"""Play MEGA videos without downloading them first.

MEGAcmd's WebDAV server serves a file on a loopback URL, fetching and decrypting only the
parts that are asked for. The browser's requests are passed on to it with their Range header,
so it buffers a little ahead and can seek.

MEGAcmd remembers what it serves even after a restart, so every file is un-served once nobody
has watched it for a while, and when the app stops. The handles being served are kept in
app.stream.state_path, so files left over from a crash are un-served at the next start.
"""

import http.client
import json
import threading
import time
from collections.abc import Iterator
from dataclasses import dataclass
from pathlib import Path
from typing import Any
from urllib.parse import quote, urlsplit

import yaml

from vsearch.api.scripts import load

ROOT = Path(__file__).resolve().parent.parent.parent

CHUNK = 256 * 1024
TIMEOUT = 60  # seconds without any data from MEGAcmd before giving up
PASS_ON = ("Content-Length", "Content-Range", "Accept-Ranges")


def _config() -> dict[str, Any]:
    with open(ROOT / "config.yaml", encoding="utf-8") as f:
        return yaml.safe_load(f)["app"]["stream"]


def enabled() -> bool:
    return bool(_config()["enabled"])


@dataclass
class _Served:
    url: str
    used: float
    active: int = 0  # responses being sent right now


class Streams:
    def __init__(self) -> None:
        # guards _served; reentrant because Body.__del__ can run at any point
        self._lock = threading.RLock()
        self._command = threading.Lock()  # one webdav command at a time
        self._served: dict[str, _Served] = {}
        self._stop = threading.Event()

    # ---- lifetime

    def start(self) -> None:
        self._stop.clear()
        threading.Thread(target=self._housekeeping, daemon=True).start()

    def close(self) -> None:
        self._stop.set()
        with self._command:
            for handle in list(self._served):
                self._unserve(handle)

    def _housekeeping(self) -> None:
        with self._command:
            for handle in self._leftovers():
                if handle not in self._served:
                    self._unserve(handle)
        while not self._stop.wait(30):
            oldest = time.monotonic() - _config()["idle_minutes"] * 60
            with self._command:
                with self._lock:
                    idle = [h for h, s in self._served.items() if not s.active and s.used < oldest]
                for handle in idle:
                    self._unserve(handle)

    def _state_path(self) -> Path:
        return ROOT / _config()["state_path"]

    def _leftovers(self) -> list[str]:
        try:
            return list(json.loads(self._state_path().read_text(encoding="utf-8")))
        except (OSError, ValueError):
            return []

    def _remember(self, handles: set[str]) -> None:
        path = self._state_path()
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps(sorted(handles)), encoding="utf-8")

    # ---- serving; both are called with _command held

    def _serve(self, handle: str) -> _Served:
        # written down first, so a crash in between can't leave it served unnoticed
        self._remember({*self._leftovers(), handle})
        served = _Served(load("01_sync_mega").serve(handle), time.monotonic())
        with self._lock:
            self._served[handle] = served
        return served

    def _unserve(self, handle: str) -> None:
        with self._lock:
            self._served.pop(handle, None)
        try:
            load("01_sync_mega").unserve(handle)
        except RuntimeError:
            return  # stays in the state file, so the next start tries again
        self._remember(set(self._leftovers()) - {handle})

    # ---- reading

    def _acquire(self, handle: str) -> _Served:
        with self._command:
            served = self._served.get(handle) or self._serve(handle)
            with self._lock:
                served.active += 1
            return served

    def _release(self, served: _Served) -> None:
        with self._lock:
            served.active -= 1
            served.used = time.monotonic()

    def open(self, handle: str, byte_range: str | None) -> tuple[int, dict[str, str], "Body"]:
        """Return (status, headers, body) for a file, or for the part in an HTTP Range header.

        Raises RuntimeError if MEGAcmd can't stream it.
        """
        error = ""
        for _ in range(2):  # MEGAcmd may have been restarted since the file was served
            served = self._acquire(handle)
            connection = None
            try:
                url = urlsplit(served.url)
                connection = http.client.HTTPConnection(url.hostname or "", url.port, timeout=TIMEOUT)
                connection.request(
                    "GET",
                    quote(url.path, safe="/%!:"),
                    headers={"Range": byte_range} if byte_range else {},
                )
                response = connection.getresponse()
                if response.status in (200, 206, 416):
                    headers = {k: v for k in PASS_ON if (v := response.getheader(k)) is not None}
                    return response.status, headers, Body(self, served, connection, response)
                error = f"HTTP {response.status}"
            except (OSError, http.client.HTTPException) as e:
                error = f"{type(e).__name__}: {e}"
            if connection is not None:
                connection.close()
            self._release(served)
            with self._lock:
                if self._served.get(handle) is served:
                    del self._served[handle]
        with self._command:
            if handle not in self._served:
                self._unserve(handle)
        raise RuntimeError(f"MEGAcmd could not stream the file ({error})")


class Body:
    """The bytes of one response; lets go of the connection when finished or dropped."""

    def __init__(
        self,
        streams: Streams,
        served: _Served,
        connection: http.client.HTTPConnection,
        response: http.client.HTTPResponse,
    ) -> None:
        self._streams, self._served = streams, served
        self._connection, self._response = connection, response
        self._closed = False

    def __iter__(self) -> Iterator[bytes]:
        return self

    def __next__(self) -> bytes:
        try:
            chunk = self._response.read1(CHUNK)
        except BaseException:
            self.close()
            raise
        if not chunk:
            self.close()
            raise StopIteration
        return chunk

    def close(self) -> None:
        if not self._closed:
            self._closed = True
            self._response.close()
            self._connection.close()
            self._streams._release(self._served)

    def __del__(self) -> None:
        self.close()  # in case it was never sent


streams = Streams()
