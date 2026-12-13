"""A 0.12.0 matrix row must not call something missing that the code does, nor contradict another row."""

import re
from pathlib import Path

from sharpit.engine.collectors.pentesting import report
from sharpit.engine.collectors.restapi import rules

ROOT = Path(__file__).parents[2]
MATRIX = ROOT / "docs" / "reference" / "matrix-updates"


def _rows() -> list[list[str]]:
    fragments = [*sorted(MATRIX.glob("0.12.0-*.tsv")), MATRIX / "agent-specialists.tsv"]
    lines = (line for f in fragments for line in f.read_text(encoding="utf-8").splitlines())
    return [line.split("\t")[:3] for line in lines if line.count("\t") >= 2]


def test_a_rule_the_engine_names_is_not_listed_as_missing():
    engine = sorted((ROOT / "src" / "sharpit" / "engine").rglob("*.py"))
    source = "".join(path.read_text(encoding="utf-8") for path in engine)

    stale = [k for k, status, _ in _rows() if status == "missing" and k.startswith("rule:") and f'"{k[5:]}"' in source]

    assert stale == []


def test_a_retirement_the_engine_made_is_not_listed_as_missing():
    retired: set[str] = set(getattr(report, "RETIRED_CHECK_IDS", ())) | set(getattr(rules, "RETIRED_RULE_IDS", ()))
    named = {k: set(re.findall(r"\b(?:PT|RAPI)-[A-Z0-9]+-\d{3}\b", text)) for k, s, text in _rows() if s == "missing"}

    stale = [key for key, ids in named.items() if key.endswith("-retired") and ids and ids <= retired]

    assert stale == []


def test_one_matrix_key_has_one_row():
    keys = [key for key, _, _ in _rows()]

    assert sorted({key for key in keys if keys.count(key) > 1}) == []


def test_a_matrix_status_is_a_known_word():
    known = {"matched", "adapted", "partial", "missing", "n-a"}

    assert [(key, status) for key, status, _ in _rows() if status not in known] == []
