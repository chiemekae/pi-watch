"""Shared helpers for pi-watch unit tests."""
from __future__ import annotations

import pathlib
import re
import unicodedata

from pi_watch import sanitize as s

OWN_CODES = re.compile(r"\x1b\[[0-9;]*m")
SRC_ENV = {"PYTHONPATH": str(pathlib.Path(__file__).resolve().parent.parent / "src")}


def plain(text: str) -> str:
    return OWN_CODES.sub("", text)


def only_own_codes(text: str) -> bool:
    stripped = plain(text)
    return "\x1b" not in stripped and not any(
        c not in s.KEPT_CONTROLS and unicodedata.category(c) in s.DROPPED for c in stripped
    )
