"""The kinds that have no Python counterpart each say why, and no row calls them missing."""

from __future__ import annotations

from pathlib import Path

import pytest

from sharpit.engine.capture.journal import RuntimeJournal
from sharpit.engine.collectors.insights.registry import KINDS
from sharpit.engine.collectors.insights.service import InsightsService
from sharpit.settings_registry import JOURNAL_SOURCES

OUT_KINDS = (
    "heap-growth-after-gc",
    "changed-code-not-executed",
    "proxy-bypass",
    "transactional-listener-skipped",
    "after-commit-writes",
    "anonymous-data-reach",
    "anonymous-success-on-restricted-route",
    "paged-without-order",
)
FRAGMENTS = Path(__file__).resolve().parents[3] / "docs" / "reference" / "matrix-updates"


def _rows(kind: str) -> list[list[str]]:
    lines = [line for path in FRAGMENTS.glob("*.tsv") for line in path.read_text(encoding="utf-8").splitlines()]
    return [row for row in (line.split("\t") for line in lines) if row[0].split(":")[:2] == ["kind", kind]]


@pytest.mark.parametrize("kind", OUT_KINDS)
def test_a_kind_that_stays_out_gives_its_reason(kind: str) -> None:
    checks = {
        check["kind"]: check for check in InsightsService(RuntimeJournal(sources=JOURNAL_SOURCES)).report()["checks"]
    }
    spec = next(spec for spec in KINDS if spec.kind == kind)
    assert checks[kind]["reason"] == spec.not_applicable_reason


@pytest.mark.parametrize("kind", OUT_KINDS)
def test_no_row_calls_a_kind_that_stays_out_missing(kind: str) -> None:
    assert [row for row in _rows(kind) if row[1] == "missing"] == []


@pytest.mark.parametrize("kind", OUT_KINDS)
def test_no_row_calls_a_kind_that_stays_out_an_unimplemented_stub(kind: str) -> None:
    assert [row for row in _rows(kind) if "unimplemented stub" in row[-1]] == []


def test_a_kind_with_a_fixed_reason_is_never_evaluated() -> None:
    fixed = [spec for spec in KINDS if spec.not_applicable_reason]
    assert {spec.kind for spec in fixed} == set(OUT_KINDS)
    assert all(spec.evaluate is None for spec in fixed)


def test_a_session_refuses_sql_after_commit() -> None:
    """The premise of the ``after-commit-writes`` reason."""
    sqlalchemy = pytest.importorskip("sqlalchemy")
    orm = pytest.importorskip("sqlalchemy.orm")
    session = orm.Session(sqlalchemy.create_engine("sqlite://"))
    sqlalchemy.event.listen(session, "after_commit", lambda s: s.execute(sqlalchemy.text("SELECT 1")))
    session.execute(sqlalchemy.text("SELECT 1"))
    with pytest.raises(sqlalchemy.exc.InvalidRequestError, match="'committed' state"):
        session.commit()
