"""Counts a gate's failing rows against the ``sharpit`` on ``PYTHONPATH`` (``python -m tests.masking.mutant_worker``).

``test_gates_bite`` starts it with a scratch copy of ``src`` that has one mutation applied, and compares its counts with
the unmutated build's. Argument: one JSON object, ``{"surface", "rows", "seeds"}``; output: ``{"visible", "shape"}``.
"""

from __future__ import annotations

import gc
import importlib
import json
import os
import sys
from collections.abc import Sequence
from functools import cache, partial
from pathlib import Path

from tests.masking import sql_corpus
from tests.masking import test_statement_surfaces as gates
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


@cache
def _cached_rows(surface: str, rows: int, seeds: tuple[int, ...]) -> tuple[Row, ...]:
    dialect = gates.DIALECTS[gates._mode(surface)]  # pyright: ignore[reportPrivateUsage]
    return tuple(row for seed in seeds for row in sql_corpus.rows(seed, rows, dialect))


def rows_for(surface: str, rows: int, seeds: Sequence[int]) -> list[Row]:
    """The corpus a surface is read against: its mode's dialect, the same rows in every process."""
    return list(_cached_rows(surface, rows, tuple(seeds)))


def counts(surface: str, rows: Sequence[Row]) -> dict[str, int]:
    found = SURFACES[surface]
    return {
        "visible": len(gates.failures_visible(found, rows)),
        "shape": len(gates.failures_shape(found, rows)),
    }


def _fresh_surface(surface: str) -> gates.Surface:
    """Build ``surface`` against the freshly imported ``sharpit`` copy without reloading unrelated test modules."""
    from sharpit.engine.masking import Exposure as FreshExposure
    from sharpit.engine.masking import Masker as FreshMasker
    from sharpit.engine.sqltext import Dialect as FreshDialect

    name, _, mode = surface.rpartition("-")
    dialect = {
        "unsupported": FreshDialect.UNSUPPORTED,
        "mysql": FreshDialect.MYSQL_FAMILY,
        "pg_valid": FreshDialect.POSTGRESQL,
    }[mode]
    masker = FreshMasker(FreshExposure.MASKED, True)
    if name == "recorder_sql":
        from sharpit.engine.capture.sqltrace import SqlTraceRecorder as FreshRecorder

        def recorded(_masker: Masker, statement: str) -> str | None:
            recorder = FreshRecorder(masker, max_sql_length=gates.NO_CAP)
            recorder.record(statement, duration_ns=1, thread="t", connection_id=None, error=None, dialect=dialect)
            return recorder.rows()[-1]["sql"]

        return recorded
    if name == "db_statement":
        from sharpit.engine.capture.traces import _attributes as fresh_attributes  # pyright: ignore[reportPrivateUsage]

        return lambda _masker, statement: fresh_attributes(masker, {"db.statement": statement}, dialect)[0]["value"]
    if name == "scan_alone":
        from sharpit.engine.capture.sqlscan import normalize as fresh_normalize

        return lambda _masker, statement: fresh_normalize(statement, dialect).sql
    sys.modules.pop("tests.masking.test_statement_surfaces", None)
    fresh_gates = importlib.import_module("tests.masking.test_statement_surfaces")
    return fresh_gates.SURFACES[surface]


def _forget_sharpit() -> None:
    for name in [name for name in list(sys.modules) if name == "sharpit" or name.startswith("sharpit.")]:
        del sys.modules[name]
    importlib.invalidate_caches()


def _serve_one(copy: Path, spec: dict[str, object]) -> dict[str, int]:
    _forget_sharpit()
    import sharpit

    assert Path(sharpit.__file__).resolve().parent == copy.resolve(), sharpit.__file__
    surface = str(spec["surface"])
    rows = _cached_rows(surface, int(str(spec["rows"])), tuple(int(str(seed)) for seed in spec["seeds"]))  # type: ignore[attr-defined]
    found = _fresh_surface(surface)
    gate = spec.get("gate")
    if gate == "visible":
        return {"visible": len(gates.failures_visible(found, rows))}
    if gate == "shape":
        return {"shape": len(gates.failures_shape(found, rows))}
    return {
        "visible": len(gates.failures_visible(found, rows)),
        "shape": len(gates.failures_shape(found, rows)),
    }


def _serve(copy: Path) -> None:
    gc.collect()
    gc.freeze()
    for line in sys.stdin:
        print(json.dumps(_serve_one(copy, json.loads(line))), flush=True)


def main(spec: dict[str, object]) -> dict[str, int]:
    import sharpit

    expected = os.path.realpath(os.environ["SHARPIT_MUTANT_SRC"])
    assert os.path.realpath(sharpit.__file__).startswith(expected), sharpit.__file__  # the mutated copy, not the repo
    surface = str(spec["surface"])
    return counts(surface, rows_for(surface, int(str(spec["rows"])), [int(str(seed)) for seed in spec["seeds"]]))  # type: ignore[attr-defined]


if __name__ == "__main__":
    if len(sys.argv) == 3 and sys.argv[1] == "--serve":
        _serve(Path(sys.argv[2]).resolve())
    else:
        print(json.dumps(main(json.loads(sys.argv[1]))))
