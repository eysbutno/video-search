"""Read config.yaml, parsing it again only when it has changed."""

import os
from pathlib import Path
from typing import Any

import yaml

ROOT = Path(__file__).resolve().parent.parent
PATH = ROOT / "config.yaml"

_cached: tuple[tuple[int, int], dict[str, Any]] | None = None  # ((mtime, size), config)


def load_config() -> dict[str, Any]:
    """Return the whole config. It is shared between callers, so don't change it.

    Parsing takes several milliseconds, which adds up when it is needed for every file of a
    folder. Edits to the file still apply without a restart.
    """
    global _cached
    stat = PATH.stat()
    version = (stat.st_mtime_ns, stat.st_size)
    cached = _cached  # another thread may replace it meanwhile
    if cached is None or cached[0] != version:
        with open(PATH, encoding="utf-8") as f:
            cached = _cached = (version, yaml.safe_load(f))
    return cached[1]


def resolve(path: str) -> Path:
    """Return a path from the config: variables filled in, and relative to the repo root."""
    return ROOT / os.path.expandvars(path)
