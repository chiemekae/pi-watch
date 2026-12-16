"""Tests for Pi JSONL parsing, tool-call pairing, rendering, and width re-wrapping."""
from __future__ import annotations

import json
import os
import unittest
from unittest import mock

from _helpers import only_own_codes, plain
from pi_watch import render as r
from pi_watch import sanitize as s

WIDTH = 60


def entry(role: str, content: object, **extra: object) -> str:
    return json.dumps(
        {
            "type": "message",
            "timestamp": "2026-12-03T10:00:00Z",
            "message": {"role": role, "content": content, **extra},
        }
    )


def call_id(cid: object, name: str, **arguments: object) -> dict[str, object]:
    return {"type": "toolCall", "id": cid, "name": name, "arguments": arguments}


def result(text: str | None, cid: str = "c1", name: str = "bash", **extra: object) -> str:
    content = [{"type": "text", "text": text}] if text is not None else []
    return entry("toolResult", content, toolCallId=cid, toolName=name, **extra)


def items_of(lines: list[str | bytes], thinking: bool = False) -> list[str]:
    transcript = r.Transcript(thinking)
    return [item for line in lines for item in transcript.feed(line)]


def render_plain(line: str, thinking: bool = False) -> list[str]:
    return [plain(item) for item in items_of([line], thinking)]


class RenderTests(unittest.TestCase):
    def setUp(self) -> None:
        patch = mock.patch.object(
            s.shutil, "get_terminal_size", return_value=os.terminal_size((WIDTH, 24))
        )
        patch.start()
        self.addCleanup(patch.stop)

    def test_prompt_is_a_solid_grey_block_with_a_caret(self) -> None:
        [item] = items_of([entry("user", [{"type": "text", "text": "Read README.md in this folder."}])])
        blank, row = item.split("\n")
        self.assertEqual(blank, "")
        self.assertTrue(row.startswith(s.PROMPT_BG) and row.endswith(s.RESET))
        self.assertEqual(len(plain(row)), WIDTH)
        self.assertTrue(plain(row).startswith("❯ Read README.md in this folder."))

    def test_prompt_wraps_indents_and_pads_every_row_to_the_width(self) -> None:
        text = "Do the first thing now and then the second thing.\n\n  indented line\n" + "z" * 130
        [item] = items_of([entry("user", text)])
        rows = item.split("\n")[1:]
        self.assertGreater(len(rows), 5)
        for row in rows:
            self.assertTrue(row.startswith(s.PROMPT_BG), repr(row))
            self.assertEqual(len(plain(row)), WIDTH, repr(row))
        flat = [plain(row) for row in rows]
        self.assertTrue(flat[0].startswith("❯ Do the first thing"))
        self.assertTrue(all(row.startswith("  ") for row in flat[1:]))
        self.assertEqual("".join(row.strip() for row in flat if "z" in row), "z" * 130)

    def test_a_wide_prompt_character_counts_as_two_columns(self) -> None:
        [item] = items_of([entry("user", "日本語" * 30)])
        for row in item.split("\n")[1:]:
            self.assertEqual(s.cells(plain(row)), WIDTH, repr(row))

    def test_prompt_shows_in_full_up_to_60_rows(self) -> None:
        [item] = items_of([entry("user", "\n".join(f"row {i}" for i in range(75)))])
        rows = [plain(row).rstrip() for row in item.split("\n")[1:]]
        self.assertEqual(len(rows), 61)
        self.assertEqual(rows[59], "  row 59")
        self.assertEqual(rows[60], "  … (15 more lines)")

    def test_assistant_text_has_a_bullet_and_a_hanging_indent(self) -> None:
        [item] = render_plain(entry("assistant", [{"type": "text", "text": "word " * 30}]))
        rows = item.split("\n")
        self.assertEqual(rows[0], "")
        self.assertTrue(rows[1].startswith("● word word"))
        self.assertTrue(all(row.startswith("  word") for row in rows[2:]), rows)
        self.assertTrue(all(len(row) <= WIDTH for row in rows))

    def test_markdown_bold_code_and_headings(self) -> None:
        [item] = items_of(
            [entry("assistant", [{"type": "text", "text": "Use **bold** and `code` here\n## A heading\n#!/bin/sh"}])]
        )
        rows = item.split("\n")
        self.assertEqual(rows[1], f"● Use {s.BOLD}bold{s.BOLD_OFF} and {s.CODE}code{s.CODE_OFF} here")
        self.assertEqual(rows[2], f"  {s.BOLD}A heading{s.BOLD_OFF}")
        self.assertEqual(rows[3], "  #!/bin/sh")

    def test_unmatched_and_wrapped_markers_stay_text(self) -> None:
        [item] = items_of([entry("assistant", [{"type": "text", "text": "a ** b ` c **d"}])])
        self.assertEqual(plain(item), "\n● a ** b ` c **d")
        self.assertNotIn("\x1b", item)
        [wrapped] = items_of([entry("assistant", [{"type": "text", "text": "**" + "word " * 30 + "**"}])])
        self.assertNotIn(s.BOLD, wrapped)

    def test_assistant_text_clipped_to_20_rows(self) -> None:
        body = "\n".join(f"line {i}" for i in range(25))
        [item] = render_plain(entry("assistant", [{"type": "text", "text": body}]))
        rows = item.split("\n")
        self.assertEqual(len(rows), 1 + 20 + 1)
        self.assertEqual(rows[20], "  line 19")
        self.assertEqual(rows[21], "  … (5 more lines)")

    def test_tool_call_formatting_and_truncation(self) -> None:
        [item] = items_of([entry("assistant", [call_id("c1", "bash", command="ls -la")])])
        self.assertEqual(item, f"\n{s.GREEN}●{s.RESET} {s.BOLD}Bash{s.RESET}(ls -la)")
        [long_item] = render_plain(entry("assistant", [call_id("c1", "bash", command="echo one\necho two " + "y" * 200)]))
        [_, row] = long_item.split("\n")
        self.assertEqual(s.cells(row), WIDTH)
        self.assertTrue(row.endswith("…)"))

    def test_single_and_parallel_tool_call_pairing(self) -> None:
        transcript = r.Transcript(False)
        [shown] = transcript.feed(entry("assistant", [call_id("c1", "bash", command="ls")]))
        self.assertIn("Bash", shown)
        [block] = transcript.feed(result("one\ntwo"))
        self.assertEqual(plain(block), "  ⎿  one\n     two")

        parallel = r.Transcript(False)
        parts = [call_id("a", "read", path="A.md"), call_id("b", "bash", command="make"), call_id("c", "grep", path="src")]
        self.assertEqual(len(parallel.feed(entry("assistant", [{"type": "text", "text": "Reading."}, *parts]))), 1)
        [second] = [plain(x) for x in parallel.feed(result("made", "b", "bash"))]
        self.assertEqual(second, "\n● Bash(make)\n  ⎿  made")
        [first] = [plain(x) for x in parallel.feed(result("# A", "a", "read"))]
        self.assertEqual(first, "\n● Read(A.md)\n  ⎿  # A")
        self.assertEqual([plain(x) for x in parallel.flush()], ["\n● Grep(src)"])

    def test_result_styles_clipping_and_empty(self) -> None:
        [ok] = items_of([result("done")])
        [bad] = items_of([result("boom", isError=True)])
        self.assertIn(f"{s.DIM}  ⎿  done", ok)
        self.assertIn(f"{s.RED}  ⎿  boom", bad)

        [clipped] = items_of([result("\n".join(map(str, range(30))))])
        rows = [plain(row) for row in clipped.split("\n")[2:]]
        self.assertEqual(len(rows), 9)
        self.assertEqual(rows[8], "     … +22 lines")

        transcript = r.Transcript(False)
        transcript.feed(entry("assistant", [call_id("c1", "bash", command="true")]))
        self.assertEqual([plain(x) for x in transcript.feed(result(""))], ["  ⎿  (no output)"])

    def test_thinking_and_model_events(self) -> None:
        line = entry("assistant", [{"type": "thinking", "thinking": "hmm"}, {"type": "text", "text": "ok"}])
        self.assertEqual(render_plain(line), ["\n● ok"])
        self.assertEqual(render_plain(line, thinking=True), ["\n✻ hmm", "\n● ok"])
        self.assertEqual(
            render_plain(json.dumps({"type": "model_change", "provider": "acme", "modelId": "m1"})),
            ["model: acme/m1"],
        )
        self.assertEqual(
            render_plain(json.dumps({"type": "thinking_level_change", "thinkingLevel": "high"})),
            ["thinking level: high"],
        )

    def test_unknown_and_malformed_shapes_never_crash(self) -> None:
        quiet = [
            json.dumps({"type": "session", "version": 4, "id": "abc", "newField": {"nested": True}}),
            json.dumps({"type": "compaction", "summary": "s"}),
            json.dumps({"type": "future_v2_event", "payload": [1, 2, 3]}),
            entry("narrator", [{"type": "text", "text": "x"}]),
            entry("assistant", [{"type": "image", "data": "..."}, "stray", 7, None, {"type": "text"}]),
            json.dumps({"type": "message", "message": "not a dict"}),
            "not json at all",
            "\xff\xfe\x00",
            "[" * 200_000 + "]" * 200_000,
        ]
        for line in quiet:
            with self.subTest(line=line[:40]):
                self.assertEqual(items_of([line.encode("utf-8", "replace")], True), [])

    def test_hostile_content_is_clean_in_every_item(self) -> None:
        evil = "a\x1b]0;pwned\x07b\x1b[2Jc\rd\u202ee"
        md = "**" + evil + "** `" + evil + "` # " + evil
        lines = [
            entry("assistant", [{"type": "text", "text": evil}, {"type": "text", "text": md}, {"type": "thinking", "thinking": evil}, call_id(evil, evil, command=evil)]),
            entry("assistant", [call_id("a", evil, command=evil), call_id("b", evil, path=evil)]),
            result(evil, "a", evil, isError=True),
            result(md, "zz", evil),
            result(evil, "b"),
            entry("user", evil),
            entry("user", md),
        ]
        for item in items_of(lines, True):
            self.assertTrue(only_own_codes(item), repr(item))

    def test_logical_items_rewrap_cleanly_at_different_widths(self) -> None:
        transcript = r.Transcript(False)
        [item] = transcript.feed_items(entry("user", "word " * 20))
        narrow_rows = r.render_rows(item, 30)
        wide_rows = r.render_rows(item, 80)
        self.assertGreater(len(narrow_rows), len(wide_rows))
        for row in narrow_rows[1:]:
            self.assertEqual(s.cells(plain(row)), 30)
        for row in wide_rows[1:]:
            self.assertEqual(s.cells(plain(row)), 80)

    def test_wrap_preserves_nbsp_and_unicode_spaces(self) -> None:
        out = plain(r.render_item(r.TextItem("10\u00a0MB free"), 60))
        self.assertIn("10\u00a0MB", out)

    def test_model_and_thinking_change_banners_are_single_line_and_capped(self) -> None:
        transcript = r.Transcript()
        line = json.dumps({"type": "model_change", "provider": "a\nb", "modelId": "m" * (1024 * 1024)})
        [item] = transcript.feed_items(line)
        self.assertIsInstance(item, r.BannerItem)
        self.assertLessEqual(len(r.render_rows(item, 100)), 3)
        self.assertEqual(len(r.render_rows(item, 200)), 1)
        self.assertNotIn("\n", item.text)
        self.assertLessEqual(len(item.text), 200)
        self.assertTrue(item.text.startswith("model: a b/"))

        tline = json.dumps({"type": "thinking_level_change", "thinkingLevel": "hi\ngh" + "x" * 1000})
        [titem] = transcript.feed_items(tline)
        self.assertIsInstance(titem, r.BannerItem)
        self.assertNotIn("\n", titem.text)
        self.assertLessEqual(len(titem.text), 200)
        self.assertEqual(len(r.render_rows(titem, 200)), 1)


if __name__ == "__main__":
    unittest.main()
