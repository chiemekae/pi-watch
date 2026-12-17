"""Tests for fullscreen ViewportModel, mouse/key input parsing, and CLI plain mode."""
from __future__ import annotations

import io
import os
import pathlib
import subprocess
import sys
import unittest
from unittest import mock

from _helpers import SRC_ENV, plain
from pi_watch import plain as pl
from pi_watch import render as r
from pi_watch import sanitize as s
from pi_watch import screen as sc

FIXTURE = pathlib.Path(__file__).resolve().parent / "fixtures" / "sample_session.jsonl"


class InputParserTests(unittest.TestCase):
    def test_parses_sgr_wheel_and_clicks(self) -> None:
        actions, rest = sc.parse_input(b"\x1b[<64;10;5M\x1b[<65;10;5M\x1b[<0;12;1M\x1b[<0;12;1m")
        self.assertEqual(rest, b"")
        self.assertEqual(
            actions,
            [
                sc.Action("scroll", -sc.WHEEL_LINES),
                sc.Action("scroll", sc.WHEEL_LINES),
                sc.Action("click", row=1, col=12),
            ],
        )

    def test_preserves_incomplete_escape_sequences(self) -> None:
        actions, rest = sc.parse_input(b"j\x1b[<64;10")
        self.assertEqual(actions, [sc.Action("scroll", 1)])
        self.assertEqual(rest, b"\x1b[<64;10")
        actions2, rest2 = sc.parse_input(rest + b";20M")
        self.assertEqual(actions2, [sc.Action("scroll", -sc.WHEEL_LINES)])
        self.assertEqual(rest2, b"")

    def test_parses_navigation_and_control_keys(self) -> None:
        seq = b"\x1b[A\x1b[B\x1b[5~\x1b[6~\x1b[H\x1b[F\x1b[1;5Fgtpq\x03"
        actions, rest = sc.parse_input(seq)
        self.assertEqual(rest, b"")
        self.assertEqual(
            [a.kind for a in actions],
            ["scroll", "scroll", "page", "page", "top", "bottom", "bottom", "top", "toggle_thinking", "toggle_pinned", "quit", "interrupt"],
        )


class ViewportModelTests(unittest.TestCase):
    def make_populated_model(self, width: int = 80, height: int = 16) -> sc.ViewportModel:
        m = sc.ViewportModel(width, height, show_thinking=False, pinned_prompt=True)
        m.append(r.PromptItem("First prompt: inspect the repo and run tests."))
        for i in range(25):
            m.append(r.TextItem(f"Assistant message number {i}"))
        return m

    def test_follow_stays_at_bottom_and_shows_pinned_prompt_when_scrolled_past(self) -> None:
        m = self.make_populated_model()
        self.assertTrue(m.follow)
        self.assertTrue(m.show_pinned)
        lines = [plain(line) for line in m.screen_lines()]
        self.assertEqual(len(lines), 16)
        self.assertTrue(lines[0].startswith("❯ First prompt: inspect the repo"))
        self.assertIn("Assistant message number 24", "\n".join(lines[1:-1]))
        self.assertIn("live", lines[-1])
        self.assertNotIn("Jump to bottom", lines[-1])

    def test_scrolling_up_pauses_follow_keeps_viewport_on_live_append_and_shows_jump_bar(self) -> None:
        m = self.make_populated_model()
        m.handle_action(sc.Action("scroll", -6))
        self.assertFalse(m.follow)
        saved_top = m.scroll_top
        before_body = [plain(line) for line in m.screen_lines()[1:-1]]

        # New live output arrives while user is scrolled up
        m.append(r.TextItem("Live update while reading"))
        self.assertFalse(m.follow)
        self.assertEqual(m.scroll_top, saved_top)
        self.assertGreater(m.unread_lines, 0)
        after_lines = [plain(line) for line in m.screen_lines()]
        self.assertEqual(after_lines[1:-1], before_body)
        self.assertIn("↓ Jump to bottom", after_lines[-1])
        self.assertIn("new line", after_lines[-1])

        # Clicking the bottom bar jumps to bottom and resumes follow
        m.handle_action(sc.Action("click", row=m.height, col=5))
        self.assertTrue(m.follow)
        self.assertEqual(m.unread_lines, 0)
        final_lines = [plain(line) for line in m.screen_lines()]
        self.assertIn("Live update while reading", "\n".join(final_lines))
        self.assertNotIn("Jump to bottom", final_lines[-1])

    def test_scrolling_down_to_bottom_resumes_follow(self) -> None:
        m = self.make_populated_model()
        m.handle_action(sc.Action("scroll", -3))
        self.assertFalse(m.follow)
        m.handle_action(sc.Action("scroll", 3))
        self.assertTrue(m.follow)

    def test_clicking_pinned_prompt_jumps_to_latest_prompt_and_hides_pin(self) -> None:
        m = self.make_populated_model()
        m.append(r.PromptItem("Second prompt: fix the parser bug."))
        for i in range(20):
            m.append(r.TextItem(f"Follow-up {i}"))
        self.assertTrue(m.show_pinned)
        self.assertIn("Second prompt", plain(m.screen_lines()[0]))

        # Click row 1 (pinned bar)
        m.handle_action(sc.Action("click", row=1, col=4))
        self.assertFalse(m.show_pinned)
        self.assertFalse(m.follow)
        top_line = plain(m.screen_lines()[0])
        self.assertTrue(top_line.startswith("❯ Second prompt: fix the parser bug."))

    def test_toggle_thinking_live_reveals_and_hides_blocks(self) -> None:
        m = sc.ViewportModel(80, 16, show_thinking=False)
        m.append(r.ThinkingItem("Secret internal reasoning"))
        m.append(r.TextItem("Visible answer"))
        self.assertNotIn("Secret internal reasoning", "\n".join(plain(x) for x in m.screen_lines()))

        m.handle_action(sc.Action("toggle_thinking"))
        self.assertTrue(m.show_thinking)
        self.assertIn("✻ Secret internal reasoning", "\n".join(plain(x) for x in m.screen_lines()))

        m.handle_action(sc.Action("toggle_thinking"))
        self.assertFalse(m.show_thinking)
        self.assertNotIn("Secret internal reasoning", "\n".join(plain(x) for x in m.screen_lines()))

    def test_resize_rewraps_without_overflowing_columns(self) -> None:
        m = self.make_populated_model(width=100, height=20)
        m.append(r.TextItem("longword " * 40))
        m.append(r.PlainLineItem("x" * 200))
        m.relayout(width=40, height=12)
        lines = m.screen_lines()
        self.assertEqual(len(lines), 12)
        for line in lines:
            self.assertLessEqual(s.cells(plain(line)), 40)

    def test_tiny_terminal_never_crashes_or_overflows(self) -> None:
        m = self.make_populated_model(width=10, height=4)
        lines = m.screen_lines()
        self.assertEqual(len(lines), 4)
        for line in lines:
            self.assertLessEqual(s.cells(plain(line)), 10)

    def test_hostile_prompt_and_status_are_clean_in_fullscreen_bars(self) -> None:
        # Also verify __init__ cleans status_text and flattens newlines/tabs (no OSC leak through clip_ansi)
        m_init = sc.ViewportModel(80, 14, status_text="a\x1b]0;init-evil\x07b\nc\td")
        self.assertEqual(m_init.status_text, "ab c d")
        for line in m_init.screen_lines():
            self.assertNotIn("\x1b", plain(line))
            self.assertNotIn("\x07", line)

        m = sc.ViewportModel(80, 14, pinned_prompt=True)
        m.set_status("sess\x1b]0;evil\x07.jsonl\nnext\ttab", ended=True)
        self.assertEqual(m.status_text, "sess.jsonl next tab")
        m.append(r.PromptItem("hello\x1b[2J\x1b]0;pwn\x07\u202eworld"))
        for i in range(20):
            m.append(r.TextItem(f"line {i}"))
        lines = m.screen_lines()
        self.assertIn("finished", plain(lines[-1]))
        self.assertIn("sess.jsonl next tab", plain(lines[-1]))
        self.assertIn("helloworld", plain(lines[0]))
        for line in lines:
            self.assertNotIn("\x1b", plain(line))
            self.assertNotIn("\x07", line)
            self.assertNotIn("\u202e", line)

    def test_retained_items_cap_drops_oldest_and_shows_marker(self) -> None:
        m = sc.ViewportModel(80, 16, max_items=50)
        for i in range(120):
            m.append(r.TextItem(f"msg {i}"))
        self.assertLessEqual(len(m.items), 55)
        self.assertGreater(m.dropped_items, 0)
        self.assertIn("older items dropped", plain(m.rows[0]))
        self.assertIn("msg 119", "\n".join(plain(x) for x in m.screen_lines()))
        # Relayout keeps the dropped marker and stays consistent
        m.relayout(width=60, height=14)
        self.assertIn("older items dropped", plain(m.rows[0]))

    def test_toggle_pinned_prompt_hides_and_restores_bar(self) -> None:
        m = self.make_populated_model()
        self.assertTrue(m.show_pinned)
        m.handle_action(sc.Action("toggle_pinned"))
        self.assertFalse(m.show_pinned)
        m.handle_action(sc.Action("toggle_pinned"))
        self.assertTrue(m.show_pinned)

    def test_hiding_pinned_prompt_one_row_above_bottom_resumes_follow(self) -> None:
        m = self.make_populated_model()
        self.assertTrue(m.show_pinned)
        m.scroll_by(-1)
        self.assertFalse(m.follow)
        m.handle_action(sc.Action("toggle_pinned"))
        self.assertTrue(m.follow)
        footer = plain(m.screen_lines()[-1])
        self.assertNotIn("Jump to bottom", footer)


class FullscreenViewTests(unittest.TestCase):
    def _pipe(self) -> tuple[int, int]:
        r_fd, w_fd = os.pipe()
        self.addCleanup(lambda: os.close(r_fd))
        self.addCleanup(lambda: os.close(w_fd))
        return r_fd, w_fd

    def test_restores_terminal_on_quit_and_ctrl_c(self) -> None:
        restore = sc.MOUSE_OFF + sc.CURSOR_SHOW + sc.ALT_SCREEN_OFF
        for key, expected_rc in ((b"q", 0), (b"\x03", 130)):
            with self.subTest(key=key):
                r_fd, w_fd = self._pipe()
                out = io.StringIO()
                view = sc.FullscreenView(stdout=out, stdin_fd=r_fd)
                os.write(w_fd, key)
                self.assertEqual(view.run(), expected_rc)
                self.assertTrue(out.getvalue().endswith(restore))

    def test_restores_terminal_on_render_frame_exception(self) -> None:
        restore = sc.MOUSE_OFF + sc.CURSOR_SHOW + sc.ALT_SCREEN_OFF
        r_fd, _w_fd = self._pipe()
        out = io.StringIO()
        view = sc.FullscreenView(stdout=out, stdin_fd=r_fd)
        with mock.patch.object(view.model, "render_frame", side_effect=RuntimeError("boom")):
            with self.assertRaises(RuntimeError):
                view.run()
        self.assertTrue(out.getvalue().endswith(restore))

    def test_request_quit_before_run_returns_requested_code(self) -> None:
        r_fd, _w_fd = self._pipe()
        out = io.StringIO()
        view = sc.FullscreenView(stdout=out, stdin_fd=r_fd)
        view.request_quit(42)
        self.assertEqual(view.run(), 42)


class PlainViewTests(unittest.TestCase):
    def test_backlog_keeps_last_20_items_and_notes_earlier(self) -> None:
        emitted: list[str] = []
        view = pl.PlainView(emitted.append, from_start=False, width_fn=lambda: 60)
        view.reset_backlog()
        for i in range(25):
            view.emit_item(r.TextItem(f"item {i}"))
        self.assertEqual(emitted, [])
        view.flush_backlog()
        self.assertEqual(len(emitted), 21)
        self.assertEqual(plain(emitted[0]), "(… 5 earlier items)")
        rendered = [plain(x) for x in emitted[1:]]
        self.assertIn("item 5", rendered[0])
        self.assertIn("item 24", rendered[-1])
        self.assertTrue(all("item 4\n" not in x and not x.endswith("item 4") for x in rendered))


class CliPlainTests(unittest.TestCase):
    def test_cli_plain_no_follow_on_fixture(self) -> None:
        done = subprocess.run(
            [sys.executable, "-m", "pi_watch.cli", "--plain", "--from-start", "--no-follow", str(FIXTURE)],
            capture_output=True,
            text=True,
            env=SRC_ENV,
            timeout=10,
            check=True,
        )
        out = plain(done.stdout)
        self.assertIn("model: example-provider/example-model-v1", out)
        self.assertIn("❯ Inspect the project layout and run the unit tests.", out)
        self.assertIn("● Read(README.md)", out)
        self.assertIn("● Bash(pytest -q)", out)
        self.assertIn("All 4 tests passed.", out)
        self.assertNotIn("First check the files", out)

    def test_cli_stdin_with_thinking(self) -> None:
        done = subprocess.run(
            [sys.executable, "-m", "pi_watch.cli", "--plain", "--from-start", "--thinking", "-"],
            input=FIXTURE.read_text(encoding="utf-8"),
            capture_output=True,
            text=True,
            env=SRC_ENV,
            timeout=10,
            check=True,
        )
        out = plain(done.stdout)
        self.assertIn("✻ First check the files in the repository", out)
        self.assertIn("All 4 tests passed.", out)

    def test_cli_live_stdin_pipe_exits_cleanly_on_sigterm(self) -> None:
        import select
        import signal
        import time

        proc = subprocess.Popen(
            [sys.executable, "-m", "pi_watch.cli", "--plain", "--from-start", "-"],
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            env=SRC_ENV,
        )
        try:
            assert proc.stdin is not None and proc.stdout is not None and proc.stderr is not None
            proc.stdin.write(b'{"type":"model_change","provider":"acme","modelId":"m1"}\n')
            proc.stdin.flush()
            ready, _, _ = select.select([proc.stdout], [], [], 5.0)
            if not ready:
                proc.kill()
                proc.wait()
                self.fail("timed out waiting for first output line")
            first = proc.stdout.readline()
            self.assertIn("model: acme/m1", plain(first.decode("utf-8", "replace")))

            t0 = time.monotonic()
            proc.send_signal(signal.SIGTERM)
            rc = proc.wait(timeout=5.0)
            elapsed = time.monotonic() - t0
            stderr = proc.stderr.read().decode("utf-8", "replace")
            self.assertEqual(rc, 0, f"rc={rc}, elapsed={elapsed:.2f}s, stderr={stderr!r}")
            self.assertLess(elapsed, 1.5, f"shutdown took {elapsed:.2f}s")
            self.assertNotIn("Fatal Python error", stderr)
        finally:
            if proc.poll() is None:
                proc.kill()
                proc.wait()
            for pipe in (proc.stdin, proc.stdout, proc.stderr):
                if pipe is not None:
                    pipe.close()

    def test_cli_refuses_symlink_in_follow_mode_immediately(self) -> None:
        import os, tempfile
        with tempfile.TemporaryDirectory() as tmp:
            link = pathlib.Path(tmp) / "link.jsonl"
            os.symlink(FIXTURE, link)
            done = subprocess.run(
                [sys.executable, "-m", "pi_watch.cli", "--plain", str(link)],
                capture_output=True,
                text=True,
                env=SRC_ENV,
                timeout=5,
            )
            self.assertEqual(done.returncode, 1)
            self.assertIn("refusing symlink", done.stderr)

    def test_cli_sanitizes_symlink_filename_on_stderr(self) -> None:
        import tempfile
        from pi_watch import cli

        with tempfile.TemporaryDirectory() as tmp:
            evil = pathlib.Path(tmp) / "evil\x1b]0;pwned\x07.jsonl"
            os.symlink(FIXTURE, evil)
            err = io.StringIO()
            with mock.patch("sys.stderr", err):
                code = cli.main(["--plain", str(evil)])
            self.assertEqual(code, 1)
            msg = err.getvalue()
            self.assertIn("refusing symlink", msg)
            self.assertNotIn("\x1b", msg)
            self.assertNotIn("\x07", msg)

    def test_cli_default_path_scans_subfolders_or_reports_empty(self) -> None:
        import os, tempfile
        from unittest import mock
        from pi_watch import cli
        with tempfile.TemporaryDirectory() as tmp:
            sessions = pathlib.Path(tmp) / ".pi" / "agent" / "sessions"
            sessions.mkdir(parents=True)
            # Empty default sessions dir reports clearly with code 2
            with mock.patch.dict(os.environ, {"HOME": tmp, "PI_SESSIONS_DIR": ""}, clear=False), \
                 mock.patch.object(sys.stdin, "isatty", return_value=True), \
                 mock.patch.object(sys.stdout, "isatty", return_value=False):
                buf = []
                with mock.patch("sys.stderr") as fake_err:
                    fake_err.write.side_effect = buf.append
                    code = cli.main(["--plain", "--no-follow"])
                self.assertEqual(code, 2)
                self.assertIn("no *.jsonl session files found", "".join(buf))

            # Populated subfolder picks the newest *.jsonl across subfolders
            sub = sessions / "--project-a--"
            sub.mkdir()
            (sub / "s1.jsonl").write_text(FIXTURE.read_text(encoding="utf-8"), encoding="utf-8")
            with mock.patch.dict(os.environ, {"HOME": tmp, "PI_SESSIONS_DIR": ""}, clear=False), \
                 mock.patch.object(sys.stdin, "isatty", return_value=True), \
                 mock.patch.object(sys.stdout, "isatty", return_value=False):
                out_lines = []
                with mock.patch("builtins.print", side_effect=lambda *a, **kw: out_lines.append(" ".join(map(str, a)))):
                    code = cli.main(["--plain", "--from-start", "--no-follow"])
                self.assertEqual(code, 0)
                self.assertIn("All 4 tests passed.", plain("\n".join(out_lines)))


if __name__ == "__main__":
    unittest.main()
