"""SQLite storage for videos and photos, their segments, and the segment embeddings.

Tables:
  files       one row per video or photo on MEGA, with how far ingestion got
  segments    time ranges of a video: one row per clip, plus one for the whole video
              (is_video = 1), which runs from 0 to the video's length.
              A photo has a single row (is_image = 1) from 0 to 0
  embeddings  one vector per segment and model, as raw float32 bytes; read one with
              np.frombuffer(vec, dtype=np.float32)
  fuzzy_captions  free-text descriptions of a file or folder, with their embeddings. They
              are blended into the segment vectors by load_embeddings; the vectors in
              the embeddings table never include them
  hard_captions   exact tags on a file or folder

A caption on a folder also covers its subfolders, including files added later. Folders are
stored by path, so a folder's captions don't follow it if it is moved or renamed on MEGA.
"""

import sqlite3
from pathlib import Path
from collections.abc import Iterable, Iterator
from typing import Any, TypedDict

import numpy as np
import yaml

ROOT = Path(__file__).resolve().parent.parent

SCHEMA = """
CREATE TABLE IF NOT EXISTS files (
    mega_handle TEXT PRIMARY KEY,         -- stays the same if the file is moved on MEGA
    mega_path   TEXT NOT NULL,
    sha256      TEXT,                     -- also the name of the proxy directory
    status      TEXT NOT NULL DEFAULT 'pending',  -- pending, done or failed
    error       TEXT                      -- why it failed
);

CREATE TABLE IF NOT EXISTS segments (
    id          INTEGER PRIMARY KEY,      -- auto-assigned 1, 2, 3...
    mega_handle TEXT NOT NULL REFERENCES files(mega_handle),
    start_s     REAL NOT NULL,
    end_s       REAL NOT NULL,
    is_video    INTEGER NOT NULL,         -- 1 = the whole video, 0 = one clip of it
    status      TEXT,
    sha256      TEXT,
    transcript  TEXT,
    tags        TEXT,                     -- JSON string, e.g. '["dog","beach"]'
    model       TEXT,
    deleted     INTEGER NOT NULL DEFAULT 0,
    is_image    INTEGER NOT NULL DEFAULT 0  -- 1 = a photo, so the times mean nothing
);
CREATE INDEX IF NOT EXISTS segments_by_file ON segments(mega_handle);

CREATE TABLE IF NOT EXISTS embeddings (
    segment_id INTEGER NOT NULL REFERENCES segments(id),
    model      TEXT NOT NULL,       -- models.embed_model from config.yaml
    dim        INTEGER NOT NULL,
    vec        BLOB NOT NULL,       -- float32 bytes, already L2-normalized
    PRIMARY KEY (segment_id, model)
);

-- In both caption tables, exactly one of mega_handle and folder is set.
CREATE TABLE IF NOT EXISTS fuzzy_captions (
    mega_handle TEXT UNIQUE REFERENCES files(mega_handle),
    folder      TEXT UNIQUE,        -- no trailing slash, except for the root "/"
    caption     TEXT NOT NULL,
    model       TEXT NOT NULL,      -- the model that made vec
    vec         BLOB NOT NULL,      -- float32 bytes, already L2-normalized
    CHECK ((mega_handle IS NULL) <> (folder IS NULL))
);

CREATE TABLE IF NOT EXISTS hard_captions (
    mega_handle TEXT REFERENCES files(mega_handle),
    folder      TEXT,
    tag         TEXT NOT NULL,      -- lowercase
    UNIQUE (mega_handle, tag),
    UNIQUE (folder, tag),
    CHECK ((mega_handle IS NULL) <> (folder IS NULL))
);
CREATE INDEX IF NOT EXISTS hard_captions_by_tag ON hard_captions(tag);
"""


class Segment(TypedDict):
    start: float  # seconds from the start of the video
    end: float
    is_video: bool  # True for the whole video, False for a clip or a photo
    is_image: bool  # True for a photo
    transcript: str
    vec: np.ndarray  # L2-normalized


def _load_config() -> dict[str, Any]:
    with open(ROOT / "config.yaml", encoding="utf-8") as f:
        return yaml.safe_load(f)


def connect(path: str | Path | None = None) -> sqlite3.Connection:
    """Open the database (by default the one in config.yaml), creating any missing tables."""
    path = ROOT / (path or _load_config()["db"]["path"])
    path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(path)
    conn.execute("PRAGMA foreign_keys = ON")
    conn.execute("PRAGMA journal_mode = WAL")  # lets the web UI read during an ingest
    conn.executescript(SCHEMA)
    # Databases made before photos were supported don't have this column yet.
    if "is_image" not in {row[1] for row in conn.execute("PRAGMA table_info(segments)")}:
        conn.execute("ALTER TABLE segments ADD COLUMN is_image INTEGER NOT NULL DEFAULT 0")
    return conn


def add_files(conn: sqlite3.Connection, files: dict[str, str]) -> None:
    """Register videos, given as {handle: path}. Known ones only get their path updated."""
    with conn:
        conn.executemany(
            "INSERT INTO files (mega_handle, mega_path) VALUES (?, ?) "
            "ON CONFLICT (mega_handle) DO UPDATE SET mega_path = excluded.mega_path",
            files.items(),
        )


def file_statuses(conn: sqlite3.Connection) -> dict[str, str]:
    """Return {handle: status} for every registered video."""
    return dict(conn.execute("SELECT mega_handle, status FROM files"))


def mark_failed(conn: sqlite3.Connection, handle: str, error: str) -> None:
    with conn:
        conn.execute(
            "UPDATE files SET status = 'failed', error = ? WHERE mega_handle = ?",
            (error, handle),
        )


def save_video(
    conn: sqlite3.Connection, handle: str, sha256: str, model: str, segments: list[Segment]
) -> None:
    """Store a video's segments and embeddings and mark it done, all or nothing.

    Replaces any segments the video already has. It must be registered with add_files.
    """
    with conn:
        conn.execute(
            "DELETE FROM embeddings WHERE segment_id IN "
            "(SELECT id FROM segments WHERE mega_handle = ?)",
            (handle,),
        )
        conn.execute("DELETE FROM segments WHERE mega_handle = ?", (handle,))
        for s in segments:
            row = conn.execute(
                "INSERT INTO segments (mega_handle, start_s, end_s, is_video, is_image, sha256, "
                "transcript) VALUES (?, ?, ?, ?, ?, ?, ?)",
                (handle, s["start"], s["end"], int(s["is_video"]), int(s["is_image"]), sha256,
                 s["transcript"]),
            )
            vec = np.asarray(s["vec"], dtype=np.float32)
            conn.execute(
                "INSERT INTO embeddings (segment_id, model, dim, vec) VALUES (?, ?, ?, ?)",
                (row.lastrowid, model, vec.size, vec.tobytes()),
            )
        conn.execute(
            "UPDATE files SET status = 'done', sha256 = ?, error = NULL WHERE mega_handle = ?",
            (sha256, handle),
        )


def file_paths(conn: sqlite3.Connection) -> dict[str, str]:
    """Return {handle: path} for every registered file."""
    return dict(conn.execute("SELECT mega_handle, mega_path FROM files"))


def normalize_folder(folder: str) -> str:
    """Return a folder path the way the caption tables store it."""
    return folder.replace("\\", "/").rstrip("/") or "/"


def parent_folders(path: str) -> Iterator[str]:
    """Yield every folder containing path, nearest first."""
    path = normalize_folder(path)
    while path != "/" and "/" in path:
        path = path.rpartition("/")[0] or "/"
        yield path


def _target(handle: str | None, folder: str | None) -> tuple[str, str]:
    """Return the (column, value) that identifies a captioned file or folder."""
    if (handle is None) == (folder is None):
        raise ValueError("Give either a handle or a folder")
    if handle is not None:
        return "mega_handle", handle
    return "folder", normalize_folder(folder)


def set_fuzzy_caption(
    conn: sqlite3.Connection,
    caption: str,
    model: str,
    vec: np.ndarray,
    *,
    handle: str | None = None,
    folder: str | None = None,
) -> None:
    """Set the fuzzy caption of a file or folder, replacing any it has.

    vec is the L2-normalized embedding of caption by model. Search results change once
    the index is rebuilt.
    """
    column, value = _target(handle, folder)
    with conn:
        conn.execute(
            f"INSERT INTO fuzzy_captions ({column}, caption, model, vec) VALUES (?, ?, ?, ?) "
            f"ON CONFLICT ({column}) DO UPDATE SET caption = excluded.caption, "
            "model = excluded.model, vec = excluded.vec",
            (value, caption, model, np.asarray(vec, dtype=np.float32).tobytes()),
        )


def remove_fuzzy_caption(
    conn: sqlite3.Connection, *, handle: str | None = None, folder: str | None = None
) -> bool:
    """Remove the fuzzy caption of a file or folder; return whether it had one."""
    column, value = _target(handle, folder)
    with conn:
        return conn.execute(f"DELETE FROM fuzzy_captions WHERE {column} = ?", (value,)).rowcount > 0


def list_fuzzy_captions(conn: sqlite3.Connection) -> list[dict[str, Any]]:
    """Return every fuzzy caption as {mega_handle, folder, caption, model}."""
    rows = conn.execute("SELECT mega_handle, folder, caption, model FROM fuzzy_captions")
    return [dict(zip(("mega_handle", "folder", "caption", "model"), r)) for r in rows]


def _normalize_tag(tag: str) -> str:
    tag = tag.strip().lower()
    if not tag:
        raise ValueError("A tag can't be empty")
    return tag


def add_tags(
    conn: sqlite3.Connection,
    tags: Iterable[str],
    *,
    handle: str | None = None,
    folder: str | None = None,
) -> None:
    """Add hard captions to a file or folder. Tags it already has are left alone."""
    column, value = _target(handle, folder)
    rows = [(value, _normalize_tag(t)) for t in tags]
    with conn:
        conn.executemany(
            f"INSERT INTO hard_captions ({column}, tag) VALUES (?, ?) "
            f"ON CONFLICT ({column}, tag) DO NOTHING",
            rows,
        )


def remove_tags(
    conn: sqlite3.Connection,
    tags: Iterable[str],
    *,
    handle: str | None = None,
    folder: str | None = None,
) -> int:
    """Remove hard captions set directly on a file or folder; return how many it had."""
    column, value = _target(handle, folder)
    rows = [(value, _normalize_tag(t)) for t in tags]
    with conn:
        return conn.executemany(
            f"DELETE FROM hard_captions WHERE {column} = ? AND tag = ?", rows
        ).rowcount


def list_tags(conn: sqlite3.Connection) -> list[dict[str, Any]]:
    """Return every hard caption as {mega_handle, folder, tag}, without inheritance."""
    rows = conn.execute("SELECT mega_handle, folder, tag FROM hard_captions ORDER BY tag")
    return [dict(zip(("mega_handle", "folder", "tag"), r)) for r in rows]


def file_tags(conn: sqlite3.Connection) -> dict[str, set[str]]:
    """Return {handle: tags} for every tagged file, counting tags on any folder above it."""
    by_handle: dict[str, set[str]] = {}
    by_folder: dict[str, set[str]] = {}
    for row in list_tags(conn):
        if row["folder"] is None:
            by_handle.setdefault(row["mega_handle"], set()).add(row["tag"])
        else:
            by_folder.setdefault(row["folder"], set()).add(row["tag"])
    result = {}
    for handle, path in file_paths(conn).items():
        inherited = (by_folder.get(f, set()) for f in parent_folders(path))
        if tags := by_handle.get(handle, set()).union(*inherited):
            result[handle] = tags
    return result


def files_with_tags(conn: sqlite3.Connection, _tags: list[str]) -> set[int]:
    """Return the whole-file segment id of each file with all the tags.

    That is the is_video segment of a video, or the only segment of a photo. Tags count
    whether they are set on the file or on any folder above it. Files that aren't ingested
    yet have no segments, so they are left out.
    """
    tags_set = {_normalize_tag(t) for t in _tags}
    handles = {handle for handle, tags in file_tags(conn).items() if tags_set <= tags}
    rows = conn.execute(
        "SELECT id, mega_handle FROM segments WHERE (is_video = 1 OR is_image = 1) AND deleted = 0"
    )
    return {segment_id for segment_id, handle in rows if handle in handles}


def _blend_captions(vecs: np.ndarray, captions: list[np.ndarray], weight: float) -> np.ndarray:
    """Mix caption vectors into each row of vecs; they share weight equally."""
    blended = (1 - weight) * vecs + weight / len(captions) * np.sum(captions, axis=0)
    return blended / np.linalg.norm(blended, axis=1, keepdims=True)


def load_embeddings(conn: sqlite3.Connection, model: str) -> tuple[np.ndarray, np.ndarray]:
    """Return (segment ids, N x dim float32 matrix) for one model, for building FAISS.

    Fuzzy captions are blended in with captions.fuzzy_weight from config.yaml. A file uses
    its own caption and that of the nearest captioned folder above it. With both, each gets
    half the weight; with one, it gets all of it; with neither, the vectors are unchanged.
    """
    rows = conn.execute(
        "SELECT e.segment_id, e.vec, s.mega_handle FROM embeddings e "
        "JOIN segments s ON s.id = e.segment_id "
        "WHERE e.model = ? AND s.deleted = 0 ORDER BY e.segment_id", (model,)
    ).fetchall()
    if not rows:
        return np.empty(0, np.int64), np.empty((0, 0), np.float32)
    ids = np.array([r[0] for r in rows], dtype=np.int64)
    vecs = np.stack([np.frombuffer(r[1], dtype=np.float32) for r in rows])

    weight = _load_config()["captions"]["fuzzy_weight"]
    if not 0 <= weight <= 1:
        raise ValueError(f"captions.fuzzy_weight must be from 0 to 1, not {weight}")
    if weight == 0:
        return ids, vecs

    by_handle: dict[str, np.ndarray] = {}
    by_folder: dict[str, np.ndarray] = {}
    for handle, folder, caption_model, vec in conn.execute(
        "SELECT mega_handle, folder, model, vec FROM fuzzy_captions"
    ):
        if caption_model != model:
            raise RuntimeError(
                f"The fuzzy caption of {handle or folder} was embedded with {caption_model}, "
                f"not {model}. Run `python scripts/caption.py reindex` to embed it again."
            )
        target, key = (by_handle, handle) if folder is None else (by_folder, folder)
        target[key] = np.frombuffer(vec, dtype=np.float32)
    if not by_handle and not by_folder:
        return ids, vecs

    rows_by_file: dict[str, list[int]] = {}
    for i, row in enumerate(rows):
        rows_by_file.setdefault(row[2], []).append(i)
    paths = file_paths(conn)
    for handle, indices in rows_by_file.items():
        captions = [by_handle[handle]] if handle in by_handle else []
        nearest = next((f for f in parent_folders(paths[handle]) if f in by_folder), None)
        if nearest is not None:
            captions.append(by_folder[nearest])
        if captions:
            vecs[indices] = _blend_captions(vecs[indices], captions, weight)
    return ids, vecs


def get_segments(conn: sqlite3.Connection, ids: Iterable[int]) -> list[dict[str, Any]]:
    """Return segment rows with their file path, for turning search hits into results.

    Rows come back in the order of ids (best hit first), skipping ids that don't exist.
    ids may be a numpy array, such as the ids FAISS returns; FAISS's -1 for "no result"
    is skipped.
    """
    ids = [int(i) for i in ids if i >= 0]  # sqlite3 can't bind numpy ints
    if not ids:
        return []
    # Set the row factory on this cursor only, so the caller's connection is unchanged.
    cursor = conn.cursor()
    cursor.row_factory = sqlite3.Row
    q = ("SELECT s.*, f.mega_path FROM segments s JOIN files f USING (mega_handle) "
         f"WHERE s.id IN ({','.join('?' * len(ids))})")
    rows = {r["id"]: dict(r) for r in cursor.execute(q, ids)}
    return [rows[i] for i in ids if i in rows]