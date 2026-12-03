"""Self-contained stdlib-only follower for Pi session JSONL files.

This module intentionally has zero internal package imports so it can also be
executed directly in an isolated subprocess (e.g. `python3 -I -c <source> ...`)
to stream tagged lines over stdout:
  F <name>     switched to / opened file <name>
  L <payload>  one raw JSONL line
  S <bytes>    skipped line exceeding line_cap
  E            caught up to current EOF
  H            periodic heartbeat (detects broken pipe)
  P <line>     optional preface/header file line (alias B also accepted on decode)
"""
from __future__ import annotations

import contextlib
import os
import pathlib
import queue
import stat
import subprocess
import sys
import threading
import time
import typing

LINE_CAP = 4 * 1024 * 1024
DEFAULT_POLL = 0.5
DEFAULT_HEADER_CAP = 256 * 1024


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


class BannerEvent(typing.NamedTuple):
    text: str
    style: str = "dim"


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
    BannerEvent,
    ErrorLineEvent,
    EofEvent,
]


def standalone_source() -> str:
    """Return this module's source code for running under `python3 -I -c`."""
    return pathlib.Path(__file__).read_text(encoding="utf-8")


def _open_regular(path: str) -> int:
    fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    try:
        if not stat.S_ISREG(os.fstat(fd).st_mode):
            raise OSError("not a regular file")
    except OSError:
        os.close(fd)
        raise
    return fd


def _make_state(fd: int) -> dict[str, typing.Any]:
    return {"fd": fd, "at": 0, "done": 0, "buf": b"", "skip": None, "caught_up": False}


def _drain(
    state: dict[str, typing.Any],
    cap: int,
    on_line: typing.Callable[[bytes], None],
    on_skip: typing.Callable[[int], None],
) -> None:
    while True:
        chunk = os.pread(state["fd"], 1 << 20, state["at"])
        if not chunk:
            return
        state["at"] += len(chunk)
        while chunk:
            end = chunk.find(b"\n")
            if state["skip"] is not None:
                if end < 0:
                    state["skip"] += len(chunk)
                    break
                on_skip(state["skip"] + end)
                state["skip"] = None
            elif end < 0:
                state["buf"] += chunk
                if len(state["buf"]) > cap:
                    state["skip"], state["buf"] = len(state["buf"]), b""
                break
            else:
                line = state["buf"] + chunk[:end]
                state["buf"] = b""
                if len(line) > cap:
                    on_skip(len(line))
                else:
                    on_line(line)
            chunk = chunk[end + 1 :]
            state["done"] = state["at"] - len(chunk)


def _read_header_lines(path: str, header_cap: int) -> list[bytes]:
    try:
        fd = _open_regular(path)
    except OSError:
        return []
    try:
        data = b""
        while len(data) < header_cap:
            chunk = os.read(fd, header_cap - len(data))
            if not chunk:
                break
            data += chunk
    finally:
        os.close(fd)
    if not data:
        return []
    return data.rstrip(b"\n").split(b"\n")


def by_age(directory: str) -> list[str]:
    """Return regular *.jsonl filenames in `directory`, oldest mtime first."""
    found: list[tuple[int, str]] = []
    try:
        with os.scandir(directory) as entries:
            for entry in entries:
                if entry.name.endswith(".jsonl") and entry.is_file(follow_symlinks=False):
                    found.append((entry.stat(follow_symlinks=False).st_mtime_ns, entry.name))
    except OSError:
        pass
    return [name for _, name in sorted(found)]


def _put(q: queue.Queue[Event], item: Event, stop: threading.Event, notify: typing.Callable[[], None] | None) -> None:
    while not stop.is_set():
        try:
            q.put(item, timeout=0.2)
            if notify is not None:
                notify()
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
    if tag in (b"P", b"B"):
        return HeaderLineEvent(payload.decode("utf-8", "replace"))
    if tag == b"H":
        return None
    return ErrorLineEvent(raw)


class BaseFollower:
    def __init__(self, queue_size: int = 4096, notify: typing.Callable[[], None] | None = None):
        self.events: queue.Queue[Event] = queue.Queue(maxsize=queue_size)
        self._stop = threading.Event()
        self._notify = notify
        self._thread: threading.Thread | None = None

    def _emit(self, event: Event) -> None:
        _put(self.events, event, self._stop, self._notify)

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
        queue_size: int = 4096,
        notify: typing.Callable[[], None] | None = None,
    ):
        super().__init__(queue_size=queue_size, notify=notify)
        self.path = os.fspath(path)
        self.poll = poll
        self.line_cap = line_cap
        self.follow = follow

    def _run(self) -> None:
        state: dict[str, typing.Any] | None = None
        try:
            while not self._stop.is_set():
                if state is None:
                    try:
                        fd = _open_regular(self.path)
                    except OSError as err:
                        if not self.follow:
                            self._emit(ErrorLineEvent(str(err).encode("utf-8", "replace")))
                            self._emit(EofEvent(1))
                            return
                        self._stop.wait(self.poll)
                        continue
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
        header_file: str | os.PathLike[str] | None = None,
        header_cap: int = DEFAULT_HEADER_CAP,
        queue_size: int = 4096,
        notify: typing.Callable[[], None] | None = None,
    ):
        super().__init__(queue_size=queue_size, notify=notify)
        self.directory = os.fspath(directory)
        self.poll = poll
        self.line_cap = line_cap
        self.all_files = all_files
        self.follow = follow
        self.header_file = os.fspath(header_file) if header_file is not None else None
        self.header_cap = header_cap

    def _run(self) -> None:
        files: dict[str, dict[str, typing.Any]] = {}
        current: str | None = None

        def open_name(name: str) -> dict[str, typing.Any]:
            if name not in files:
                fd = _open_regular(os.path.join(self.directory, name))
                files[name] = _make_state(fd)
            else:
                files[name].update(at=files[name]["done"], buf=b"", skip=None)
            return files[name]

        try:
            if self.header_file:
                for line in _read_header_lines(self.header_file, self.header_cap):
                    self._emit(HeaderLineEvent(line.decode("utf-8", "replace")))
            if self.all_files:
                for name in by_age(self.directory)[:-1]:
                    if self._stop.is_set():
                        return
                    try:
                        st = open_name(name)
                    except OSError:
                        continue
                    self._emit(FileEvent(name))
                    _drain(
                        st,
                        self.line_cap,
                        lambda line: self._emit(LineEvent(line)),
                        lambda size: self._emit(SkipEvent(size)),
                    )
            while not self._stop.is_set():
                if current is not None:
                    _drain(
                        files[current],
                        self.line_cap,
                        lambda line: self._emit(LineEvent(line)),
                        lambda size: self._emit(SkipEvent(size)),
                    )
                names = by_age(self.directory)
                newest = names[-1] if names else None
                if newest and newest != current:
                    try:
                        st = open_name(newest)
                    except OSError:
                        newest = None
                    else:
                        current = newest
                        self._emit(FileEvent(newest))
                        _drain(
                            st,
                            self.line_cap,
                            lambda line: self._emit(LineEvent(line)),
                            lambda size: self._emit(SkipEvent(size)),
                        )
                        if not st["caught_up"]:
                            st["caught_up"] = True
                            self._emit(CaughtUpEvent())
                elif not self.follow:
                    if current is None:
                        self._emit(CaughtUpEvent())
                    self._emit(EofEvent(0))
                    return
                if not self.follow:
                    self._emit(EofEvent(0))
                    return
                self._stop.wait(self.poll)
        finally:
            for st in files.values():
                with contextlib.suppress(OSError):
                    os.close(st["fd"])


class StdinFollower(BaseFollower):
    """Read raw JSONL lines from a binary stream (default: sys.stdin.buffer) until EOF."""

    def __init__(
        self,
        stream: typing.BinaryIO | None = None,
        *,
        line_cap: int = LINE_CAP,
        queue_size: int = 4096,
        notify: typing.Callable[[], None] | None = None,
    ):
        super().__init__(queue_size=queue_size, notify=notify)
        self.stream = stream if stream is not None else sys.stdin.buffer
        self.line_cap = line_cap

    def _run(self) -> None:
        try:
            while not self._stop.is_set():
                raw = self.stream.readline(self.line_cap + 2)
                if not raw:
                    break
                if raw.endswith(b"\n"):
                    line = raw[:-1]
                    if len(line) > self.line_cap:
                        self._emit(SkipEvent(len(line)))
                    else:
                        self._emit(LineEvent(line))
                else:
                    # Either EOF without newline or line exceeded cap.
                    if len(raw) <= self.line_cap:
                        self._emit(LineEvent(raw))
                        break
                    total = len(raw)
                    while not self._stop.is_set():
                        more = self.stream.readline(1 << 20)
                        if not more:
                            break
                        if more.endswith(b"\n"):
                            total += len(more) - 1
                            break
                        total += len(more)
                    self._emit(SkipEvent(total))
        except (OSError, ValueError):
            pass
        self._emit(CaughtUpEvent())
        self._emit(EofEvent(0))


class SubprocessFollower(BaseFollower):
    """Read tagged-line events from a subprocess (e.g. a privileged follower)."""

    def __init__(
        self,
        argv: typing.Sequence[str],
        *,
        queue_size: int = 4096,
        notify: typing.Callable[[], None] | None = None,
    ):
        super().__init__(queue_size=queue_size, notify=notify)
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


def _cli_main(argv: list[str]) -> int:
    """Subprocess entrypoint: stream tagged lines for a sessions directory.

    argv: <sessions_dir> <poll> <line_cap> <all_files 0|1> [header_file [header_cap]]
    """
    sessions = argv[0]
    poll = float(argv[1])
    cap = int(argv[2])
    all_files = argv[3] == "1"
    header_file = argv[4] if len(argv) > 4 and argv[4] else None
    header_cap = int(argv[5]) if len(argv) > 5 else DEFAULT_HEADER_CAP

    out = sys.stdout.buffer
    files: dict[str, dict[str, typing.Any]] = {}
    current: str | None = None
    last_beat = 0.0
    parent = os.getppid()

    def emit(tag: bytes, payload: bytes = b"") -> None:
        out.write(tag + (b" " + payload if payload else b"") + b"\n")
        out.flush()

    def open_name(name: str) -> dict[str, typing.Any]:
        if name not in files:
            fd = _open_regular(os.path.join(sessions, name))
            files[name] = _make_state(fd)
        else:
            files[name].update(at=files[name]["done"], buf=b"", skip=None)
        return files[name]

    try:
        if header_file:
            for line in _read_header_lines(header_file, header_cap):
                emit(b"P", line)
        if all_files:
            for name in by_age(sessions)[:-1]:
                try:
                    st = open_name(name)
                except OSError:
                    continue
                emit(b"F", name.encode())
                _drain(
                    st,
                    cap,
                    lambda line: emit(b"L", line),
                    lambda size: emit(b"S", str(size).encode()),
                )
        while True:
            if current is not None:
                _drain(
                    files[current],
                    cap,
                    lambda line: emit(b"L", line),
                    lambda size: emit(b"S", str(size).encode()),
                )
            names = by_age(sessions)
            name = names[-1] if names else None
            if name and name != current:
                try:
                    st = open_name(name)
                except OSError:
                    name = None
                else:
                    current = name
                    emit(b"F", name.encode())
                    _drain(
                        st,
                        cap,
                        lambda line: emit(b"L", line),
                        lambda size: emit(b"S", str(size).encode()),
                    )
                    if not st["caught_up"]:
                        st["caught_up"] = True
                        emit(b"E")
            if time.monotonic() - last_beat > 5:
                last_beat = time.monotonic()
                emit(b"H")
            if os.getppid() != parent:
                break
            time.sleep(poll)
    except (BrokenPipeError, KeyboardInterrupt):
        pass
    finally:
        for st in files.values():
            with contextlib.suppress(OSError):
                os.close(st["fd"])
    return 0


if __name__ == "__main__":
    sys.exit(_cli_main(sys.argv[1:]))
