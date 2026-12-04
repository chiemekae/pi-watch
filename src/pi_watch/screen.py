"""Fullscreen alternate-screen terminal viewer for Pi sessions.

Structured in three layers:
1. `ViewportModel` — pure, TTY-free state machine (scroll buffer, follow mode,
   live append while scrolled up, jump-to-bottom bar, pinned latest prompt bar,
   resize re-wrap, and thinking toggle).
2. `parse_input` — pure byte-stream parser for keyboard and SGR/X10 mouse events.
3. `FullscreenView` — thread-safe terminal driver using a wakeup self-pipe and
   select(), restoring terminal modes on every exit path.
"""
from __future__ import annotations

import contextlib
import dataclasses
import errno
import fcntl
import os
import queue
import re
import select
import shutil
import signal
import sys
import termios
import threading
import tty
import typing

from .render import Item, PromptItem, ThinkingItem, render_rows
from .sanitize import (
    BOLD,
    DIM,
    MAX_WIDTH,
    MIN_WIDTH,
    PROMPT_BG,
    RESET,
    cells,
    clean,
    clip_ansi,
    cut,
    one_line,
)

ALT_SCREEN_ON = "\x1b[?1049h"
ALT_SCREEN_OFF = "\x1b[?1049l"
CURSOR_HIDE = "\x1b[?25l"
CURSOR_SHOW = "\x1b[?25h"
MOUSE_ON = "\x1b[?1000h\x1b[?1006h"
MOUSE_OFF = "\x1b[?1006l\x1b[?1000l"
SYNC_START = "\x1b[?2026h"
SYNC_END = "\x1b[?2026l"

JUMP_BAR_BG = "\x1b[48;5;24m\x1b[97m"
FOOTER_BG = "\x1b[48;5;235m"

WHEEL_LINES = 3

SGR_MOUSE_RE = re.compile(rb"^\x1b\[<(\d+);(\d+);(\d+)([Mm])")
CSI_PREFIX_RE = re.compile(rb"^\x1b\[[0-9;?<>]*")


@dataclasses.dataclass(frozen=True)
class Action:
    kind: str
    value: int = 0
    row: int = 0
    col: int = 0


def parse_input(buf: bytes, *, flush_bare_esc: bool = False) -> tuple[list[Action], bytes]:
    """Parse raw terminal input bytes into (actions, leftover_bytes)."""
    actions: list[Action] = []
    i = 0
    n = len(buf)
    while i < n:
        b = buf[i : i + 1]
        if b == b"\x03":
            actions.append(Action("interrupt"))
            i += 1
            continue
        if b == b"\x1b":
            if i + 1 >= n:
                if flush_bare_esc:
                    i += 1
                    continue
                break
            nxt = buf[i + 1 : i + 2]
            if nxt == b"[":
                if i + 2 >= n:
                    break
                # SGR mouse: ESC [ < btn ; col ; row M/m
                if buf[i + 2 : i + 3] == b"<":
                    m = SGR_MOUSE_RE.match(buf[i:])
                    if m:
                        btn = int(m.group(1))
                        col = int(m.group(2))
                        row = int(m.group(3))
                        kind = m.group(4)
                        if btn & 64:
                            if (btn & 3) == 0:
                                actions.append(Action("scroll", -WHEEL_LINES))
                            elif (btn & 3) == 1:
                                actions.append(Action("scroll", WHEEL_LINES))
                        elif kind == b"M" and (btn & 3) == 0 and (btn & 32) == 0:
                            actions.append(Action("click", row=row, col=col))
                        i += m.end()
                        continue
                    # Incomplete SGR sequence? Wait if still digits/semicolons and reasonable length.
                    tail = buf[i + 3 :]
                    if len(tail) < 24 and all(c in b"0123456789;" for c in tail):
                        break
                    i += 2
                    continue
                # Legacy X10 mouse: ESC [ M cb cx cy
                if buf[i + 2 : i + 3] == b"M":
                    if i + 6 > n:
                        break
                    cb, cx, cy = buf[i + 3], buf[i + 4], buf[i + 5]
                    btn = cb - 32
                    if btn == 64:
                        actions.append(Action("scroll", -WHEEL_LINES))
                    elif btn == 65:
                        actions.append(Action("scroll", WHEEL_LINES))
                    elif btn == 0:
                        actions.append(Action("click", row=max(1, cy - 32), col=max(1, cx - 32)))
                    i += 6
                    continue
                # Standard CSI sequences
                m_pre = CSI_PREFIX_RE.match(buf[i:])
                assert m_pre is not None
                end_idx = i + m_pre.end()
                if end_idx >= n:
                    if end_idx - i < 16:
                        break
                    i = end_idx
                    continue
                final = buf[end_idx : end_idx + 1]
                seq = buf[i : end_idx + 1]
                i = end_idx + 1
                if seq == b"\x1b[A":
                    actions.append(Action("scroll", -1))
                elif seq == b"\x1b[B":
                    actions.append(Action("scroll", 1))
                elif seq == b"\x1b[5~":
                    actions.append(Action("page", -1))
                elif seq == b"\x1b[6~":
                    actions.append(Action("page", 1))
                elif seq in (b"\x1b[H", b"\x1b[1~", b"\x1b[1;5H"):
                    actions.append(Action("top"))
                elif seq in (b"\x1b[F", b"\x1b[4~", b"\x1b[1;5F"):
                    actions.append(Action("bottom"))
                elif final == b"~":
                    pass
                continue
            if nxt == b"O":
                if i + 2 >= n:
                    break
                code = buf[i + 2 : i + 3]
                i += 3
                if code == b"A":
                    actions.append(Action("scroll", -1))
                elif code == b"B":
                    actions.append(Action("scroll", 1))
                elif code == b"H":
                    actions.append(Action("top"))
                elif code == b"F":
                    actions.append(Action("bottom"))
                continue
            # Unknown Alt+key or escape pair
            i += 2
            continue

        # Single-byte keys
        i += 1
        if b == b"q":
            actions.append(Action("quit"))
        elif b == b"k":
            actions.append(Action("scroll", -1))
        elif b == b"j":
            actions.append(Action("scroll", 1))
        elif b == b"g":
            actions.append(Action("top"))
        elif b == b"G":
            actions.append(Action("bottom"))
        elif b in (b" ",):
            actions.append(Action("page", 1))
        elif b == b"b":
            actions.append(Action("page", -1))
        elif b in (b"u", b"\x15"):
            actions.append(Action("half_page", -1))
        elif b in (b"d", b"\x04"):
            actions.append(Action("half_page", 1))
        elif b == b"t":
            actions.append(Action("toggle_thinking"))
        elif b == b"p":
            actions.append(Action("toggle_pinned"))

    return actions, buf[i:]


DEFAULT_MAX_ITEMS = 5000


class ViewportModel:
    """Pure state machine for the fullscreen transcript buffer and viewport."""

    def __init__(
        self,
        width: int = 100,
        height: int = 24,
        *,
        show_thinking: bool = False,
        pinned_prompt: bool = True,
        status_text: str = "",
        max_items: int = DEFAULT_MAX_ITEMS,
    ):
        self.width = max(1, width)
        self.height = max(1, height)
        self.show_thinking = show_thinking
        self.pinned_prompt_enabled = pinned_prompt
        self.status_text = one_line(clean(status_text))
        self.max_items = max(1, max_items)
        self._trim_batch = max(1, self.max_items // 10)
        self.dropped_items = 0
        self.ended = False

        self.items: list[Item] = []
        self.rows: list[str] = []
        self._item_starts: list[int] = []
        self.prompt_ranges: list[tuple[int, int, str]] = []

        self.follow = True
        self.scroll_top = 0
        self.unread_lines = 0

    @property
    def content_width(self) -> int:
        return max(MIN_WIDTH, min(MAX_WIDTH, self.width))

    @property
    def footer_rows(self) -> int:
        return 1 if self.height >= 3 else 0

    @property
    def base_body_height(self) -> int:
        return max(1, self.height - self.footer_rows)

    def _can_pin(self) -> bool:
        return self.pinned_prompt_enabled and self.height >= 8 and bool(self.prompt_ranges)

    def _layout_metrics(self) -> tuple[bool, int, int]:
        """Return (show_pinned, body_height, max_scroll) consistently."""
        base = self.base_body_height
        if not self._can_pin():
            return False, base, max(0, len(self.rows) - base)
        p_start, _p_end, _preview = self.prompt_ranges[-1]
        p_vis = p_start + 1
        if self.follow:
            unpinned_top = max(0, len(self.rows) - base)
            show_pinned = unpinned_top > p_vis
        else:
            show_pinned = self.scroll_top > p_vis
        body = max(1, base - (1 if show_pinned else 0))
        max_scroll = max(0, len(self.rows) - body)
        return show_pinned, body, max_scroll

    @property
    def show_pinned(self) -> bool:
        return self._layout_metrics()[0]

    @property
    def body_height(self) -> int:
        return self._layout_metrics()[1]

    @property
    def max_scroll(self) -> int:
        return self._layout_metrics()[2]

    def _render_and_append(self, item: Item) -> int:
        start = len(self.rows)
        self._item_starts.append(start)
        if isinstance(item, ThinkingItem) and not self.show_thinking:
            return 0
        new_rows = render_rows(item, self.content_width, wrap_plain=True)
        self.rows.extend(new_rows)
        if isinstance(item, PromptItem):
            preview = one_line(clean(item.text))
            self.prompt_ranges.append((start, len(self.rows), preview))
        return len(new_rows)

    def _dropped_marker_row(self) -> str:
        noun = "item" if self.dropped_items == 1 else "items"
        return f"{DIM}(… {self.dropped_items} older {noun} dropped){RESET}"

    def _trim_if_needed(self) -> None:
        if len(self.items) < self.max_items + self._trim_batch:
            return
        drop_count = len(self.items) - self.max_items
        had_marker = self.dropped_items > 0
        old_cut_row = self._item_starts[drop_count]
        del self.items[:drop_count]
        self.dropped_items += drop_count

        # Remove dropped rows in place without re-rendering retained items
        del self.rows[:old_cut_row]
        self.rows.insert(0, self._dropped_marker_row())
        row_shift = old_cut_row - 1  # inserted 1 marker row at index 0

        del self._item_starts[:drop_count]
        self._item_starts = [s - row_shift for s in self._item_starts]
        self.prompt_ranges = [
            (p_start - row_shift, p_end - row_shift, preview)
            for p_start, p_end, preview in self.prompt_ranges
            if p_start >= old_cut_row
        ]

        if not self.follow:
            self.scroll_top = max(0, self.scroll_top - row_shift)
        _ = had_marker

    def append(self, item: Item) -> None:
        """Append one logical item to the transcript buffer."""
        self.items.append(item)
        added = self._render_and_append(item)
        self._trim_if_needed()
        if self.follow:
            _, _, max_scroll = self._layout_metrics()
            self.scroll_top = max_scroll
            self.unread_lines = 0
        elif added > 0:
            self.unread_lines += added

    def extend(self, items: typing.Iterable[Item]) -> None:
        for item in items:
            self.append(item)

    def set_status(self, text: str, *, ended: bool | None = None) -> None:
        self.status_text = one_line(clean(text))
        if ended is not None:
            self.ended = ended

    def _anchor_item_index(self) -> int:
        """Find the item index corresponding to the current scroll_top."""
        if not self._item_starts:
            return 0
        lo, hi = 0, len(self._item_starts) - 1
        while lo < hi:
            mid = (lo + hi + 1) // 2
            if self._item_starts[mid] <= self.scroll_top:
                lo = mid
            else:
                hi = mid - 1
        return lo

    def relayout(self, width: int | None = None, height: int | None = None) -> None:
        """Re-render all logical items for the current (or new) dimensions and settings."""
        anchor_idx = None if self.follow else self._anchor_item_index()
        anchor_offset = 0
        if anchor_idx is not None and anchor_idx < len(self._item_starts):
            anchor_offset = max(0, self.scroll_top - self._item_starts[anchor_idx])

        if width is not None:
            self.width = max(1, width)
        if height is not None:
            self.height = max(1, height)

        self.rows = [self._dropped_marker_row()] if self.dropped_items > 0 else []
        self._item_starts = []
        self.prompt_ranges = []
        for item in self.items:
            self._render_and_append(item)

        if self.follow:
            _, _, max_scroll = self._layout_metrics()
            self.scroll_top = max_scroll
            self.unread_lines = 0
        else:
            if anchor_idx is not None and anchor_idx < len(self._item_starts):
                self.scroll_top = self._item_starts[anchor_idx] + anchor_offset
            _, _, max_scroll = self._layout_metrics()
            self.scroll_top = max(0, min(self.scroll_top, max_scroll))
            if self.scroll_top >= max_scroll:
                self.follow = True
                self.unread_lines = 0

    def scroll_by(self, delta: int) -> None:
        if delta == 0:
            return
        if delta < 0:
            new_top = max(0, self.scroll_top + delta)
            self.scroll_top = new_top
            _, _, max_scroll = self._layout_metrics()
            if self.scroll_top < max_scroll:
                self.follow = False
        else:
            _, _, max_scroll = self._layout_metrics()
            self.scroll_top = min(max_scroll, self.scroll_top + delta)
            _, _, max_scroll2 = self._layout_metrics()
            if self.scroll_top >= max_scroll2:
                self.follow = True
                self.unread_lines = 0
                _, _, final_max = self._layout_metrics()
                self.scroll_top = final_max

    def scroll_to_top(self) -> None:
        self.scroll_top = 0
        _, _, max_scroll = self._layout_metrics()
        if max_scroll > 0:
            self.follow = False

    def jump_to_bottom(self) -> None:
        self.follow = True
        self.unread_lines = 0
        _, _, max_scroll = self._layout_metrics()
        self.scroll_top = max_scroll

    def jump_to_latest_prompt(self) -> None:
        if not self.prompt_ranges:
            return
        p_start, _p_end, _preview = self.prompt_ranges[-1]
        p_vis = p_start + 1
        unpinned_max = max(0, len(self.rows) - self.base_body_height)
        self.scroll_top = max(0, min(p_vis, unpinned_max))
        if self.scroll_top >= unpinned_max:
            self.follow = True
            self.unread_lines = 0
        else:
            self.follow = False

    def toggle_thinking(self) -> None:
        self.show_thinking = not self.show_thinking
        self.relayout()

    def toggle_pinned_prompt(self) -> None:
        self.pinned_prompt_enabled = not self.pinned_prompt_enabled
        if self.follow:
            _, _, max_scroll = self._layout_metrics()
            self.scroll_top = max_scroll
        else:
            _, _, max_scroll = self._layout_metrics()
            self.scroll_top = min(self.scroll_top, max_scroll)

    def handle_action(self, action: Action) -> str | None:
        """Apply one parsed Action. Returns 'quit' or 'interrupt' if the view should exit."""
        if action.kind in ("quit", "interrupt"):
            return action.kind
        if action.kind == "scroll":
            self.scroll_by(action.value)
        elif action.kind == "page":
            step = max(1, self.body_height - 2)
            self.scroll_by(action.value * step)
        elif action.kind == "half_page":
            step = max(1, self.body_height // 2)
            self.scroll_by(action.value * step)
        elif action.kind == "top":
            self.scroll_to_top()
        elif action.kind == "bottom":
            self.jump_to_bottom()
        elif action.kind == "toggle_thinking":
            self.toggle_thinking()
        elif action.kind == "toggle_pinned":
            self.toggle_pinned_prompt()
        elif action.kind == "click":
            self.handle_click(action.row, action.col)
        return None

    def handle_click(self, row: int, col: int) -> None:
        """Handle a 1-based terminal mouse click."""
        _ = col
        if self.show_pinned and row == 1:
            self.jump_to_latest_prompt()
        elif not self.follow and self.footer_rows and row == self.height:
            self.jump_to_bottom()

    def _pinned_bar(self) -> str:
        _, _, preview = self.prompt_ranges[-1]
        bar_w = min(self.width, self.content_width)
        hint = " ↑" if bar_w >= 24 else ""
        prefix = "❯ "
        avail = max(1, bar_w - cells(prefix) - cells(hint))
        body = prefix + cut(preview, avail)
        pad = max(0, bar_w - cells(body) - cells(hint))
        if hint:
            return f"{PROMPT_BG}{body}{' ' * pad}{DIM}{hint}{RESET}"
        return f"{PROMPT_BG}{body}{' ' * pad}{RESET}"

    def _footer_bar(self, body_height: int) -> str:
        total = len(self.rows)
        if not self.follow:
            if self.unread_lines > 0:
                noun = "line" if self.unread_lines == 1 else "lines"
                left = f" ↓ Jump to bottom · {self.unread_lines} new {noun}"
            else:
                left = " ↓ Jump to bottom"
            shown_end = min(total, self.scroll_top + body_height)
            right = f"End/G · {shown_end}/{total} " if self.width >= 48 else "End/G "
            if cells(left) + cells(right) + 1 <= self.width:
                pad = self.width - cells(left) - cells(right)
                line = f"{left}{' ' * pad}{right}"
            else:
                line = cut(left, self.width)
                line += " " * max(0, self.width - cells(line))
            return f"{JUMP_BAR_BG}{BOLD}{line}{RESET}"

        state = "finished" if self.ended else "live"
        left_parts = [state]
        if self.status_text:
            left_parts.append(self.status_text)
        left = " " + " · ".join(left_parts)
        think_tag = " · thinking:on" if self.show_thinking else ""
        right = f"↑↓/wheel scroll · t thinking · q quit{think_tag} "
        if cells(left) + cells(right) + 1 <= self.width:
            pad = self.width - cells(left) - cells(right)
            line = f"{left}{' ' * pad}{right}"
        else:
            line = cut(left, self.width)
            line += " " * max(0, self.width - cells(line))
        return f"{FOOTER_BG}{DIM}{line}{RESET}"

    def screen_lines(self) -> list[str]:
        """Return the exact list of `self.height` rendered terminal lines."""
        show_pinned, body_height, max_scroll = self._layout_metrics()
        if self.follow:
            self.scroll_top = max_scroll
        else:
            self.scroll_top = max(0, min(self.scroll_top, max_scroll))

        lines: list[str] = []
        if show_pinned:
            lines.append(clip_ansi(self._pinned_bar(), self.width))

        visible = self.rows[self.scroll_top : self.scroll_top + body_height]
        for row in visible:
            lines.append(clip_ansi(row, self.width))
        while len(lines) < (1 if show_pinned else 0) + body_height:
            lines.append("")

        if self.footer_rows:
            lines.append(clip_ansi(self._footer_bar(body_height), self.width))

        return lines[: self.height]

    def render_frame(self) -> str:
        """Build a complete synchronized-output frame for the alternate screen."""
        lines = self.screen_lines()
        body = "\r\n".join(f"\x1b[2K{line}{RESET}" for line in lines)
        return f"{SYNC_START}\x1b[H{body}{SYNC_END}"


class _AddItems(typing.NamedTuple):
    items: list[Item]


class _SetStatus(typing.NamedTuple):
    text: str
    ended: bool | None


class _Quit(typing.NamedTuple):
    code: int


_Command = typing.Union[_AddItems, _SetStatus, _Quit]


class FullscreenView:
    """Thread-safe alternate-screen terminal driver wrapping ViewportModel."""

    def __init__(
        self,
        *,
        show_thinking: bool = False,
        pinned_prompt: bool = True,
        status_text: str = "",
        max_items: int = DEFAULT_MAX_ITEMS,
        stdout: typing.TextIO | None = None,
        stdin_fd: int | None = None,
    ):
        self._stdout = stdout if stdout is not None else sys.stdout
        self._stdin_fd_override = stdin_fd
        cols, rows = shutil.get_terminal_size((100, 24))
        self.model = ViewportModel(
            cols,
            rows,
            show_thinking=show_thinking,
            pinned_prompt=pinned_prompt,
            status_text=status_text,
            max_items=max_items,
        )
        self._inbox: queue.Queue[_Command] = queue.Queue()
        self._wake_r, self._wake_w = os.pipe()
        for fd in (self._wake_r, self._wake_w):
            flags = fcntl.fcntl(fd, fcntl.F_GETFL)
            fcntl.fcntl(fd, fcntl.F_SETFL, flags | os.O_NONBLOCK)
        self._closed = threading.Event()
        self._exit_code = 0

    def _wake(self, byte: bytes = b"x") -> None:
        if self._closed.is_set():
            return
        with contextlib.suppress(OSError):
            os.write(self._wake_w, byte)

    def emit_item(self, item: Item) -> None:
        self._inbox.put(_AddItems([item]))
        self._wake()

    def emit_items(self, items: typing.Iterable[Item]) -> None:
        batch = list(items)
        if batch:
            self._inbox.put(_AddItems(batch))
            self._wake()

    def emit_direct(self, item: Item) -> None:
        self.emit_item(item)

    def reset_backlog(self) -> None:
        pass

    def flush_backlog(self) -> None:
        pass

    def set_status(self, text: str, *, ended: bool = False) -> None:
        self._inbox.put(_SetStatus(text, ended))
        self._wake()

    def request_quit(self, code: int = 0) -> None:
        self._inbox.put(_Quit(code))
        self._wake(b"q")

    def _open_tty(self) -> tuple[int, bool]:
        if self._stdin_fd_override is not None:
            return self._stdin_fd_override, False
        if sys.stdin.isatty():
            return sys.stdin.fileno(), False
        fd = os.open("/dev/tty", os.O_RDONLY)
        return fd, True

    def _drain_wakeup(self) -> tuple[bool, bool]:
        resized = False
        signalled_quit = False
        while True:
            try:
                data = os.read(self._wake_r, 4096)
                if not data:
                    break
                if b"w" in data:
                    resized = True
                if b"q" in data:
                    signalled_quit = True
            except BlockingIOError:
                break
            except OSError:
                break
        return resized, signalled_quit

    def _drain_inbox(self) -> tuple[bool, int | None]:
        dirty = False
        quit_code: int | None = None
        while True:
            try:
                cmd = self._inbox.get_nowait()
            except queue.Empty:
                break
            if isinstance(cmd, _AddItems):
                self.model.extend(cmd.items)
                dirty = True
            elif isinstance(cmd, _SetStatus):
                self.model.set_status(cmd.text, ended=cmd.ended)
                dirty = True
            elif isinstance(cmd, _Quit):
                quit_code = cmd.code
        return dirty, quit_code

    def _write(self, text: str) -> None:
        self._stdout.write(text)
        self._stdout.flush()

    def run(self, stop: threading.Event | None = None, *, quit_code: int = 0) -> int:
        """Enter alternate screen and drive the UI loop until quit/interrupt/signal."""
        tty_fd, owned_tty = self._open_tty()
        old_termios = None
        old_winch = signal.getsignal(signal.SIGWINCH)
        old_term = signal.getsignal(signal.SIGTERM)
        old_hup = signal.getsignal(signal.SIGHUP)
        old_int = signal.getsignal(signal.SIGINT)
        input_buf = b""

        def on_winch(_signum: int, _frame: typing.Any) -> None:
            self._wake(b"w")

        def on_term(_signum: int, _frame: typing.Any) -> None:
            self._exit_code = 0
            self._wake(b"q")

        def on_int(_signum: int, _frame: typing.Any) -> None:
            self._exit_code = 130
            self._wake(b"q")

        try:
            if os.isatty(tty_fd):
                old_termios = termios.tcgetattr(tty_fd)
                tty.setcbreak(tty_fd)
                new_attrs = termios.tcgetattr(tty_fd)
                new_attrs[3] &= ~(termios.ECHO | termios.ICANON | termios.IEXTEN | termios.ISIG)
                new_attrs[0] &= ~(termios.IXON | termios.IXOFF)
                termios.tcsetattr(tty_fd, termios.TCSADRAIN, new_attrs)

            signal.signal(signal.SIGWINCH, on_winch)
            signal.signal(signal.SIGTERM, on_term)
            signal.signal(signal.SIGHUP, on_term)
            signal.signal(signal.SIGINT, on_int)

            cols, rows = shutil.get_terminal_size((100, 24))
            self.model.relayout(cols, rows)
            self._write(ALT_SCREEN_ON + CURSOR_HIDE + MOUSE_ON)
            self._drain_inbox()
            self._write(self.model.render_frame())

            while True:
                timeout = 0.05 if input_buf else 0.5
                try:
                    readable, _, _ = select.select([tty_fd, self._wake_r], [], [], timeout)
                except InterruptedError:
                    continue
                except OSError as err:
                    if err.errno == errno.EINTR:
                        continue
                    break

                dirty = False

                if self._wake_r in readable:
                    resized, signalled_quit = self._drain_wakeup()
                    if signalled_quit:
                        # Check if _Quit carried an explicit code
                        _, inbox_quit = self._drain_inbox()
                        if inbox_quit is not None:
                            return inbox_quit
                        return self._exit_code
                    if resized:
                        cols, rows = shutil.get_terminal_size((100, 24))
                        if cols != self.model.width or rows != self.model.height:
                            self.model.relayout(cols, rows)
                            dirty = True

                inbox_dirty, inbox_quit = self._drain_inbox()
                if inbox_quit is not None:
                    return inbox_quit
                if inbox_dirty:
                    dirty = True

                if tty_fd in readable:
                    try:
                        chunk = os.read(tty_fd, 4096)
                    except BlockingIOError:
                        chunk = b""
                    except OSError:
                        return 0
                    if not chunk:
                        return 0
                    input_buf += chunk
                    actions, input_buf = parse_input(input_buf, flush_bare_esc=False)
                elif input_buf:
                    actions, input_buf = parse_input(input_buf, flush_bare_esc=True)
                else:
                    actions = []

                for action in actions:
                    outcome = self.model.handle_action(action)
                    dirty = True
                    if outcome == "quit":
                        return quit_code
                    if outcome == "interrupt":
                        return 130

                if dirty:
                    try:
                        self._write(self.model.render_frame())
                    except BrokenPipeError:
                        return 0
        finally:
            if stop is not None:
                stop.set()
            self._closed.set()
            with contextlib.suppress(OSError, BrokenPipeError):
                self._write(MOUSE_OFF + CURSOR_SHOW + ALT_SCREEN_OFF)
            if old_termios is not None:
                with contextlib.suppress(termios.error, OSError):
                    termios.tcsetattr(tty_fd, termios.TCSADRAIN, old_termios)
            for sig, prev in (
                (signal.SIGWINCH, old_winch),
                (signal.SIGTERM, old_term),
                (signal.SIGHUP, old_hup),
                (signal.SIGINT, old_int),
            ):
                with contextlib.suppress(OSError, ValueError):
                    signal.signal(sig, prev)
            if owned_tty:
                with contextlib.suppress(OSError):
                    os.close(tty_fd)
            for fd in (self._wake_r, self._wake_w):
                with contextlib.suppress(OSError):
                    os.close(fd)
        return 0
