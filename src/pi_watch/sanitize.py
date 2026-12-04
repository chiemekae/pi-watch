"""Terminal sanitization and display-width helpers.

Every untrusted string from a session file passes through clean() before reaching
the terminal. paint() is the single entry point for adding SGR styling, and it
always cleans first.
"""
from __future__ import annotations

import re
import shutil
import unicodedata

RED = "\x1b[31m"
GREEN = "\x1b[32m"
DIM = "\x1b[2m"
ITALIC = "\x1b[3m"
BOLD = "\x1b[1m"
BOLD_OFF = "\x1b[22m"
PROMPT_BG = "\x1b[48;5;236m"
CODE = "\x1b[38;5;147m"
CODE_OFF = "\x1b[39m"
RESET = "\x1b[0m"

MIN_WIDTH = 20
MAX_WIDTH = 160
CLEAN_CAP = 100_000

ESCAPES = re.compile(
    r"(?:\x1b\]|\x9d).*?(?:\x07|\x1b\\|\x9c|\Z)"
    r"|(?:\x1bP|\x90|\x1bX|\x98|\x1b\^|\x9e|\x1b_|\x9f).*?(?:\x1b\\|\x9c|\Z)"
    r"|(?:\x1b\[|\x9b)[0-?]*[ -/]*[@-~]"
    r"|\x1b[ -/]*[0-~]",
    re.DOTALL,
)
SGR_RE = re.compile(r"\x1b\[[0-9;]*m")
KEPT_CONTROLS = "\n\t"
DROPPED = ("Cc", "Cf", "Cs", "Zl", "Zp")


def clean(text: object) -> str:
    """Return text safe to print to a terminal.

    Removes every escape sequence (CSI, OSC, DCS, APC, PM, SOS in 7- and 8-bit
    forms), every control character except newline and tab, DEL, C1 controls,
    surrogates, and Unicode format/line/paragraph-separator characters.
    """
    text_s = ESCAPES.sub("", str(text))
    return "".join(
        c for c in text_s if c in KEPT_CONTROLS or unicodedata.category(c) not in DROPPED
    )


def paint(style: str, text: object) -> str:
    """Clean text and wrap each non-empty line in an SGR style + RESET."""
    lines = clean(text).split("\n")
    return "\n".join(
        f"{style}{line}{RESET}" if style and line else line for line in lines
    )


def terminal_width(default: int = 100) -> int:
    """Clamp current terminal width to [MIN_WIDTH, MAX_WIDTH]."""
    return max(MIN_WIDTH, min(MAX_WIDTH, shutil.get_terminal_size((default, 24)).columns))


def cells(text: str) -> int:
    """Return how many terminal columns `text` occupies (East Asian wide = 2, combining = 0)."""
    if text.isascii():
        return len(text)
    return sum(
        0
        if unicodedata.category(c) in ("Mn", "Me")
        else 2
        if unicodedata.east_asian_width(c) in "WF"
        else 1
        for c in text
    )


def cut(text: str, width: int) -> str:
    """Truncate `text` to at most `width` terminal columns, appending '…' if cut."""
    if width <= 0:
        return ""
    if cells(text) <= width:
        return text
    if width == 1:
        return "…"
    out: list[str] = []
    used = 0
    for c in text:
        size = cells(c)
        if used + size > width - 1:
            break
        out.append(c)
        used += size
    return "".join(out) + "…"


def split_long(token: str, width: int) -> tuple[list[str], str]:
    """Split a token wider than `width` into (full_rows, remainder)."""
    if width <= 0:
        return [], ""
    rows: list[str] = []
    row = ""
    used = 0
    for c in token:
        size = cells(c)
        if row and used + size > width:
            rows.append(row)
            row, used = "", 0
        row += c
        used += size
    return rows, row


def wrap(text: str, width: int) -> list[str]:
    """Wrap `text` into rows of at most `width` columns, preserving leading indentation."""
    width = max(1, width)
    rows: list[str] = []
    for line in text.split("\n"):
        row = ""
        for token in re.findall(r" *\S+", line.expandtabs(4)):
            if row and cells(row) + cells(token) > width:
                rows.append(row)
                row, token = "", token.lstrip(" ")
            if cells(token) > width:
                full, token = split_long(token, width)
                rows.extend(full)
            row += token
        rows.append(row)
    return rows


def clip_rows(rows: list[str], limit: int) -> tuple[list[str], str | None]:
    """Clip `rows` to at most `limit` rows, returning an optional overflow note."""
    if len(rows) <= limit:
        return rows, None
    return rows[:limit], f"… ({len(rows) - limit} more lines)"


def one_line(text: str) -> str:
    """Collapse internal whitespace runs to single spaces and strip ends."""
    return re.sub(r"\s+", " ", text).strip()


def clip_ansi(line: str, max_cols: int) -> str:
    """Clip an already-styled SGR line to at most `max_cols` visible columns.

    Preserves SGR escapes (zero display width) and ensures RESET is appended if
    any SGR escape was emitted or the line was truncated.
    """
    if max_cols <= 0:
        return ""
    out: list[str] = []
    used = 0
    pos = 0
    has_sgr = False
    n = len(line)
    while pos < n:
        if line[pos] == "\x1b":
            match = SGR_RE.match(line, pos)
            if match:
                out.append(match.group(0))
                has_sgr = True
                pos = match.end()
                continue
            bad = ESCAPES.match(line, pos)
            pos = bad.end() if bad else pos + 1
            continue
        ch = line[pos]
        if ch not in KEPT_CONTROLS and unicodedata.category(ch) in DROPPED:
            pos += 1
            continue
        w = cells(ch)
        if used + w > max_cols:
            break
        out.append(ch)
        used += w
        pos += 1
    result = "".join(out)
    if has_sgr and not result.endswith(RESET):
        result += RESET
    return result
