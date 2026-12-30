"""The limits in the decision record are the limits the runtime gate prints, and the pass names the record."""

from __future__ import annotations

import re
from pathlib import Path

from sharpit.cli.docs_catalog import TOPICS
from sharpit.engine.testsession import runtime_gate as gate

DOCUMENT = "docs/decisions/runtime-gate.md"
TEXT = Path(__file__).parents[2].joinpath(DOCUMENT).read_text(encoding="utf-8")


def test_the_table_of_the_document_is_the_list_of_the_gate() -> None:
    rows = re.findall(r"^\| `([a-z0-9-]+)` \| (.+?) \| (.+?) \|$", TEXT, re.MULTILINE)
    assert rows != []
    assert [(name, text) for name, text, _ in rows] == [*gate.LIMITS]
    assert [name for name, _, reason in rows if not reason.strip()] == []


def test_the_pass_names_a_document_the_command_line_shows() -> None:
    told = re.findall(r"Limits: sharpit docs ([a-z-]+)\.", gate._passed(dict.fromkeys(gate.COUNTS, 1)))
    assert [TOPICS[topic][0] for topic in told] == [DOCUMENT]
