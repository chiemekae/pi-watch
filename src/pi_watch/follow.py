"""Followers for Pi session JSONL files, directories, stdin, and subprocess streams."""
from __future__ import annotations

import contextlib
import errno
import os
import pathlib
import queue
import select
import subprocess
import sys
import threading
import typing

from . import _tail
from ._tail import (
    DEFAULT_HEADER_CAP,
    by_age as _flat_by_age,
    drain as _drain,
    make_state as _make_state,
    open_regular as _open_regular,
    read_header_lines as _read_header_lines,
    safe_name,
)
from .sanitize import clean

LINE_CAP = 4 * 1024 * 1024
DEFAULT_POLL = 0.5


def by_age(directory: str, recursive: bool = False) -> list[str]:
    """Return regular *.jsonl filenames in `directory` (or immediate subfolders if recursive), oldest first."""
    if not recursive:
        return _flat_by_age(directory)
    found: list[tuple[int, str]] = []

    def scan(root: str, prefix: str) -> None:
        try:
            with os.scandir(root) as entries:
                for entry in entries:
                    if entry.is_file(follow_symlinks=False):
                        if safe_name(entry.name):
                            rel = os.path.join(prefix, entry.name) if prefix else entry.name
                            found.append((entry.stat(follow_symlinks=False).st_mtime_ns, rel))
                    elif not prefix and entry.is_dir(follow_symlinks=False):
                        if safe_name(entry.name + ".jsonl"):
                            scan(entry.path, entry.name)
        except OSError:
            pass

    scan(directory, "")
    return [name for _, name in sorted(found)]


class FileEvent(typing.NamedTuple):
    name: str


class LineEvent(typing.NamedTuple):
    raw: bytes


class SkipEvent(typing.NamedTuple):
    size: int


class CaughtUpEvent(typing.NamedTuple):
    pass


class HeaderLineEvent(typing.NamedTuple):
    text: str


class ErrorLineEvent(typing.NamedTuple):
    raw: bytes


class EofEvent(typing.NamedTuple):
    returncode: int = 0


Event = typing.Union[
    FileEvent,
    LineEvent,
    SkipEvent,
    CaughtUpEvent,
    HeaderLineEvent,
    ErrorLineEvent,
    EofEvent,
]


def standalone_source() -> str:
    """Return the slim stdlib-only tailer source (under 5 KB) for `python3 -I -c`."""
    return pathlib.Path(_tail.__file__).read_text(encoding="utf-8")


def read_preface_lines(path: str | os.PathLike[str], cap: int = DEFAULT_HEADER_CAP) -> list[str]:
    """Read lines of a regular preface file (O_NOFOLLOW, capped); empty list on error."""
    return [line.decode("utf-8", "replace") for line in _read_header_lines(os.fspath(path), cap)]


def describe_open_error(path: str, err: OSError) -> str:
    if err.errno == errno.ELOOP:
        return clean(f"refusing symlink: {path}")
    return clean(f"cannot open {path}: {err}")


def _put(q: queue.Queue[Event], item: Event, stop: threading.Event) -> None:
    while not stop.is_set():
        try:
            q.put(item, timeout=0.2)
            return
        except queue.Full:
            pass


def decode_tagged_line(raw: bytes) -> Event | None:
    """Decode one tagged line from the subprocess protocol into an Event (None for heartbeat)."""
    tag, _, payload = raw.rstrip(b"\n").partition(b" ")
    if tag == b"L":
        return LineEvent(payload)
    if tag == b"F":
        return FileEvent(payload.decode("utf-8", "replace"))
    if tag == b"E":
        return CaughtUpEvent()
    if tag == b"S":
        try:
            return SkipEvent(int(payload))
        except ValueError:
            return SkipEvent(0)
    if tag == b"P":
        return HeaderLineEvent(payload.decode("utf-8", "replace"))
    if tag == b"H":
        return None
    return ErrorLineEvent(raw)


class BaseFollower:
    def __init__(self) -> None:
        self.events: queue.Queue[Event] = queue.Queue(maxsize=4096)
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None

    def _emit(self, event: Event) -> None:
        _put(self.events, event, self._stop)

    def start(self) -> BaseFollower:
        self._thread = threading.Thread(target=self._run, daemon=True)
        self._thread.start()
        return self

    def stop(self) -> None:
        self._stop.set()
        if self._thread is not None and self._thread.is_alive():
            self._thread.join(timeout=2.0)

    def _run(self) -> None:
        raise NotImplementedError


class FileFollower(BaseFollower):
    """Tail a single regular .jsonl file by byte offset."""

    def __init__(
        self,
        path: str | os.PathLike[str],
        *,
        poll: float = DEFAULT_POLL,
        line_cap: int = LINE_CAP,
        follow: bool = True,
        header_file: str | os.PathLike[str] | None = None,
    ):
        super().__init__()
        self.path = os.fspath(path)
        self.poll = poll
        self.line_cap = line_cap
        self.follow = follow
        self.header_file = os.fspath(header_file) if header_file is not None else None

    def _run(self) -> None:
        state: dict[str, typing.Any] | None = None
        header_sent = False
        try:
            while not self._stop.is_set():
                if state is None:
                    try:
                        fd = _open_regular(self.path)
                    except FileNotFoundError as err:
                        if not self.follow:
                            self._emit(ErrorLineEvent(describe_open_error(self.path, err).encode("utf-8", "replace")))
                            self._emit(EofEvent(1))
                            return
                        self._stop.wait(self.poll)
                        continue
                    except OSError as err:
                        # Symlink (ELOOP), FIFO/device ("not a regular file"), permission denied, directory, etc.
                        self._emit(ErrorLineEvent(describe_open_error(self.path, err).encode("utf-8", "replace")))
                        self._emit(EofEvent(1))
                        return
                    if self.header_file and not header_sent:
                        header_sent = True
                        for line in _read_header_lines(self.header_file):
                            self._emit(HeaderLineEvent(line.decode("utf-8", "replace")))
                    state = _make_state(fd)
                    self._emit(FileEvent(os.path.basename(self.path)))
                _drain(
                    state,
                    self.line_cap,
                    lambda line: self._emit(LineEvent(line)),
                    lambda size: self._emit(SkipEvent(size)),
                )
                if not state["caught_up"]:
                    state["caught_up"] = True
                    self._emit(CaughtUpEvent())
                if not self.follow:
                    self._emit(EofEvent(0))
                    return
                self._stop.wait(self.poll)
        finally:
            if state is not None:
                with contextlib.suppress(OSError):
                    os.close(state["fd"])


class DirFollower(BaseFollower):
    """Follow the newest *.jsonl file in a directory, switching when a newer one appears."""

    def __init__(
        self,
        directory: str | os.PathLike[str],
        *,
        poll: float = DEFAULT_POLL,
        line_cap: int = LINE_CAP,
        all_files: bool = False,
        follow: bool = True,
        recursive: bool = False,
        header_file: str | os.PathLike[str] | None = None,
    ):
        super().__init__()
        self.directory = os.fspath(directory)
        self.poll = poll
        self.line_cap = line_cap
        self.all_files = all_files
        self.follow = follow
        self.recursive = recursive
        self.header_file = os.fspath(header_file) if header_file is not None else None

    def _run(self) -> None:
        offsets: dict[str, int] = {}
        caught_up: set[str] = set()
        current: str | None = None
        current_state: dict[str, typing.Any] | None = None

        def on_line(line: bytes) -> None:
            self._emit(LineEvent(line))

        def on_skip(size: int) -> None:
            self._emit(SkipEvent(size))

        def open_name(name: str) -> dict[str, typing.Any]:
            fd = _open_regular(os.path.join(self.directory, name))
            st = _make_state(fd)
            done = offsets.get(name, 0)
            st["at"] = st["done"] = done
            return st

        def close_state(name: str, st: dict[str, typing.Any]) -> None:
            offsets[name] = st["done"]
            with contextlib.suppress(OSError):
                os.close(st["fd"])

        try:
            if self.header_file:
                for line in _read_header_lines(self.header_file):
                    self._emit(HeaderLineEvent(line.decode("utf-8", "replace")))
            if self.all_files:
                for name in by_age(self.directory, recursive=self.recursive)[:-1]:
                    if self._stop.is_set():
                        return
                    try:
                        st = open_name(name)
                    except OSError:
                        continue
                    try:
                        self._emit(FileEvent(name))
                        _drain(st, self.line_cap, on_line, on_skip)
                    finally:
                        close_state(name, st)
            while not self._stop.is_set():
                if current_state is not None:
                    _drain(current_state, self.line_cap, on_line, on_skip)
                names = by_age(self.directory, recursive=self.recursive)
                newest = names[-1] if names else None
                if newest and newest != current:
                    try:
                        st = open_name(newest)
                    except OSError:
                        pass
                    else:
                        if current is not None and current_state is not None:
                            close_state(current, current_state)
                        current = newest
                        current_state = st
                        self._emit(FileEvent(newest))
                        _drain(st, self.line_cap, on_line, on_skip)
                        if newest not in caught_up:
                            caught_up.add(newest)
                            self._emit(CaughtUpEvent())
                if not self.follow:
                    if current is None:
                        self._emit(CaughtUpEvent())
                    self._emit(EofEvent(0))
                    return
                self._stop.wait(self.poll)
        finally:
            if current is not None and current_state is not None:
                close_state(current, current_state)


class StdinFollower(BaseFollower):
    """Read raw JSONL lines from a binary stream (default: sys.stdin.buffer) until EOF."""

    def __init__(
        self,
        stream: typing.BinaryIO | None = None,
        *,
        line_cap: int = LINE_CAP,
    ):
        super().__init__()
        self.stream = stream if stream is not None else sys.stdin.buffer
        self.line_cap = line_cap

    def _run(self) -> None:
        fd: int | None
        try:
            fd = self.stream.fileno()
        except (AttributeError, OSError, ValueError):
            fd = None

        buf = b""
        skip: int | None = None
        eof = False
        try:
            while not self._stop.is_set():
                if fd is not None:
                    try:
                        readable, _, _ = select.select([fd], [], [], 0.2)
                        if not readable:
                            continue
                        chunk = os.read(fd, 65536)
                    except InterruptedError:
                        continue
                else:
                    chunk = self.stream.read(65536)
                if not chunk:
                    eof = True
                    break
                while chunk:
                    end = chunk.find(b"\n")
                    if skip is not None:
                        if end < 0:
                            skip += len(chunk)
                            break
                        self._emit(SkipEvent(skip + end))
                        skip = None
                    elif end < 0:
                        buf += chunk
                        if len(buf) > self.line_cap:
                            skip, buf = len(buf), b""
                        break
                    else:
                        line = buf + chunk[:end]
                        buf = b""
                        if len(line) > self.line_cap:
                            self._emit(SkipEvent(len(line)))
                        else:
                            self._emit(LineEvent(line))
                    chunk = chunk[end + 1 :]
        except (OSError, ValueError):
            pass
        if eof:
            if skip is not None:
                self._emit(SkipEvent(skip))
            elif buf:
                self._emit(LineEvent(buf))
        self._emit(CaughtUpEvent())
        self._emit(EofEvent(0))


class SubprocessFollower(BaseFollower):
    """Read tagged-line events from a subprocess (e.g. a privileged follower)."""

    def __init__(self, argv: typing.Sequence[str]):
        super().__init__()
        self.argv = list(argv)
        self.proc: subprocess.Popen[bytes] | None = None

    def start(self) -> SubprocessFollower:
        self.proc = subprocess.Popen(
            self.argv,
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
        )
        super().start()
        return self

    def stop(self) -> None:
        self._stop.set()
        proc = self.proc
        if proc is not None:
            for action in (
                lambda: proc.stdin.close() if proc.stdin else None,
                proc.terminate,
            ):
                with contextlib.suppress(OSError):
                    action()
            try:
                proc.wait(timeout=2)
            except subprocess.TimeoutExpired:
                with contextlib.suppress(OSError):
                    proc.kill()
        super().stop()

    def _run(self) -> None:
        proc = self.proc
        if proc is None or proc.stdout is None:
            self._emit(EofEvent(1))
            return
        for raw in iter(proc.stdout.readline, b""):
            if self._stop.is_set():
                break
            event = decode_tagged_line(raw)
            if event is not None:
                self._emit(event)
        with contextlib.suppress(OSError):
            proc.stdout.close()
        self._emit(EofEvent(proc.wait()))
