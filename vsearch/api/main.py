"""Web API and UI: uvicorn vsearch.api.main:app --reload

Endpoints (all JSON unless noted):
  GET  /api/config               defaults for the settings panel
  GET  /api/feed?seed&offset     a shuffled page of clips and photos for the home page
  GET  /api/search?q&k&threshold&max_per_video
                                 text search; "#dog #beach" searches tags instead
  POST /api/search/image?...     image search; the body is the image file itself
  GET  /api/media/{id}           the original video or photo (file)
  GET  /api/thumb/{id}           a JPEG thumbnail (file)
  GET  /api/import?since         status and new log lines of the MEGA import
  POST /api/import               start one: {"folder": "/Videos", "limit": 5}
  POST /api/import/cancel
  POST /api/reindex              rebuild the FAISS index (e.g. after captions change)
"""

import io
import random
import sqlite3
import threading
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path, PurePosixPath
from typing import Any

import yaml
from fastapi import FastAPI, HTTPException, Query, Request
from fastapi.responses import FileResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, Field

from vsearch import db
from vsearch.api import importer, media

ROOT = Path(__file__).resolve().parent.parent.parent
MAX_UPLOAD = 50 * 1024 * 1024

app = FastAPI(title="vsearch")

# the embedding model isn't safe to call from several threads at once
_model_lock = threading.Lock()


def _load_config() -> dict[str, Any]:
    with open(ROOT / "config.yaml", encoding="utf-8") as f:
        return yaml.safe_load(f)


@contextmanager
def _connect() -> Iterator[sqlite3.Connection]:
    conn = db.connect()
    try:
        yield conn
    finally:
        conn.close()


def _file_tags(conn: sqlite3.Connection, handles: set[str]) -> dict[str, list[str]]:
    if not handles:
        return {}
    return {h: sorted(t) for h, t in db.file_tags(conn).items() if h in handles}


def _items(
    conn: sqlite3.Connection, ids: list[int], scores: dict[int, float] | None = None
) -> list[dict[str, Any]]:
    """Turn segment ids into what the UI shows, in the same order."""
    rows = db.get_segments(conn, ids)
    tags = _file_tags(conn, {r["mega_handle"] for r in rows})
    items = []
    for r in rows:
        path = PurePosixPath(r["mega_path"].replace("\\", "/"))
        kind = "image" if r["is_image"] else "video" if r["is_video"] else "clip"
        items.append({
            "id": r["id"],
            "handle": r["mega_handle"],
            "path": str(path),
            "name": path.name,
            "folder": str(path.parent),
            "kind": kind,
            "start": r["start_s"],
            "end": r["end_s"],
            "score": None if scores is None else scores.get(r["id"]),
            "transcript": r["transcript"] or "",
            "tags": tags.get(r["mega_handle"], []),
            "playable": kind == "image" or path.suffix.lower() in media.BROWSER_VIDEO,
        })
    return items


def _cap_per_file(items: list[dict[str, Any]], max_per_video: int) -> list[dict[str, Any]]:
    counts: dict[str, int] = {}
    kept = []
    for item in items:
        n = counts.get(item["handle"], 0)
        if n < max_per_video:
            kept.append(item)
            counts[item["handle"]] = n + 1
    return kept


# ---- settings, feed and search ------------------------------------------------------


@app.get("/api/config")
def get_config() -> dict[str, Any]:
    config = _load_config()
    return {
        "defaults": config["app"]["defaults"],
        "mega_folder": config["script"]["ingest"].get("mega_folder"),
    }


@app.get("/api/feed")
def feed(seed: int = 0, offset: int = Query(0, ge=0), limit: int | None = None) -> dict[str, Any]:
    """Every clip and photo in a shuffled order fixed by seed, a page at a time.

    The order goes round-robin over files: one random clip of each file comes before
    the second clip of any, so the top of the feed isn't one long video.
    """
    limit = limit or _load_config()["app"]["feed_page"]
    with _connect() as conn:
        rows = conn.execute(
            "SELECT id, mega_handle FROM segments WHERE deleted = 0 AND is_video = 0"
        ).fetchall()
        rng = random.Random(seed)
        by_file: dict[str, list[int]] = {}
        for segment_id, handle in rows:
            by_file.setdefault(handle, []).append(segment_id)
        rounds: list[list[int]] = []
        for ids in by_file.values():
            rng.shuffle(ids)
            for i, segment_id in enumerate(ids):
                if i == len(rounds):
                    rounds.append([])
                rounds[i].append(segment_id)
        order: list[int] = []
        for r in rounds:
            rng.shuffle(r)
            order += r
        page = order[offset:offset + limit]
        return {
            "items": _items(conn, page),
            "next": offset + limit if offset + limit < len(order) else None,
            "total": len(order),
        }


def _results(
    hits: list[tuple[int, float]], max_per_video: int
) -> dict[str, Any]:
    with _connect() as conn:
        items = _items(conn, [i for i, _ in hits], dict(hits))
    shown = _cap_per_file(items, max_per_video)
    return {"items": shown, "hits": len(items)}


@app.get("/api/search")
def search_text(
    q: str = Query(..., min_length=1),
    k: int = Query(100, ge=1, le=5000),
    threshold: float = Query(0.2, ge=-1, le=1),
    max_per_video: int = Query(3, ge=1),
) -> dict[str, Any]:
    from vsearch import search

    words = q.split()
    if words and all(w.startswith("#") and len(w) > 1 for w in words):
        tags = [w[1:] for w in words]
        with _connect() as conn:
            ids = search.search_by_tag(conn, tags, k)
            items = _items(conn, ids)
        return {"items": items, "hits": len(items), "tags": tags}

    with _model_lock:
        hits = search.recall_k(q, k, threshold)
    return _results(hits, max_per_video)


@app.post("/api/search/image")
async def search_image(
    request: Request,
    k: int = Query(100, ge=1, le=5000),
    threshold: float = Query(0.2, ge=-1, le=1),
    max_per_video: int = Query(3, ge=1),
) -> dict[str, Any]:
    from starlette.concurrency import run_in_threadpool

    from vsearch import search

    body = await request.body()
    if not body:
        raise HTTPException(400, "Send the image as the request body")
    if len(body) > MAX_UPLOAD:
        raise HTTPException(413, "Image is too large")

    def run() -> list[tuple[int, float]]:
        with _model_lock:
            return search.recall_k_image(io.BytesIO(body), k, threshold)

    try:
        hits = await run_in_threadpool(run)
    except Exception as e:  # mostly Pillow failing to open it
        if type(e).__name__ in ("UnidentifiedImageError", "DecompressionBombError"):
            raise HTTPException(400, f"Could not read that image: {e}") from e
        raise
    return await run_in_threadpool(_results, hits, max_per_video)


# ---- media --------------------------------------------------------------------------


def _segment(segment_id: int) -> tuple[dict[str, Any], Path]:
    with _connect() as conn:
        rows = db.get_segments(conn, [segment_id])
    if not rows:
        raise HTTPException(404, "No such segment")
    row = rows[0]
    source = media.raw_path(row["mega_handle"], row["mega_path"])
    if source is None:
        raise HTTPException(404, "The original file isn't on disk")
    return row, source


@app.get("/api/media/{segment_id}")
def get_media(segment_id: int) -> FileResponse:
    row, source = _segment(segment_id)
    if row["is_image"]:
        source = media.browser_image(source)
    # FileResponse handles Range requests, so the browser can seek in videos
    return FileResponse(source, headers={"Cache-Control": "private, max-age=3600"})


@app.get("/api/thumb/{segment_id}")
def get_thumb(segment_id: int) -> FileResponse:
    row, source = _segment(segment_id)
    # a frame a little into the clip is less often a black transition frame
    at = row["start_s"] + min(1.0, (row["end_s"] - row["start_s"]) / 2)
    try:
        thumb = media.thumbnail(source, at, bool(row["is_image"]))
    except Exception as e:
        raise HTTPException(500, f"Could not make a thumbnail: {e}") from e
    return FileResponse(thumb, media_type="image/jpeg",
                        headers={"Cache-Control": "private, max-age=86400"})


# ---- import and index ---------------------------------------------------------------


class ImportRequest(BaseModel):
    folder: str = Field(min_length=1)
    limit: int | None = Field(default=None, ge=1)


@app.get("/api/import")
def import_status(since: int = Query(0, ge=0)) -> dict[str, Any]:
    return importer.job.status(since)


@app.post("/api/import")
def import_start(req: ImportRequest) -> dict[str, Any]:
    try:
        importer.job.start(req.folder.strip(), req.limit)
    except RuntimeError as e:
        raise HTTPException(409, str(e)) from e
    return importer.job.status()


@app.post("/api/import/cancel")
def import_cancel() -> dict[str, Any]:
    importer.job.cancel()
    return importer.job.status()


@app.post("/api/reindex")
def reindex() -> dict[str, str]:
    importer.rebuild_index()
    return {"state": "done"}


# ---- the UI -------------------------------------------------------------------------

app.mount(
    "/",
    StaticFiles(directory=ROOT / _load_config()["app"]["static_dir"], html=True),
    name="ui",
)
