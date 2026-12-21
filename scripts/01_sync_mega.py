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
