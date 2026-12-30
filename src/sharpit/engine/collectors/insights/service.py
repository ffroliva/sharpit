"""The Runtime Insights report over the journal (BootUI ``RuntimeInsightsService.java:1032-1126``).

The journal is copied once (``snapshot.project``) and every kind runs on the copy, so a slow kind never holds the
journal lock. Insight text is built only from journal fields, which are masked and literal-free at offer.
"""

from __future__ import annotations

import functools
import hashlib
import logging
from collections import Counter
from collections.abc import Callable, Sequence
from dataclasses import replace
from typing import TYPE_CHECKING, Any, NamedTuple, Protocol, cast

from sharpit.engine import sqla
from sharpit.engine.capture import outbound, transactions
from sharpit.engine.capture.route_totals import RouteTotalsSnapshot
from sharpit.engine.collectors.insights import listing, not_exercised
from sharpit.engine.collectors.insights import pool_sizing as sizing
from sharpit.engine.collectors.insights.finding import Evaluation, Finding
from sharpit.engine.collectors.insights.kinds import event_loop_blocking, pool_demand
from sharpit.engine.collectors.insights.registry import KINDS
from sharpit.engine.collectors.insights.requests import project_requests, unrecorded_open_transactions
from sharpit.engine.collectors.insights.snapshot import (
    DEFAULT_AI_TOKEN_THRESHOLD,
    LEFT_OUT_BEFORE_LOSS,
    DisabledReason,
    PanelEnabled,
    PoolSizes,
    Producing,
    SharedPools,
    Snapshot,
    project,
)
from sharpit.engine.collectors.insights.sqlcapture import NOT_RECORDED_SUFFIX, SQL_SOURCES, SWITCHED_OFF, SqlCapture
from sharpit.engine.collectors.insights.sqlcapture import UNREADABLE as SQL_CAPTURE_UNREADABLE
from sharpit.engine.collectors.insights.sqlcapture import for_context as sql_capture_for
from sharpit.engine.collectors.insights.text import UNDER_DEFAULT_FLOOR, counted, stable_hash
from sharpit.engine.sensors import gc_pauses
from sharpit.engine.spi import RouteInfo
from sharpit.engine.sqla import leases
from sharpit.engine.sqla.leases import OpenConnections, Pools

if TYPE_CHECKING:
    from sharpit.engine.context import SharpitContext

logger = logging.getLogger("sharpit")

DISABLED = "Runtime Insights reads the runtime journal, which is disabled: set SHARPIT_RUNTIME_JOURNAL_ENABLED=true."
NOT_IMPLEMENTED = "sharpit has not implemented this observation yet."
NOT_EVALUATED = "This observation could not be evaluated."
UNKNOWN_PREFIX = "No observation "
UNKNOWN_SUFFIX = " in this run's retained events: it may have been evicted or cleared."
UNCOUNTED_WITHHELD = "Some recorded work was not counted; the detail is withheld under METADATA_ONLY exposure."
TEXT_OMITTED = "The text of this observation is withheld under METADATA_ONLY exposure: counts, ids and statuses only."
EXPLANATION_OMITTED = "The explanation is withheld under METADATA_ONLY exposure."
MAX_EXEMPLARS, MAX_EVIDENCE_ROWS = 3, 20  # RuntimeInsightsService.MAX_EXEMPLARS, MAX_EVIDENCE_ROWS
MAX_EXERCISED_OWNERS = 1024  # RuntimeInsightsReportDto.MAX_EXERCISED_OWNERS

Row = dict[str, object]
Mask = Callable[[str], str | None]  # None: METADATA_ONLY shows no text
Details = dict[str, tuple[Row, Finding]]


class Observation(Protocol):
    @property
    def kind(self) -> str: ...
    @property
    def title(self) -> str: ...
    @property
    def minimum_tier(self) -> str: ...
    @property
    def reads(self) -> frozenset[str]: ...
    @property
    def optional_reads(self) -> frozenset[str]: ...

    @property
    def evaluate(self) -> Callable[[Snapshot], Evaluation] | None: ...  # None while a kind is a stub


def id_of(kind: str, key: str) -> str:
    return f"{kind}:{stable_hash(key)}"


def owner_digest(owner: str) -> str:
    """SHA-256 digest of a masked route owner (``RuntimeInsightsService.ownerDigest``)."""
    return hashlib.sha256(f"owner:{owner}".encode()).hexdigest()


def _not_recorded(source: str) -> str:
    return f"The runtime journal does not record the {source} source (SHARPIT_RUNTIME_JOURNAL_SOURCES)."


def _not_armed(source: str) -> str:
    """The setting enables ``source`` but its listener is off, so no setting is wrong (sharpit only)."""
    return (
        f"The {source} source is enabled in the runtime journal, but its listener is not armed here "
        "(SQLAlchemy is not imported or its listeners are suspended): nothing is recorded."
    )


def _panels_label(panels: Sequence[str]) -> str:
    """``The sql-trace panel`` / ``The a, b and c panels`` (``RuntimeInsightsService.panelsLabel``)."""
    if len(panels) == 1:
        return f"The {panels[0]} panel"
    return f"The {', '.join(panels[:-1])} and {panels[-1]} panels"


def _verb(panels: Sequence[str]) -> str:
    return "is" if len(panels) == 1 else "are"


def _missing(snapshot: Snapshot, source: str) -> str:
    """Why a required source is absent (``missingSource``): disabled, unarmed, not journaled, or hidden panel."""
    if reason := snapshot.disabled.get(source):
        return reason
    if source in snapshot.unarmed:
        return _not_armed(source)
    if not snapshot.journaled(source):
        return _not_recorded(source)
    panels = snapshot.hidden[source]
    return f"{_panels_label(panels)}, whose evidence this reads, {_verb(panels)} disabled."


def _requests_hidden(observation: Observation, snapshot: Snapshot) -> str | None:
    """``missingSource``'s last rule (v2.3.0 :1362-1368): the http panel is off, so no request is visible to a kind
    that examines requests."""
    if not getattr(observation, "uses_requests", True) or not (panels := snapshot.hidden.get("http")):
        return None
    return f"{_panels_label(panels)} {_verb(panels)} disabled, so its unit-of-work evidence cannot be evaluated."


def _inapplicable(observation: Observation, snapshot: Snapshot) -> str | None:
    """Why the kind cannot run, in order: a fixed framework reason, a missing source, hidden requests, then BootUI's
    ``Observation.notApplicable``; else ``None``. A kind without the fixed reason or the gate skips that step."""
    if fixed := getattr(observation, "not_applicable_reason", None):
        return fixed
    missing = next((s for s in sorted(observation.reads) if not snapshot.available(s)), None)
    if missing is not None:
        return _missing(snapshot, missing)
    if (hidden := _requests_hidden(observation, snapshot)) is not None:
        return hidden
    gate = getattr(observation, "not_applicable", None)
    return gate(snapshot) if gate else None


def _check(observation: Observation, status: str, eligible: int, findings: int, reason: str | None) -> Row:
    return {
        "kind": observation.kind, "title": observation.title, "status": status, "eligibleRequests": eligible,
        "findings": findings, "reason": reason,
    }  # fmt: skip


def _partial(observation: Observation, snapshot: Snapshot) -> str | None:
    sources = observation.reads | {s for s in observation.optional_reads if snapshot.available(s)}
    sources |= getattr(observation, "reads_when_dropped", frozenset())
    dropped = sum(snapshot.dropped(source) for source in sources)
    if not dropped:
        return None
    return (
        f"The journal dropped {dropped} events this observation reads, so its findings are incomplete: "
        "a dropped event can hide a finding, or make one appear."
    )


def _unseen(observation: Observation, snapshot: Snapshot) -> list[str]:
    unseen: list[str] = []
    for source in sorted(observation.optional_reads):
        if panels := snapshot.hidden.get(source):
            unseen.append(f"{_panels_label(panels)} {_verb(panels)} disabled, so its evidence is not counted.")
        elif reason := snapshot.disabled.get(source):
            unseen.append(f"Without the {source} source ({reason.rstrip('.')}), its evidence is not counted.")
        elif source in snapshot.unarmed:
            unseen.append(
                f"Without the {source} source, whose listener is not armed here, its evidence is not counted."
            )
        elif not snapshot.journaled(source):
            unseen.append(
                f"Without the {source} source, which the runtime journal does not record, its evidence is not counted."
            )
    return unseen


def _row_status(sufficient: bool, partial: str | None) -> str:
    if not sufficient:
        return "INSUFFICIENT"
    return "OBSERVED" if partial is None else "PARTIAL"


def _check_status(worked: bool, partial: str | None) -> str:
    if not worked:
        return "INSUFFICIENT"
    return "EVALUATED" if partial is None else "PARTIAL"


def _ids(ids: Sequence[str], mask: Mask) -> list[str]:
    """Ids are metadata: METADATA_ONLY (``None``) keeps them, any other mask answer, even "", replaces them."""
    return [i if (m := mask(i)) is None else m for i in ids]


def _mask_constants_once(observation: Observation, mask: Mask) -> Mask:
    """``mask`` for the findings of one kind in one report: its fixed advice, repeated for each route, is masked once.
    Any other text may hold something of the host, so none is kept and each is masked."""
    constant: frozenset[str] = getattr(observation, "constant_texts", frozenset())
    once = functools.cache(mask)
    return lambda text: once(text) if text in constant else mask(text)


def _row(
    observation: Observation, found: Any, partial: str | None, unseen: list[str], mask: Mask
) -> tuple[Row, Finding]:
    finding = listing.apply(observation.kind, found)
    status = _row_status(finding.sufficient, partial)
    hidden = mask("") is None  # METADATA_ONLY: every text is withheld, and the row says so
    own = [] if hidden else [t for t in map(mask, finding.limitations) if t is not None]
    own += [TEXT_OMITTED, *(t for t in finding.limitations if t == UNDER_DEFAULT_FLOOR)] if hidden else []
    return {
        "id": id_of(observation.kind, finding.key), "kind": observation.kind, "subject": mask(finding.subject) or "",
        "status": status, "sentence": mask(finding.sentence) or "", "eligible": finding.eligible,
        "affected": finding.affected,
        "minimumTier": finding.tier or observation.minimum_tier,
        "whatToCheck": [t for t in map(mask, finding.what_to_check) if t is not None],
        "exemplarRequestIds": _ids(finding.exemplar_request_ids[:MAX_EXEMPLARS], mask),
        "evidenceRows": min(MAX_EVIDENCE_ROWS, len(finding.rows)),
        "limitations": [*own, *unseen, *([partial] if partial else [])],
        "listed": finding.listed, "unlistedReason": finding.unlisted,
    }, finding  # fmt: skip


def _link(snapshot: Snapshot, event: Row) -> int:
    """``InsightsSnapshot.java:171-220``: a request or execution id links by itself, a trace id only to an owner."""
    if event.get("requestId"):
        return 0
    if event.get("executionId"):
        return 1
    return 2 if snapshot.request_index.owner(event) is not None else 3


def _coverage(snapshot: Snapshot) -> list[Row]:
    rows: list[Row] = []
    index = snapshot.request_index
    for source, retained in snapshot.records.items():
        # InsightsSnapshot.of reads the visible entries; with nothing left out they are all of them
        events = [e for e in retained if not index.left_out_event(e)] if index.left_out else list(retained)
        if not events:
            continue
        linked = [_link(snapshot, event) for event in events]
        rows.append({
            "source": source, "events": len(events), "byRequestId": linked.count(0), "byExecutionId": linked.count(1),
            "byTraceId": linked.count(2), "unlinked": linked.count(3), "dropped": snapshot.dropped(source),
        })  # fmt: skip
    return rows


def _capture_interrupted(snapshot: Snapshot) -> bool:
    """Whether capture is paused, request capture is not armed, or any event was lost or cleared (BootUI
    ``captureInterrupted``)."""
    status = snapshot.status
    return bool(
        snapshot.http_suspended
        or "http" in snapshot.unarmed
        or snapshot.loss_horizon is not None
        or snapshot.cleared_events
        or int(status["evictedEvents"]) > 0
        or int(status["droppedEvents"]) > 0
    )


def _window(snapshot: Snapshot) -> Row:
    status, left_out = snapshot.status, snapshot.request_index.left_out
    return {
        "runId": status["runId"], "firstEventAt": status["oldestRetainedAt"], "lastEventAt": snapshot.newest_at,
        "retainedEvents": status["retainedEvents"], "requests": len(snapshot.records.get("http", ())) - left_out,
        "evictedEvents": status["evictedEvents"], "droppedEvents": status["droppedEvents"],
        "recordingClears": snapshot.clears, "captureInterrupted": _capture_interrupted(snapshot),
        "unsampledRequests": None,  # ``report`` counts them
    }  # fmt: skip


def _unsampled_reason(unsampled: int | None, totals: RouteTotalsSnapshot | None) -> str | None:
    if unsampled is None:
        return (
            "How many requests the request sampling did not select is not known: the observations may lack the "
            "evidence of some."
        )
    if not unsampled or totals is None:
        return None
    requests = counted(sum(row.requests for row in totals.routes), "request")
    return (
        f"Request sampling did not select {unsampled} of {requests}: one that failed, was slow or was cancelled, or "
        "that has a recorded failed or slow statement, transaction, connection or AI call, a started process or a "
        "security finding, keeps its event and is in `requests`, any other only counts for its route, so the "
        "observations may lack their evidence."
    )


def _exercised_owner_counts(snapshot: Snapshot, totals: RouteTotalsSnapshot | None, mask: Mask) -> dict[str, int]:
    """SHA-256 digests of masked exercised routes mapped to their requests, each route masked once: those of the whole
    run where ``totals`` counts the route, else the retained ones. A redirect (``/a/`` to ``/a``) carries the label of
    its target without having matched it, so it adds nothing to a route the run counts, stored or evicted.

    Fails closed to ``{}`` under METADATA_ONLY exposure or when distinct digests exceed ``MAX_EXERCISED_OWNERS``.
    BootUI also counts a transaction that is read-only or did ORM work: the capture records neither, so none qualifies.
    """
    if mask("") is None:
        return {}
    run = Counter[str]()
    for row in totals.routes if totals is not None else ():
        # an empty template names no route; no request: one that crossed the last clear named it
        if row.requests and row.route and not row.route.endswith(" "):
            run[row.route] += row.requests  # two routes can be masked to one label
    counts: dict[str, int] = {}
    for route, requests in {**Counter(request.route for request in snapshot.request_index.all_requests), **run}.items():
        owner = mask(route) if route.strip() else None
        if not owner or not owner.strip():
            continue
        digest = owner_digest(owner)
        counts[digest] = counts.get(digest, 0) + requests  # two routes can mask to one owner
        if len(counts) > MAX_EXERCISED_OWNERS:
            return {}
    return dict(sorted(counts.items()))


def _left_out(units: int) -> str | None:
    """``leftOutBeforeLoss``: the requests left out because they started before an event the journal lost."""
    if not units:
        return None
    one = units == 1
    return (
        f"{counted(units, 'request or execution', 'requests or executions')} {LEFT_OUT_BEFORE_LOSS}, so "
        f"{'it is left out: some of its' if one else 'they are left out: some of their'} events may be missing."
    )


def _left_out_reasons(observation: Observation, snapshot: Snapshot) -> list[str]:
    left_out = _left_out(snapshot.request_index.left_out) if getattr(observation, "uses_requests", True) else None
    return [left_out] if left_out else []


def _limitations(snapshot: Snapshot) -> list[str]:
    evicted = int(snapshot.status["evictedEvents"])
    limitations: list[str] = []
    if evicted:
        limitations.append(
            f"The journal evicted {counted(evicted, 'older event')}, so requests before the oldest retained event "
            "are not projected."
        )
    if left_out := _left_out(snapshot.request_index.left_out):
        limitations.append(left_out)
    return limitations


def _report(
    available: bool, reason: str | None, window: Row | None, coverage: list[Row], checks: list[Row],
    observations: list[Row], limitations: list[str],
) -> Row:  # fmt: skip
    return {
        "available": available, "unavailableReason": reason, "window": window, "coverage": coverage,
        "checks": checks, "observations": observations, "limitations": limitations, "notExercised": [],
        "notExercisedOmitted": 0, "exercisedOwnerCounts": {},
    }  # fmt: skip


class PoolLookups(NamedTuple):
    """What the registered engines say of a pool, by its data source name."""

    size: PoolSizes | None = None  # None: no pool size is known (``RuntimeInsightsService.setPoolSizes``)
    shared: SharedPools | None = None  # None: no pool is known to share its connection


def _checkout_capture(snapshot: Snapshot, capture: SqlCapture, paused: bool) -> sizing.Capture:
    """``evaluateCapture``: why no checkout is recorded now, else what the capture misses. What a setting switched off
    comes before a pause: resuming would not record it."""
    if capture.reason in SWITCHED_OFF:
        return sizing.Capture(capture.reason)
    if paused and "connection" not in snapshot.hidden:
        return sizing.Capture(paused=True)
    if not capture.recorded:
        return sizing.Capture(capture.reason)
    if not snapshot.available("connection"):
        return sizing.Capture(_missing(snapshot, "connection"))
    return sizing.Capture(limitation=capture.limitation)


class InsightsService:
    def __init__(
        self,
        journal: Any,
        observations: Sequence[Observation] | None = None,
        ai_token_threshold: int = DEFAULT_AI_TOKEN_THRESHOLD,
        panel_enabled: PanelEnabled | None = None,
        sql_capture: Callable[[], SqlCapture] | None = None,
        producing: Producing | None = None,
        pool_lookups: PoolLookups | None = None,
        declared_routes: Callable[[], Sequence[RouteInfo] | None] | None = None,
        disabled_reason: DisabledReason | None = None,
        open_transactions: Callable[[], tuple[dict[str, object], ...]] | None = None,
        open_connections: Callable[[], OpenConnections] | None = None,
        pool_facts: Callable[[], Pools] | None = None,
        pool_names: Callable[[], Sequence[str] | None] | None = None,
    ) -> None:
        self.journal = journal
        self.declared_routes = declared_routes
        self.pool_lookups = pool_lookups or PoolLookups()
        self.producing = producing  # None: every produced source's producer can run
        self.disabled_reason = disabled_reason
        self.open_transactions = open_transactions
        self.open_connections = open_connections or OpenConnections  # default: none is known to be open
        self.pool_facts = pool_facts or Pools  # default: no pool is known
        self.pool_names = pool_names  # the registered pools by data source name; None: no pool library
        self.sql_capture = sql_capture or SqlCapture.capturing  # RuntimeInsightsService.sqlCapture, default capturing
        self.panel_enabled = panel_enabled  # None: every panel counts as enabled
        # BootUI rejects a non-positive threshold at startup; sharpit takes the default (settings fail-safe)
        self.ai_token_threshold = ai_token_threshold if ai_token_threshold >= 1 else DEFAULT_AI_TOKEN_THRESHOLD
        self.observations: Sequence[Observation] = KINDS if observations is None else observations
        masker = getattr(journal, "masker", None)
        self._mask: Mask = masker.mask_text if masker else str

    def report(self) -> Row:
        report, _, snapshot = self._build()
        if snapshot is None:
            return report
        limitations = cast("list[str]", report["limitations"])
        totals = snapshot.route_totals
        unsampled = self._unsampled(totals)
        cast("Row", report["window"])["unsampledRequests"] = unsampled
        if reason := _unsampled_reason(unsampled, totals):
            limitations.append(reason)
        report["exercisedOwnerCounts"] = _exercised_owner_counts(snapshot, totals, self._mask)
        if self.declared_routes is not None:
            missing = not_exercised.list_for(
                snapshot,
                self.declared_routes,
                limitations,
                metadata_only=self._mask("") is None,
            )
            shown = sorted({self._mask(label) or "" for label in missing})  # masked first: two secrets are one label
            report["notExercised"] = shown[:100]  # RuntimeInsightsReportDto.MAX_NOT_EXERCISED
            report["notExercisedOmitted"] = max(0, len(shown) - 100)
        return report

    def _unsampled(self, totals: RouteTotalsSnapshot | None) -> int | None:
        """The requests the sampler did not select, those kept for how they ended included; ``None`` when that is not
        known: a route beyond the counted ones does not say how many of its requests were sampled."""
        if self.journal.sampler is not None and (totals is None or totals.overflow):
            return None
        return sum(row.requests - row.sampled for row in totals.routes) if totals is not None else 0

    def insight(self, observation_id: str) -> Row:
        """One observation with its evidence (``RuntimeInsightsService.insight``): at most 20 masked rows."""
        if self.journal is None:
            return _detail(False, DISABLED, None, [], [], 0)
        kind, sep, _ = observation_id.partition(":")
        matching = [obs for obs in self.observations if obs.kind == kind] if sep else []
        found: tuple[Row, Finding] | None = None
        if matching:
            snapshot, capture = self._snapshot()
            for obs in matching:
                _, rows = self._evaluate(obs, snapshot, capture)
                for row, finding in rows:
                    if row["id"] == observation_id:
                        found = (row, finding)
        if found is None:
            return _detail(False, f"{UNKNOWN_PREFIX}{observation_id}{UNKNOWN_SUFFIX}", None, [], [], 0)
        row, finding = found
        shown = (
            []
            if self._mask("") is None
            else [[self._mask(c) or "" for c in r] for r in finding.rows[:MAX_EVIDENCE_ROWS]]
        )
        return _detail(True, None, row, finding.columns, shown, len(finding.rows) - len(shown))

    def pool_sizing(self) -> Row:
        """``PoolSizingRecommendationService.report``: what the recorded checkouts say about each registered pool."""
        names = self.pool_names() if self.pool_names is not None else None
        if self.journal is None:
            snapshot, state = Snapshot({}, {}, pools=self._pools()), sizing.Capture(DISABLED)
        else:
            before = self._recording()
            snapshot, capture = self._snapshot()
            state = _checkout_capture(snapshot, capture, self._paused())
            if state.inactive_reason is None and self._recording() != before:
                state = sizing.Capture(sizing.CHANGED)
        report = sizing.sizing_report(
            snapshot,
            names,
            replace(state, withheld=self._mask("") is None),
            insights_available=self.journal is not None
            and (self.panel_enabled is None or self.panel_enabled("runtime-insights")),
            observation_id=id_of(pool_demand.KIND, pool_demand.SUBJECT),
        )
        for pool in cast("list[Row]", report["pools"]):  # an explanation can name a route; every other text is fixed
            if (explanation := self._mask(str(pool["explanation"]))) is None:
                cast("list[str]", pool["limitations"]).append(EXPLANATION_OMITTED)
            pool["explanation"] = explanation
        return report

    def _recording(self) -> tuple[int, bool]:
        """``RuntimeJournal.pollingBoundary``: it changes when the recording is cleared, paused or resumed."""
        completeness: dict[str, int] = {}
        self.journal.view((), completeness=completeness)
        return completeness["clears"], self._paused()

    def _paused(self) -> bool:
        sources = self.journal.sources
        return (sources is None or "connection" in sources) and not self.journal.accepts("connection")

    def _build(self) -> tuple[Row, Details, Snapshot | None]:
        if self.journal is None:
            return _report(False, DISABLED, None, [], [], [], []), {}, None
        snapshot, capture = self._snapshot()
        checks: list[Row] = []
        found: list[tuple[Row, Finding]] = []
        for observation in self.observations:
            check, rows = self._evaluate(observation, snapshot, capture)
            checks.append(check)
            found += rows
        found.sort(
            key=lambda pair: (pair[0]["status"] == "INSUFFICIENT", -int(str(pair[0]["affected"])), str(pair[0]["id"]))
        )
        rows = [row for row, _ in found]
        return (
            _report(
                True,
                None,
                _window(snapshot),
                _coverage(snapshot),
                checks,
                rows,
                _limitations(snapshot),
            ),
            {str(row["id"]): (row, finding) for row, finding in found},
            snapshot,
        )

    def _snapshot(self) -> tuple[Snapshot, SqlCapture]:
        open_tx = self.open_transactions() if self.open_transactions is not None else ()
        open_connections = self.open_connections()  # before the journal: a lease that ends in between is in both
        snapshot = project(
            self.journal,
            self.ai_token_threshold,
            self.panel_enabled,
            self.producing,
            self.pool_lookups.size,
            self.pool_lookups.shared,
            self.disabled_reason,
        )
        # after the journal: a pool that fills in between then reads as full, never as proof that nobody waited
        pools = self._pools()
        capture = self._capture()
        tx_records = snapshot.records.get("transaction")
        deduped_open = _masked_open_transactions(self.journal, tx_records, open_tx) if tx_records is not None else ()
        read = cast(  # pyright: ignore[reportUnnecessaryCast]
            "Snapshot",
            replace(
                snapshot,
                open_connections=open_connections,
                pools=pools,
                sql_capture_recorded=capture.recorded,
                sql_capture_complete=capture.recorded and capture.reason is None,
                open_transactions=deduped_open,
            ),
        )
        return read, capture

    def _pools(self) -> Pools:
        """The pools are the host's objects: when one cannot be read, every wait is unknown and the report goes on."""
        try:
            return self.pool_facts()
        except Exception as error:  # noqa: BLE001 - the report never fails over this question
            logger.debug("the connection pools could not be read (%s)", type(error).__name__)
            return Pools()

    def _capture(self) -> SqlCapture:
        """RuntimeInsightsService.sqlCapture: asked once per report; null is capturing, a failure is not recorded."""
        try:
            return self.sql_capture() or SqlCapture.capturing()
        except Exception as error:  # noqa: BLE001 - the report never fails over this question
            return SqlCapture.not_recorded(SQL_CAPTURE_UNREADABLE.format(type(error).__name__))

    def _evaluate(
        self, observation: Observation, snapshot: Snapshot, capture: SqlCapture
    ) -> tuple[Row, list[tuple[Row, Finding]]]:
        if (reason := _inapplicable(observation, snapshot)) is not None:
            return _check(observation, "NOT_APPLICABLE", 0, 0, reason), []
        evaluate = observation.evaluate
        if evaluate is None:
            return _check(observation, "NOT_APPLICABLE", 0, 0, NOT_IMPLEMENTED), []
        required = _required_sql(observation, snapshot)
        if not capture.recorded and required and not _has_retained_sql(required, snapshot):
            return _check(observation, "UNAVAILABLE", 0, 0, capture.reason), []
        partial, unseen = _partial(observation, snapshot), _unseen(observation, snapshot)
        caveat = _sql_capture_caveat(observation, snapshot, capture)
        if caveat:
            unseen.append(caveat)
        try:
            evaluation: Evaluation = evaluate(snapshot)
        except Exception:  # noqa: BLE001 - a kind never crashes the host or the other kinds
            logger.debug("insights kind %s could not be evaluated", observation.kind)  # the id only, never the error
            return _check(observation, "UNAVAILABLE", 0, 0, NOT_EVALUATED), []
        reasons = _lead_reasons(partial, unseen)
        if evaluation.uncounted:
            reasons.append(
                self._mask(evaluation.uncounted) or UNCOUNTED_WITHHELD
            )  # masked away: still say work went uncounted
        reasons += _left_out_reasons(observation, snapshot)  # what it did not judge: empty is not "nothing found"
        if not evaluation.worked:
            reasons.insert(0, "No eligible work was recorded for this check.")
        status = _check_status(evaluation.worked, partial)
        reason = " ".join(r for r in reasons if r) or None
        check = _check(observation, status, evaluation.eligible, len(evaluation.findings), reason)
        mask = _mask_constants_once(observation, self._mask)
        return check, [_row(observation, f, partial, unseen, mask) for f in evaluation.findings]


def _masked_open_transactions(
    journal: Any,
    tx_records: tuple[dict[str, object], ...],
    open_tx: tuple[dict[str, object], ...],
) -> tuple[dict[str, object], ...]:
    """Mask open transaction stubs via the journal and drop any that already completed before ``project()``."""
    if not open_tx:
        return ()
    mask_events = getattr(journal, "masked_events", None)
    masked = (
        cast("tuple[dict[str, object], ...]", mask_events("transaction", open_tx)) if callable(mask_events) else open_tx
    )
    return unrecorded_open_transactions(tx_records, masked)


def _required_sql(observation: Observation, snapshot: Snapshot) -> frozenset[str]:
    """The SQL sources the check cannot do without: ``event-loop-blocking`` has SQL alone to judge while no outbound
    HTTP call is recorded (``sqlOnlyEventLoop``)."""
    if observation.kind == event_loop_blocking.KIND and not snapshot.available(outbound.SOURCE):
        return frozenset({"sql"})
    return observation.reads & SQL_SOURCES


def _has_retained_sql(required: frozenset[str], snapshot: Snapshot) -> bool:
    """Whether any retained request has a child of one of these SQL/connection sources."""
    sources = tuple(source for source in ("sql", "connection") if source in required)
    return any(any(request.children[s] for s in sources) for request in project_requests(snapshot, *sources))


def _lead_reasons(partial: str | None, unseen: list[str]) -> list[str]:
    """What the check could not judge: ``partial`` first when events were dropped, followed by ``unseen``."""
    return [partial, *unseen] if partial else list(unseen)


def _sql_capture_caveat(observation: Observation, snapshot: Snapshot, capture: SqlCapture) -> str | None:
    """The SQL-capture caveat for a read of SQL (required or optional) while a SQL source is enabled and producing for
    the journal (BootUI ``snapshot.records``: the source is on, not that statements exist), else None."""
    if capture.reason is None or not any(snapshot.journaled(s) for s in SQL_SOURCES):
        return None
    if not (observation.reads | observation.optional_reads) & SQL_SOURCES:
        return None
    return capture.reason if capture.recorded else capture.reason + NOT_RECORDED_SUFFIX


def _detail(
    available: bool,
    reason: str | None,
    observation: Row | None,
    columns: list[str],
    rows: list[list[str]],
    truncated: int,
) -> Row:
    return {
        "available": available, "unavailableReason": reason, "observation": observation, "columns": list(columns),
        "rows": [{"cells": cells} for cells in rows], "truncated": truncated,
    }  # fmt: skip


def _gc_unavailable(ctx: SharpitContext) -> str | None:
    pauses = ctx.capture.gc_pauses
    if pauses is None or pauses.measuring():  # None: the journal takes no request, which is that source's reason
        return None
    return gc_pauses.NOT_ASSESSED if gc_pauses.free_threaded() else gc_pauses.NOT_MEASURED


def _producing(ctx: SharpitContext, panel_enabled: Callable[[str], bool], source: str) -> bool:
    """A source whose listener is not armed here is not recorded, however enabled."""
    if source == "http":  # a too-late install added no capture middleware: no request is recorded
        return not getattr(ctx.capture.wiring, "capture_too_late", False)
    if source == "transaction":
        return not panel_enabled("transactions") or transactions.following(ctx)
    if source == "orm":
        return sqla.following_sessions(ctx)
    if source == gc_pauses.SOURCE:
        return _gc_unavailable(ctx) is None
    if source == outbound.SOURCE:
        return outbound.observing(ctx)
    # no recorder (capture or its panel off): the SQL-capture state already says why, as it does for ``sql``
    return source != "connection" or ctx.capture.sql_trace is None or sqla.following_connections(ctx)


def _pool_names(ctx: SharpitContext) -> list[str] | None:
    """The data source name of each registered pool; None: SQLAlchemy is not there."""
    if sqla.sqlalchemy_module() is None:
        return None
    registry = ctx.capture.engine_registry
    if registry is None:
        return []
    # an engine made by ``execution_options()`` shares its parent's pool, and so its name
    return list(dict.fromkeys(registry.name_of_pool(engine.pool) or name for name, engine in registry.engines()))


def insights_service(ctx: SharpitContext) -> InsightsService:
    """The install's service over its journal, shared by the routes and the tools (a test seeds it through ``lazy``)."""
    threshold = ctx.settings.runtime_insights_ai_token_threshold

    def panel_enabled(panel_id: str) -> bool:  # settings only: a panel sharpit has not shipped yet is not "disabled"
        panel = ctx.settings.panels.get(panel_id)
        return panel is None or panel.enabled

    def producing(source: str) -> bool:
        return _producing(ctx, panel_enabled, source)

    def pool_size(name: str) -> int | None:  # ``DataSourcePoolSizes``: the registered engine of that display name
        registry = ctx.capture.engine_registry
        return None if registry is None else registry.pool_size_of(name)

    def shared_pool(name: str) -> str | None:
        registry = ctx.capture.engine_registry
        return None if registry is None else registry.shared_pool_of(name)

    def disabled_reason(source: str) -> str | None:
        if source == "transaction" and not ctx.settings.transactions_enabled:
            return "Transactions are disabled via SHARPIT_TRANSACTIONS_ENABLED=false."
        if source == gc_pauses.SOURCE:
            return _gc_unavailable(ctx)
        return sqla.sessions_unavailable_reason(ctx) if source == "orm" else None

    def open_transactions() -> tuple[dict[str, object], ...]:
        recorder = ctx.capture.transactions
        return recorder.open_journal_events() if isinstance(recorder, transactions.TransactionRecorder) else ()

    return ctx.lazy(
        "runtime-insights",
        lambda: InsightsService(
            ctx.capture.journal,
            None,
            threshold,
            panel_enabled,
            lambda: sql_capture_for(ctx),
            producing,
            PoolLookups(pool_size, shared_pool),
            ctx.introspector.routes,
            disabled_reason,
            open_transactions,
            lambda: leases.open_connections(ctx),
            lambda: leases.pool_facts(ctx),
            lambda: _pool_names(ctx),
        ),
    )
