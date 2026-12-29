"""Request-sampling overhead budgets for the FastAPI capture middleware.

Guards the middleware sampling decision (below and above the arrival-rate threshold) and the
overhead sharpit adds to a whole unsampled request on 0-statement and 10-statement endpoints.
Each timing uses the alternating paired harness (``tests/overhead.py``) with an injected clock
so machine speed does not choose the sampler branch. How to read a failure:
``docs/development/overhead-budgets.md``.
"""

from __future__ import annotations

import asyncio
import time
from dataclasses import dataclass
from typing import Any

import pytest
from starlette.authentication import SimpleUser
from starlette.responses import PlainTextResponse
from starlette.types import Message
from tests.overhead import Paired, check_budget, paired

from fastapi import FastAPI
from sharpit import install
from sharpit.engine import sqla
from sharpit.engine.capture import transactions
from sharpit.engine.capture.journal import RuntimeJournal
from sharpit.engine.capture.request_sampler import RequestSampler, SamplingSettings
from sharpit.fastapi.adapter import SharpitHandle
from sharpit.fastapi.capture import _sampled, wiring_of  # pyright: ignore[reportPrivateUsage]

DECISION_BUDGET_US = 8.6  # twice the highest quiet-machine base (4.32 µs), rounded down; overhead-budgets.md
UNSAMPLED_REQUEST_BUDGET_US = 150.0  # twice the highest quiet-machine base (76.78 µs), rounded down
UNSAMPLED_SQL_REQUEST_BUDGET_US = 770.0  # twice the highest quiet-machine base (385.12 µs), rounded down

DEFAULT_SETTINGS = SamplingSettings()
SECOND_NS = 1_000_000_000
NEVER_SLOW_MS = 3_600_000
STATEMENTS_PER_REQUEST = 10

DECISION_ROUNDS, DECISION_CALLS = 30, 1_000
HTTP_ROUNDS, HTTP_REQUESTS = 20, 40
SQL_ROUNDS, SQL_REQUESTS = 20, 20
WARMUP_REQUESTS = 120

PATH_0_SQL = "/api/v1/owners/42"
PATH_10_SQL = "/api/v1/sql/42"


class _SteadyClock:
    """Monotonic nanosecond clock advancing by a fixed step per call."""

    def __init__(self, step_ns: int) -> None:
        self._now = 0
        self._step_ns = step_ns

    def __call__(self) -> int:
        self._now += self._step_ns
        return self._now


@dataclass
class _HarnessSide:
    app: FastAPI
    handle: SharpitHandle | None
    engine: Any = None

    def set_attached(self, attached: bool) -> None:
        if self.handle is None:
            return
        wiring = wiring_of(self.handle.context)
        if wiring is None:
            return
        if attached and wiring.detached:
            wiring.on_startup(self.handle.context)
        elif not attached and not wiring.detached:
            wiring.detach(self.handle.context)

    def close(self) -> None:
        if self.handle is not None:
            self.handle.uninstall_capture()
        if self.engine is not None:
            self.engine.dispose()


def _scope(path: str) -> dict[str, Any]:
    return {
        "type": "http",
        "asgi": {"version": "3.0"},
        "http_version": "1.1",
        "method": "GET",
        "scheme": "http",
        "path": path,
        "raw_path": path.encode("ascii"),
        "root_path": "",
        "query_string": b"",
        "headers": [(b"host", b"localhost"), (b"user-agent", b"bench"), (b"accept", b"*/*")],
        "client": ("127.0.0.1", 50000),
        "server": ("localhost", 80),
        "user": SimpleUser("bench"),
    }


async def _receive() -> Message:
    return {"type": "http.request", "body": b"", "more_body": False}


async def _send(_message: Message) -> None:
    return None


def _build_side(*, with_sharpit: bool, with_sql: bool, step_ns: int | None) -> _HarnessSide:
    app = FastAPI()
    engine: Any = None
    statement: Any = None
    if with_sql:
        sa = pytest.importorskip("sqlalchemy")
        engine = sa.create_engine("sqlite://", poolclass=sa.pool.StaticPool, connect_args={"check_same_thread": False})
        statement = sa.text("select * from (select 1 as n) where n = :n")

    @app.get("/api/v1/owners/{owner_id}")
    async def owner(owner_id: int) -> PlainTextResponse:  # pyright: ignore[reportUnusedFunction]
        del owner_id
        return PlainTextResponse("ok")

    @app.get("/api/v1/sql/{owner_id}")
    async def sql_owner(owner_id: int) -> PlainTextResponse:  # pyright: ignore[reportUnusedFunction]
        del owner_id
        with engine.begin() as conn:
            for i in range(STATEMENTS_PER_REQUEST):
                conn.execute(statement, {"n": i})
        return PlainTextResponse("ok")

    if not with_sharpit:
        return _HarnessSide(app=app, handle=None, engine=engine)

    sampling_enabled = step_ns is not None
    handle = install(
        app,
        enabled="ON",
        show_banner=False,
        config_scan=False,
        engines=[engine] if engine is not None else [],
        runtime_journal_sampling_enabled=sampling_enabled,
        activity_request_slow_threshold_ms=NEVER_SLOW_MS,
        sql_trace_slow_query_threshold_millis=NEVER_SLOW_MS,
        transactions_slow_transaction_threshold_millis=NEVER_SLOW_MS,
    )
    if sampling_enabled:
        journal = handle.context.capture.journal
        assert journal is not None
        assert journal.sampler is not None
        journal.sampler = RequestSampler(journal.sampler.settings, clock=_SteadyClock(step_ns))
    return _HarnessSide(app=app, handle=handle, engine=engine)


async def _round_ns(app: FastAPI, scope: dict[str, Any], count: int) -> float:
    started = time.perf_counter_ns()
    for _ in range(count):
        await app(dict(scope), _receive, _send)
    return (time.perf_counter_ns() - started) / count


def _decision_round_ns(journal: RuntimeJournal, scope: dict[str, Any], calls: int) -> float:
    started = time.perf_counter_ns()
    for _ in range(calls):
        _ = journal.sampler is None or _sampled(journal, scope, PATH_0_SQL)
    return (time.perf_counter_ns() - started) / calls


def _enforce_budget(name: str, result: Paired, budget_us: float) -> None:
    check_budget(name, result, budget_us * 1_000, "µs", 1_000)


def _route_counts(journal: RuntimeJournal, route: str) -> tuple[int, int]:
    rows = {row.route: (row.requests, row.sampled) for row in journal.route_totals().routes}
    return rows[route]


def _run_requests(side: _HarnessSide, path: str, count: int) -> dict[str, Any]:
    scope = _scope(path)
    loop = asyncio.new_event_loop()
    try:
        loop.run_until_complete(_round_ns(side.app, scope, count))
    finally:
        loop.close()
    assert side.handle is not None
    journal = side.handle.context.capture.journal
    assert journal is not None
    return journal.status()


def test_harness_exercises_real_sampler_below_and_above_threshold() -> None:
    """With sampling enabled, requests below the threshold are recorded in full and traffic above it sheds."""
    threshold = DEFAULT_SETTINGS.threshold_per_second
    below_step = SECOND_NS // (threshold // 2)
    above_step = SECOND_NS // (threshold * 20)

    sqla.detach_all()
    transactions.clear_contexts()
    below = _build_side(with_sharpit=True, with_sql=False, step_ns=below_step)
    try:
        below_status = _run_requests(below, PATH_0_SQL, 40)
        assert below.handle is not None
        below_journal = below.handle.context.capture.journal
        below_exchanges = below.handle.context.capture.exchanges
        assert below_journal is not None
        assert below_journal.sampler is not None
        assert below_exchanges is not None
        assert below_status["samplingThresholdPerSecond"] == threshold
        assert below_status["adaptiveSamplingActive"] is False
        assert below_status["sampledRequests"] == 40
        assert below_status["unsampledRequests"] == 0
        assert len(below_exchanges.rows()) == 40
        assert _route_counts(below_journal, "GET /api/v1/owners/{owner_id}") == (40, 40)
    finally:
        below.close()

    above = _build_side(with_sharpit=True, with_sql=False, step_ns=above_step)
    try:
        above_status = _run_requests(above, PATH_0_SQL, 200)
        assert above.handle is not None
        above_journal = above.handle.context.capture.journal
        above_exchanges = above.handle.context.capture.exchanges
        assert above_journal is not None
        assert above_journal.sampler is not None
        assert above_exchanges is not None
        sampled = int(above_status["sampledRequests"])
        unsampled = int(above_status["unsampledRequests"])
        assert above_status["adaptiveSamplingActive"] is True
        assert sampled > 0
        assert unsampled > 0
        assert sampled + unsampled == 200
        assert len(above_exchanges.rows()) == sampled
        assert len(above_journal.records("http")) == sampled
        assert _route_counts(above_journal, "GET /api/v1/owners/{owner_id}") == (200, sampled)
    finally:
        above.close()

    off = _build_side(with_sharpit=True, with_sql=False, step_ns=None)
    try:
        off_status = _run_requests(off, PATH_0_SQL, 20)
        assert off.handle is not None
        off_journal = off.handle.context.capture.journal
        assert off_journal is not None
        assert off_journal.sampler is None
        assert off_status["recorded"].get("http") == 20
    finally:
        off.close()


@pytest.mark.needs_sqlalchemy
def test_harness_exercises_real_sampler_with_sql_statements() -> None:
    """Unsampled requests on the 10-statement endpoint record no routine SQL, transaction, or connection events."""
    threshold = DEFAULT_SETTINGS.threshold_per_second
    below_step = SECOND_NS // (threshold // 2)
    above_step = SECOND_NS // (threshold * 20)

    sqla.detach_all()
    transactions.clear_contexts()
    below = _build_side(with_sharpit=True, with_sql=True, step_ns=below_step)
    try:
        below_status = _run_requests(below, PATH_10_SQL, 20)
        assert below_status["adaptiveSamplingActive"] is False
        assert below_status["unsampledRequests"] == 0
        assert below_status["recorded"].get("sql") == 20 * STATEMENTS_PER_REQUEST
        assert below_status["recorded"].get("transaction") == 20
        assert below_status["recorded"].get("connection") == 20
    finally:
        below.close()
        sqla.detach_all()
        transactions.clear_contexts()

    above = _build_side(with_sharpit=True, with_sql=True, step_ns=above_step)
    try:
        above_status = _run_requests(above, PATH_10_SQL, 160)
        assert above.handle is not None
        above_journal = above.handle.context.capture.journal
        assert above_journal is not None
        sampled = int(above_status["sampledRequests"])
        unsampled = int(above_status["unsampledRequests"])
        assert above_status["adaptiveSamplingActive"] is True
        assert sampled > 0
        assert unsampled > 0
        assert sampled + unsampled == 160
        assert above_status["recorded"].get("sql") == sampled * STATEMENTS_PER_REQUEST
        assert above_status["recorded"].get("transaction") == sampled
        assert above_status["recorded"].get("connection") == sampled
        assert _route_counts(above_journal, "GET /api/v1/sql/{owner_id}") == (160, sampled)
    finally:
        above.close()
        sqla.detach_all()
        transactions.clear_contexts()


@pytest.mark.parametrize(
    ("rate_per_second", "above_threshold"),
    [(50, False), (2_000, True)],
    ids=["below-0.5x", "above-20x"],
)
def test_sampling_decision_overhead_budget(rate_per_second: int, above_threshold: bool) -> None:
    """Middleware sampling decision (``_sampled``) against sampler-off short-circuit."""
    scope = _scope(PATH_0_SQL)
    handle_off = install(FastAPI(), enabled="ON", show_banner=False, config_scan=False)
    handle_on = install(
        FastAPI(),
        enabled="ON",
        show_banner=False,
        config_scan=False,
        runtime_journal_sampling_enabled=True,
    )
    try:
        journal_off = handle_off.context.capture.journal
        journal_on = handle_on.context.capture.journal
        assert journal_off is not None
        assert journal_on is not None
        assert journal_off.sampler is None
        assert journal_on.sampler is not None
        journal_on.sampler = RequestSampler(
            journal_on.sampler.settings,
            clock=_SteadyClock(SECOND_NS // rate_per_second),
        )
        _decision_round_ns(journal_off, scope, WARMUP_REQUESTS)
        _decision_round_ns(journal_on, scope, WARMUP_REQUESTS)
        result = paired(
            lambda: _decision_round_ns(journal_off, scope, DECISION_CALLS),
            lambda: _decision_round_ns(journal_on, scope, DECISION_CALLS),
            DECISION_ROUNDS,
        )
        total_calls = WARMUP_REQUESTS + DECISION_ROUNDS * DECISION_CALLS
        assert journal_on.sampler.active is above_threshold
        assert journal_on.sampler.sampled + journal_on.sampler.unsampled == total_calls
        assert (journal_on.sampler.unsampled > 0) is above_threshold
    finally:
        handle_off.uninstall_capture()
        handle_on.uninstall_capture()
    _enforce_budget(f"sampling decision at {rate_per_second}/s", result, DECISION_BUDGET_US)


def _measure_whole_unsampled(*, with_sql: bool, rounds: int, requests_per_round: int) -> Paired:
    path = PATH_10_SQL if with_sql else PATH_0_SQL
    route = "GET /api/v1/sql/{owner_id}" if with_sql else "GET /api/v1/owners/{owner_id}"
    scope = _scope(path)
    sqla.detach_all()
    transactions.clear_contexts()
    bare = _build_side(with_sharpit=False, with_sql=with_sql, step_ns=None)
    sampled_off = _build_side(with_sharpit=True, with_sql=with_sql, step_ns=0)
    sampled_off.set_attached(False)
    loop = asyncio.new_event_loop()
    try:
        loop.run_until_complete(_round_ns(bare.app, scope, WARMUP_REQUESTS))

        sampled_off.set_attached(True)
        loop.run_until_complete(_round_ns(sampled_off.app, scope, WARMUP_REQUESTS))
        assert sampled_off.handle is not None
        journal = sampled_off.handle.context.capture.journal
        exchanges = sampled_off.handle.context.capture.exchanges
        assert journal is not None
        assert journal.sampler is not None
        assert exchanges is not None
        warm_status = journal.status()
        warm_sampled = int(warm_status["sampledRequests"])
        warm_unsampled = int(warm_status["unsampledRequests"])
        assert warm_status["adaptiveSamplingActive"] is True
        assert warm_unsampled > 0

        def run_bare() -> float:
            sampled_off.set_attached(False)
            return loop.run_until_complete(_round_ns(bare.app, scope, requests_per_round))

        def run_unsampled() -> float:
            sampled_off.set_attached(True)
            return loop.run_until_complete(_round_ns(sampled_off.app, scope, requests_per_round))

        result = paired(run_bare, run_unsampled, rounds)
        after = journal.status()
        timed_requests = rounds * requests_per_round
        assert after["sampledRequests"] == warm_sampled
        assert after["unsampledRequests"] == warm_unsampled + timed_requests
        assert len(exchanges.rows()) == warm_sampled
        if with_sql:
            assert after["recorded"].get("sql") == warm_sampled * STATEMENTS_PER_REQUEST
            assert after["recorded"].get("transaction") == warm_sampled
            assert after["recorded"].get("connection") == warm_sampled
        assert _route_counts(journal, route) == (WARMUP_REQUESTS + timed_requests, warm_sampled)
        return result
    finally:
        loop.close()
        bare.close()
        sampled_off.close()
        sqla.detach_all()
        transactions.clear_contexts()


def test_unsampled_request_overhead_budget() -> None:
    """Whole unsampled request on a 0-statement endpoint, bare FastAPI against sharpit shedding."""
    result = _measure_whole_unsampled(with_sql=False, rounds=HTTP_ROUNDS, requests_per_round=HTTP_REQUESTS)
    _enforce_budget("whole unsampled request, 0 SQL", result, UNSAMPLED_REQUEST_BUDGET_US)


@pytest.mark.needs_sqlalchemy
def test_unsampled_sql_request_overhead_budget() -> None:
    """Whole unsampled request on a 10-statement endpoint, bare FastAPI against sharpit shedding."""
    result = _measure_whole_unsampled(with_sql=True, rounds=SQL_ROUNDS, requests_per_round=SQL_REQUESTS)
    _enforce_budget("whole unsampled request, 10 SQL", result, UNSAMPLED_SQL_REQUEST_BUDGET_US)
