from functools import lru_cache
from pathlib import Path
from typing import BinaryIO
from sentence_transformers import SentenceTransformer
import numpy as np
import yaml

from vsearch.images import load_image

ROOT = Path(__file__).resolve().parent.parent

def _load_config() -> str:
    with open(ROOT / "config.yaml", encoding="utf-8") as f:
        return yaml.safe_load(f)["models"]["embed_model"]

@lru_cache(maxsize=1)
def get_model() -> SentenceTransformer:
    return SentenceTransformer(_load_config(), processor_kwargs={"cap_pixels_per_frame": True})

def _normalize(vector: np.ndarray) -> np.ndarray:
    # precision error :D so have to renormalize
    return vector / np.linalg.norm(vector)

def embed_video(path: str | Path) -> np.ndarray:
    return _normalize(get_model().encode({"video": str(path)}))

def embed_video_with_sub(path: str | Path, sub: str) -> np.ndarray:
    return _normalize(get_model().encode({"video": str(path), "text": sub}))

def embed_image(image: str | Path | BinaryIO) -> np.ndarray:
    return _normalize(get_model().encode({"image": load_image(image)}))

def embed_text(text: str) -> np.ndarray:
    return _normalize(get_model().encode(text))