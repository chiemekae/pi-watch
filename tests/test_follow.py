"""Tests for FileFollower, DirFollower, StdinFollower, and the standalone subprocess tailer."""
from __future__ import annotations

import io
import os
import pathlib
import queue
import subprocess
import sys
import tempfile
import time
import unittest

from pi_watch import follow as f


def collect_until(q: queue.Queue[f.Event], predicate, limit: float = 5.0) -> list[f.Event]:
    got: list[f.Event] = []
    deadline = time.monotonic() + limit
    while time.monotonic() < deadline:
        try:
            event = q.get(timeout=0.05)
        except queue.Empty:
            continue
        got.append(event)
        if predicate(event):
            return got
    raise AssertionError(f"timed out waiting for event; got {got!r}")


class StandaloneSubprocessFollowerTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = pathlib.Path(self.tmp.name)
        self.sessions = self.root / ".pi-sessions"
        self.cap = 1000

    def start(self, all_files: bool = False, header_file: str = "") -> subprocess.Popen[bytes]:
        argv = [
            sys.executable,
            "-I",
            "-c",
            f.standalone_source(),
            str(self.sessions),
            "0.02",
            str(self.cap),
            "1" if all_files else "0",
        ]
        if header_file:
            argv.extend([header_file, "4096"])
        proc = subprocess.Popen(argv, stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.STDOUT)
        self.addCleanup(self._reap, proc)
        return proc

    @staticmethod
    def _reap(proc: subprocess.Popen[bytes]) -> None:
        proc.kill()
        proc.wait()
        if proc.stdin:
            proc.stdin.close()
        if proc.stdout:
            proc.stdout.close()

    def lines_until(self, proc: subprocess.Popen[bytes], last: bytes, limit: float = 5.0) -> list[bytes]:
        got: list[bytes] = []
        deadline = time.monotonic() + limit
        assert proc.stdout is not None
        while time.monotonic() < deadline:
            raw = proc.stdout.readline().rstrip(b"\n")
            if raw == b"H":
                continue
            got.append(raw)
            if raw == last:
                return got
        self.fail(f"never saw {last!r}: {got!r}")

    def test_waits_for_missing_dir_and_follows_appends(self) -> None:
        proc = self.start()
        time.sleep(0.1)
        self.assertIsNone(proc.poll())
        self.sessions.mkdir(parents=True)
        (self.sessions / "a.jsonl").write_bytes(b'{"n": 1}\n{"n": 2}\n')
        self.assertEqual(self.lines_until(proc, b"E"), [b"F a.jsonl", b'L {"n": 1}', b'L {"n": 2}', b"E"])
        with open(self.sessions / "a.jsonl", "ab") as handle:
            handle.write(b'{"n": 3}\n')
        self.assertEqual(self.lines_until(proc, b'L {"n": 3}'), [b'L {"n": 3}'])

    def test_partial_line_waits_for_newline_and_skips_over_cap(self) -> None:
        self.sessions.mkdir(parents=True)
        path = self.sessions / "a.jsonl"
        big = b"x" * 2500
        path.write_bytes(b'{"n": 1}\n' + big + b'\n{"n"')
        proc = self.start()
        self.assertEqual(self.lines_until(proc, b"E"), [b"F a.jsonl", b'L {"n": 1}', b"S 2500", b"E"])
        with open(path, "ab") as handle:
            handle.write(b': 2}\n')
        self.assertEqual(self.lines_until(proc, b'L {"n": 2}'), [b'L {"n": 2}'])

    def test_switches_to_newer_file_and_back_without_replaying(self) -> None:
        self.sessions.mkdir(parents=True)
        one, two = self.sessions / "one.jsonl", self.sessions / "two.jsonl"
        one.write_bytes(b'{"f": "one"}\n')
        os.utime(one, (1000, 1000))
        proc = self.start()
        self.assertEqual(self.lines_until(proc, b"E"), [b"F one.jsonl", b'L {"f": "one"}', b"E"])
        two.write_bytes(b'{"f": "two"}\n')
        os.utime(two, (2000, 2000))
        self.assertEqual(self.lines_until(proc, b"E"), [b"F two.jsonl", b'L {"f": "two"}', b"E"])
        with open(one, "ab") as handle:
            handle.write(b'{"f": "one again"}\n')
        os.utime(one, (3000, 3000))
        self.assertEqual(self.lines_until(proc, b'L {"f": "one again"}'), [b"F one.jsonl", b'L {"f": "one again"}'])

    def test_refuses_symlinks_and_fifos(self) -> None:
        self.sessions.mkdir(parents=True)
        secret = self.root / "secret.jsonl"
        secret.write_text('{"secret": true}\n')
        os.symlink(secret, self.sessions / "link.jsonl")
        os.mkfifo(self.sessions / "fifo.jsonl")
        (self.sessions / "real.jsonl").write_bytes(b'{"n": 1}\n')
        os.utime(self.sessions / "real.jsonl", (1, 1))
        self.assertEqual(self.lines_until(self.start(), b"E"), [b"F real.jsonl", b'L {"n": 1}', b"E"])

    def test_header_file_and_all_files_replay(self) -> None:
        self.sessions.mkdir(parents=True)
        header = self.root / "HEADER.md"
        header.write_text("# Header\nLine two\n")
        first, second = self.sessions / "a.jsonl", self.sessions / "b.jsonl"
        first.write_bytes(b'{"n": 1}\n')
        second.write_bytes(b'{"n": 2}\n')
        os.utime(first, (1000, 1000))
        os.utime(second, (2000, 2000))
        proc = self.start(all_files=True, header_file=str(header))
        self.assertEqual(
            self.lines_until(proc, b"E"),
            [b"P # Header", b"P Line two", b"F a.jsonl", b'L {"n": 1}', b"F b.jsonl", b'L {"n": 2}', b"E"],
        )

    def test_session_line_cannot_spoof_protocol_markers(self) -> None:
        self.sessions.mkdir(parents=True)
        (self.sessions / "a.jsonl").write_bytes(b'{"type":"__watch_file__"}\nE\nF evil.jsonl\nP fake\n')
        got = self.lines_until(self.start(), b"E")
        self.assertEqual(got[0], b"F a.jsonl")
        self.assertTrue(all(line.startswith(b"L ") for line in got[1:-1]), got)

    def test_exits_when_reader_closes_stdout(self) -> None:
        self.sessions.mkdir(parents=True)
        (self.sessions / "a.jsonl").write_bytes(b'{"n": 1}\n')
        proc = self.start()
        self.lines_until(proc, b"E")
        assert proc.stdout is not None
        proc.stdout.close()
        with open(self.sessions / "a.jsonl", "ab") as handle:
            handle.write(b'{"n": 2}\n')
        self.assertIsNotNone(proc.wait(5.0))


class InProcessFollowerTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = pathlib.Path(self.tmp.name)

    def test_file_follower_follows_appends_and_no_follow_exits(self) -> None:
        path = self.root / "s.jsonl"
        path.write_bytes(b'{"n": 1}\n')
        follower = f.FileFollower(path, poll=0.02).start()
        self.addCleanup(follower.stop)
        got = collect_until(follower.events, lambda e: isinstance(e, f.CaughtUpEvent))
        self.assertEqual(got, [f.FileEvent("s.jsonl"), f.LineEvent(b'{"n": 1}'), f.CaughtUpEvent()])
        with open(path, "ab") as handle:
            handle.write(b'{"n": 2}\n')
        got2 = collect_until(follower.events, lambda e: isinstance(e, f.LineEvent))
        self.assertEqual(got2, [f.LineEvent(b'{"n": 2}')])

        once = f.FileFollower(path, poll=0.02, follow=False).start()
        self.addCleanup(once.stop)
        got_once = collect_until(once.events, lambda e: isinstance(e, f.EofEvent))
        self.assertEqual(got_once[-1], f.EofEvent(0))
        self.assertEqual(len([e for e in got_once if isinstance(e, f.LineEvent)]), 2)

    def test_dir_follower_all_files_and_newest_switch(self) -> None:
        sdir = self.root / "sessions"
        sdir.mkdir()
        a, b = sdir / "a.jsonl", sdir / "b.jsonl"
        a.write_bytes(b'{"s": "a"}\n')
        b.write_bytes(b'{"s": "b"}\n')
        os.utime(a, (1000, 1000))
        os.utime(b, (2000, 2000))

        follower = f.DirFollower(sdir, poll=0.02, all_files=True).start()
        self.addCleanup(follower.stop)
        got = collect_until(follower.events, lambda e: isinstance(e, f.CaughtUpEvent))
        self.assertEqual(
            got,
            [
                f.FileEvent("a.jsonl"),
                f.LineEvent(b'{"s": "a"}'),
                f.FileEvent("b.jsonl"),
                f.LineEvent(b'{"s": "b"}'),
                f.CaughtUpEvent(),
            ],
        )

    def test_stdin_follower_reads_lines_and_skips_oversized(self) -> None:
        buf = io.BytesIO(b'{"a": 1}\n' + b"x" * 200 + b'\n{"a": 2}\n')
        follower = f.StdinFollower(buf, line_cap=50).start()
        self.addCleanup(follower.stop)
        got = collect_until(follower.events, lambda e: isinstance(e, f.EofEvent))
        self.assertEqual(
            got,
            [
                f.LineEvent(b'{"a": 1}'),
                f.SkipEvent(200),
                f.LineEvent(b'{"a": 2}'),
                f.CaughtUpEvent(),
                f.EofEvent(0),
            ],
        )

    def test_subprocess_follower_decodes_events(self) -> None:
        sdir = self.root / "sessions"
        sdir.mkdir()
        (sdir / "one.jsonl").write_bytes(b'{"ok": true}\n')
        argv = [sys.executable, "-I", "-c", f.standalone_source(), str(sdir), "0.02", "4096", "0"]
        follower = f.SubprocessFollower(argv).start()
        self.addCleanup(follower.stop)
        got = collect_until(follower.events, lambda e: isinstance(e, f.CaughtUpEvent))
        self.assertEqual(got, [f.FileEvent("one.jsonl"), f.LineEvent(b'{"ok": true}'), f.CaughtUpEvent()])


if __name__ == "__main__":
    unittest.main()
