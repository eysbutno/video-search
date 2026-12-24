"""Keep only the most recently used thumbnails, photos and videos on disk.

app.cache in config.yaml says how many of each. The rest are deleted; they can be fetched
from MEGA again. Files are ordered by access time, which mark_used sets: the modification
time can't be used, since the names of thumbnails depend on it.
"""

import os
import re
import threading
import time
from collections.abc import Iterator
from pathlib import Path

from vsearch.api import media, mega
from vsearch.config import load_config, resolve

SETTLE = 5  # seconds to wait after a new file, to handle a burst of them in one go
INTERVAL = 300  # seconds between checks anyway: ingest.py downloads files too

IN_USE = ".in-use"  # in the folder of a download that ingest.py is working on, which holds it open

_FOLDER = re.compile(r"^[\w-]+$")  # downloads are in a folder named after their handle


def mark_used(path: Path) -> None:
    try:
        os.utime(path, ns=(time.time_ns(), path.stat().st_mtime_ns))
    except OSError:
        pass  # just deleted, or read-only


def _files(folder: Path) -> list[Path]:
    try:
        return [Path(e.path) for e in os.scandir(folder) if e.is_file()]
    except OSError:
        return []


def _busy(folder: Path) -> bool:
    """Whether a download is being written, or used by ingest.py."""
    try:
        if any(e.name.startswith(".partial-") for e in os.scandir(folder)):
            return True
        (folder / IN_USE).unlink(missing_ok=True)  # one left by a crash can be deleted
    except OSError:
        return True
    return False


def _downloads() -> Iterator[tuple[Path, str]]:
    """Yield (file, 'video' or 'image') for every finished download."""
    raw_dir = resolve(load_config()["script"]["download"]["raw_dir"])
    try:
        folders = [Path(e.path) for e in os.scandir(raw_dir) if e.is_dir() and _FOLDER.match(e.name)]
    except OSError:
        return
    kinds = mega.kinds()
    for folder in folders:
        found = [(f, kinds[f.suffix.lower()]) for f in _files(folder) if f.suffix.lower() in kinds]
        if found and not _busy(folder):
            yield from found


def _keep(files: list[Path], count: int) -> int:
    """Delete all but the `count` last used files; return how many were deleted."""
    used = []
    for file in files:
        try:
            used.append((file.stat().st_atime_ns, file))
        except OSError:
            pass
    deleted = 0
    for _, file in sorted(used, reverse=True)[count:]:
        try:
            file.unlink()
            deleted += 1
        except OSError:
            pass  # being sent to the browser; next time
    return deleted


def prune() -> int:
    """Delete what is over the limits; return how many files."""
    config = load_config()
    limits = config["app"]["cache"]
    thumb_dir = resolve(config["app"]["thumb_dir"])
    thumbs = [f for d in (thumb_dir, thumb_dir / "mega") for f in _files(d) if f.suffix == ".jpg"]
    deleted = _keep(thumbs, limits["thumbnails"])

    images = [f for f in _files(media.photo_dir()) if f.suffix == ".jpg"]
    videos = []
    if not config["script"]["ingest"].get("keep_raw", False):  # else downloads are meant to stay
        for file, kind in _downloads():
            (videos if kind == "video" else images).append(file)
    deleted += _keep(images, limits["images"])
    deleted += _keep(videos, limits["videos"])
    for folder in {f.parent for f in images + videos}:
        try:
            folder.rmdir()
        except OSError:
            pass  # not empty
    return deleted


class Pruner:
    def __init__(self) -> None:
        self._changed = threading.Event()
        self._stop = threading.Event()

    def start(self) -> None:
        self._stop.clear()
        self._changed.set()  # check once at the start
        threading.Thread(target=self._run, daemon=True).start()

    def close(self) -> None:
        self._stop.set()
        self._changed.set()

    def changed(self) -> None:
        """Say that there may be a new file."""
        self._changed.set()

    def _run(self) -> None:
        while not self._stop.is_set():
            self._changed.wait(INTERVAL)
            if self._stop.wait(SETTLE):
                return
            self._changed.clear()
            try:
                prune()
            except Exception as e:  # e.g. config.yaml is being edited; keep going
                print(f"could not clean the cache: {type(e).__name__}: {e}")


pruner = Pruner()
