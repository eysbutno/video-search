"""Step 01: download videos and photos from MEGA into the raw data directory.

Requires MEGAcmd (https://mega.io/cmd). Sign in once with `mega-login`; MEGAcmd
keeps the session, so no credentials are handled here.

Usage: python scripts/01_sync_mega.py /Videos/clip.mp4
"""

import argparse
import os
import re
import subprocess
import tempfile
from pathlib import Path, PurePosixPath
from typing import Any

import yaml

ROOT = Path(__file__).resolve().parent.parent


def _load_config() -> dict[str, Any]:
    with open(ROOT / "config.yaml", encoding="utf-8") as f:
        return yaml.safe_load(f)["script"]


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


def _require_login(client: str) -> None:
    result = _run_mega(client, "whoami")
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
# if this MEGAcmd ignores --time-format, the default "04Feb2021 17:25:52". The handle that
# --show-handles adds is taken out of the line first.
_LS_LINE = re.compile(
    r"^(?P<flags>\S{4})\s+(?P<vers>\S+)\s+(?P<size>\S+)\s+"
    r"(?P<date>\d{4}-\d\d-\d\dT\d\d:\d\d:\d\d\S*|\d{1,2}[A-Za-z]{3}\d{4} \d\d:\d\d:\d\d)\s+"
    r"(?P<name>.+?)\s*$"
)
_HANDLE = re.compile(r"\s*<(H:[\w-]+)>")


def list_folder(folder: str) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    """Return (subfolders, files) directly inside a MEGA folder, each sorted by name.

    Each is {name, path, handle}; files also have size (bytes, or None if unknown).
    Unlike list_media, every file is returned, whatever its extension.
    Raises RuntimeError if the folder can't be listed (not signed in, no such folder).
    """
    client = os.path.expandvars(_load_config()["download"]["mega_client"])
    folder = "/" + folder.strip("/")
    result = _run_mega(
        client, "ls", "-l", "--show-handles", "--time-format=ISO6081_WITH_TIME", folder
    )
    if result.returncode != 0:
        raise RuntimeError(f"Could not list {folder} on MEGA: {result.stdout.strip()}")

    folders, files = [], []
    lines = [line for line in result.stdout.splitlines()
             if line.strip() and not line.lstrip().startswith("FLAGS")]
    for line in lines:
        handle_match = _HANDLE.search(line)
        match = _LS_LINE.match(_HANDLE.sub("", line))
        if not match:
            continue
        name = match["name"]
        entry = {
            "name": name,
            "path": f"{folder.rstrip('/')}/{name}",
            "handle": handle_match[1] if handle_match else None,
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


def download_preview(path: str, target: Path) -> bool:
    """Save the preview MEGA stores for a file (or else its thumbnail) as target.

    MEGA makes these when a photo or video is uploaded from its apps, so nothing has to
    be downloaded but a small JPEG. Returns False if the file has neither.
    """
    client = os.path.expandvars(_load_config()["download"]["mega_client"])
    target.parent.mkdir(parents=True, exist_ok=True)
    for command in ("preview", "thumbnail"):
        with tempfile.TemporaryDirectory(dir=target.parent, prefix=".partial-") as tmp:
            out = Path(tmp) / "preview.jpg"
            result = _run_mega(client, command, path, str(out))
            if result.returncode != 0:
                continue
            # depending on the version, the JPEG is written to that path or into a folder there
            found = [out] if out.is_file() else [p for p in Path(tmp).rglob("*") if p.is_file()]
            if found and found[0].stat().st_size > 0:
                found[0].replace(target)
                return True
    return False


def download(path: str, handle: str | None = None) -> Path:
    """Download one file, given its remote MEGA path, and return its local path.

    With a handle (from list_media), the file is fetched by it and stored in its own
    folder, <raw_dir>/<handle>/, so files that share a name don't clash. Skips the
    download if the file is already there. Raises RuntimeError if not signed in to MEGA
    or if the download fails.
    """
    config = _load_config()["download"]
    client = os.path.expandvars(config["mega_client"])
    raw_dir = ROOT / config["raw_dir"]
    if handle is not None:
        raw_dir /= handle.removeprefix("H:")

    target = raw_dir / PurePosixPath(path).name
    if target.is_file():
        return target

    _require_login(client)
    raw_dir.mkdir(parents=True, exist_ok=True)
    # Download to a temp dir first so an interrupted transfer never looks complete.
    with tempfile.TemporaryDirectory(dir=raw_dir, prefix=".partial-") as tmp:
        result = _run_mega(client, "get", handle or path, tmp)
        if result.returncode != 0:
            raise RuntimeError(f"MEGA download failed for {path}: {result.stdout.strip()}")

        items = list(Path(tmp).iterdir())
        if len(items) != 1 or not items[0].is_file():
            raise RuntimeError(f"Expected {path} to be a single file on MEGA")
        items[0].replace(target)

    return target


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description="Download a file from MEGA.")
    parser.add_argument("path", help="remote MEGA path, e.g. /Videos/clip.mp4")
    print(download(parser.parse_args().path))
