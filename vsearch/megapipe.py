"""Send read-only commands straight to MEGAcmd's server, without starting MEGAclient.exe.

Starting MEGAclient.exe takes about 0.65 s per command, and it only passes the command on to
the server over a named pipe. This does the same in a few milliseconds.

The protocol isn't documented; it follows MEGAcmd 2.8.1's source
(src/megacmdshell/megacmdshellcommunicationsnamedpipes.cpp). So anything unexpected raises
PipeUnavailable, and the caller should use MEGAclient.exe instead.
"""

import os
import time

# Run again with MEGAclient.exe after a failure, these do no harm. Nothing else is allowed.
COMMANDS = ("ls", "preview", "thumbnail", "whoami")

BUSY_TIMEOUT = 5.0  # seconds to wait for the server to take another command
MAX_LINE = 1000  # characters; the server reads up to 1023 at once

# reply codes that aren't exit codes (MCMD_* in MEGAcmd's megacmdcommonutils.h)
_PARTIAL = (-62, -63)  # a piece of output or of an error message; more follows
_ASKS = (-60, -61)  # wants an answer from the user
_NOT_READY = (-57, -58)  # not signed in, or still starting; MEGAclient.exe waits for that

_ERROR_PIPE_BUSY = 231
_HUNG_UP = (109, 233)  # the server closed or disconnected the pipe


class PipeUnavailable(Exception):
    """The command couldn't be run this way."""


def run(*args: str) -> tuple[int, str]:
    """Run a MEGAcmd command and return (exit code, output including errors)."""
    line = _command_line(args)
    try:
        return _exchange(line)
    except (ImportError, OSError, EOFError) as e:
        raise PipeUnavailable(f"{type(e).__name__}: {e}") from e


def _command_line(args: tuple[str, ...]) -> str:
    if not args or args[0] not in COMMANDS:
        raise PipeUnavailable(f"not a command for the pipe: {args[:1]}")
    if args[0] != "ls" and any(a.startswith("-") for a in args[1:]):
        raise PipeUnavailable("no options here: -s would change the file on MEGA")
    words = [args[0], "--client-width=80", *args[1:]]
    # the server has no way to escape these inside an argument
    if any(not w or '"' in w or w.endswith("\\") or any(c < " " for c in w) for w in words):
        raise PipeUnavailable("an argument can't be quoted")
    line = " ".join(f'"{w}"' if " " in w or "'" in w else w for w in words)
    if len(line.encode("utf-16-le")) // 2 > MAX_LINE:
        raise PipeUnavailable("the command is too long")
    return line


def _exchange(line: str) -> tuple[int, str]:
    import _winapi  # Windows only

    # the command goes to a shared pipe, which answers with the number of a private one
    name = rf"\\.\pipe\megacmdpipe_{os.getlogin()}"
    if suffix := os.environ.get("MEGACMD_PIPE_SUFFIX"):
        name += f"_{suffix}"
    pipe = _open(name)
    try:
        _winapi.WriteFile(pipe, line.encode("utf-16-le"))
        number = _read_int(pipe, 4)
    finally:
        _winapi.CloseHandle(pipe)

    output = b""
    pipe = _open(f"{name}{number}")
    try:
        while (code := _read_int(pipe, 4)) in _PARTIAL:
            output += _read(pipe, _read_int(pipe, 8))
        if code in _ASKS or code in _NOT_READY:
            raise PipeUnavailable(f"MEGAcmd answered {code}")
        output += _read(pipe, 1)  # there is always something, if only a NUL
        try:
            while True:
                output += _winapi.ReadFile(pipe, 65536)[0]
        except OSError as e:
            if e.winerror not in _HUNG_UP:  # which it does when it is done
                raise
    finally:
        _winapi.CloseHandle(pipe)
    # an empty piece of output is sent as a NUL
    return code, output.replace(b"\0", b"").decode("utf-8", errors="replace")


def _open(name: str) -> int:
    import _winapi

    deadline = time.monotonic() + BUSY_TIMEOUT
    while True:
        try:
            return _winapi.CreateFile(
                name, _winapi.GENERIC_READ | _winapi.GENERIC_WRITE, 0, 0, _winapi.OPEN_EXISTING, 0, 0
            )
        except OSError as e:
            if e.winerror != _ERROR_PIPE_BUSY or time.monotonic() > deadline:
                raise
        try:
            _winapi.WaitNamedPipe(name, 1000)
        except OSError:
            time.sleep(0.01)  # timed out, or between two clients; try again until the deadline


def _read(pipe: int, size: int) -> bytes:
    import _winapi

    data = b""
    while len(data) < size:
        piece = _winapi.ReadFile(pipe, size - len(data))[0]
        if not piece:
            raise EOFError("MEGAcmd stopped answering")
        data += piece
    return data


def _read_int(pipe: int, size: int) -> int:
    return int.from_bytes(_read(pipe, size), "little", signed=True)
