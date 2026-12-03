"""Tests for terminal sanitization, width math, and ANSI clipping."""
from __future__ import annotations

import re
import unicodedata
import unittest

from pi_watch import sanitize as s

OWN_CODES = re.compile(r"\x1b\[[0-9;]*m")


def plain(text: str) -> str:
    return OWN_CODES.sub("", text)


def only_own_codes(text: str) -> bool:
    return "\x1b" not in plain(text) and not any(
        0x80 <= ord(c) <= 0x9F or c in "\r\x07\x08\x7f" for c in text
    )


class CleanTests(unittest.TestCase):
    def test_hostile_strings_lose_their_control_data(self) -> None:
        hostile = {
            "OSC title, BEL": ("pre\x1b]0;pwned\x07post", "prepost"),
            "OSC title, ST": ("pre\x1b]2;pwned\x1b\\post", "prepost"),
            "OSC title, 8-bit": ("pre\x9d0;pwned\x9cpost", "prepost"),
            "OSC hyperlink": ("\x1b]8;;http://evil\x07click\x1b]8;;\x07", "click"),
            "OSC never ends": ("shown\x1b]0;pwned and no end", "shown"),
            "DCS": ("a\x1bPq#0;2;0;0;0\x1b\\b", "ab"),
            "APC": ("a\x1b_Gf=24,s=1\x1b\\b", "ab"),
            "PM": ("a\x1b^secret\x1b\\b", "ab"),
            "SOS": ("a\x1bXjunk\x1b\\b", "ab"),
            "8-bit DCS": ("a\x90q\x9cb", "ab"),
            "CSI clear": ("a\x1b[2J\x1b[Hb", "ab"),
            "CSI colour": ("\x1b[31;1mred\x1b[0m", "red"),
            "CSI with intermediates": ("a\x1b[?25l\x1b[ qb", "ab"),
            "raw 0x9b CSI": ("a\x9b2Jb\x9b31mc", "abc"),
            "ESC c reset": ("a\x1bcb", "ab"),
            "ESC 7 save cursor": ("a\x1b7b\x1b8c", "abc"),
            "carriage return overwrite": ("good news\rbad news", "good newsbad news"),
            "backspace": ("abc\x08\x08\x08xyz", "abcxyz"),
            "bell": ("ding\x07", "ding"),
            "form feed and vertical tab": ("a\x0cb\x0bc", "abc"),
            "NUL and DEL": ("a\x00b\x7fc", "abc"),
            "C1 controls": ("a\x80b\x85c\x9f", "abc"),
            "bidi override": ("evil\u202egnp.exe", "evilgnp.exe"),
            "bidi isolate": ("a\u2066b\u2069c", "abc"),
            "zero width": ("a\u200bb\u200dc\ufeffd", "abcd"),
            "line separator": ("a\u2028b\u2029c", "abc"),
            "lone surrogate": ("a\ud800b", "ab"),
            "lone ESC": ("a\x1b", "a"),
        }
        for name, (text, expected) in hostile.items():
            with self.subTest(name):
                self.assertEqual(s.clean(text), expected)

    def test_ordinary_text_survives(self) -> None:
        text = "héllo wörld 日本語 ✓ Привет\ttab\nsecond line\n"
        self.assertEqual(s.clean(text), text)

    def test_no_character_or_escape_pair_gets_through(self) -> None:
        for code in range(0x110000):
            out = s.clean(chr(code))
            self.assertFalse(
                any(unicodedata.category(c) in s.DROPPED and c not in "\n\t" for c in out),
                hex(code),
            )
        for code in range(0x100):
            self.assertNotIn("\x1b", s.clean("\x1b" + chr(code) + "zz"), hex(code))

    def test_clean_is_idempotent(self) -> None:
        hostile = "a\x1b]0;x\x07b\x1b[31m\u202ec\rd"
        self.assertEqual(s.clean(s.clean(hostile)), s.clean(hostile))

    def test_paint_cleans_and_adds_only_its_own_codes(self) -> None:
        out = s.paint(s.GREEN, "line1\x1b[2J\x1b]0;x\x07\nline2\r")
        self.assertTrue(only_own_codes(out))
        self.assertEqual(plain(out), "line1\nline2")
        self.assertIn(s.GREEN, out)

    def test_clip_ansi_respects_columns_and_resets(self) -> None:
        styled = f"{s.BOLD}hello 日本語 world{s.RESET}"
        clipped = s.clip_ansi(styled, 8)
        self.assertLessEqual(s.cells(plain(clipped)), 8)
        self.assertTrue(clipped.endswith(s.RESET))
        self.assertTrue(only_own_codes(clipped))


if __name__ == "__main__":
    unittest.main()
