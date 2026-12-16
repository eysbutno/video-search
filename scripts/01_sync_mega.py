"""Step 01: download videos from MEGA into the raw data directory.

Requires MEGAcmd (https://mega.io/cmd). Sign in once with `mega-login`; MEGAcmd
keeps the session, so no credentials are handled here.

Usage: python scripts/01_sync_mega.py /Videos/clip.mp4
"""

import argparse
import os
import subprocess
import tempfile
from pathlib import Path, PurePosixPath

import yaml

ROOT = Path(__file__).resolve().parent.parent


def _load_config() -> dict[str, str]:
    with open(ROOT / "config.yaml", encoding="utf-8") as f:
        return yaml.safe_load(f)["script"]["download"]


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


def download(path: str) -> Path:
    """Download one file, given its remote MEGA path, and return its local path.

    Skips the download if a file with the same name is already in the raw directory.
    Raises RuntimeError if not signed in to MEGA or if the download fails.
    """
    config = _load_config()
    client = os.path.expandvars(config["mega_client"])
    raw_dir = ROOT / config["raw_dir"]

    _require_login(client)

    target = raw_dir / PurePosixPath(path).name
    if target.is_file():
        return target

    raw_dir.mkdir(parents=True, exist_ok=True)
    # Download to a temp dir first so an interrupted transfer never looks complete.
    with tempfile.TemporaryDirectory(dir=raw_dir, prefix=".partial-") as tmp:
        result = _run_mega(client, "get", path, tmp)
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
