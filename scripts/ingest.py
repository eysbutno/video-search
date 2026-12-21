"""Run the pipeline on a MEGA folder or one local file and store the results.

Each MEGA video is downloaded (step 01), cut into clips and transcribed (02) and embedded
(03), then its clips and the whole video are added to the database. Several videos are
processed at once: script.ingest in config.yaml sets how many processes run steps 02 and
03, each with its own copy of the model.

Photos take the same route, but are only shrunk and embedded, and get a single segment.

With --file, one video or photo already on disk goes through steps 02 and 03 only. It is read in
place, not copied, and needs no MEGA sign-in.

Safe to stop and rerun: finished videos are skipped and failed ones are retried last.

Usage:
  python scripts/ingest.py /Videos --limit 5
  python scripts/ingest.py --file clip.mp4
"""

import argparse
import hashlib
import importlib
import json
import sys
from collections import deque
from concurrent.futures import (
    FIRST_COMPLETED,
    BrokenExecutor,
    Executor,
    Future,
    ProcessPoolExecutor,
    ThreadPoolExecutor,
    wait,
)
from dataclasses import dataclass
from pathlib import Path
from sqlite3 import Connection
from typing import Any

import numpy as np
import yaml

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))  # so vsearch imports when run as a script

from vsearch import db  # noqa: E402


@dataclass
class Job:
    handle: str
    path: str
    stage: str = "download"  # then "prepare", then "embed"
    raw: Path | None = None
    sha256: str = ""


def _load_config() -> dict[str, Any]:
    with open(ROOT / "config.yaml", encoding="utf-8") as f:
        return yaml.safe_load(f)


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
    conn: Connection, todo: dict[str, str], model: str, prepare_workers: int, embed_workers: int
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
    finished = failed = 0

    pools: dict[str, Executor] = {
        "download": ThreadPoolExecutor(1),
        "prepare": ProcessPoolExecutor(prepare_workers),
        "embed": ProcessPoolExecutor(embed_workers),
    }

    def start(job: Job, stage: str, *args: Any) -> None:
        job.stage = stage
        step = {"download": _download, "prepare": _prepare, "embed": _embed}[stage]
        running[pools[stage].submit(step, *args)] = job

    try:
        while queue or running:
            while queue and len(running) + len(parked) < max_active:
                job = queue.popleft()
                start(job, "download", job.path, job.handle)

            # The timeout keeps Ctrl+C responsive on Windows.
            done, _ = wait(running, timeout=1, return_when=FIRST_COMPLETED)
            for future in done:
                job = running.pop(future)
                try:
                    result = future.result()
                    if job.stage == "download":
                        job.raw, job.sha256 = result
                        if job.sha256 in busy:
                            parked.append(job)
                        else:
                            busy.add(job.sha256)
                            start(job, "prepare", job.raw)
                        continue
                    if job.stage == "prepare":
                        start(job, "embed", result)
                        continue
                    db.save_video(conn, job.handle, job.sha256, model, result)
                    outcome = "done"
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
                print(f"[{finished}/{len(todo)}] {job.path}: {outcome}", flush=True)
                busy.discard(job.sha256)
                copy = next((j for j in parked if j.sha256 == job.sha256), None)
                if copy is not None:
                    parked.remove(copy)
                    busy.add(copy.sha256)
                    start(copy, "prepare", copy.raw)
    finally:
        for pool in pools.values():
            pool.shutdown(cancel_futures=True)
    return failed


def ingest(folder: str, limit: int | None = None) -> int:
    """Ingest up to limit unfinished files from a MEGA folder; return how many failed."""
    config = _load_config()
    settings = config["script"]["ingest"]

    media = importlib.import_module("01_sync_mega").list_media(folder)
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
            f"done, processing {len(todo)}"
        )
        if not todo:
            return 0
        failed = _process(
            conn,
            todo,
            config["models"]["embed_model"],
            settings["prepare_workers"],
            settings["embed_workers"],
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
    model = _load_config()["models"]["embed_model"]

    sha256 = _hash_file(source)
    handle = f"local:{sha256}"
    conn = db.connect()
    try:
        db.add_files(conn, {handle: str(source)})
        if db.file_statuses(conn)[handle] == "done":
            print(f"{source}: already done")
            return True

        stage = "prepare"
        try:
            print(f"{source}: preparing", flush=True)
            clip_dir = _prepare(source)
            stage = "embed"
            print(f"{source}: embedding", flush=True)
            segments = _embed(clip_dir)
        except Exception as e:
            error = f"{type(e).__name__}: {e}"
            db.mark_failed(conn, handle, f"{stage}: {error}")
            print(f"{source}: FAILED ({stage}): {error}")
            return False

        db.save_video(conn, handle, sha256, model, segments)
        print(f"{source}: done, {len(segments)} segments from {clip_dir}")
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
