"""Run the pipeline on a MEGA folder or one local file and store the results.

Each MEGA video is downloaded (step 01), cut into clips and transcribed (02) and embedded
(03), then its clips and the whole video are added to the database. Several videos are
processed at once: script.ingest in config.yaml sets how many processes run steps 02 and
03, each with its own copy of the model.

Photos take the same route, but are only shrunk and embedded, and get a single segment.

With --file, one video or photo already on disk goes through steps 02 and 03 only. It is read in
place, not copied, and needs no MEGA sign-in.

Once a file is stored, its proxy folder and the download are deleted, unless
script.ingest.keep_proxy or keep_raw is true. Files given with --file are never deleted.

Safe to stop and rerun: finished videos are skipped and failed ones are retried last.

While it runs it reports each stage as a video enters it, then how long each stage took and
its speed as a multiple of realtime (seconds of video handled per second of work). In a
terminal a status line at the bottom refreshes every second; when output goes to a file the
status is printed every script.ingest.status_interval seconds instead.

Usage:
  python scripts/ingest.py /Videos --limit 5
  python scripts/ingest.py --file clip.mp4
"""

import argparse
import hashlib
import importlib
import json
import shutil
import sys
import time
from collections import Counter, deque
from collections.abc import Callable
from concurrent.futures import (
    FIRST_COMPLETED,
    BrokenExecutor,
    Executor,
    Future,
    ProcessPoolExecutor,
    ThreadPoolExecutor,
    wait,
)
from dataclasses import dataclass, field
from pathlib import Path
from sqlite3 import Connection
from typing import IO, Any, TypeVar

import numpy as np
import yaml

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))  # so vsearch imports when run as a script

from vsearch import db  # noqa: E402
from vsearch.config import load_config, resolve  # noqa: E402

T = TypeVar("T")

STAGES = ("download", "prepare", "embed")
STAGE_VERBS = {"download": "downloading", "prepare": "preparing", "embed": "embedding"}


@dataclass
class Job:
    handle: str
    path: str
    stage: str = "download"  # then "prepare", then "embed"
    raw: Path | None = None
    clip_dir: Path | None = None  # its proxy folder, known after "prepare"
    sha256: str = ""
    started: float = 0.0  # perf_counter when its download was submitted
    size: int = 0  # bytes of the raw file
    duration: float | None = None  # seconds of video, known after "prepare"
    is_image: bool = False
    times: dict[str, float] = field(default_factory=dict)  # work seconds per stage


def _load_config() -> dict[str, Any]:
    with open(ROOT / "config.yaml", encoding="utf-8") as f:
        return yaml.safe_load(f)


# ---- timing and reporting -----------------------------------------------------------


def _timed(step: Callable[..., T], *args: Any) -> tuple[float, T]:
    """Run step in the worker and return how long it took there (excludes queue wait)."""
    began = time.perf_counter()
    result = step(*args)
    return time.perf_counter() - began, result


def _fmt_time(seconds: float) -> str:
    if seconds < 60:
        return f"{seconds:.1f}s"
    minutes, secs = divmod(int(seconds), 60)
    if minutes < 60:
        return f"{minutes}m{secs:02d}s"
    hours, minutes = divmod(minutes, 60)
    return f"{hours}h{minutes:02d}m"


def _fmt_size(size: float) -> str:
    for unit in ("B", "KB", "MB", "GB"):
        if size < 1024 or unit == "GB":
            return f"{size:.0f} {unit}" if unit == "B" else f"{size:.1f} {unit}"
        size /= 1024
    raise AssertionError  # unreachable


def _fmt_speed(media_seconds: float, work_seconds: float) -> str:
    """Speed as a multiple of realtime, e.g. '4.2x realtime'."""
    if work_seconds <= 0:
        return "instant"
    return f"{media_seconds / work_seconds:.1f}x realtime"


def _media_info(clip_dir: Path) -> tuple[float, bool]:
    """Return (seconds of video, is_image) from the clips.json step 02 wrote."""
    manifest = json.loads((clip_dir / "clips.json").read_text(encoding="utf-8"))
    clips = manifest["clips"]
    return (clips[-1]["end"] if clips else 0.0), manifest.get("is_image", False)


def _describe(job: Job) -> str:
    if job.is_image:
        return "photo"
    if job.duration is not None:
        return f"{_fmt_time(job.duration)} of video"
    return _fmt_size(job.size) if job.size else ""


def _stage_report(job: Job) -> str:
    """One stage per part, e.g. 'download 4.1s (52.3 MB/s), prepare 1m10s (10.7x realtime)'."""
    parts = []
    for stage in STAGES:
        if stage not in job.times:
            continue
        took = job.times[stage]
        if stage == "download":
            speed = f"{_fmt_size(job.size / took)}/s" if took > 0.05 and job.size else "cached"
        elif job.is_image or not job.duration:
            speed = ""
        else:
            speed = _fmt_speed(job.duration, took)
        parts.append(f"{stage} {_fmt_time(took)}" + (f" ({speed})" if speed else ""))
    return ", ".join(parts)


class Progress:
    """Prints events, and keeps a status line.

    In a terminal the status line sits at the bottom and is redrawn in place; otherwise
    (output piped to a file) it is printed as a normal line every `interval` seconds.
    """

    def __init__(self, interval: float) -> None:
        self.live = sys.stdout.isatty()
        self.interval = interval
        self.began = time.perf_counter()
        self._last_printed = self.began
        self._drawn = False

    def elapsed(self) -> float:
        return time.perf_counter() - self.began

    def _clear(self) -> None:
        if self._drawn:
            width = shutil.get_terminal_size().columns
            sys.stdout.write("\r" + " " * (width - 1) + "\r")
            self._drawn = False

    def event(self, message: str) -> None:
        self._clear()
        print(message, flush=True)

    def status(self, text: str) -> None:
        text = f"[{_fmt_time(self.elapsed())}] {text}"
        if self.live:
            width = shutil.get_terminal_size().columns
            if len(text) > width - 1:
                text = text[: width - 4] + "..."
            sys.stdout.write("\r" + text.ljust(width - 1))
            sys.stdout.flush()
            self._drawn = True
        elif time.perf_counter() - self._last_printed >= self.interval:
            self._last_printed = time.perf_counter()
            print(text, flush=True)

    def close(self) -> None:
        self._clear()


# The steps are imported inside these functions so that each process only loads the
# libraries and model it needs.


def _hash_file(path: Path) -> str:
    with open(path, "rb") as f:
        return hashlib.file_digest(f, "sha256").hexdigest()


def _download(path: str, handle: str) -> tuple[Path, str]:
    """Download a video and return its local path and sha256."""
    raw = importlib.import_module("01_sync_mega").download(path, handle)
    return raw, _hash_file(raw)


def _prepare(raw: Path) -> Path:
    return importlib.import_module("02_prepare_media").prepare(raw)


def _delete_proxy(clip_dir: Path) -> str | None:
    """Delete one file's proxy folder; return a warning if that didn't work."""
    # Step 02 takes an existing folder as finished, so rename it first: a half-deleted one
    # must not be reused.
    trash = clip_dir.with_name(f".partial-{clip_dir.name}")
    try:
        clip_dir.rename(trash)
        shutil.rmtree(trash)
    except OSError as e:
        return f"warning: could not delete proxy folder {clip_dir}: {e}"
    return None


def _hold(handle: str) -> IO[str]:
    """Mark a file's download folder as in use, so the web UI doesn't clean it up.

    Windows doesn't let anyone delete the mark while it is open here. Release it with _release.
    """
    folder = resolve(load_config()["script"]["download"]["raw_dir"]) / handle.removeprefix("H:")
    folder.mkdir(parents=True, exist_ok=True)
    return open(folder / ".in-use", "w", encoding="utf-8")


def _release(mark: IO[str]) -> None:
    mark.close()
    path = Path(mark.name)
    path.unlink(missing_ok=True)
    try:
        path.parent.rmdir()  # if the download failed
    except OSError:
        pass


def _delete_raw(raw: Path, handle: str) -> str | None:
    """Delete one file's download from MEGA; return a warning if that didn't work."""
    # Downloads are in a folder named after the handle; anything else isn't ours to delete.
    if not handle.startswith("H:") or raw.parent.name != handle.removeprefix("H:"):
        return f"warning: not deleting {raw}: it isn't in a download folder"
    try:
        raw.unlink(missing_ok=True)
    except OSError as e:  # e.g. it is being watched in the web UI
        return f"warning: could not delete download {raw}: {e}"
    try:
        raw.parent.rmdir()
    except OSError:
        pass  # something else is in there
    return None


def _embed(clip_dir: Path) -> list[db.Segment]:
    embeddings = importlib.import_module("03_embed_clips").embed_clips(clip_dir)
    return _load_segments(clip_dir, embeddings)


def _load_segments(clip_dir: Path, embeddings: Path) -> list[db.Segment]:
    """Read the output of steps 02 and 03 as one segment per clip plus the whole video.

    A photo gives just one segment.
    """
    manifest = json.loads((clip_dir / "clips.json").read_text(encoding="utf-8"))
    clips, is_image = manifest["clips"], manifest.get("is_image", False)
    speech = json.loads((clip_dir / "transcript.json").read_text(encoding="utf-8"))

    def text_between(start: float, end: float) -> str:
        # Same overlap rule as step 03, so this is the text that was embedded.
        return " ".join(
            s["text"] for s in speech if s["start"] < end and s["end"] > start
        ).strip()

    with np.load(embeddings) as saved:
        clip_vecs, video_vec = saved["clips"], saved["video"]

    segments: list[db.Segment] = [
        {
            "start": clip["start"],
            "end": clip["end"],
            "is_video": False,
            "is_image": is_image,
            "transcript": text_between(clip["start"], clip["end"]),
            "vec": vec,
        }
        for clip, vec in zip(clips, clip_vecs, strict=True)
    ]
    if is_image:
        return segments
    segments.append(
        {
            "start": 0.0,
            "end": clips[-1]["end"],
            "is_video": True,
            "is_image": False,
            "transcript": " ".join(s["text"] for s in speech).strip(),
            "vec": video_vec,
        }
    )
    return segments


def _process(
    conn: Connection,
    todo: dict[str, str],
    model: str,
    prepare_workers: int,
    embed_workers: int,
    status_interval: float,
    keep_proxy: bool,
    keep_raw: bool,
) -> int:
    """Run every video in todo ({handle: path}) through the steps; return how many failed.

    Only this process writes to the database.
    """
    queue = deque(Job(handle, path) for handle, path in todo.items())
    # Stops downloads from running far ahead of the GPU and filling the disk.
    max_active = 2 * (prepare_workers + embed_workers)
    running: dict[Future[Any], Job] = {}
    # Copies of the same video share a proxy directory, so only one runs at a time.
    busy: set[str] = set()
    parked: list[Job] = []
    held: dict[str, IO[str]] = {}  # {handle: mark on its download folder}
    finished = failed = 0
    total = len(todo)
    width = len(str(total))

    # Totals over the videos that finished, for the speed figures and the summary.
    media_done = 0.0  # seconds of video stored
    bytes_done = 0
    stage_work: Counter[str] = Counter()  # work seconds per stage, videos only
    stage_media: Counter[str] = Counter()  # seconds of video per stage
    photos = 0

    progress = Progress(status_interval)

    pools: dict[str, Executor] = {
        "download": ThreadPoolExecutor(1),
        "prepare": ProcessPoolExecutor(prepare_workers),
        "embed": ProcessPoolExecutor(embed_workers),
    }
    pools_size = {"download": 1, "prepare": prepare_workers, "embed": embed_workers}

    def tag() -> str:
        return f"[{finished:>{width}}/{total}]"

    def start(job: Job, stage: str, *args: Any) -> None:
        job.stage = stage
        if stage == "download":
            job.started = time.perf_counter()
        step = {"download": _download, "prepare": _prepare, "embed": _embed}[stage]
        running[pools[stage].submit(_timed, step, *args)] = job
        about = _describe(job)
        suffix = f" ({about})" if about else ""
        progress.event(f"{tag()} {STAGE_VERBS[stage]:<11} {job.path}{suffix}")

    def status() -> None:
        counts = Counter(job.stage for job in running.values())
        stages = " | ".join(
            f"{stage} {counts[stage]}/{pools_size[stage]}" for stage in STAGES
        )
        extra = f" | waiting {len(parked)}" if parked else ""
        line = f"{finished}/{total} done"
        if failed:
            line += f" ({failed} failed)"
        line += f" | {stages}{extra} | queued {len(queue)}"
        elapsed = progress.elapsed()
        if media_done:
            line += f" | {_fmt_time(media_done)} of video, {_fmt_speed(media_done, elapsed)}"
        if 0 < finished < total:
            line += f" | ETA {_fmt_time(elapsed / finished * (total - finished))}"
        progress.status(line)

    try:
        while queue or running:
            while queue and len(running) + len(parked) < max_active:
                job = queue.popleft()
                held[job.handle] = _hold(job.handle)
                start(job, "download", job.path, job.handle)

            # The timeout keeps Ctrl+C responsive on Windows, and refreshes the status.
            done, _ = wait(running, timeout=1, return_when=FIRST_COMPLETED)
            for future in done:
                job = running.pop(future)
                stored = False
                try:
                    took, result = future.result()
                    job.times[job.stage] = took
                    if job.stage == "download":
                        job.raw, job.sha256 = result
                        job.size = job.raw.stat().st_size
                        if job.sha256 in busy:
                            parked.append(job)
                            progress.event(
                                f"{tag()} {'waiting':<11} {job.path} "
                                "(same file as one already running)"
                            )
                        else:
                            busy.add(job.sha256)
                            start(job, "prepare", job.raw)
                        continue
                    if job.stage == "prepare":
                        job.clip_dir = result
                        job.duration, job.is_image = _media_info(result)
                        start(job, "embed", result)
                        continue
                    db.save_video(conn, job.handle, job.sha256, model, result)
                    outcome = "done"
                    stored = True
                except BrokenExecutor as e:
                    raise RuntimeError(
                        f"A worker process crashed during the {job.stage} step. "
                        "Rerun to continue; if it keeps happening, lower the worker "
                        "counts under script.ingest in config.yaml."
                    ) from e
                except Exception as e:
                    outcome = f"FAILED ({job.stage}): {type(e).__name__}: {e}"
                    db.mark_failed(conn, job.handle, f"{job.stage}: {type(e).__name__}: {e}")
                    failed += 1

                finished += 1
                wall = time.perf_counter() - job.started
                if outcome == "done":
                    bytes_done += job.size
                    if job.is_image:
                        photos += 1
                    elif job.duration:
                        media_done += job.duration
                        for stage, took in job.times.items():
                            stage_work[stage] += took
                            stage_media[stage] += job.duration
                    summary = f"done in {_fmt_time(wall)}"
                    if job.duration and not job.is_image:
                        summary += f" ({_describe(job)}, {_fmt_speed(job.duration, wall)} overall)"
                    outcome = f"{summary}\n{' ' * (len(tag()) + 1)}{_stage_report(job)}"
                progress.event(f"{tag()} {job.path}: {outcome}")
                _release(held.pop(job.handle))
                if stored and not keep_raw and job.raw is not None:
                    if warning := _delete_raw(job.raw, job.handle):
                        progress.event(warning)
                busy.discard(job.sha256)
                copy = next((j for j in parked if j.sha256 == job.sha256), None)
                if copy is not None:
                    parked.remove(copy)
                    busy.add(copy.sha256)
                    start(copy, "prepare", copy.raw)
                elif stored and not keep_proxy and job.clip_dir is not None:
                    # A waiting copy reuses the folder, so only the last one deletes it.
                    if warning := _delete_proxy(job.clip_dir):
                        progress.event(warning)
            status()
    finally:
        progress.close()
        for pool in pools.values():
            pool.shutdown(cancel_futures=True)
        for mark in held.values():
            _release(mark)

    elapsed = progress.elapsed()
    print(
        f"\nTook {_fmt_time(elapsed)} for {finished} files "
        f"({_fmt_size(bytes_done)} of source media)"
    )
    if media_done:
        print(
            f"  {_fmt_time(media_done)} of video at {_fmt_speed(media_done, elapsed)} overall"
            + (f", plus {photos} photos" if photos else "")
        )
        for stage in STAGES:
            if stage_work[stage]:
                # Per worker: how fast one worker gets through video in this stage.
                print(
                    f"  {stage:<8} {_fmt_time(stage_work[stage]):>7} of work, "
                    f"{_fmt_speed(stage_media[stage], stage_work[stage])} per worker "
                    f"x {pools_size[stage]} worker(s)"
                )
    elif photos:
        print(f"  {photos} photos")
    return failed


def ingest(folder: str, limit: int | None = None) -> int:
    """Ingest up to limit unfinished files from a MEGA folder; return how many failed."""
    config = _load_config()
    settings = config["script"]["ingest"]

    print(f"Listing {folder} on MEGA...", flush=True)
    began = time.perf_counter()
    media = importlib.import_module("01_sync_mega").list_media(folder)
    print(f"Found {len(media)} files in {_fmt_time(time.perf_counter() - began)}")
    conn = db.connect()
    try:
        db.add_files(conn, media)
        statuses = db.file_statuses(conn)
        unfinished = [h for h in media if statuses[h] != "done"]
        # Failed files go last, so they can't use up the limit on every run.
        unfinished.sort(key=lambda h: statuses[h] == "failed")
        todo = {h: media[h] for h in unfinished[:limit]}
        print(
            f"{len(media)} files in {folder}: {len(media) - len(unfinished)} already "
            f"done, processing {len(todo)} with {settings['prepare_workers']} prepare "
            f"and {settings['embed_workers']} embed worker(s)"
        )
        if not todo:
            return 0
        failed = _process(
            conn,
            todo,
            config["models"]["embed_model"],
            settings["prepare_workers"],
            settings["embed_workers"],
            settings.get("status_interval", 30),
            settings.get("keep_proxy", False),
            settings.get("keep_raw", False),
        )
        print(f"Finished: {len(todo) - failed} added, {failed} failed")
        return failed
    finally:
        conn.close()


def ingest_file(path: str | Path) -> bool:
    """Run one local video or photo through steps 02 and 03 and store it; return whether it worked.

    Local files have no MEGA handle, so they are registered as "local:<sha256>". A file
    that was moved or renamed is therefore still recognized as done.
    """
    source = Path(path).resolve()
    if not source.is_file():
        raise FileNotFoundError(f"No such file: {source}")
    config = _load_config()
    model = config["models"]["embed_model"]
    keep_proxy = config["script"]["ingest"].get("keep_proxy", False)

    sha256 = _hash_file(source)
    handle = f"local:{sha256}"
    conn = db.connect()
    try:
        db.add_files(conn, {handle: str(source)})
        if db.file_statuses(conn)[handle] == "done":
            print(f"{source}: already done")
            return True

        job = Job(handle, str(source), size=source.stat().st_size, sha256=sha256)
        began = time.perf_counter()
        try:
            job.stage = "prepare"
            print(f"{source}: preparing ({_describe(job)})", flush=True)
            job.times["prepare"], clip_dir = _timed(_prepare, source)
            job.duration, job.is_image = _media_info(clip_dir)
            job.stage = "embed"
            print(f"{source}: embedding ({_describe(job)})", flush=True)
            job.times["embed"], segments = _timed(_embed, clip_dir)
        except Exception as e:
            error = f"{type(e).__name__}: {e}"
            db.mark_failed(conn, handle, f"{job.stage}: {error}")
            print(f"{source}: FAILED ({job.stage}) after "
                  f"{_fmt_time(time.perf_counter() - began)}: {error}")
            return False

        db.save_video(conn, handle, sha256, model, segments)
        wall = time.perf_counter() - began
        summary = f"done in {_fmt_time(wall)}"
        if job.duration and not job.is_image:
            summary += f" ({_describe(job)}, {_fmt_speed(job.duration, wall)})"
        print(f"{source}: {summary}, {len(segments)} segments"
              + (f" from {clip_dir}" if keep_proxy else ""))
        print(f"  {_stage_report(job)}")
        if not keep_proxy and (warning := _delete_proxy(clip_dir)):
            print(warning)
        return True
    finally:
        conn.close()


def _positive(value: str) -> int:
    number = int(value)
    if number < 1:
        raise argparse.ArgumentTypeError("must be at least 1")
    return number


if __name__ == "__main__":
    sys.stdout.reconfigure(errors="replace")  # video names may not fit the console encoding
    parser = argparse.ArgumentParser(
        description="Ingest every video and photo in a MEGA folder, or one local file."
    )
    parser.add_argument(
        "folder",
        nargs="?",
        help="remote MEGA folder, e.g. /Videos (default: script.ingest.mega_folder)",
    )
    parser.add_argument("--file", type=Path, help="ingest this local file instead of a MEGA folder")
    parser.add_argument(
        "--limit", type=_positive, help="process at most this many files from the MEGA folder"
    )
    args = parser.parse_args()
    if args.file is not None:
        if args.folder or args.limit:
            parser.error("--file can't be combined with a MEGA folder or --limit")
        if not args.file.is_file():
            parser.error(f"no such file: {args.file}")
        sys.exit(0 if ingest_file(args.file) else 1)

    folder = args.folder or _load_config()["script"]["ingest"]["mega_folder"]
    if not folder:
        parser.error(
            "give a MEGA folder or --file, or set script.ingest.mega_folder in config.yaml"
        )
    sys.exit(1 if ingest(folder, args.limit) else 0)
