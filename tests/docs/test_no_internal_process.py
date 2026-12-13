"""Parity rows are read by outside contributors: they give a decision by its content, not by the process behind it."""

import re
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
INTERNAL = re.compile(r"\bcouncil\b|\bcoordinator\b|\bcodex exec\b|\bagy\b", re.IGNORECASE)


def test_parity_rows_name_no_internal_process():
    files = [*(ROOT / "docs/reference/matrix-updates").glob("*.tsv"), ROOT / "docs/reference/PARITY.md"]
    found = [
        f"{file.name}:{number}"
        for file in files
        for number, line in enumerate(file.read_text("utf-8").splitlines(), 1)
        if INTERNAL.search(line)
    ]

    assert found == []
