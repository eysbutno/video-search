"""Import the pipeline scripts (scripts/01_sync_mega.py, scripts/caption.py) as modules."""

import importlib.util
from functools import cache
from pathlib import Path
from types import ModuleType

ROOT = Path(__file__).resolve().parent.parent.parent


@cache
def load(name: str) -> ModuleType:
    """Load scripts/<name>.py once; names may start with a digit, unlike a normal import."""
    spec = importlib.util.spec_from_file_location(f"vsearch_script_{name}", ROOT / "scripts" / f"{name}.py")
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module
