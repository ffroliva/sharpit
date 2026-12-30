"""The ``oracle`` panel's report: ``oracle_report`` serves the last read, ``read_oracle`` reads every Oracle engine.

Port of BootUI ``OracleInsightService``. Each engine is read through ``sqla.run_db_read(read_only=True, oracle=True)``,
which reads nothing unless the read-only transaction was accepted and the account is no administrator. The counters of
the last read live in memory only.
"""

from __future__ import annotations

import asyncio
import importlib.metadata
import threading
import time
from collections.abc import Sequence
from concurrent.futures import Executor
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any

from sharpit.engine import dbread, sqla
from sharpit.engine.collectors.oracle import queries
from sharpit.engine.collectors.oracle.common import State, data_source, empty_data_source, insight_report, now_ms
from sharpit.engine.collectors.oracle.comparisons import Comparisons
from sharpit.engine.collectors.oracle.dto import DataSource, Diagnostic, InsightReport
from sharpit.engine.collectors.oracle.identity import IdentityError, identify
from sharpit.engine.collectors.oracle.limits import RowLimits
from sharpit.engine.collectors.oracle.sections import collect_all
from sharpit.engine.collectors.oracle.values import text
from sharpit.engine.daemon_executor import DaemonExecutor
from sharpit.engine.dbread import READ_BUDGET, STATEMENT_TIMEOUT, ReadBudget
from sharpit.engine.masking import Exposure, Masker
from sharpit.engine.singleflight import ActionBusy, Flight, SingleFlight
from sharpit.engine.sqla.readonly import oracle_code

if TYPE_CHECKING:
    from sharpit.engine.context import SharpitContext

OPERATION = "oracle-read"
MAX_SOURCES = 32
POOL_WAIT = 5.0  # seconds: one busy pool leaves time for the other engines
_POOL_POLL = 0.05

NOT_READ = "No Oracle read has run. Run Oracle read explicitly to contact existing SQLAlchemy engines."
POLICY_CHANGED = "Exposure policy changed; the cached report was invalidated without contacting Oracle."
DISCARDED = "Exposure policy changed during collection; its result was discarded. Run a new read."
NO_DRIVER = "No Oracle SQLAlchemy engine is configured, and the python-oracledb driver is not installed."
NOT_AN_ORACLE_ENGINE = "A non-Oracle SQLAlchemy engine was skipped without borrowing a connection."
TOO_MANY = f"Datasource collection is limited to {MAX_SOURCES} targets."
WITHHELD = "Collection failed; driver/error text is withheld for safety."
NOT_RESTORED = "Session restoration failed; the connection was discarded."
POOL_FULL = "The application's connection pool had no free connection in time, so sharpit did not read this datasource."
# a checkout that did not return: a full pool and a server that does not answer look alike
NO_CONNECTION = (
    "sharpit got no connection in time: the application's connection pool was full or the server did not answer."
)
_MESSAGES = {
    "DISABLED": "No supported Oracle SQLAlchemy engine was found.",
    "ERROR": "No Oracle datasource produced usable observations.",
    "PARTIAL": "Some evidence is incomplete; inspect section reasons and collection limits.",
}

_clock = time.monotonic  # test seam: the read budget's clock

type _Policy = tuple[Exposure, Masker]


@dataclass
class OracleState:
    policy: _Policy | None = None
    report: InsightReport | None = None
    generation: int = 0
    comparisons: Comparisons = field(default_factory=Comparisons)
    lock: threading.Lock = field(default_factory=threading.Lock)

    def invalidate(self, current: _Policy) -> None:
        if self.policy is not None and self.policy != current:
            self.policy = current
            self.generation += 1
            if self.report is not None:
                self.report = insight_report("NOT_READ", POLICY_CHANGED)
            self.comparisons = Comparisons()


def _policy(ctx: SharpitContext) -> _Policy:
    return ctx.settings.expose_values, ctx.masker


def unavailable_reason(ctx: SharpitContext) -> str | None:
    """Why the panel has nothing to read, from what is known without a connection. An engine is registered when it first
    connects, so with the driver installed one can still come (BootUI's rule for a datasource without a URL)."""
    if (reason := sqla.unavailable_reason()) is not None:
        return reason
    registry = ctx.capture.engine_registry
    if registry is not None and any(engine.dialect.name == "oracle" for _name, engine in registry.engines()):
        return None
    try:  # the distribution's metadata: nothing is imported (find_spec belongs to appsource alone)
        importlib.metadata.distribution("oracledb")
    except importlib.metadata.PackageNotFoundError:
        return NO_DRIVER
    return None


def has_async_engine(ctx: SharpitContext) -> bool:
    """Whether a registered Oracle engine is async (its pool belongs to the application's event loop)."""
    return dbread.has_async_engine(ctx, ("oracle",))


def unavailable_report(reason: str) -> InsightReport:
    """A ``DISABLED`` report that read nothing, for a read sharpit refused to start."""
    return insight_report("DISABLED", reason)


def oracle_report(ctx: SharpitContext) -> InsightReport:
    """The last read, or a ``NOT_READ`` report: looks for no engine and never connects; drops the cache if the policy
    changed."""
    if (reason := sqla.unavailable_reason()) is not None:
        return unavailable_report(reason)
    state = ctx.peek("oracle")
    if not isinstance(state, OracleState):
        return insight_report("NOT_READ", NOT_READ)
    with state.lock:
        state.invalidate(_policy(ctx))
        return state.report if state.report is not None else insight_report("NOT_READ", NOT_READ)


async def read_oracle(ctx: SharpitContext) -> InsightReport:
    """Read every registered Oracle engine (single-flight, held until every worker thread returns)."""
    if (reason := sqla.unavailable_reason()) is not None:
        return unavailable_report(reason)
    single = ctx.lazy(f"singleflight:{OPERATION}", SingleFlight)
    release = single.try_acquire(OPERATION)
    if release is None:
        raise ActionBusy(OPERATION, single.active)
    flight = Flight(release)
    try:
        state = ctx.lazy("oracle", OracleState)
        with state.lock:
            policy = _policy(ctx)
            state.invalidate(policy)
            if state.policy is None:
                state.policy = policy
            generation = state.generation
            staged = state.comparisons.copy()
        report = await _read(ctx, policy, staged, flight)
        with state.lock:
            current = _policy(ctx)
            state.invalidate(current)
            if current != policy or state.generation != generation:
                state.comparisons = Comparisons()
                report = insight_report("NOT_READ", DISCARDED)
            else:
                state.comparisons = staged
            state.report = report
            return report
    finally:
        flight.done()


async def _read(ctx: SharpitContext, policy: _Policy, comparisons: Comparisons, flight: Flight) -> InsightReport:
    started_at = now_ms()
    registry = ctx.capture.engine_registry
    engines = registry.engines() if registry is not None else []
    budget = ReadBudget.start(READ_BUDGET, clock=_clock)
    executor = ctx.lazy("oracle.executor", lambda: DaemonExecutor(2, thread_name_prefix="sharpit-oracle"))
    limits = RowLimits.from_settings(ctx.settings)
    reader = _Reader(*policy, limits, comparisons, budget, executor, flight)
    oracle_engines: list[tuple[str, Any]] = []
    for name, engine in engines:
        if engine.dialect.name == "oracle":
            oracle_engines.append((name, engine))
        else:
            shown = text(name, reader.masker) or ""
            reader.diagnostics.append({"source": shown, "level": "INFO", "message": NOT_AN_ORACLE_ENGINE})
    cut = len(oracle_engines) > MAX_SOURCES
    sources, unreached = await reader.read_all(oracle_engines[:MAX_SOURCES])
    limitations = ([TOO_MANY] if cut else []) + unreached
    status = _status(sources, limitations)
    limitations += [
        f"{source['name']}: {section['title']} retained {section['rowCount']} rows; additional rows were omitted by "
        "sharpit caps."
        for source in sources
        for section in source["sections"]
        if section["truncated"]
    ]
    report = insight_report(
        status,
        _MESSAGES.get(status),
        read_started_at=started_at,
        read_at=now_ms(),
        data_sources=sources,
        diagnostics=reader.diagnostics,
        limitations=limitations,
    )
    return {**report, "truncated": cut or report["truncated"]}


def _status(sources: list[DataSource], limitations: list[str]) -> str:
    statuses = {source["status"] for source in sources}
    if statuses - {"ERROR"}:
        return "PARTIAL" if limitations or statuses != {"READ"} else "READ"
    return "ERROR" if sources or limitations else "DISABLED"


@dataclass
class _Reader:
    """One read of all engines, under the policy that held when it began."""

    exposure: Exposure
    masker: Masker
    limits: RowLimits
    comparisons: Comparisons
    budget: ReadBudget
    executor: Executor
    flight: Flight
    diagnostics: list[Diagnostic] = field(default_factory=lambda: [])

    async def read_all(self, engines: Sequence[tuple[str, Any]]) -> tuple[list[DataSource], list[str]]:
        """Read distinct Oracle pools within the budget; return collected sources and unreached notices."""
        sources: list[DataSource] = []
        limitations: list[str] = []
        reached: set[str] = set()
        pools: set[object] = set()  # an engine and its copies with other options share one
        try:
            for name, engine in engines:
                shown = text(name, self.masker) or ""
                if engine.dialect.name != "oracle":
                    self.diagnostics.append({"source": shown, "level": "INFO", "message": NOT_AN_ORACLE_ENGINE})
                    continue
                if engine.pool in pools:
                    continue
                if self.budget.exhausted():
                    limitations.append(f"{shown}: not reached because collection stopped.")
                    continue
                reached.add(name)
                source = await self.read(name, shown, engine)
                if source is not None:
                    sources.append(source)
                if source is None or source["status"] != "ERROR" or source["message"] in (POOL_FULL, NO_CONNECTION):
                    pools.add(engine.pool)
        finally:
            # an abandoned worker already in collect asks nothing more; one that gets its connection late still sends
            # SET TRANSACTION READ ONLY, the account query and a rollback before identify sees the deadline
            self.budget.deadline = float("-inf")
        self.comparisons.retain(reached)
        return sources, limitations

    async def read(self, name: str, shown: str, engine: Any) -> DataSource | None:
        """The engine's entry in the report; None for a server that is not Oracle Database 19c or later."""
        started = False
        finished: list[State] = []

        def collect(conn: Any) -> str | None:
            nonlocal started
            started = True
            server = identify(conn, self.budget, self.masker)
            if server.refused is None:
                state = State(
                    conn,
                    self.budget,
                    self.limits,
                    self.masker,
                    self.exposure,
                    shown,
                    server.context,
                    server.version,
                    server.banner,
                    now_ms(),
                )
                collect_all(state)
                finished.append(state)
            return server.refused

        try:
            if not await self._has_room(engine):
                return empty_data_source(shown, POOL_FULL)
            refused = await sqla.run_db_read(
                engine,
                collect,
                STATEMENT_TIMEOUT,
                executor=self.executor,
                done=self.flight.worker(),
                wall_timeout=self.budget.remaining() + STATEMENT_TIMEOUT + dbread.WALL_MARGIN,
                read_only=True,
                oracle=True,
            )
        except TimeoutError:
            # what was read is dropped: the thread may still write it, and a section that it did not reach looks empty
            if not self.budget.exhausted():
                reason = WITHHELD
            elif started:
                reason = dbread.BUDGET_RAN_OUT
            else:
                reason = NO_CONNECTION
            return empty_data_source(shown, reason)
        except Exception as exc:  # noqa: BLE001 - every failure of one engine is that engine's entry
            if not finished:
                return empty_data_source(shown, _reason(exc))
            self.diagnostics.append({"source": shown, "level": "ERROR", "message": NOT_RESTORED})
            return {**data_source(finished[0]), "status": "ERROR", "message": NOT_RESTORED}
        if refused is not None:
            self.diagnostics.append({"source": shown, "level": "INFO", "message": refused})
            return None
        return self._compared(name, finished[0])

    async def _has_room(self, engine: Any) -> bool:
        """Wait until the application's pool can give a connection. A checkout would queue among the application's own
        for as long as the pool allows, 30 seconds by default, in a thread that nothing can stop.

        shortcut: another checkout can take the connection after this look. The thread then waits for the pool's own
        timeout, but the answer ends with ``wall_timeout``. SQLAlchemy has no timeout for one checkout."""
        wait = ReadBudget.start(min(POOL_WAIT, self.budget.remaining()), clock=_clock)
        while (limit := sqla.maximum_pool_size(engine.pool)) is not None and engine.pool.checkedout() >= limit:
            if wait.exhausted():
                return False
            await asyncio.sleep(_POOL_POLL)
        return True

    def _compared(self, name: str, state: State) -> DataSource:
        source = data_source(state)
        changes, waits = self.comparisons.observe(name, state, source["readAt"] or now_ms())
        return {**source, "changes": changes, "waitEvents": waits[: state.limits.max_waits]}


def _reason(exc: Exception) -> str:
    """Why an engine was not read, in sharpit's own words: the text of an error can hold addresses, names and SQL."""
    if isinstance(exc, sqla.ReadOnlyUnavailable | IdentityError):
        return exc.reason
    module = sqla.sqlalchemy_module()
    if module is not None and isinstance(exc, module.exc.TimeoutError):
        return POOL_FULL
    return queries.reason_of(exc, "datasource metadata") if oracle_code(exc) else WITHHELD


def summary(report: InsightReport) -> dict[str, Any]:
    """McpScanSummaries.oracle: the read's status and each datasource's and section's coverage, without rows."""
    return {
        "reportTool": "get_oracle_report",
        "status": report["status"],
        "message": report["message"],
        "readAt": report["readAt"],
        "dataSourcesRead": report["dataSourcesRead"],
        "truncated": report["truncated"],
        "dataSources": dbread.summary_items(report["dataSources"]),
        "diagnostics": len(report["diagnostics"]),
        "limitations": report["limitations"],
    }
