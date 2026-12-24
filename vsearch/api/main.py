"""Web API and UI: uvicorn vsearch.api.main:app --reload

Endpoints (all JSON unless noted):
  GET  /api/config               defaults for the settings panel
  GET  /api/feed?seed&offset     a shuffled page of clips and photos for the home page
  GET  /api/search?q&k&threshold&max_per_video
                                 text search; "#dog #beach" searches tags instead
  POST /api/search/image?...     image search; the body is the image file itself
  GET  /api/media/{id}           the original video or photo (file, or streamed from MEGA)
  GET  /api/thumb/{id}           a JPEG thumbnail (file)

  GET  /api/meta?handle|folder   tags and fuzzy captions of a file or folder, own and inherited
  POST /api/tags                 {"handle" or "folder", "path"?, "add": [...], "remove": [...]}
  POST /api/caption              {"handle" or "folder", "path"?, "caption": "..." ("" removes)}
  GET  /api/index                state of the index rebuild that caption changes start

  GET  /api/mega/ls?path         a MEGA folder: its subfolders and media files
  GET  /api/mega/thumb?handle&path   MEGA's preview of a file (file)
  POST /api/mega/previews        get several ready in advance: {"files": [{"handle", "path"}]}
  POST /api/mega/fetch           start downloading a file: {"handle", "path", "size"?}
  GET  /api/mega/fetch?handle&path   how far that download is
  GET  /api/mega/media?handle&path   the file, once downloaded; videos are streamed until then

  GET  /api/import?since         status and new log lines of the MEGA import
  POST /api/import               start one: {"folder": "/Videos", "limit": 5}
  POST /api/import/cancel
  POST /api/reindex              rebuild the FAISS index now
"""

import io
import mimetypes
import os
import random
import sqlite3
import threading
from collections.abc import AsyncIterator, Iterator
from contextlib import asynccontextmanager, contextmanager
from pathlib import Path, PurePosixPath
from typing import Any
from urllib.parse import urlencode

from fastapi import FastAPI, HTTPException, Query, Request
from fastapi.concurrency import run_in_threadpool
from fastapi.responses import FileResponse, JSONResponse, Response, StreamingResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, Field
from starlette.types import Receive, Scope, Send

from vsearch import db
from vsearch.api import cache, importer, media, mega, stream
from vsearch.api.scripts import load
from vsearch.config import load_config

ROOT = Path(__file__).resolve().parent.parent.parent
MAX_UPLOAD = 50 * 1024 * 1024


@asynccontextmanager
async def _lifespan(_: FastAPI) -> AsyncIterator[None]:
    stream.streams.start()
    cache.pruner.start()
    yield
    cache.pruner.close()
    await run_in_threadpool(stream.streams.close)


app = FastAPI(title="vsearch", lifespan=_lifespan)

# the embedding model isn't safe to call from several threads at once
_model_lock = threading.Lock()


def _load_config() -> dict[str, Any]:
    return load_config()


@contextmanager
def _connect() -> Iterator[sqlite3.Connection]:
    conn = db.connect()
    try:
        yield conn
    finally:
        conn.close()


def _split(path: str) -> tuple[str, str]:
    p = PurePosixPath(path.replace("\\", "/"))
    return p.name, str(p.parent)


def _mega_query(handle: str, path: str) -> str:
    return urlencode({"handle": handle, "path": path})


def _streamable(name: str) -> bool:
    """Whether a MEGA file can be played before it is downloaded."""
    return PurePosixPath(name).suffix.lower() in media.BROWSER_VIDEO and stream.enabled()


def _items(
    conn: sqlite3.Connection, ids: list[int], scores: dict[int, float] | None = None
) -> list[dict[str, Any]]:
    """Turn segment ids into what the UI shows, in the same order."""
    rows = db.get_segments(conn, ids)
    tags = db.file_tags(conn) if rows else {}
    items = []
    for r in rows:
        handle, path = r["mega_handle"], r["mega_path"]
        name, folder = _split(path)
        kind = "image" if r["is_image"] else "video" if r["is_video"] else "clip"
        is_mega = bool(mega.HANDLE.match(handle))
        items.append({
            "id": r["id"],
            "key": f"s{r['id']}",
            "handle": handle,
            "path": path,
            "name": name,
            "folder": folder,
            "kind": kind,
            "start": r["start_s"],
            "end": r["end_s"],
            "score": None if scores is None else scores.get(r["id"]),
            "transcript": r["transcript"] or "",
            "tags": sorted(tags.get(handle, ())),
            "playable": kind == "image" or PurePosixPath(name).suffix.lower() in media.BROWSER_VIDEO,
            "media_url": f"/api/media/{r['id']}",
            "thumb_url": f"/api/thumb/{r['id']}",
            # a MEGA file whose original isn't on disk can be downloaded again
            "remote": is_mega,
            "local": media.raw_path(handle, path) is not None,
            "stream": is_mega and _streamable(name),
            "status": "done",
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


def _results(hits: list[tuple[int, float]], max_per_video: int) -> dict[str, Any]:
    with _connect() as conn:
        items = _items(conn, [i for i, _ in hits], dict(hits))
    return {"items": _cap_per_file(items, max_per_video), "hits": len(items)}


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


def _segment(segment_id: int) -> dict[str, Any]:
    with _connect() as conn:
        rows = db.get_segments(conn, [segment_id])
    if not rows:
        raise HTTPException(404, "No such segment")
    return rows[0]


def _serve(source: Path, is_image: bool) -> FileResponse:
    cache.mark_used(source)
    if is_image:
        source = media.browser_image(source)
        cache.mark_used(source)
    cache.pruner.changed()
    # FileResponse handles Range requests, so the browser can seek in videos
    return FileResponse(source, headers={"Cache-Control": "private, max-age=3600"})


class _MegaStream(StreamingResponse):
    """A StreamingResponse that stops reading from MEGA as soon as the browser goes away."""

    def __init__(self, body: stream.Body, **kwargs: Any) -> None:
        super().__init__(body, **kwargs)
        self._body = body

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        try:
            await super().__call__(scope, receive, send)
        finally:
            self._body.close()


def _stream(handle: str, name: str, request: Request) -> StreamingResponse:
    try:
        status, headers, body = stream.streams.open(handle, request.headers.get("range"))
    except RuntimeError as e:
        raise HTTPException(502, str(e)) from e
    return _MegaStream(
        body,
        status_code=status,
        headers={**headers, "Cache-Control": "no-store"},
        media_type=mimetypes.guess_type(name)[0] or "application/octet-stream",
    )


def _jpeg(path: Path) -> FileResponse:
    cache.mark_used(path)
    cache.pruner.changed()
    return FileResponse(path, media_type="image/jpeg",
                        headers={"Cache-Control": "private, max-age=86400"})


@app.get("/api/media/{segment_id}")
def get_media(segment_id: int, request: Request) -> Response:
    row = _segment(segment_id)
    handle, path = row["mega_handle"], row["mega_path"]
    source = media.raw_path(handle, path)
    if source is None:
        if mega.HANDLE.match(handle) and _streamable(path):
            return _stream(handle, path, request)
        raise HTTPException(404, "The original file isn't on disk")
    return _serve(source, bool(row["is_image"]))


@app.get("/api/thumb/{segment_id}")
def get_thumb(segment_id: int) -> FileResponse:
    row = _segment(segment_id)
    handle, path = row["mega_handle"], row["mega_path"]
    source = media.raw_path(handle, path)
    try:
        if source is not None:
            # a frame a little into the clip is less often a black transition frame
            at = row["start_s"] + min(1.0, (row["end_s"] - row["start_s"]) / 2)
            return _jpeg(media.thumbnail(source, at, bool(row["is_image"])))
        if mega.HANDLE.match(handle) and (thumb := mega.preview(handle, path)) is not None:
            return _jpeg(thumb)  # the original was deleted; MEGA's preview will do
    except Exception as e:
        raise HTTPException(500, f"Could not make a thumbnail: {e}") from e
    raise HTTPException(404, "The original file isn't on disk")


# ---- tags and fuzzy captions --------------------------------------------------------


def _meta(conn: sqlite3.Connection, handle: str | None, folder: str | None, path: str | None) -> dict[str, Any]:
    """Tags and fuzzy captions set on a file or folder, and those it gets from folders above."""
    if handle is not None:
        path = db.file_paths(conn).get(handle) or path
        if path is None:
            raise HTTPException(404, "Unknown file; give its path")
    else:
        assert folder is not None
        path = db.normalize_folder(folder)
    parents = list(db.parent_folders(path))  # nearest first

    own_tags, inherited = [], []
    for row in db.list_tags(conn):
        if (handle is not None and row["mega_handle"] == handle) or (
            handle is None and row["folder"] == path
        ):
            own_tags.append(row["tag"])
        elif row["folder"] in parents:
            inherited.append({"tag": row["tag"], "folder": row["folder"]})

    caption, folder_caption = None, None
    captions = db.list_fuzzy_captions(conn)
    by_folder = {r["folder"]: r["caption"] for r in captions if r["folder"] is not None}
    if handle is not None:
        caption = next((r["caption"] for r in captions if r["mega_handle"] == handle), None)
    else:
        caption = by_folder.get(path)
    if nearest := next((f for f in parents if f in by_folder), None):
        folder_caption = {"folder": nearest, "caption": by_folder[nearest]}

    return {
        "handle": handle,
        "folder": None if handle is not None else path,
        "path": path,
        "tags": sorted(own_tags),
        "inherited_tags": sorted(inherited, key=lambda t: (t["tag"], t["folder"])),
        "caption": caption,
        "inherited_caption": folder_caption,
        "index": importer.rebuilder.status(),
    }


class Target(BaseModel):
    handle: str | None = None
    folder: str | None = None
    path: str | None = None  # a MEGA file's path, so one not ingested yet can be registered


def _target(conn: sqlite3.Connection, t: Target) -> dict[str, str]:
    """Return the db keyword arguments for t, registering a MEGA file the db doesn't know yet."""
    if (t.handle is None) == (t.folder is None):
        raise HTTPException(400, "Give either a handle or a folder")
    if t.folder is not None:
        if not t.folder.strip():
            raise HTTPException(400, "Empty folder")
        return {"folder": db.normalize_folder(t.folder)}
    if t.handle not in db.file_paths(conn):
        if not (mega.HANDLE.match(t.handle) and t.path):
            raise HTTPException(404, "Unknown file")
        # registered as pending, so the next import of its folder picks it up as usual
        db.add_files(conn, {t.handle: t.path})
    return {"handle": t.handle}


@app.get("/api/meta")
def get_meta(handle: str | None = None, folder: str | None = None, path: str | None = None) -> dict[str, Any]:
    if (handle is None) == (folder is None):
        raise HTTPException(400, "Give either a handle or a folder")
    with _connect() as conn:
        return _meta(conn, handle, folder, path)


class TagEdit(Target):
    add: list[str] = []
    remove: list[str] = []


@app.post("/api/tags")
def edit_tags(req: TagEdit) -> dict[str, Any]:
    add = [t.strip().lstrip("#") for t in req.add if t.strip().lstrip("#")]
    remove = [t.strip().lstrip("#") for t in req.remove if t.strip().lstrip("#")]
    with _connect() as conn:
        target = _target(conn, req)
        if add:
            db.add_tags(conn, add, **target)
        if remove:
            db.remove_tags(conn, remove, **target)
        return _meta(conn, target.get("handle"), target.get("folder"), req.path)


class CaptionEdit(Target):
    caption: str = ""


@app.post("/api/caption")
def edit_caption(req: CaptionEdit) -> dict[str, Any]:
    with _connect() as conn:
        target = _target(conn, req)
        if req.caption.strip():
            with _model_lock:  # embeds the caption
                load("caption").set_fuzzy(conn, [target], req.caption)
            changed = True
        else:
            changed = db.remove_fuzzy_caption(conn, **target)
        if changed:
            importer.rebuilder.schedule()  # captions only reach search through the index
        return _meta(conn, target.get("handle"), target.get("folder"), req.path)


@app.get("/api/index")
def index_status() -> dict[str, Any]:
    return importer.rebuilder.status()


# ---- MEGA explorer ------------------------------------------------------------------


@app.get("/api/mega/ls")
def mega_ls(path: str = "/") -> JSONResponse:
    folder = db.normalize_folder("/" + path.strip("/"))
    try:
        folders, files = mega.list_folder(folder)
    except RuntimeError as e:
        raise HTTPException(502, str(e)) from e

    # looked up once here, not per file: a folder can have thousands
    kinds = mega.kinds()
    on_disk = media.raw_handles()
    can_stream = stream.enabled()

    media_files = [(f, os.path.splitext(f["name"])[1].lower()) for f in files if f["handle"]]
    media_files = [(f, ext) for f, ext in media_files if ext in kinds]
    handles = [f["handle"] for f, _ in media_files]
    with _connect() as conn:
        statuses = db.file_statuses(conn)
        tags = db.file_tags(conn)
        whole: dict[str, sqlite3.Row] = {}
        if handles:
            cursor = conn.cursor()
            cursor.row_factory = sqlite3.Row
            marks = ",".join("?" * len(handles))
            for row in cursor.execute(
                "SELECT id, mega_handle, end_s, transcript FROM segments WHERE deleted = 0 "
                f"AND (is_video = 1 OR is_image = 1) AND mega_handle IN ({marks})",
                handles,
            ):
                whole[row["mega_handle"]] = row

    items = []
    for f, ext in media_files:
        kind = kinds[ext]
        in_browser = ext in media.BROWSER_VIDEO
        handle, fpath = f["handle"], f["path"]
        seg = whole.get(handle)
        q = _mega_query(handle, fpath)
        items.append({
            "id": seg["id"] if seg else None,
            "key": handle,
            "handle": handle,
            "path": fpath,
            "name": f["name"],
            "folder": folder,
            "kind": kind,
            "start": 0.0,
            "end": seg["end_s"] if seg else 0.0,
            "score": None,
            "transcript": (seg["transcript"] or "") if seg else "",
            "tags": sorted(tags.get(handle, ())),
            "playable": kind == "image" or in_browser,
            "media_url": f"/api/mega/media?{q}",
            "thumb_url": f"/api/mega/thumb?{q}",
            "remote": True,
            "local": handle in on_disk and media.raw_path(handle, fpath) is not None,
            "stream": in_browser and can_stream,
            "status": statuses.get(handle),  # None (never seen), pending, done or failed
            "size": f.get("size"),
        })
    # a response, not a dict: FastAPI would first go through every value to convert it
    return JSONResponse({
        "path": folder,
        "parent": None if folder == "/" else str(PurePosixPath(folder).parent),
        "folders": folders,
        "items": items,
        "other_files": len(files) - len(items),
    })


def _check(handle: str) -> None:
    try:
        mega.check_handle(handle)
    except ValueError as e:
        raise HTTPException(400, str(e)) from e


@app.get("/api/mega/thumb")
def mega_thumb(handle: str, path: str) -> FileResponse:
    _check(handle)
    try:
        thumb = mega.preview(handle, path)
    except Exception as e:
        raise HTTPException(500, f"Could not get a preview: {e}") from e
    if thumb is None:
        raise HTTPException(404, "MEGA has no preview of this file")
    return _jpeg(thumb)


class PreviewFile(BaseModel):
    handle: str
    path: str = Field(min_length=1)


class PreviewList(BaseModel):
    files: list[PreviewFile] = Field(max_length=200)
    later: list[PreviewFile] | None = Field(default=None, max_length=2000)


@app.post("/api/mega/previews", status_code=202)
def mega_previews(req: PreviewList) -> dict[str, int]:
    """Start fetching previews that will be needed soon, instead of any asked for before.

    Those in `later` are fetched when there is nothing else to do.
    """
    for f in [*req.files, *(req.later or [])]:
        _check(f.handle)
    mega.previews.want(
        [(f.handle, f.path) for f in req.files],
        None if req.later is None else [(f.handle, f.path) for f in req.later],
    )
    return {"files": len(req.files)}


class Fetch(BaseModel):
    handle: str
    path: str = Field(min_length=1)
    size: int | None = None


@app.post("/api/mega/fetch")
def mega_fetch(req: Fetch) -> dict[str, Any]:
    _check(req.handle)
    return mega.downloads.start(req.handle, req.path, req.size)


@app.get("/api/mega/fetch")
def mega_fetch_status(handle: str, path: str) -> dict[str, Any]:
    _check(handle)
    return mega.downloads.status(handle, path)


@app.get("/api/mega/media")
def mega_media(handle: str, path: str, request: Request) -> Response:
    _check(handle)
    source = media.raw_path(handle, path)
    if source is None:
        if _streamable(path):
            return _stream(handle, path, request)
        raise HTTPException(409, "Not downloaded yet; POST /api/mega/fetch first")
    return _serve(source, mega.kind_of(path) == "image")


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
