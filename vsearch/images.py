"""Open photos the same way for ingestion and for image queries."""

from pathlib import Path
from typing import Any, BinaryIO

import yaml
from PIL import Image, ImageOps
from pillow_heif import register_heif_opener

ROOT = Path(__file__).resolve().parent.parent

register_heif_opener()  # lets Pillow open HEIC/HEIF, the iPhone default


def _load_config() -> dict[str, Any]:
    with open(ROOT / "config.yaml", encoding="utf-8") as f:
        return yaml.safe_load(f)["script"]


def is_image(path: str | Path) -> bool:
    """True if the extension is in script.ingest.image_extensions."""
    extensions = {e.lower() for e in _load_config()["ingest"]["image_extensions"]}
    return Path(path).suffix.lower().removeprefix(".") in extensions


def load_image(source: str | Path | BinaryIO) -> Image.Image:
    """Return an upright RGB copy, its shorter side at most script.proxy.image_max_res."""
    max_res = _load_config()["proxy"]["image_max_res"]
    with Image.open(source) as opened:
        # Phones store photos sideways with a rotation tag, so apply it.
        image = ImageOps.exif_transpose(opened).convert("RGB")
    scale = max_res / min(image.size)
    if scale < 1:
        width, height = image.size
        size = (round(width * scale), round(height * scale))
        image = image.resize(size, Image.Resampling.LANCZOS)
    return image
