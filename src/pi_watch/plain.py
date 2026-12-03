"""Append-only stdout viewer for pipes, non-TTY environments, and --plain mode."""
from __future__ import annotations

import collections
import dataclasses
import typing

from .render import BannerItem, Item, render_item
from .sanitize import DIM, paint, terminal_width

BACKLOG_ITEMS = 20


@dataclasses.dataclass
class Backlog:
    """Buffer initial items before caught-up, keeping only the last `keep` items."""

    keep: int
    items: collections.deque[str] = dataclasses.field(init=False)
    seen: int = 0

    def __post_init__(self) -> None:
        self.items = collections.deque(maxlen=self.keep)


class PlainView:
    """Append-only output sink that renders items straight to `say(text)`."""

    def __init__(
        self,
        say: typing.Callable[[str], None],
        *,
        from_start: bool = False,
        backlog_items: int = BACKLOG_ITEMS,
        width_fn: typing.Callable[[], int] = terminal_width,
    ):
        self.say = say
        self.from_start = from_start
        self.backlog_items = backlog_items
        self.width_fn = width_fn
        self.backlog: Backlog | None = None
        self.status_text = ""
        self.ended = False

    def reset_backlog(self) -> None:
        self.backlog = None if self.from_start else Backlog(self.backlog_items)

    def emit_item(self, item: Item) -> None:
        rendered = render_item(item, self.width_fn())
        if self.backlog is None:
            self.say(rendered)
        else:
            self.backlog.seen += 1
            self.backlog.items.append(rendered)

    def emit_items(self, items: typing.Iterable[Item]) -> None:
        for item in items:
            self.emit_item(item)

    def emit_direct(self, item: Item) -> None:
        """Emit immediately, bypassing any backlog (e.g. job headers/banners/errors)."""
        self.say(render_item(item, self.width_fn()))

    def flush_backlog(self) -> None:
        backlog, self.backlog = self.backlog, None
        if backlog is None:
            return
        if backlog.seen > backlog.keep:
            self.say(paint(DIM, f"(… {backlog.seen - backlog.keep} earlier items)"))
        for item in backlog.items:
            self.say(item)

    def set_status(self, text: str, *, ended: bool = False) -> None:
        self.status_text = text
        self.ended = ended
