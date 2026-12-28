"""Code in messages: what the page gets, what the composer sends, and what the edit box starts from."""
import sys
from pathlib import Path
from types import SimpleNamespace

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
from telethon import types  # noqa: E402

import tg  # noqa: E402

parse, unparse = tg.ComposerMarkdown.parse, tg.ComposerMarkdown.unparse


def codes(src):
    text, ents = parse(src)
    return text, tg.text_codes(SimpleNamespace(entities=ents))


def test_inline_and_block():
    assert codes("😀 run `ls -la` now") == ("😀 run ls -la now", [[7, 6, None]])  # UTF-16: the emoji is 2
    assert codes("xem:\n```sql\nselect 1\n```\nok") == ("xem:\nselect 1\nok", [[5, 8, "sql"]])
    assert codes("```\na\n  b\n```") == ("a\n  b", [[0, 5, ""]])
    assert tg.text_codes(SimpleNamespace(entities=None)) == []


def test_a_first_line_that_is_not_a_language_stays_in_the_code():
    assert codes("```hello\nworld```") == ("hello\nworld", [[0, 11, ""]])
    assert codes("```one line```") == ("one line", [[0, 8, ""]])


def test_editing_keeps_the_formatting():
    for src in ["a `b` **c** [d](https://x.vn/1) ++e++", "😀 **đậm** `mã`", "x\n```sql\nselect 1\n```\ny",
                "```\na\n  b\n```\n```json\n{}\n```", "**a `b` c**", "nhờ [Ann](tg://user?id=42) xem"]:
        assert unparse(*parse(src)) == src
    assert unparse("plain", None) == "plain"
