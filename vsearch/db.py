"""SQLite storage for videos and photos, their segments, and the segment embeddings.

Tables:
  files       one row per video or photo on MEGA, with how far ingestion got
  segments    time ranges of a video: one row per clip, plus one for the whole video
              (is_video = 1), which runs from 0 to the video's length.
              A photo has a single row (is_image = 1) from 0 to 0
  embeddings  one vector per segment and model, as raw float32 bytes; read one with
              np.frombuffer(vec, dtype=np.float32)
"""

import sqlite3
from pathlib import Path
from collections.abc import Iterable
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
"""


class Segment(TypedDict):
    start: float  # seconds from the start of the video
    end: float
    is_video: bool  # True for the whole video, False for a clip or a photo
    is_image: bool  # True for a photo
    transcript: str
    vec: np.ndarray  # L2-normalized


def _load_config() -> str:
    with open(ROOT / "config.yaml", encoding="utf-8") as f:
        return yaml.safe_load(f)["db"]["path"]


def connect(path: str | Path | None = None) -> sqlite3.Connection:
    """Open the database (by default the one in config.yaml), creating any missing tables."""
    path = ROOT / (path or _load_config())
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

def load_embeddings(conn, model: str) -> tuple[np.ndarray, np.ndarray]:
    """Return (segment ids, N x dim float32 matrix) for one model, for building FAISS."""
    rows = conn.execute(
        "SELECT e.segment_id, e.vec FROM embeddings e "
        "JOIN segments s ON s.id = e.segment_id "
        "WHERE e.model = ? AND s.deleted = 0 ORDER BY e.segment_id", (model,)
    ).fetchall()
    ids = np.array([r[0] for r in rows], dtype=np.int64)
    vecs = np.stack([np.frombuffer(r[1], dtype=np.float32) for r in rows]) if rows else np.empty((0, 0), np.float32)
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