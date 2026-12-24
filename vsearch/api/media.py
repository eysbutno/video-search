"""Find a segment's original file on disk and make browser-friendly versions of it."""

import hashlib
import os
import threading
from pathlib import Path, PurePosixPath
from typing import Any

from vsearch.config import load_config, resolve


ROOT = Path(__file__).resolve().parent.parent.parent

# Extensions a browser can show directly; others get converted (photos) or can't play (videos).
BROWSER_VIDEO = {".mp4", ".m4v", ".mov", ".webm", ".mkv"}
BROWSER_IMAGE = {".jpg", ".jpeg", ".png", ".webp", ".bmp", ".gif"}


def _load_config() -> dict[str, Any]:
    return load_config()


def raw_path(handle: str, mega_path: str) -> Path | None:
    """Return where the original file is, or None if it isn't on disk.

    MEGA files are in <raw_dir>/<handle without "H:">/<name> (see 01_sync_mega.download);
    files added with ingest.py --file are read in place, so mega_path is their local path.
    """
    if handle.startswith("local:"):
        path = Path(mega_path)
    else:
        raw_dir = resolve(_load_config()["script"]["download"]["raw_dir"])
        path = raw_dir / handle.removeprefix("H:") / PurePosixPath(mega_path).name
    return path if path.is_file() else None


def raw_handles() -> set[str]:
    """Return the MEGA handles that have a download folder; only these can have a raw_path.

    Much quicker than asking raw_path about every file of a big folder.
    """
    raw_dir = resolve(_load_config()["script"]["download"]["raw_dir"])
    try:
        return {f"H:{name}" for name in os.listdir(raw_dir)}
    except FileNotFoundError:
        return set()


# One lock per cache file: two requests making the same thumbnail at once would otherwise
# race, and on Windows replacing a file another request has open fails.
_locks: dict[str, threading.Lock] = {}
_locks_guard = threading.Lock()


def _lock(target: Path) -> threading.Lock:
    with _locks_guard:
        return _locks.setdefault(target.name, threading.Lock())


def _cache_dir() -> Path:
    path = resolve(_load_config()["app"]["thumb_dir"])
    path.mkdir(parents=True, exist_ok=True)
    return path


def photo_dir() -> Path:
    """Return where photos converted for the browser are kept."""
    return resolve(_load_config()["app"]["thumb_dir"]) / "photos"


def _cache_name(source: Path, *parts: object) -> str:
    stat = source.stat()
    key = f"{source}|{stat.st_size}|{stat.st_mtime_ns}|" + "|".join(map(str, parts))
    return hashlib.sha1(key.encode()).hexdigest() + ".jpg"


def thumbnail(source: Path, at: float, is_image: bool) -> Path:
    """Return a cached JPEG of a photo, or of the video frame `at` seconds in."""
    size = _load_config()["app"]["thumb_size"]
    target = _cache_dir() / _cache_name(source, "thumb", size, round(at, 2))
    if target.is_file():
        return target
    with _lock(target):
        if not target.is_file():  # another request may have made it while this one waited
            _make_thumbnail(source, at, is_image, size, target)
    return target


def _make_thumbnail(source: Path, at: float, is_image: bool, size: int, target: Path) -> None:
    from PIL import Image

    if is_image:
        from vsearch.images import load_image

        image = load_image(source)
    else:
        import cv2

        capture = cv2.VideoCapture(str(source))
        try:
            capture.set(cv2.CAP_PROP_POS_MSEC, at * 1000)
            ok, frame = capture.read()
            if not ok:  # seeking past the end, or a stream cv2 can't seek: use the first frame
                capture.set(cv2.CAP_PROP_POS_MSEC, 0)
                ok, frame = capture.read()
        finally:
            capture.release()
        if not ok:
            raise RuntimeError(f"Could not read a frame from {source}")
        image = Image.fromarray(cv2.cvtColor(frame, cv2.COLOR_BGR2RGB))

    image.thumbnail((size, size), Image.Resampling.LANCZOS)
    temp = target.with_suffix(".tmp")
    image.save(temp, "JPEG", quality=85)
    temp.replace(target)


def browser_image(source: Path) -> Path:
    """Return the photo itself if a browser can show it, else a cached JPEG copy (e.g. HEIC)."""
    if source.suffix.lower() in BROWSER_IMAGE:
        return source
    photo_dir().mkdir(parents=True, exist_ok=True)
    target = photo_dir() / _cache_name(source, "full")
    if target.is_file():
        return target
    with _lock(target):
        if not target.is_file():
            from vsearch.images import load_image

            temp = target.with_suffix(".tmp")
            load_image(source).save(temp, "JPEG", quality=90)
            temp.replace(target)
    return target
