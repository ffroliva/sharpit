"""The journal projected into one immutable snapshot (BootUI ``InsightsSnapshot``), copied before any kind runs.

``PRODUCED_SOURCES`` is the honesty gate: ``runtime_journal_sources`` lists all 23 BootUI sources, so "enabled" is not
"recorded". A source is recorded only when it is enabled **and** a merged producer publishes it; every kind that reads
an unproduced source answers not applicable, never "no eligible work". A producer lane adds its source here in the
same PR (``test_every_produced_source_has_a_producer_test``).

A produced source also counts as evidence only while its panel is enabled (BootUI ``InsightsSnapshot.available`` =
``records && visible``, ``JournalSourcePanels``): ``project`` leaves a hidden source out of ``records`` and names its
disabled panels in ``hidden``, so a disabled panel reads as absent evidence, never as proof that nothing happened.
"""

from __future__ import annotations

from collections.abc import Callable, Mapping
from dataclasses import dataclass, field
from functools import cached_property
from typing import TYPE_CHECKING, Any

from sharpit.engine.capture.route_totals import RouteTotalsSnapshot
from sharpit.engine.sqla.leases import OpenConnections, Pools
from sharpit.settings_registry import JOURNAL_SOURCES

if TYPE_CHECKING:
    from sharpit.engine.collectors.insights.orm_totals import OrmTotals
    from sharpit.engine.collectors.insights.requests import Request, RequestIndex
    from sharpit.engine.collectors.insights.transaction_windows import TransactionWindows

# W7 A2 (#134), W5a P-http, P-sql, P-exception, W7 E, P-log, P-connection, L3.9 P-transaction, the ORM session events,
# the garbage-collection pauses, the outgoing HTTP calls
PRODUCED_SOURCES: frozenset[str] = frozenset(
    {"ai", "connection", "exception", "gc", "http", "log", "mail", "orm", "rest-client", "sql", "transaction"}
)


# JournalSourcePanels.panelsOf (v2.3.0 :31-48) with sharpit's panel ids. A source whose BootUI panel sharpit lacks maps
# to its nearest panel, or to none (always visible): rest-client (no rest-client-trace panel), messaging (no broker
# panels), fault-tolerance, websocket; orm -> sqlalchemy-statistics; processes, files -> side-effects (sharpit's
# own mapping: BootUI 2.3.0 has no such sources). app-event,
# lifecycle, gc, resources own no panel in BootUI either.
SOURCE_PANELS: Mapping[str, tuple[str, ...]] = {
    "http": ("http-exchanges",), "sql": ("sql-trace",), "connection": ("sql-trace",),
    "transaction": ("transactions",), "exception": ("exceptions",), "agent.caught-exceptions": ("exceptions",),
    "security": ("security-logs",), "authorization": ("security-logs",), "cache": ("cache",),
    "scheduled": ("scheduled",), "log": ("log-tail",), "mail": ("email",), "ai": ("ai",),
    "orm": ("sqlalchemy-statistics",), "agent.executors": ("java-agent",),
    "processes": ("side-effects",), "files": ("side-effects",),
}  # fmt: skip
PanelEnabled = Callable[[str], bool]
PoolSizes = Callable[[str], int | None]  # a data source's maximum pool size by the name its connections carry
SharedPools = Callable[[str], str | None]  # the pool class of a data source whose checkouts share one connection
Producing = Callable[[str], bool]  # whether this install's producer of a source can run now (its listener is armed)
DisabledReason = Callable[[str], str | None]  # why a source is disabled by configuration, distinct from unarmed

# RuntimeInsightsService.LOSS_HORIZON_SLACK_MILLIS: how long after the horizon a request may still have lost an event
LOSS_HORIZON_SLACK_MILLIS = 16
LEFT_OUT_BEFORE_LOSS = "started before events the journal evicted or cleared"  # RuntimeInsightsService constant

DEFAULT_AI_TOKEN_THRESHOLD = 8000  # AiUsageByRoute.DEFAULT_TOKEN_THRESHOLD


@dataclass(frozen=True)
class Snapshot:
    status: Mapping[str, Any]
    records: Mapping[str, tuple[dict[str, object], ...]]  # recorded sources only
    newest_at: int | None = None
    ai_token_threshold: int = DEFAULT_AI_TOKEN_THRESHOLD  # runtime_insights_ai_token_threshold, validated positive
    hidden: Mapping[str, tuple[str, ...]] = field(
        default_factory=dict[str, tuple[str, ...]]
    )  # source -> its off panels
    pool_sizes: PoolSizes | None = None  # ``InsightsSnapshot.poolSizes``
    shared_pools: SharedPools | None = None  # sharpit only: pools whose checkouts are one connection
    # enabled sources whose producer is not armed here: not recorded, though no setting says so
    unarmed: frozenset[str] = frozenset()
    disabled: Mapping[str, str] = field(default_factory=dict[str, str])
    loss_horizon: int | None = None  # the latest start of an evicted or cleared unit-of-work event; None while none
    clears: int = 0
    http_suspended: bool = False
    cleared_events: bool = False
    sql_capture_recorded: bool = True
    sql_capture_complete: bool = True
    open_transactions: tuple[dict[str, object], ...] = ()
    pools: Pools = Pools()  # ``poolFacts``
    open_connections: OpenConnections = OpenConnections()  # ``openConnections``: read before the journal
    # how many of a source's first records the journal kept only because they failed or were slow. A statistic over
    # ``records`` leaves them out; ``requests`` has none: every request that started after the loss horizon is retained.
    reserved: Mapping[str, int] = field(default_factory=dict[str, int])
    # the run's requests per route at the moment ``records`` was read; None while http is no evidence here
    route_totals: RouteTotalsSnapshot | None = None

    @cached_property
    def request_index(self) -> RequestIndex:
        """The http requests, projected once per snapshot however many kinds read them."""
        from sharpit.engine.collectors.insights.requests import RequestIndex  # noqa: PLC0415 - requests imports this

        return RequestIndex(self.records.get("http", ()), self.loss_horizon)

    @cached_property
    def orm_totals(self) -> dict[str, OrmTotals]:
        """Each request's ORM session totals by request id, summed once however many kinds read them."""
        from sharpit.engine.collectors.insights.orm_totals import totals_by_request  # noqa: PLC0415 - as above

        return totals_by_request(self)

    @cached_property
    def transaction_windows(self) -> dict[str, TransactionWindows]:
        """The transactions of each request that has one, by request id, placed once however many kinds read them."""
        from sharpit.engine.collectors.insights.transaction_windows import windows_by_request  # noqa: PLC0415 - as above

        return windows_by_request(self)

    @property
    def requests(self) -> tuple[Request, ...]:
        """The requests whose work was recorded; ``request_index.all_requests`` has the others that were kept."""
        return self.request_index.requests

    @property
    def ids_withheld(self) -> bool:
        """http events were recorded but none kept its request id (the exposure withheld them). A request left out
        before a loss kept its id, so it is not this."""
        index = self.request_index
        return not index.all_requests and not index.left_out and bool(self.records.get("http"))

    def journaled(self, source: str) -> bool:
        """BootUI ``records``: the journal records ``source`` (a source with its panel off is still journaled)."""
        return source in self.records or source in self.hidden

    def available(self, source: str) -> bool:
        """BootUI ``available`` = ``records && visible``: journaled and its panel enabled."""
        return source in self.records

    def pool_size(self, data_source: str) -> int | None:
        """``InsightsSnapshot.poolSize``: ``data_source``'s maximum pool size when known (positive, no failure)."""
        if self.pool_sizes is None:
            return None
        try:
            size = self.pool_sizes(data_source)
        except Exception:  # noqa: BLE001 - BootUI swallows a RuntimeException: the size is then unknown
            return None
        return size if size is not None and size > 0 else None

    def shared_pool(self, data_source: str) -> str | None:
        """The pool class of ``data_source`` when every checkout of it is one connection, else ``None``."""
        if self.shared_pools is None:
            return None
        try:
            return self.shared_pools(data_source)
        except Exception:  # noqa: BLE001 - as ``pool_size``: unknown is not shared
            return None

    @property
    def unsampled(self) -> int:
        """The requests that sampling left out: their routine work is in no record."""
        return int(self.status.get("unsampledRequests", 0))

    @property
    def first_request_is_cold(self) -> bool:
        """Whether each route's first retained request is the first it served in this run (``firstRequestIsCold``)."""
        return int(self.status.get("evictedEvents", 0)) == 0 and self.clears == 0

    def dropped(self, source: str) -> int:
        return int(self.status["dropped"].get(source, 0))


def hidden_panels(source: str, panel_enabled: PanelEnabled | None) -> tuple[str, ...]:
    """The panels owning ``source`` when none is enabled (BootUI ``visible`` false); empty when it is visible."""
    panels = SOURCE_PANELS.get(source, ())
    if panel_enabled is None or any(panel_enabled(p) for p in panels):
        return ()
    return panels


def project(
    journal: Any,
    ai_token_threshold: int = DEFAULT_AI_TOKEN_THRESHOLD,
    panel_enabled: PanelEnabled | None = None,
    producing: Producing | None = None,
    pool_sizes: PoolSizes | None = None,
    shared_pools: SharedPools | None = None,
    disabled_reason: DisabledReason | None = None,
) -> Snapshot:
    """Copy what the journal holds in one lock acquisition (``view``): the window and the coverage never tear.
    ``panel_enabled`` None: every panel is enabled. ``producing`` None: every produced source's producer can run."""
    enabled = JOURNAL_SOURCES if journal.sources is None else journal.sources
    enabled_produced = [s for s in JOURNAL_SOURCES if s in enabled and s in PRODUCED_SOURCES]
    produced = [s for s in enabled_produced if producing is None or producing(s)]
    disabled = {
        s: reason
        for s in enabled_produced
        if s not in produced and disabled_reason is not None and (reason := disabled_reason(s))
    }
    unarmed = frozenset(enabled_produced) - set(produced) - set(disabled)
    hidden = {s: off for s in produced if (off := hidden_panels(s, panel_enabled))}
    completeness: dict[str, int] = {}
    totals: list[RouteTotalsSnapshot] = []
    status, records, newest, horizon = journal.view(
        [s for s in produced if s not in hidden], completeness=completeness, totals=totals
    )
    # BootUI's journal refuses an event of a disabled source without counting it; sharpit's counts it, so it is left out
    dropped = {s: n for s, n in status["dropped"].items() if s in enabled or s not in JOURNAL_SOURCES}
    return Snapshot(
        {**status, "dropped": dropped, "droppedEvents": sum(dropped.values())},
        records,
        newest,
        ai_token_threshold,
        hidden,
        pool_sizes,
        shared_pools,
        unarmed,
        disabled,
        horizon,
        completeness["clears"],
        bool(completeness["httpSuspended"]),
        bool(completeness.get("clearedEvents", 0)),
        reserved={s: completeness.get(f"reserved:{s}", 0) for s in records},
        route_totals=totals[0] if "http" in records else None,
    )
