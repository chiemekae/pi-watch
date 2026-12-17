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

    def test_filename_with_newline_or_control_chars_cannot_inject_protocol_lines(self) -> None:
        self.sessions.mkdir(parents=True)
        evil = self.sessions / "bad\nP fake brief\nE.jsonl"
        evil.write_bytes(b'{"evil": 1}\n')
        real = self.sessions / "real.jsonl"
        real.write_bytes(b'{"ok": 1}\n')
        os.utime(real, (1000, 1000))
        os.utime(evil, (2000, 2000))
        got = self.lines_until(self.start(), b"E")
        self.assertEqual(got, [b"F real.jsonl", b'L {"ok": 1}', b"E"])

    def test_non_utf8_and_control_filenames_rejected_by_safe_name_and_by_age(self) -> None:
        self.assertTrue(f.safe_name("2026-12-03_abc.jsonl"))
        self.assertFalse(f.safe_name("bad\nE.jsonl"))
        self.assertFalse(f.safe_name("bad\r.jsonl"))
        self.assertFalse(f.safe_name("bad\x1b[2J.jsonl"))
        self.assertFalse(f.safe_name("bad\udcff.jsonl"))
        self.assertFalse(f.safe_name("notes.txt"))

        # Simulate Linux surrogate-escaped non-UTF-8 entry in os.scandir
        class FakeStat:
            st_mtime_ns = 9999

        class FakeEntry:
            def __init__(self, name: str):
                self.name = name

            def is_file(self, follow_symlinks: bool = False) -> bool:
                return True

            def stat(self, follow_symlinks: bool = False) -> FakeStat:
                return FakeStat()

        class FakeScan:
            def __enter__(self):
                return iter([FakeEntry("bad\udcff.jsonl"), FakeEntry("evil\nP x.jsonl"), FakeEntry("good.jsonl")])

            def __exit__(self, *args):
                return False

        from unittest import mock
        with mock.patch("os.scandir", return_value=FakeScan()):
            self.assertEqual(f.by_age("/tmp/fake"), ["good.jsonl"])

    def test_standalone_source_is_compact(self) -> None:
        self.assertLess(len(f.standalone_source().encode("utf-8")), 5000)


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

        c = sdir / "c.jsonl"
        c.write_bytes(b'{"s": "c"}\n')
        os.utime(c, (3000, 3000))
        got2 = collect_until(follower.events, lambda e: isinstance(e, f.CaughtUpEvent))
        self.assertEqual(
            got2,
            [
                f.FileEvent("c.jsonl"),
                f.LineEvent(b'{"s": "c"}'),
                f.CaughtUpEvent(),
            ],
        )

    def test_dir_follower_all_files_closes_replayed_fds(self) -> None:
        sdir = self.root / "sessions"
        sdir.mkdir()
        for i in range(40):
            p = sdir / f"s{i:02d}.jsonl"
            p.write_bytes(f'{{"n": {i}}}\n'.encode("utf-8"))
            os.utime(p, (1000 + i, 1000 + i))

        before_fds = len(os.listdir("/dev/fd"))
        follower = f.DirFollower(sdir, poll=0.02, all_files=True).start()
        self.addCleanup(follower.stop)
        got = collect_until(follower.events, lambda e: isinstance(e, f.CaughtUpEvent))
        after_fds = len(os.listdir("/dev/fd"))
        lines = [e for e in got if isinstance(e, f.LineEvent)]
        self.assertEqual(len(lines), 40)
        self.assertLessEqual(after_fds - before_fds, 2, f"fds grew from {before_fds} to {after_fds}")

        s0 = sdir / "s00.jsonl"
        with open(s0, "ab") as handle:
            handle.write(b'{"n": 999}\n')
        os.utime(s0, (5000, 5000))
        got2 = collect_until(follower.events, lambda e: isinstance(e, f.CaughtUpEvent))
        self.assertEqual(got2, [f.FileEvent("s00.jsonl"), f.LineEvent(b'{"n": 999}'), f.CaughtUpEvent()])
        self.assertLessEqual(len(os.listdir("/dev/fd")) - before_fds, 2)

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

    def test_stdin_follower_handles_chunked_over_cap_and_eof_tails(self) -> None:
        class ChunkedStream(io.BytesIO):
            def read(self, size: int | None = -1) -> bytes:
                limit = 7 if size is None or size < 0 else min(size, 7)
                return super().read(limit)

        payload = b"x" * 200 + b'\n{"a": 1}\n' + b"y" * 120
        follower = f.StdinFollower(ChunkedStream(payload), line_cap=50).start()
        self.addCleanup(follower.stop)
        got = collect_until(follower.events, lambda e: isinstance(e, f.EofEvent))
        self.assertEqual(
            got,
            [
                f.SkipEvent(200),
                f.LineEvent(b'{"a": 1}'),
                f.SkipEvent(120),
                f.CaughtUpEvent(),
                f.EofEvent(0),
            ],
        )

        tail_follower = f.StdinFollower(ChunkedStream(b'{"a": 1}\n{"a": 2}'), line_cap=50).start()
        self.addCleanup(tail_follower.stop)
        got_tail = collect_until(tail_follower.events, lambda e: isinstance(e, f.EofEvent))
        self.assertEqual(
            got_tail,
            [
                f.LineEvent(b'{"a": 1}'),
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

    def test_file_follower_reports_symlink_and_fifo_in_follow_mode(self) -> None:
        target = self.root / "real.jsonl"
        target.write_bytes(b'{"n": 1}\n')
        link = self.root / "link.jsonl"
        os.symlink(target, link)
        fifo = self.root / "pipe.jsonl"
        os.mkfifo(fifo)

        for refused, expected_text in ((link, "refusing symlink"), (fifo, "not a regular file")):
            with self.subTest(path=refused.name):
                follower = f.FileFollower(refused, poll=0.02, follow=True).start()
                self.addCleanup(follower.stop)
                got = collect_until(follower.events, lambda e: isinstance(e, f.EofEvent), limit=2.0)
                self.assertEqual(got[-1], f.EofEvent(1))
                errors = [e.raw.decode("utf-8", "replace") for e in got if isinstance(e, f.ErrorLineEvent)]
                self.assertTrue(any(expected_text in msg for msg in errors), got)

    def test_recursive_by_age_finds_newest_across_subfolders(self) -> None:
        root = self.root / "pi-sessions"
        (root / "proj-a").mkdir(parents=True)
        (root / "proj-b").mkdir(parents=True)
        old = root / "proj-a" / "old.jsonl"
        new = root / "proj-b" / "new.jsonl"
        old.write_bytes(b'{"n": 1}\n')
        new.write_bytes(b'{"n": 2}\n')
        os.utime(old, (1000, 1000))
        os.utime(new, (2000, 2000))
        self.assertEqual(f.by_age(str(root), recursive=False), [])
        self.assertEqual(f.by_age(str(root), recursive=True), [os.path.join("proj-a", "old.jsonl"), os.path.join("proj-b", "new.jsonl")])


if __name__ == "__main__":
    unittest.main()
