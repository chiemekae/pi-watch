"""Parse Pi session JSONL entries into structured items and render them for any width."""
from __future__ import annotations

import collections
import dataclasses
import json
import re
from typing import Any, Union

from .sanitize import (
    BOLD,
    BOLD_OFF,
    CLEAN_CAP,
    CODE,
    CODE_OFF,
    DIM,
    GREEN,
    ITALIC,
    PROMPT_BG,
    RED,
    RESET,
    cells,
    clean,
    clip_rows,
    cut,
    one_line,
    paint,
    terminal_width,
    wrap,
)

PROMPT_LINES = 60
TEXT_LINES = 20
THINKING_LINES = 6
RESULT_LINES = 8

HEADING = re.compile(r"#{1,6}[ \t]+(.*)")
INLINE = re.compile(r"\*\*(\S(?:.*?\S)?)\*\*|`([^`]+)`")
INLINE_CODE = re.compile(r"()`([^`]+)`")


@dataclasses.dataclass(frozen=True)
class PromptItem:
    text: str


@dataclasses.dataclass(frozen=True)
class TextItem:
    text: str


@dataclasses.dataclass(frozen=True)
class ThinkingItem:
    text: str


@dataclasses.dataclass(frozen=True)
class CallItem:
    name: str
    summary: str


@dataclasses.dataclass(frozen=True)
class ResultItem:
    text: str
    is_error: bool


@dataclasses.dataclass(frozen=True)
class CallResultItem:
    name: str
    summary: str | None
    text: str
    is_error: bool


@dataclasses.dataclass(frozen=True)
class BannerItem:
    text: str
    style: str = DIM


@dataclasses.dataclass(frozen=True)
class PlainLineItem:
    text: str


Item = Union[
    PromptItem,
    TextItem,
    ThinkingItem,
    CallItem,
    ResultItem,
    CallResultItem,
    BannerItem,
    PlainLineItem,
]


def inline(row: str, bold: bool = True) -> str:
    """Apply **bold** and `code` styling on one already-wrapped row."""

    def style(match: re.Match[str]) -> str:
        if match.group(1):
            return f"{BOLD}{match.group(1)}{BOLD_OFF}"
        return f"{CODE}{match.group(2)}{CODE_OFF}"

    return (INLINE if bold else INLINE_CODE).sub(style, row)


def markdown_rows(text: str, width: int) -> list[str]:
    rows: list[str] = []
    for line in text.split("\n"):
        heading = HEADING.fullmatch(line)
        for row in wrap(heading.group(1) if heading else line, width):
            if heading and row:
                rows.append(f"{BOLD}{inline(row, bold=False)}{BOLD_OFF}")
            else:
                rows.append(inline(row))
    return rows


def hanging(first: str, rest: str, rows: list[str], note: str | None, style: str = "") -> str:
    """Format rows with `first` on line 0, `rest` on subsequent lines, and optional dim note."""
    lines = [(first if i == 0 else rest) + row for i, row in enumerate(rows)]
    if note:
        lines.append(f"{rest}{DIM}{note}{RESET}")
    return "\n".join(
        f"{style}{line}{RESET}" if style and line.strip() else line for line in lines
    )


def render_prompt(text: str, width: int) -> str:
    rows, note = clip_rows(wrap(text, max(1, width - 2)), PROMPT_LINES)
    lines = [
        ("❯ " if i == 0 else "  ") + row
        for i, row in enumerate(rows + ([note] if note else []))
    ]
    return "\n" + "\n".join(
        f"{PROMPT_BG}{line}{' ' * max(0, width - cells(line))}{RESET}" for line in lines
    )


def render_text(text: str, width: int) -> str:
    rows, note = clip_rows(markdown_rows(text, max(1, width - 2)), TEXT_LINES)
    return "\n" + hanging("● ", "  ", rows, note)


def render_thinking(text: str, width: int) -> str:
    rows, note = clip_rows(wrap(text, max(1, width - 2)), THINKING_LINES)
    return "\n" + hanging("✻ ", "  ", rows, note, DIM + ITALIC)


def tool_summary(arguments: Any) -> str:
    if isinstance(arguments, dict):
        for key in ("command", "path"):
            if arguments.get(key) not in (None, ""):
                return str(arguments[key])[:200]
        return json.dumps(arguments, ensure_ascii=False, default=str)[:200]
    return str(arguments)[:200]


def call_head(name: str, width: int) -> tuple[str, int]:
    cleaned = cut(one_line(clean(name)) or "tool", max(1, width // 2))
    titled = cleaned[0].upper() + cleaned[1:]
    return f"\n{GREEN}●{RESET} {BOLD}{titled}{RESET}", cells(titled)


def render_call_fields(name: str, summary: str, width: int) -> str:
    head, used = call_head(name, width)
    clipped = cut(one_line(clean(summary)), max(width - used - 4, 1))
    return f"{head}({clipped})"


def render_call(part: dict[str, Any], width: int) -> str:
    return render_call_fields(text_of(part, "name"), tool_summary(part.get("arguments")), width)


def render_result(text: str, is_error: bool, width: int) -> str:
    cleaned = clean(text[:CLEAN_CAP])
    lines = cleaned.rstrip().split("\n") if cleaned.strip() else ["(no output)"]
    style = RED if is_error else DIM
    out = [
        f"{style}{'  ⎿  ' if i == 0 else '     '}{cut(line.expandtabs(4).rstrip(), max(1, width - 5))}{RESET}"
        for i, line in enumerate(lines[:RESULT_LINES])
    ]
    if len(lines) > RESULT_LINES:
        out.append(f"{DIM}     … +{len(lines) - RESULT_LINES} lines{RESET}")
    return "\n".join(out)


def render_item(item: Item, width: int) -> str:
    """Render a logical item to an ANSI string for append-only output."""
    if isinstance(item, PromptItem):
        return render_prompt(item.text, width)
    if isinstance(item, TextItem):
        return render_text(item.text, width)
    if isinstance(item, ThinkingItem):
        return render_thinking(item.text, width)
    if isinstance(item, CallItem):
        return render_call_fields(item.name, item.summary, width)
    if isinstance(item, ResultItem):
        return render_result(item.text, item.is_error, width)
    if isinstance(item, CallResultItem):
        block = render_result(item.text, item.is_error, width)
        if item.summary is not None:
            head = render_call_fields(item.name, item.summary, width)
        else:
            head = call_head(item.name, width)[0]
        return f"{head}\n{block}"
    if isinstance(item, BannerItem):
        return paint(item.style, item.text)
    if isinstance(item, PlainLineItem):
        return paint("", item.text)
    return ""


def render_rows(item: Item, width: int, *, wrap_plain: bool = True) -> list[str]:
    """Render a logical item to individual terminal rows bounded to `width` columns."""
    if wrap_plain and isinstance(item, BannerItem):
        wrapped = wrap(clean(item.text), width)
        return [
            f"{item.style}{row}{RESET}" if item.style and row else row for row in wrapped
        ]
    if wrap_plain and isinstance(item, PlainLineItem):
        return wrap(clean(item.text), width)
    return render_item(item, width).split("\n")


def parts_of(content: Any) -> list[dict[str, Any]]:
    if isinstance(content, str):
        return [{"type": "text", "text": content}]
    return [p for p in content if isinstance(p, dict)] if isinstance(content, list) else []


def text_of(part: dict[str, Any], key: str) -> str:
    value = part.get(key)
    return value if isinstance(value, str) else ""


def texts_of(parts: list[dict[str, Any]]) -> list[str]:
    return [text_of(p, "text") for p in parts if p.get("type") == "text"]


class Transcript:
    """Parse Pi session lines into logical items, pairing parallel tool calls with results.

    A message with one tool call emits the call immediately and remembers its id so
    its result emits only the result block. A message with several calls holds them,
    and each emits paired with its result when that arrives. Any held call whose
    result never arrives emits bare when the next assistant/user message arrives or
    on flush()/flush_items().
    """

    REMEMBER = 256

    def __init__(self, thinking: bool = False):
        self.thinking = thinking
        self.held: dict[Any, CallItem] = {}
        self.shown: collections.OrderedDict[Any, None] = collections.OrderedDict()

    def remember(self, key: Any) -> None:
        self.shown[key] = None
        while len(self.shown) > self.REMEMBER:
            self.shown.popitem(last=False)

    def flush_items(self) -> list[Item]:
        items: list[Item] = list(self.held.values())
        for key in self.held:
            self.remember(key)
        self.held.clear()
        return items

    def flush(self, width: int | None = None) -> list[str]:
        w = terminal_width() if width is None else width
        return [render_item(item, w) for item in self.flush_items()]

    def feed_items(self, raw: str | bytes) -> list[Item]:
        """Parse one raw JSONL session line into zero or more cleaned logical items."""
        try:
            entry = json.loads(raw)
        except (ValueError, RecursionError):
            return []
        if not isinstance(entry, dict):
            return []
        kind = entry.get("type")
        try:
            if kind == "message" and isinstance(entry.get("message"), dict):
                return self._message(entry["message"])
            if kind == "model_change":
                return [
                    BannerItem(
                        f"model: {entry.get('provider', '?')}/{entry.get('modelId', '?')}",
                        DIM,
                    )
                ]
            if kind == "thinking_level_change":
                return [
                    BannerItem(
                        f"thinking level: {entry.get('thinkingLevel', '?')}",
                        DIM,
                    )
                ]
        except (AttributeError, TypeError, KeyError, ValueError):
            return []
        return []

    def feed(self, raw: str | bytes, width: int | None = None) -> list[str]:
        """Parse one raw JSONL line and render its items to ANSI strings."""
        items = self.feed_items(raw)
        if not items:
            return []
        w = terminal_width() if width is None else width
        return [render_item(item, w) for item in items]

    def _message(self, message: dict[str, Any]) -> list[Item]:
        role = message.get("role")
        parts = parts_of(message.get("content"))
        if role == "assistant":
            return self.flush_items() + self._assistant(parts)
        if role == "user":
            texts = [t for t in texts_of(parts) if t.strip()]
            return self.flush_items() + [
                PromptItem(clean(t[:CLEAN_CAP]).strip("\n").rstrip()) for t in texts
            ]
        if role == "toolResult":
            return self._result(message, parts)
        return []

    def _assistant(self, parts: list[dict[str, Any]]) -> list[Item]:
        alone = sum(p.get("type") == "toolCall" for p in parts) == 1
        items: list[Item] = []
        for part in parts:
            kind = part.get("type")
            if kind == "text" and text_of(part, "text").strip():
                items.append(TextItem(clean(text_of(part, "text")[:CLEAN_CAP])))
            elif kind == "toolCall":
                call_id = part.get("id") if isinstance(part.get("id"), str) else object()
                call_item = CallItem(
                    name=one_line(clean(text_of(part, "name"))) or "tool",
                    summary=one_line(clean(tool_summary(part.get("arguments")))),
                )
                if alone:
                    items.append(call_item)
                    self.remember(call_id)
                else:
                    self.held[call_id] = call_item
            elif kind == "thinking" and self.thinking and text_of(part, "thinking").strip():
                items.append(ThinkingItem(clean(text_of(part, "thinking")[:CLEAN_CAP])))
        return items

    def _result(self, message: dict[str, Any], parts: list[dict[str, Any]]) -> list[Item]:
        text = clean("\n".join(texts_of(parts))[:CLEAN_CAP])
        is_error = bool(message.get("isError"))
        call_id = message.get("toolCallId")
        if isinstance(call_id, str) and call_id in self.held:
            self.remember(call_id)
            held = self.held.pop(call_id)
            return [CallResultItem(held.name, held.summary, text, is_error)]
        if isinstance(call_id, str) and call_id in self.shown:
            return [ResultItem(text, is_error)]
        name = one_line(clean(text_of(message, "toolName"))) or "tool"
        return [CallResultItem(name, None, text, is_error)]
