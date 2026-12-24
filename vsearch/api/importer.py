"""Run scripts/ingest.py on a MEGA folder in the background, then rebuild the search index.

One import at a time. Its output is kept so the web UI can show it.
"""

import os
import subprocess
import sys
import threading
import time
from collections import deque
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parent.parent.parent

LOG_LINES = 400


class ImportJob:
    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._proc: subprocess.Popen[str] | None = None
        self._log: deque[str] = deque(maxlen=LOG_LINES)
        self._lines = 0  # total lines ever logged, so the UI can ask for only new ones
        self.state = "idle"  # idle, running, indexing, done, failed, cancelled
        self.folder: str | None = None
        self.limit: int | None = None
        self.started: float | None = None
        self.finished: float | None = None
        self.exit_code: int | None = None
        self._cancelled = False

    def _append(self, line: str) -> None:
        with self._lock:
            self._log.append(line.rstrip("\r\n"))
            self._lines += 1

    def start(self, folder: str, limit: int | None) -> None:
        with self._lock:
            if self.state in ("running", "indexing"):
                raise RuntimeError("An import is already running")
            self._log.clear()
            self._lines = 0
            self.state = "running"
            self.folder, self.limit = folder, limit
            self.started, self.finished, self.exit_code = time.time(), None, None
            self._cancelled = False

        args = [sys.executable, str(ROOT / "scripts" / "ingest.py"), folder]
        if limit:
            args += ["--limit", str(limit)]
        env = {**os.environ, "PYTHONUNBUFFERED": "1", "PYTHONIOENCODING": "utf-8"}
        try:
            self._proc = subprocess.Popen(
                args,
                cwd=ROOT,
                env=env,
                stdout=subprocess.PIPE,
                stderr=subprocess.STDOUT,
                stdin=subprocess.DEVNULL,
                encoding="utf-8",
                errors="replace",
            )
        except OSError as e:
            self.state = "failed"
            self._append(f"could not start ingest.py: {e}")
            return
        threading.Thread(target=self._watch, daemon=True).start()

    def _watch(self) -> None:
        proc = self._proc
        assert proc is not None and proc.stdout is not None
        for line in proc.stdout:
            self._append(line)
        self.exit_code = proc.wait()
        if self._cancelled:
            self._append("cancelled; finished files are kept, rerun to continue")
        else:
            # ingest.py exits 1 when some files failed; the rest are still worth indexing
            self._append(f"ingest.py exited with code {self.exit_code}")
        self.state = "indexing"
        self._append("rebuilding the search index...")
        try:
            rebuild_index()
            self._append("index rebuilt")
            if self._cancelled:
                self.state = "cancelled"
            else:
                self.state = "done" if self.exit_code == 0 else "failed"
        except Exception as e:
            self._append(f"index rebuild failed: {type(e).__name__}: {e}")
            self.state = "failed"
        self.finished = time.time()

    def cancel(self) -> None:
        proc = self._proc
        if proc is None or proc.poll() is not None:
            return
        self._cancelled = True
        self._append("cancelling...")
        if os.name == "nt":
            # ingest.py runs worker processes; take the whole tree down
            subprocess.run(["taskkill", "/T", "/F", "/PID", str(proc.pid)], capture_output=True)
        else:
            proc.terminate()

    def status(self, since: int = 0) -> dict[str, Any]:
        with self._lock:
            lines = list(self._log)
            first = self._lines - len(lines)  # line number of lines[0]
            new = lines[max(0, since - first):]
            return {
                "state": self.state,
                "folder": self.folder,
                "limit": self.limit,
                "started": self.started,
                "finished": self.finished,
                "exit_code": self.exit_code,
                "lines": new,
                "next": self._lines,
            }


_index_lock = threading.Lock()


def rebuild_index() -> None:
    """Rebuild the FAISS index, embedding again any caption made with another model."""
    from vsearch import db
    from vsearch.api.scripts import load

    with _index_lock:
        conn = db.connect()
        try:
            load("caption").reindex(conn)
        finally:
            conn.close()


class IndexRebuilder:
    """Rebuild the index in the background shortly after captions change.

    Several edits in a row cause one rebuild, DELAY seconds after the last.
    """

    DELAY = 3.0

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._timer: threading.Timer | None = None
        self.state = "idle"  # idle, pending, running, failed
        self.error: str | None = None

    def schedule(self) -> None:
        with self._lock:
            if self._timer is not None:
                self._timer.cancel()
            self._timer = threading.Timer(self.DELAY, self._run)
            self._timer.daemon = True
            self._timer.start()
            if self.state != "running":
                self.state = "pending"

    def _run(self) -> None:
        self.state = "running"
        try:
            rebuild_index()
            self.error = None
        except Exception as e:
            self.error = f"{type(e).__name__}: {e}"
        with self._lock:
            # another edit may have come in while this ran; its timer is still due
            timer = self._timer
            if timer is not None and timer is not threading.current_thread() and timer.is_alive():
                self.state = "pending"
            else:
                self.state = "failed" if self.error else "idle"

    def status(self) -> dict[str, str | None]:
        return {"state": self.state, "error": self.error}


rebuilder = IndexRebuilder()
job = ImportJob()
