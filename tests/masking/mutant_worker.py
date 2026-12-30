"""Counts a gate's failing rows against the ``sharpit`` on ``PYTHONPATH`` (``python -m tests.masking.mutant_worker``).

``test_gates_bite`` starts it with a scratch copy of ``src``, applies one mutation after another to that copy, and
compares the counts with the unmutated build's. Input: one JSON object per line, ``{"surface", "rows", "seeds",
"gate"}``; output: one JSON line for each, the failing rows of that gate.
"""

from __future__ import annotations

import importlib
import json
import os
import sys
from collections.abc import Sequence
from functools import partial
from pathlib import Path

from tests.masking import sql_corpus
from tests.masking import test_statement_surfaces as gates
from tests.masking.node_worker import TESTS, forget
from tests.masking.sql_corpus import Row

from sharpit.engine.capture.sqlscan import normalize
from sharpit.engine.masking import Masker
from sharpit.engine.sqltext import Dialect


def _scan_alone(dialect: Dialect, _masker: Masker, statement: str) -> str:
    """The scan with no masker before it: elsewhere a masker hides the token, so a scan-only branch moves ``shape``.

    Task 29: ``UNSUPPORTED`` is never scanned, so the scan is read on the known dialect whose rules reach the branch.
    """
    return normalize(statement, dialect).sql


SURFACES: dict[str, gates.Surface] = {
    **gates.SURFACES,
    "scan_alone-mysql": partial(_scan_alone, Dialect.MYSQL_FAMILY),
    "scan_alone-pg_valid": partial(_scan_alone, Dialect.POSTGRESQL),
}


def rows_for(surface: str, rows: int, seeds: Sequence[int]) -> list[Row]:
    """The corpus a surface is read against: its mode's dialect, the same rows in every process."""
    dialect = gates.DIALECTS[gates._mode(surface)]  # pyright: ignore[reportPrivateUsage]
    return [row for seed in seeds for row in sql_corpus.rows(seed, rows, dialect)]


def counts(surface: str, rows: Sequence[Row]) -> dict[str, int]:
    found = SURFACES[surface]
    return {
        "visible": len(gates.failures_visible(found, rows)),
        "shape": len(gates.failures_shape(found, rows)),
    }


def main(spec: dict[str, object]) -> int:
    import sharpit

    expected = os.path.realpath(os.environ["SHARPIT_MUTANT_SRC"])
    assert os.path.realpath(sharpit.__file__).startswith(expected), sharpit.__file__  # the mutated copy, not the repo
    surface = str(spec["surface"])
    rows = rows_for(surface, int(str(spec["rows"])), [int(str(seed)) for seed in spec["seeds"]])  # type: ignore[attr-defined]
    failing = {"visible": gates.failures_visible, "shape": gates.failures_shape}[str(spec["gate"])]
    return len(failing(SURFACES[surface], rows))


def serve() -> None:
    """Each run imports the copy and every test module again: the gates and their masker too are the mutant's own."""
    for line in sys.stdin:
        forget((Path(os.environ["SHARPIT_MUTANT_SRC"]).resolve(), TESTS))
        print(json.dumps(importlib.import_module("tests.masking.mutant_worker").main(json.loads(line))), flush=True)


if __name__ == "__main__":
    serve()
