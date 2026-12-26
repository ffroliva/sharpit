"""Row limits of the Oracle panel, and what a statement gives past its limit or its time."""

from __future__ import annotations

from dataclasses import astuple, fields

import pytest
from tests.engine.collectors.oracle.fakes import FakeOracleConnection, budget

from sharpit.engine.collectors.oracle.limits import RowLimits
from sharpit.engine.collectors.oracle.queries import VERSION_V_DOLLAR, read

NAMES = [field.name for field in fields(RowLimits)]


# ported: OracleDataSourceDetectionTests.rowLimitsRejectNonPositiveAndMaxIntValues
def test_the_defaults_are_bootuis() -> None:
    assert astuple(RowLimits()) == (100, 100, 50, 500, 200, 50, 100, 40)


# ported: OracleDataSourceDetectionTests.rowLimitsRejectNonPositiveAndMaxIntValues
@pytest.mark.parametrize("value", [0, -1, 2_147_483_647])
def test_a_limit_out_of_range_is_refused_by_name(value: int) -> None:
    refused: list[str] = []
    for name in NAMES:
        try:
            RowLimits(**{name: value})
        except ValueError as error:
            refused.append(str(error).split()[0])
    assert refused == NAMES


def _banners(count: int) -> FakeOracleConnection:
    return FakeOracleConnection({VERSION_V_DOLLAR: (["BANNER"], [(f"b{n}",) for n in range(count)])})


@pytest.mark.parametrize(("sent", "truncated"), [(2, False), (3, False), (4, True)])
def test_one_row_past_the_cap_means_truncated(sent: int, truncated: bool) -> None:
    rows = read(_banners(sent), VERSION_V_DOLLAR, {}, 3, budget())
    assert (len(rows.values), rows.truncated, rows.reason) == (min(sent, 3), truncated, None)


def test_the_server_is_asked_for_one_row_past_the_cap() -> None:
    conn = _banners(1)
    read(conn, VERSION_V_DOLLAR, {"owner": "APP"}, 3, budget())
    assert conn.sent == [(VERSION_V_DOLLAR, {"owner": "APP", "cap": 4})]


def test_rows_read_before_the_budget_ran_out_are_kept_and_the_rest_is_unknown() -> None:
    conn = _banners(5)
    rows = read(conn, VERSION_V_DOLLAR, {}, 9, budget(free_looks=2))
    assert rows.values == [{"banner": "b0"}, {"banner": "b1"}]
    assert not rows.truncated
    assert str(rows.reason).startswith("Read budget exhausted while consuming results;")
    assert conn.results[0].closed
