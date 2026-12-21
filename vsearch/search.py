from vsearch import db
from vsearch import embed
from pathlib import Path
from typing import BinaryIO
import numpy as np
import yaml
import faiss
import sqlite3
import os

ROOT = Path(__file__).resolve().parent.parent


def _load_config() -> dict:
    with open(ROOT / "config.yaml", encoding="utf-8") as f:
        return yaml.safe_load(f)


def _index_path() -> Path:
    return ROOT / _load_config()["db"]["index_path"]


def build_index(conn: sqlite3.Connection) -> None:
    ids, vecs = db.load_embeddings(conn, _load_config()["models"]["embed_model"])
    path = _index_path()
    if len(vecs) == 0:
        # nothing to index: remove any old index so searches return nothing
        path.unlink(missing_ok=True)
        return

    # using flat indexing, cuz I'm assuming HNSW/similar not needed
    index = faiss.index_factory(vecs.shape[1], "IDMap,Flat", faiss.METRIC_INNER_PRODUCT)
    index.add_with_ids(np.ascontiguousarray(vecs, dtype=np.float32), ids)

    # write to temp, then replace (for atomic rewrites)
    path.parent.mkdir(parents=True, exist_ok=True)
    temp = path.with_suffix(".tmp")
    faiss.write_index(index, str(temp))
    os.replace(temp, path)


# the loaded index and the modification time of the file it came from
_cache: tuple[faiss.Index, int] | None = None


def _get_index() -> faiss.Index | None:
    """Return the index, loading it again only when the file has changed."""
    global _cache
    path = _index_path()
    try:
        mtime = path.stat().st_mtime_ns
    except FileNotFoundError:
        _cache = None
        return None
    if _cache is None or _cache[1] != mtime:
        _cache = (faiss.read_index(str(path)), mtime)
    return _cache[0]


def _search(qry_vec: np.ndarray, k: int, thresh: float) -> list[tuple[int, float]]:
    index = _get_index()
    if index is None or index.ntotal == 0:
        return []
    qry_vec = np.ascontiguousarray(qry_vec, dtype=np.float32).reshape(1, -1)
    scores, ids = index.search(qry_vec, k)
    return [(int(i), float(s)) for i, s in zip(ids[0], scores[0]) if i != -1 and s >= thresh]


def recall_k(qry: str, k: int, thresh: float) -> list[tuple[int, float]]:
    """Return up to k (segment id, cosine similarity) pairs scoring at least thresh, best first."""
    return _search(embed.embed_text(qry), k, thresh)


def recall_k_image(image: str | Path | BinaryIO, k: int, thresh: float) -> list[tuple[int, float]]:
    """Like recall_k, but the query is an image: a path, or an open binary file (e.g. an upload)."""
    return _search(embed.embed_image(image), k, thresh)

def search_by_tag(conn: sqlite3.Connection, tags: list[str], k: int) -> list[int]:
    """Return at most k media with the listed tags"""
    return sorted(db.files_with_tags(conn, tags))[:k]
