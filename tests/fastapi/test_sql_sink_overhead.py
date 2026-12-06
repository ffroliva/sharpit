"""SQL-sink overhead budgets (L3.10 A7): SQL listener with security-sinks matching on and 32 non-matching values.

Rounds alternate and the first side swaps every round, through tests/overhead.py; how to read a failure:
docs/development/overhead-budgets.md.
"""

from __future__ import annotations

import itertools
import time
from collections.abc import Iterator

import pytest

sa = pytest.importorskip("sqlalchemy")

from tests.overhead import check_budget, paired  # noqa: E402

from fastapi import FastAPI  # noqa: E402
from sharpit import install  # noqa: E402
from sharpit.engine import sqla  # noqa: E402
from sharpit.engine.capture.correlation import REQUEST, RequestInfo  # noqa: E402
from sharpit.engine.sensors.sinks.sql import mask_sql  # noqa: E402
from sharpit.engine.sqltext import Dialect  # noqa: E402
from sharpit.fastapi.adapter import SharpitHandle  # noqa: E402

pytestmark = pytest.mark.needs_sqlalchemy

# Measured base 2026-12-06 (-n 0): 34.6 us repeated (50 us SQL Trace + 20 us margin),
# 179.8 us unique miss (300 us SQL Trace + 100 us margin), 9.50 ms ~16 KiB (~2x margin).
REPEATED_BUDGET_NS = 70_000
UNIQUE_MISS_BUDGET_NS = 400_000
LARGE_16K_BUDGET_NS = 20_000_000
# Measured base 2026-12-06 (-n 0, ~60% CPU load): matcher added 5.2-10.0 us (~2x margin -> 20 us),
# matched short mask_sql 167-208.5 us (~2x margin -> 400 us),
# matched 16 KiB code-heavy mask_sql 23.1-33.1 ms (~1.5-2x margin -> 50 ms; slow due to secret_spans + LEXER.scan),
# per-request 24x16 KiB matched SQL 153.2 ms with 64 KiB render budget (~1.7x margin -> 260 ms; 402.1 ms uncapped).
MATCHER_ADDED_BUDGET_NS = 20_000
MATCHED_SHORT_BUDGET_NS = 400_000
MATCHED_16K_BUDGET_NS = 50_000_000
PER_REQUEST_BUDGET_NS = 260_000_000

ROUNDS, PER_ROUND = 45, 200
MISS_ROUNDS, MISS_PER_ROUND = 20, 50
LARGE_ROUNDS, LARGE_PER_ROUND = 15, 4
MATCHER_ROUNDS, MATCHER_PER_ROUND = 120, 50
MASK_SHORT_ROUNDS, MASK_SHORT_PER_ROUND = 100, 20
MASK_16K_ROUNDS, MASK_16K_PER_ROUND = 20, 2
PER_REQUEST_ROUNDS, PER_REQUEST_STATEMENTS = 8, 24

QUERY_32_12 = "&".join(f"q{i}=unmatched{i:03d}" for i in range(32)).encode()
QUERY_32_4 = "&".join(f"q{i}=u{i:03d}" for i in range(32)).encode()
LARGE_VALUES_16K = ",".join(f"'k{i}=v{i}'" for i in range(1310))
MATCHED_SHORT_SQL = "SELECT * FROM users WHERE name = 'alice' AND active = 1 ORDER BY created_at"
MATCHED_16K_CODE_SQL = (
    "SELECT a, b, c FROM t WHERE n = 'alice' AND " + " AND ".join(f"col{i} = col{i + 1}" for i in range(1200))
)[:16_384]


@pytest.fixture
def handle(recorded_audit_hook: object) -> Iterator[SharpitHandle]:
    del recorded_audit_hook
    sqla.detach_all()
    engine = sa.create_engine("sqlite://")
    installed = install(
        FastAPI(),
        enabled="ON",
        show_banner=False,
        config_scan=False,
        engines=[engine],
        agent_sensors=("processes", "files", "security-sinks"),
        agent_security_sinks_request_values=True,
    )
    yield installed
    installed.uninstall_capture()


def _matcher(handle: SharpitHandle):
    lane = handle.context.capture.sensors
    assert lane is not None
    matcher = lane._matcher  # pyright: ignore[reportPrivateUsage]
    assert matcher is not None
    return matcher


def test_sql_sink_repeated_statement_within_budget(handle: SharpitHandle) -> None:
    engine = handle.context.engines[0]
    matcher = _matcher(handle)
    statement = sa.text("select * from (select 1 as n) where n = :n")
    scope = {"query_string": QUERY_32_12, "path_params": {}}

    def run_round(conn: object) -> int:
        started = time.perf_counter_ns()
        for i in range(PER_ROUND):
            conn.execute(statement, {"n": i})  # type: ignore[attr-defined]
        return (time.perf_counter_ns() - started) // PER_ROUND

    with engine.connect() as conn:  # type: ignore[attr-defined]
        run_round(conn)
        sqla.remove(handle.context)
        matcher.clear()
        round_idx = itertools.count()

        def on() -> int:
            matcher.clear()
            req = RequestInfo(
                f"rep{next(round_idx):013x}",
                handle.context.context_id,
                "GET",
                "/",
                None,
                0,
                None,
                scope=scope,
            )
            token = REQUEST.set(req)
            sqla.add(handle.context, statements=True, discovery=True)
            try:
                return run_round(conn)
            finally:
                sqla.remove(handle.context)
                REQUEST.reset(token)

        def off() -> int:
            return run_round(conn)

        result = paired(off, on, ROUNDS)
    status = matcher.holder_status()
    assert status["checks"] == ROUNDS
    assert status["stopped"] == 0
    check_budget("SQL sink repeated statement (32 values)", result, REPEATED_BUDGET_NS, "µs", 1000)


def test_sql_sink_unique_literals_within_budget(handle: SharpitHandle) -> None:
    engine = handle.context.engines[0]
    matcher = _matcher(handle)
    serial = itertools.count()
    scope = {"query_string": QUERY_32_12, "path_params": {}}

    with engine.connect() as conn:  # type: ignore[attr-defined]
        sqla.remove(handle.context)
        round_idx = itertools.count()

        def on() -> int:
            matcher.clear()
            req = RequestInfo(
                f"unq{next(round_idx):013x}",
                handle.context.context_id,
                "GET",
                "/",
                None,
                0,
                None,
                scope=scope,
            )
            statements = [f"select * from (select 1 as n) where n = {next(serial)}" for _ in range(MISS_PER_ROUND)]
            token = REQUEST.set(req)
            sqla.add(handle.context, statements=True, discovery=True)
            try:
                started = time.perf_counter_ns()
                for stmt in statements:
                    conn.exec_driver_sql(stmt)  # type: ignore[attr-defined]
                return (time.perf_counter_ns() - started) // MISS_PER_ROUND
            finally:
                sqla.remove(handle.context)
                REQUEST.reset(token)

        def off() -> int:
            statements = [f"select * from (select 1 as n) where n = {next(serial)}" for _ in range(MISS_PER_ROUND)]
            started = time.perf_counter_ns()
            for stmt in statements:
                conn.exec_driver_sql(stmt)  # type: ignore[attr-defined]
            return (time.perf_counter_ns() - started) // MISS_PER_ROUND

        result = paired(off, on, MISS_ROUNDS)
    status = matcher.holder_status()
    assert status["checks"] == MISS_ROUNDS * MISS_PER_ROUND
    assert status["stopped"] == 0
    check_budget("SQL sink unique literals (32 values)", result, UNIQUE_MISS_BUDGET_NS, "µs", 1000)


def test_sql_sink_large_statement_within_budget(handle: SharpitHandle) -> None:
    engine = handle.context.engines[0]
    matcher = _matcher(handle)
    serial = itertools.count()
    scope = {"query_string": QUERY_32_4, "path_params": {}}

    with engine.connect() as conn:  # type: ignore[attr-defined]
        sqla.remove(handle.context)
        round_idx = itertools.count()

        def on() -> int:
            matcher.clear()
            r = next(round_idx)
            reqs = [
                RequestInfo(
                    f"lrg{r:09x}{k:04x}",
                    handle.context.context_id,
                    "GET",
                    "/",
                    None,
                    0,
                    None,
                    scope=scope,
                )
                for k in range(2)
            ]
            statements = [
                f"select /*{next(serial):06d}*/ 1 where 0 and 'k' in ({LARGE_VALUES_16K})"
                for _ in range(LARGE_PER_ROUND)
            ]
            sqla.add(handle.context, statements=True, discovery=True)
            try:
                started = time.perf_counter_ns()
                for idx, stmt in enumerate(statements):
                    token = REQUEST.set(reqs[idx // 2])
                    try:
                        conn.exec_driver_sql(stmt)  # type: ignore[attr-defined]
                    finally:
                        REQUEST.reset(token)
                return (time.perf_counter_ns() - started) // LARGE_PER_ROUND
            finally:
                sqla.remove(handle.context)

        def off() -> int:
            statements = [
                f"select /*{next(serial):06d}*/ 1 where 0 and 'k' in ({LARGE_VALUES_16K})"
                for _ in range(LARGE_PER_ROUND)
            ]
            started = time.perf_counter_ns()
            for stmt in statements:
                conn.exec_driver_sql(stmt)  # type: ignore[attr-defined]
            return (time.perf_counter_ns() - started) // LARGE_PER_ROUND

        result = paired(off, on, LARGE_ROUNDS)
    status = matcher.holder_status()
    assert status["checks"] == LARGE_ROUNDS * LARGE_PER_ROUND
    assert status["stopped"] == 0
    check_budget("SQL sink 16 KiB statement (32 values)", result, LARGE_16K_BUDGET_NS, "ms", 1_000_000)


def test_sql_sink_matcher_added_cost_within_budget(handle: SharpitHandle) -> None:
    """Paired budget on the matcher's added cost: SQL Trace on vs SQL Trace plus matcher, same statement."""
    engine = handle.context.engines[0]
    matcher = _matcher(handle)
    statement = sa.text("select * from (select 1 as n) where n = :n")
    scope = {"query_string": QUERY_32_12, "path_params": {}}

    with engine.connect() as conn:  # type: ignore[attr-defined]
        for i in range(MATCHER_PER_ROUND):
            conn.execute(statement, {"n": i})  # type: ignore[attr-defined]
        matcher.clear()
        round_idx = itertools.count()

        def run_side(*, with_matcher: bool) -> int:
            handle.context.capture.sink_matcher = matcher if with_matcher else None
            if with_matcher:
                matcher.clear()
            req = RequestInfo(
                f"add{next(round_idx):013x}",
                handle.context.context_id,
                "GET",
                "/",
                None,
                0,
                None,
                scope=scope,
            )
            token = REQUEST.set(req)
            try:
                started = time.perf_counter_ns()
                for i in range(MATCHER_PER_ROUND):
                    conn.execute(statement, {"n": i})  # type: ignore[attr-defined]
                return (time.perf_counter_ns() - started) // MATCHER_PER_ROUND
            finally:
                REQUEST.reset(token)

        try:
            result = paired(lambda: run_side(with_matcher=False), lambda: run_side(with_matcher=True), MATCHER_ROUNDS)
        finally:
            handle.context.capture.sink_matcher = matcher
    status = matcher.holder_status()
    assert status["checks"] == MATCHER_ROUNDS
    assert status["stopped"] == 0
    check_budget("SQL sink matcher added cost (SQL Trace on vs +matcher)", result, MATCHER_ADDED_BUDGET_NS, "µs", 1000)


def test_sql_sink_matched_mask_sql_within_budget() -> None:
    """Matched-path budget on mask_sql for a short statement holding a matched value."""
    spans = [(0, MATCHED_SHORT_SQL.index("alice"), MATCHED_SHORT_SQL.index("alice") + 5)]

    def off() -> float:
        started = time.perf_counter_ns()
        for _ in range(MASK_SHORT_PER_ROUND):
            pass
        return (time.perf_counter_ns() - started) / MASK_SHORT_PER_ROUND

    def on() -> float:
        started = time.perf_counter_ns()
        for _ in range(MASK_SHORT_PER_ROUND):
            mask_sql(MATCHED_SHORT_SQL, Dialect.POSTGRESQL, spans, ("name",))
        return (time.perf_counter_ns() - started) / MASK_SHORT_PER_ROUND

    result = paired(off, on, MASK_SHORT_ROUNDS)
    check_budget("mask_sql matched short statement", result, MATCHED_SHORT_BUDGET_NS, "µs", 1000)


def test_sql_sink_matched_16k_code_heavy_within_budget() -> None:
    """Matched-path budget on mask_sql for a 16 KiB code-heavy statement (1,200 column pairs)."""
    spans = [(0, MATCHED_16K_CODE_SQL.index("alice"), MATCHED_16K_CODE_SQL.index("alice") + 5)]

    def off() -> float:
        started = time.perf_counter_ns()
        for _ in range(MASK_16K_PER_ROUND):
            pass
        return (time.perf_counter_ns() - started) / MASK_16K_PER_ROUND

    def on() -> float:
        started = time.perf_counter_ns()
        for _ in range(MASK_16K_PER_ROUND):
            mask_sql(MATCHED_16K_CODE_SQL, Dialect.POSTGRESQL, spans, ("name",))
        return (time.perf_counter_ns() - started) / MASK_16K_PER_ROUND

    result = paired(off, on, MASK_16K_ROUNDS)
    check_budget("mask_sql matched 16 KiB code-heavy statement", result, MATCHED_16K_BUDGET_NS, "ms", 1_000_000)


def test_sql_sink_per_request_budget_within_budget() -> None:
    """Matched-path per-request budget: 24 distinct 16 KiB code-heavy matched statements in one request."""
    from sharpit.engine.sensors.sinks.matcher import SinkMatcher

    matcher = SinkMatcher("ctx", on=True, owner=lambda _scope: "app:fn")
    scope = {"query_string": b"name=alice", "path_params": {}}
    stmts = [(f"SELECT /*{k:04d}*/ {MATCHED_16K_CODE_SQL[7:]}")[:16_384] for k in range(PER_REQUEST_STATEMENTS)]
    warm = RequestInfo("warm000000000000", "ctx", "GET", "/", None, 0, None, scope=scope)
    matcher.check_sql(stmts[0], Dialect.POSTGRESQL, warm)
    matcher.clear()
    base_checks = matcher.holder_status()["checks"]
    round_idx = itertools.count()

    def off() -> int:
        started = time.perf_counter_ns()
        for _ in range(PER_REQUEST_STATEMENTS):
            pass
        return time.perf_counter_ns() - started

    def on() -> int:
        matcher.clear()
        req = RequestInfo(f"req{next(round_idx):013x}", "ctx", "GET", "/", None, 0, None, scope=scope)
        started = time.perf_counter_ns()
        for stmt in stmts:
            matcher.check_sql(stmt, Dialect.POSTGRESQL, req)
        return time.perf_counter_ns() - started

    result = paired(off, on, PER_REQUEST_ROUNDS)
    status = matcher.holder_status()
    assert status["checks"] - base_checks == PER_REQUEST_ROUNDS * PER_REQUEST_STATEMENTS
    assert status["stopped"] == 0
    check_budget(
        "security-sinks per-request 24x16 KiB matched SQL",
        result,
        PER_REQUEST_BUDGET_NS,
        "ms",
        1_000_000,
    )
