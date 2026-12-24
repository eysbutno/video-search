"""Browse MEGA from the web UI: folder listings, MEGA's own previews, and on-demand downloads.

Files are downloaded with 01_sync_mega.download into <raw_dir>/<handle>/, the same place
ingest.py uses, so a file opened here doesn't need downloading again when it is ingested.
"""

import re
import threading
import time
from collections import deque
from pathlib import Path, PurePosixPath
from typing import Any


from vsearch.api import media
from vsearch.api.scripts import load
from vsearch.config import load_config, resolve

ROOT = Path(__file__).resolve().parent.parent.parent

HANDLE = re.compile(r"^H:[\w-]+$")
MAX_DOWNLOADS = 2  # at once; more wait their turn


def _load_config() -> dict[str, Any]:
    return load_config()


def check_handle(handle: str) -> str:
    if not HANDLE.match(handle):
        raise ValueError(f"Not a MEGA handle: {handle}")
    return handle


def kinds() -> dict[str, str]:
    """Return {extension, with its dot: 'video' or 'image'} for the files the pipeline takes."""
    ingest = _load_config()["script"]["ingest"]
    return {
        **{f".{e.lower()}": "image" for e in ingest["image_extensions"]},
        **{f".{e.lower()}": "video" for e in ingest["video_extensions"]},
    }


def kind_of(name: str) -> str | None:
    """'video', 'image', or None for files the pipeline doesn't take."""
    return kinds().get(PurePosixPath(name).suffix.lower())


def list_folder(folder: str) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    return load("01_sync_mega").list_folder(folder)


# ---- previews ------------------------------------------------------------------------

_preview_locks: dict[str, threading.Lock] = {}
_preview_guard = threading.Lock()
# MEGAcmd calls at once. Each preview takes a round trip to MEGA of up to half a second, but
# MEGAcmd fetches all those waiting in one request, so many at once take hardly longer than one.
PREVIEW_WORKERS = 32
LATER_WORKERS = 24  # of those, for previews nobody is looking at yet; the rest stay free
_preview_slots = threading.Semaphore(PREVIEW_WORKERS + 4)  # some for tiles that ask by themselves


def preview(handle: str, path: str) -> Path | None:
    """Return a cached JPEG for a MEGA file, or None if there is none to be had.

    Uses the original if it is on disk, else the preview MEGA stores. A miss is cached
    too (as an empty file), so a folder of files without previews isn't asked about again.
    """
    check_handle(handle)
    cache_dir = resolve(_load_config()["app"]["thumb_dir"]) / "mega"
    target = cache_dir / f"{handle.removeprefix('H:')}.jpg"
    miss = target.with_suffix(".none")

    source = media.raw_path(handle, path)
    if source is not None:
        kind = kind_of(path)
        if kind is not None:
            return media.thumbnail(source, 1.0, kind == "image")

    with _preview_guard:
        lock = _preview_locks.setdefault(handle, threading.Lock())
    with lock:  # two tiles asking at once shouldn't both call MEGAcmd
        if target.is_file():
            return target
        if miss.is_file():
            return None
        with _preview_slots:
            found = load("01_sync_mega").download_preview(path, target)
        if found:
            return target
        cache_dir.mkdir(parents=True, exist_ok=True)
        miss.touch()
        return None


class Previews:
    """Fetches previews in the background, so that they are cached by the time the UI asks."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._waiting: deque[tuple[str, str]] = deque()
        self._later: deque[tuple[str, str]] = deque()  # only when nothing is waiting
        self._workers = 0
        self._on_later = 0  # workers busy with one of those

    def want(
        self, files: list[tuple[str, str]], later: list[tuple[str, str]] | None = None
    ) -> None:
        """Fetch the previews of these (handle, path), in this order.

        Replaces what was asked for before and hasn't been started: after a scroll, the
        tiles that were passed don't matter any more. `later` is for when there is nothing
        else to do; it also replaces the last one, unless it is None.
        """
        with self._lock:
            self._waiting = deque(files)
            if later is not None:
                self._later = deque(later)
            new = min(PREVIEW_WORKERS - self._workers, len(files) + len(self._later))
            self._workers += new
        for _ in range(new):
            threading.Thread(target=self._work, daemon=True).start()

    def _work(self) -> None:
        while True:
            with self._lock:
                is_later = not self._waiting
                if not is_later:
                    handle, path = self._waiting.popleft()
                elif self._later and self._on_later < LATER_WORKERS:
                    handle, path = self._later.popleft()
                    self._on_later += 1
                else:
                    self._workers -= 1
                    return
            try:
                if media.raw_path(handle, path) is None:  # else it's made when asked for
                    preview(handle, path)
            except Exception:
                pass  # the tile asks again itself, and gets the error
            if is_later:
                with self._lock:
                    self._on_later -= 1


previews = Previews()


# ---- downloads -----------------------------------------------------------------------


class Downloads:
    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._slots = threading.Semaphore(MAX_DOWNLOADS)
        self._jobs: dict[str, dict[str, Any]] = {}

    def _raw_dir(self, handle: str) -> Path:
        return resolve(_load_config()["script"]["download"]["raw_dir"]) / handle.removeprefix("H:")

    def start(self, handle: str, path: str, size: int | None = None) -> dict[str, Any]:
        check_handle(handle)
        if media.raw_path(handle, path) is not None:
            return {"state": "done", "bytes": size, "size": size}
        with self._lock:
            job = self._jobs.get(handle)
            if job is None or job["state"] in ("failed", "done"):  # done, but deleted since
                job = {"state": "queued", "error": None, "size": size, "started": time.time()}
                self._jobs[handle] = job
                threading.Thread(target=self._run, args=(handle, path, job), daemon=True).start()
        return self.status(handle, path)

    def _run(self, handle: str, path: str, job: dict[str, Any]) -> None:
        with self._slots:
            job["state"] = "downloading"
            try:
                load("01_sync_mega").download(path, handle)
                job["state"] = "done"
            except Exception as e:
                job["state"] = "failed"
                job["error"] = f"{type(e).__name__}: {e}"

    def status(self, handle: str, path: str) -> dict[str, Any]:
        check_handle(handle)
        job = self._jobs.get(handle)
        if media.raw_path(handle, path) is not None:
            return {"state": "done", "bytes": job and job["size"], "size": job and job["size"]}
        if job is None:
            return {"state": "none", "bytes": 0, "size": None}
        # bytes so far: what MEGAcmd has written into the download's temp folder
        done = 0
        for partial in self._raw_dir(handle).glob(".partial-*"):
            for f in partial.rglob("*"):
                try:
                    done += f.stat().st_size if f.is_file() else 0
                except OSError:
                    pass
        return {"state": job["state"], "bytes": done, "size": job["size"], "error": job["error"]}


downloads = Downloads()
