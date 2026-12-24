"""Step 01: download videos and photos from MEGA into the raw data directory.

Requires MEGAcmd (https://mega.io/cmd). Sign in once with `mega-login`; MEGAcmd
keeps the session, so no credentials are handled here.

Usage: python scripts/01_sync_mega.py /Videos/clip.mp4
"""

import argparse
import os
import re
import shutil
import subprocess
import sys
import time
import uuid
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path, PurePosixPath
from typing import Any


ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))  # so vsearch imports when run as a script

from vsearch import megapipe  # noqa: E402
from vsearch.config import load_config, resolve  # noqa: E402


def _load_config() -> dict[str, Any]:
    return load_config()["script"]


def _run_mega(client: str, *args: str) -> subprocess.CompletedProcess[str]:
    try:
        return subprocess.run(
            [client, *args],
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            encoding="utf-8",
            errors="replace",
        )
    except FileNotFoundError as e:
        raise RuntimeError(
            f"MEGAcmd not found at {client}. Install it from https://mega.io/cmd "
            "or set script.download.mega_client in config.yaml."
        ) from e


def _run_mega_fast(client: str, *args: str) -> subprocess.CompletedProcess[str]:
    """Like _run_mega for the commands in megapipe.COMMANDS, but without starting a program."""
    try:
        code, output = megapipe.run(*args)
    except megapipe.PipeUnavailable:
        return _run_mega(client, *args)
    return subprocess.CompletedProcess([client, *args], code, output)


@contextmanager
def _temp_dir(parent: Path) -> Iterator[Path]:
    """Make a temporary folder that MEGAcmd can write to, and delete it afterwards.

    Not tempfile: on Windows it only lets the folder's owner in, which locks out MEGAcmd's
    server when this runs as administrator and the server doesn't. A plain mkdir inherits
    the parent's permissions.
    """
    path = parent / f".partial-{uuid.uuid4().hex}"
    path.mkdir(parents=True)
    try:
        yield path
    finally:
        for _ in range(10):
            shutil.rmtree(path, ignore_errors=True)
            if not path.exists():
                break
            time.sleep(0.2)


def _move(source: Path, target: Path) -> None:
    """Move a finished download into place, waiting if another program still has it open."""
    for attempt in range(20):
        try:
            source.replace(target)
            return
        except PermissionError:  # MEGAcmd or a virus scanner, usually for a moment
            if attempt == 19:
                raise
            time.sleep(0.5)


def _require_login(client: str) -> None:
    result = _run_mega_fast(client, "whoami")
    if result.returncode != 0:
        raise RuntimeError(
            "Could not confirm a MEGA sign-in. Run `mega-login` first. "
            f"MEGAcmd said: {result.stdout.strip()}"
        )


def list_media(folder: str) -> dict[str, str]:
    """Return {handle: remote path} for every video and photo in a MEGA folder, subfolders included.

    These are the files with an extension in script.ingest.video_extensions or
    image_extensions.
    """
    config = _load_config()
    client = os.path.expandvars(config["download"]["mega_client"])
    ingest = config["ingest"]
    extensions = {
        f".{e.lower()}" for e in ingest["video_extensions"] + ingest["image_extensions"]
    }

    _require_login(client)
    folder = "/" + folder.strip("/")
    result = _run_mega(client, "find", folder, "--type=f", "--show-handles")
    if result.returncode != 0:
        raise RuntimeError(f"Could not list {folder} on MEGA: {result.stdout.strip()}")

    files = re.findall(r"^(/.+) <(H:[\w-]+)>$", result.stdout, re.MULTILINE)
    return {
        handle: path
        for path, handle in files
        if PurePosixPath(path).suffix.lower() in extensions
    }


# One line of `ls -l`: FLAGS VERS SIZE DATE NAME, where DATE is ISO (as requested below) or,
# if this MEGAcmd ignores --time-format, the default "04Feb2021 17:25:52". --show-handles
# adds the handle before NAME, as a bare H:xxx (unlike `find`, which puts <H:xxx> after it).
_LS_LINE = re.compile(
    r"^(?P<flags>\S{4})\s+(?P<vers>\S+)\s+(?P<size>\S+)\s+"
    r"(?P<date>\d{4}-\d\d-\d\dT\d\d:\d\d:\d\d\S*|\d{1,2}[A-Za-z]{3}\d{4} \d\d:\d\d:\d\d)\s+"
    r"(?:<?(?P<handle>H:[\w-]+)>?\s+)?(?P<name>.+?)\s*$"
)


def list_folder(folder: str) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    """Return (subfolders, files) directly inside a MEGA folder, each sorted by name.

    Each is {name, path, handle}; files also have size (bytes, or None if unknown).
    Unlike list_media, every file is returned, whatever its extension.
    Raises RuntimeError if the folder can't be listed (not signed in, no such folder).
    """
    client = os.path.expandvars(_load_config()["download"]["mega_client"])
    folder = "/" + folder.strip("/")
    result = _run_mega_fast(
        client, "ls", "-l", "--show-handles", "--time-format=ISO6081_WITH_TIME", folder
    )
    if result.returncode != 0:
        raise RuntimeError(f"Could not list {folder} on MEGA: {result.stdout.strip()}")

    folders, files = [], []
    lines = [line for line in result.stdout.splitlines()
             if line.strip() and not line.lstrip().startswith("FLAGS")]
    for line in lines:
        match = _LS_LINE.match(line)
        if not match:
            continue
        name = match["name"]
        entry = {
            "name": name,
            "path": f"{folder.rstrip('/')}/{name}",
            "handle": match["handle"],
        }
        if match["flags"].startswith("d"):
            folders.append(entry)
        else:
            entry["size"] = int(match["size"]) if match["size"].isdigit() else None
            files.append(entry)
    if lines and not folders and not files:
        raise RuntimeError(f"Could not read MEGAcmd's listing of {folder}: {result.stdout.strip()}")
    key = lambda e: e["name"].lower()  # noqa: E731
    return sorted(folders, key=key), sorted(files, key=key)


# exit codes for a file without a preview (MEGA's API_ENOENT), or no such file (MCMD_NOTFOUND)
_NO_PREVIEW = (9, 53)


def download_preview(path: str, target: Path) -> bool:
    """Save the preview MEGA stores for a file (or else its thumbnail) as target.

    MEGA makes these when a photo or video is uploaded from its apps, so nothing has to
    be downloaded but a small JPEG. Returns False if the file has neither. Raises
    RuntimeError if MEGA couldn't be asked, which says nothing about whether it has one.
    """
    client = os.path.expandvars(_load_config()["download"]["mega_client"])
    target.parent.mkdir(parents=True, exist_ok=True)
    for command in ("preview", "thumbnail"):
        with _temp_dir(target.parent) as tmp:
            out = tmp / "preview.jpg"
            for attempt in range(2):
                result = _run_mega_fast(client, command, path, str(out))
                # MEGAclient.exe drops the minus sign of the exit codes
                if result.returncode == 0 or abs(result.returncode) in _NO_PREVIEW:
                    break
                if attempt:
                    raise RuntimeError(f"MEGA {command} failed: {result.stdout.strip()}")
                time.sleep(0.3)
            if result.returncode != 0:
                continue
            # depending on the version, the JPEG is written to that path or into a folder there
            found = [out] if out.is_file() else [p for p in tmp.rglob("*") if p.is_file()]
            if found and found[0].stat().st_size > 0:
                _move(found[0], target)
                return True
    return False


def serve(handle: str) -> str:
    """Have MEGAcmd serve one file for streaming, and return its URL on this machine.

    MEGAcmd keeps serving it, even after a restart, until unserve is called.
    """
    client = os.path.expandvars(_load_config()["download"]["mega_client"])
    result = _run_mega(client, "webdav", handle)
    # "Serving via webdav <path>: http://127.0.0.1:4443/<handle>/<name>"
    urls = re.findall(r"http://(?:127\.0\.0\.1|\[::1\]):\d+/.*", result.stdout)
    if result.returncode != 0 or not urls:
        raise RuntimeError(f"MEGAcmd could not stream the file: {result.stdout.strip()}")
    return urls[-1].strip()


def unserve(handle: str) -> None:
    """Stop serving a file; the file itself is untouched. Fine if it isn't being served."""
    client = os.path.expandvars(_load_config()["download"]["mega_client"])
    result = _run_mega(client, "webdav", "-d", handle)
    if result.returncode != 0 and "is not served" not in result.stdout:
        raise RuntimeError(f"MEGAcmd could not stop streaming: {result.stdout.strip()}")


def download(path: str, handle: str | None = None) -> Path:
    """Download one file, given its remote MEGA path, and return its local path.

    With a handle (from list_media), the file is fetched by it and stored in its own
    folder, <raw_dir>/<handle>/, so files that share a name don't clash. Skips the
    download if the file is already there. Raises RuntimeError if not signed in to MEGA
    or if the download fails.
    """
    config = _load_config()["download"]
    client = os.path.expandvars(config["mega_client"])
    raw_dir = resolve(config["raw_dir"])
    if handle is not None:
        raw_dir /= handle.removeprefix("H:")

    target = raw_dir / PurePosixPath(path).name
    if target.is_file():
        return target

    _require_login(client)
    raw_dir.mkdir(parents=True, exist_ok=True)
    # Download to a temp dir first so an interrupted transfer never looks complete.
    with _temp_dir(raw_dir) as tmp:
        result = _run_mega(client, "get", handle or path, str(tmp))
        if result.returncode != 0:
            raise RuntimeError(f"MEGA download failed for {path}: {result.stdout.strip()}")

        items = list(tmp.iterdir())
        if len(items) != 1 or not items[0].is_file():
            raise RuntimeError(f"Expected {path} to be a single file on MEGA")
        _move(items[0], target)

    return target


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description="Download a file from MEGA.")
    parser.add_argument("path", help="remote MEGA path, e.g. /Videos/clip.mp4")
    print(download(parser.parse_args().path))
