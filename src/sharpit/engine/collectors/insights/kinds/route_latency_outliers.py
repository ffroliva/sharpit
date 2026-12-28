"""``route-latency-outliers``: BootUI ``E/insights/RouteLatencyOutliers.java``."""

from __future__ import annotations

from collections import defaultdict
from collections.abc import Callable
from dataclasses import dataclass, field

from sharpit.engine.collectors.insights.finding import Evaluation, Finding
from sharpit.engine.collectors.insights.requests import Request, project_requests
from sharpit.engine.collectors.insights.snapshot import Snapshot
from sharpit.engine.collectors.insights.sql_readability import read_statement
from sharpit.engine.collectors.insights.text import counted, millis
from sharpit.engine.sqltext import MASK

KIND = "route-latency-outliers"
TITLE = "Slow route outliers vs. baseline"
MINIMUM_TIER = "REQUEST_ID"
UNKNOWN = "unknown"  # a cell whose value was not measured
READS: frozenset[str] = frozenset({"http"})
OPTIONAL_READS: frozenset[str] = frozenset({"sql", "connection", "cache", "rest-client", "orm"})
IMPLEMENTED = True

MIN_WARM_REQUESTS = 5
MIN_PRELIMINARY_WARM_REQUESTS = 2
MIN_OUTLIER_MULTIPLIER = 4
MIN_OUTLIER_DELTA_NANOS = 100_000_000
MAX_DISTINGUISHING_SQL_SHAPES = 5
MAX_OUTLIER_CANDIDATES = 3
MIN_UNATTRIBUTED_GAP_NANOS = 50_000_000
COLUMNS = ["Dimension", "Outlier", "Baseline", "Delta"]
CHECKS = [
    "Open the outlier request in Live Activity to inspect its timeline and the Compared with baseline request card.",
    "Compare the distinguishing SQL shapes, cache misses, and outbound calls between the outlier and the "
    "baseline request.",
]
# BootUI's texts count the connection wait as recorded; here it is not measured, so it is a possible cause
POOL_WAIT = "A wait for a pooled connection is not measured and can be part of it (see `pool-demand`)."
UNATTRIBUTED_CHECK = (
    f"Most of the latency gap is outside recorded SQL and HTTP client calls. {POOL_WAIT} Also check handler CPU work "
    "(such as password hashing or serialization) and unrecorded I/O."
)
UNATTRIBUTED_CHECK_NO_HTTP = (
    f"Most of the latency gap is outside recorded SQL. {POOL_WAIT} Also check handler CPU work (such as password "
    "hashing or serialization), outbound HTTP calls, and other unrecorded I/O."
)


@dataclass
class _Metrics:
    sql_executions: int = 0
    sql_nanos: int = 0
    unverified_sql: bool = False
    sql_shapes: dict[str, list[int]] = field(default_factory=dict[str, list[int]])
    sql_display_shapes: dict[str, str] = field(default_factory=dict[str, str])
    connection: bool = False
    connection_wait: int = 0
    cache: bool = False
    cache_hits: int = 0
    cache_misses: int = 0
    rest_calls: int = 0
    rest_nanos: int = 0
    ai_nanos: int = 0
    messaging_nanos: int = 0
    orm: bool = False
    orm_flushes: int = 0
    orm_auto_flushes: int = 0
    orm_unknown_flushes: int = 0
    orm_incomplete: bool = False  # a session does not know its statements or its flush time
    orm_flush_nanos: int = 0
    orm_statement_nanos: int = 0
    orm_entities_measured: bool = False
    orm_entities_unmeasured: bool = False
    orm_entities_bound: bool = False  # the peak is at least orm_max_entities
    orm_max_entities: int = 0

    @classmethod
    def of(cls, request: Request) -> _Metrics:
        result = cls()
        for source, add in _METRIC_ADDITIONS.items():
            for event in request.children.get(source, ()):
                add(result, event)
        return result


def _is_sql_write(event: dict[str, object]) -> bool:
    if event.get("failed") is True or event.get("provenance") not in {"EXECUTION", "PREPARATION"}:
        return False
    text = event.get("sql")
    # by verb, not by table: a quoted table name is masked. The journal holds the lexer's shape under every exposure
    # (no literal, no comment), so ";" separates statements
    return isinstance(text, str) and any(read_statement(part).is_write for part in text.split(";"))


def _add_sql(result: _Metrics, event: dict[str, object]) -> None:
    if event.get("provenance") != "EXECUTION":
        result.unverified_sql = True
        return
    duration = max(0, _integer(event.get("durationNanos")))
    result.sql_executions += 1
    result.sql_nanos += duration
    text = event.get("sql")
    if isinstance(text, str) and text.strip():
        display_shape = read_statement(text).normalized
        shape = display_shape.casefold()
        if shape:
            result.sql_display_shapes.setdefault(shape, display_shape)
            tally = result.sql_shapes.setdefault(shape, [0, 0])
            tally[0] += 1
            tally[1] += duration


def _add_connection(result: _Metrics, event: dict[str, object]) -> None:
    result.connection = True
    result.connection_wait += max(0, _integer(event.get("waitNanos")))


def _add_cache(result: _Metrics, event: dict[str, object]) -> None:
    result.cache = True
    operation = event.get("operation")
    result.cache_hits += isinstance(operation, str) and operation.upper() == "HIT"
    result.cache_misses += isinstance(operation, str) and operation.upper() == "MISS"


def _add_rest(result: _Metrics, event: dict[str, object]) -> None:
    result.rest_calls += 1
    result.rest_nanos += max(0, _integer(event.get("durationNanos")))


def _add_ai(result: _Metrics, event: dict[str, object]) -> None:
    result.ai_nanos += max(0, _integer(event.get("durationNanos")))


def _add_messaging(result: _Metrics, event: dict[str, object]) -> None:
    result.messaging_nanos += max(0, _integer(event.get("durationNanos")))


def _add_orm(result: _Metrics, event: dict[str, object]) -> None:
    result.orm = True
    result.orm_flushes += _integer(event.get("flushes"))
    result.orm_auto_flushes += _integer(event.get("partialFlushes"))
    result.orm_unknown_flushes += _integer(event.get("unknownFlushes"))
    result.orm_incomplete |= event.get("statementsIncomplete") is True
    for nanos in ("flushNanos", "partialFlushNanos", "unknownFlushNanos"):
        result.orm_flush_nanos += max(0, _integer(event.get(nanos)))
    result.orm_statement_nanos += max(0, _integer(event.get("statementNanos")))
    entities = _integer(event.get("entitiesInContext"), -1)
    if entities >= 0:
        result.orm_entities_measured = True
        result.orm_max_entities = max(result.orm_max_entities, entities)
        result.orm_entities_bound |= event.get("entitiesLowerBound") is True
    else:
        result.orm_entities_unmeasured = True


_METRIC_ADDITIONS: dict[str, Callable[[_Metrics, dict[str, object]], None]] = {
    "sql": _add_sql,
    "connection": _add_connection,
    "cache": _add_cache,
    "rest-client": _add_rest,
    "ai": _add_ai,
    "messaging": _add_messaging,
    "orm": _add_orm,
}


@dataclass(frozen=True, slots=True)
class _SelectedOutlier:
    outlier: Request
    baseline: Request
    target_metrics: _Metrics
    baseline_metrics: _Metrics
    highlights: list[str]
    rows: list[list[str]]
    unattributed_nanos: int
    cohort_count: int
    outlier_count: int
    warm_p50_nanos: int
    status_class: int


def _integer(value: object, default: int = 0) -> int:
    return value if isinstance(value, int) and not isinstance(value, bool) else default


def _signed(value: int) -> str:
    return f"+{value}" if value > 0 else str(value)


def _signed_ms(nanos: int) -> str:
    return ("+" if nanos >= 0 else "-") + millis(abs(nanos))


def _safe_method(request: Request) -> bool:
    return (request.method or "").upper() in {"GET", "HEAD"}


def _writing_requests(warm: list[Request]) -> set[str]:
    """The ids of the unsafe-method requests that ran or prepared a write, read once for every candidate."""
    return {
        r.request_id
        for r in warm
        if not _safe_method(r) and any(_is_sql_write(event) for event in r.children.get("sql", ()))
    }


def _shape_diffs(target: _Metrics, baseline: _Metrics) -> list[tuple[str, int, int]]:
    candidates: list[tuple[int, int, int, int, str, int, int]] = []
    for order, (shape, (count, nanos)) in enumerate(target.sql_shapes.items()):
        baseline_count = baseline.sql_shapes.get(shape, [0])[0]
        delta = count - baseline_count
        if delta > 0:
            candidates.append((-int(baseline_count == 0), -delta, -nanos, order, shape, baseline_count, delta))
    candidates.sort()
    return [
        (target.sql_display_shapes[shape], base, delta)
        for _, _, _, _, shape, base, delta in candidates[:MAX_DISTINGUISHING_SQL_SHAPES]
    ]


def _explained_delta_nanos(target: _Metrics, base: _Metrics, snapshot: Snapshot, *, sql_verified: bool) -> int:
    explained = 0
    if sql_verified:
        explained += max(0, target.sql_nanos - base.sql_nanos)
    elif snapshot.available("orm") and (target.orm or base.orm):
        explained += max(0, target.orm_statement_nanos - base.orm_statement_nanos)
    if snapshot.available("connection") and (target.connection or base.connection):
        explained += max(0, target.connection_wait - base.connection_wait)
    if snapshot.available("rest-client") and (target.rest_calls > 0 or base.rest_calls > 0):
        explained += max(0, target.rest_nanos - base.rest_nanos)
    if snapshot.available("ai") and (target.ai_nanos > 0 or base.ai_nanos > 0):
        explained += max(0, target.ai_nanos - base.ai_nanos)
    if snapshot.available("messaging") and (target.messaging_nanos > 0 or base.messaging_nanos > 0):
        explained += max(0, target.messaging_nanos - base.messaging_nanos)
    if snapshot.available("orm") and (target.orm or base.orm):
        explained += max(0, target.orm_flush_nanos - base.orm_flush_nanos)
    return explained


def _compare(
    slowest: Request, baseline: Request, p50: int, target: _Metrics, base: _Metrics, snapshot: Snapshot
) -> tuple[list[str], list[list[str]], int]:
    rows = [
        [
            "Request",
            f"{slowest.request_id} ({slowest.status})",
            f"{baseline.request_id} ({baseline.status})",
            _signed_ms((slowest.duration_nanos or 0) - (baseline.duration_nanos or 0)) + " ms",
        ],
        [
            "Duration (ms)",
            millis(slowest.duration_nanos or 0),
            f"{millis(baseline.duration_nanos or 0)} (warm p50 {millis(p50)})",
            _signed_ms((slowest.duration_nanos or 0) - (baseline.duration_nanos or 0)),
        ],
    ]
    highlights: list[str] = []
    for difference in (_sql_diff, _connection_diff, _cache_diff, _rest_diff, _orm_diff):
        source_highlights, source_rows = difference(target, base, snapshot)
        highlights.extend(source_highlights)
        rows.extend(source_rows)
    sql_verified = snapshot.available("sql") and not target.unverified_sql and not base.unverified_sql
    explained = _explained_delta_nanos(target, base, snapshot, sql_verified=sql_verified)
    total_delta = max(0, (slowest.duration_nanos or 0) - (baseline.duration_nanos or 0))
    unattributed = max(0, total_delta - explained)
    unmeasured_sql = target.unverified_sql and not target.orm
    mostly_unattributed = (
        bool(highlights)
        and not unmeasured_sql
        and not (target.orm_incomplete or base.orm_incomplete)  # part of the gap may be theirs
        and total_delta > 0
        and unattributed >= MIN_UNATTRIBUTED_GAP_NANOS
        and explained * 2 < total_delta
    )
    if mostly_unattributed:
        highlights.append(f"+{millis(unattributed)} ms outside recorded child calls")
        rows.append(["Unattributed gap (ms)", "—", "—", f"+{millis(unattributed)}"])
    return highlights, rows, unattributed if mostly_unattributed else 0


def _sql_diff(target: _Metrics, base: _Metrics, snapshot: Snapshot) -> tuple[list[str], list[list[str]]]:
    if not snapshot.available("sql") or target.unverified_sql or base.unverified_sql:
        return [], []
    if not (target.sql_executions or base.sql_executions):
        return [], []
    delta, nanos = target.sql_executions - base.sql_executions, target.sql_nanos - base.sql_nanos
    shapes = _shape_diffs(target, base)
    if not (delta or nanos or shapes):
        return [], []
    rows = [
        [
            "SQL executions",
            f"{target.sql_executions} ({millis(target.sql_nanos)} ms)",
            f"{base.sql_executions} ({millis(base.sql_nanos)} ms)",
            f"{_signed(delta)} ({_signed_ms(nanos)} ms)",
        ]
    ]
    rows.extend(
        [["Distinguishing SQL", shape, f"{count} execution(s)", _signed(change)] for shape, count, change in shapes]
    )
    if delta > 0:
        return [f"+{counted(delta, 'SQL execution')} ({_signed_ms(nanos)} ms)"], rows
    if nanos >= 10_000_000:
        return [f"{_signed_ms(nanos)} ms in SQL"], rows
    if not shapes:
        return [], rows
    shape = shapes[0][0]  # a mask inside the sentence would hide the highlights after it
    return ["different SQL query shape" + ("" if MASK in shape else f" `{shape}`")], rows


def _connection_diff(target: _Metrics, base: _Metrics, snapshot: Snapshot) -> tuple[list[str], list[list[str]]]:
    delta = target.connection_wait - base.connection_wait
    if not snapshot.available("connection") or not (target.connection or base.connection) or not delta:
        return [], []
    highlight = [f"{_signed_ms(delta)} ms connection wait"] if delta >= 5_000_000 else []
    row = ["Connection wait (ms)", millis(target.connection_wait), millis(base.connection_wait), _signed_ms(delta)]
    return highlight, [row]


def _cache_diff(target: _Metrics, base: _Metrics, snapshot: Snapshot) -> tuple[list[str], list[list[str]]]:
    miss, hit = target.cache_misses - base.cache_misses, target.cache_hits - base.cache_hits
    if not snapshot.available("cache") or not (target.cache or base.cache) or not (miss or hit):
        return [], []
    row = [
        "Cache (misses / hits)",
        f"{target.cache_misses} / {target.cache_hits}",
        f"{base.cache_misses} / {base.cache_hits}",
        f"{_signed(miss)} misses, {_signed(hit)} hits",
    ]
    return ([f"+{counted(miss, 'cache miss', 'cache misses')}"] if miss > 0 else []), [row]


def _rest_diff(target: _Metrics, base: _Metrics, snapshot: Snapshot) -> tuple[list[str], list[list[str]]]:
    delta, nanos = target.rest_calls - base.rest_calls, target.rest_nanos - base.rest_nanos
    if not snapshot.available("rest-client") or not (target.rest_calls or base.rest_calls) or not (delta or nanos):
        return [], []
    row = [
        "REST client calls",
        f"{target.rest_calls} ({millis(target.rest_nanos)} ms)",
        f"{base.rest_calls} ({millis(base.rest_nanos)} ms)",
        f"{_signed(delta)} ({_signed_ms(nanos)} ms)",
    ]
    if delta > 0:
        highlight = [f"+{counted(delta, 'REST client call')} ({_signed_ms(nanos)} ms)"]
    elif nanos >= 10_000_000:
        highlight = [f"{_signed_ms(nanos)} ms in REST client calls"]
    else:
        highlight = []
    return highlight, [row]


def _orm_diff(target: _Metrics, base: _Metrics, snapshot: Snapshot) -> tuple[list[str], list[list[str]]]:
    if not snapshot.available("orm") or not (target.orm or base.orm):
        return [], []
    highlights: list[str] = []
    rows: list[list[str]] = []
    flushes, auto = target.orm_flushes - base.orm_flushes, target.orm_auto_flushes - base.orm_auto_flushes
    if not (_flushes_known(target) and _flushes_known(base)):
        rows.append(["ORM (flushes / auto-flushes)", _flush_counts(target), _flush_counts(base), UNKNOWN])
    elif flushes or auto:
        rows.append(
            [
                "ORM (flushes / auto-flushes)",
                _flush_counts(target),
                _flush_counts(base),
                f"{_signed(flushes)} flushes, {_signed(auto)} auto-flushes",
            ]
        )
        if auto > 0:
            highlights.append(f"+{counted(auto, 'auto-flush', 'auto-flushes')}")
        elif flushes > 0:
            highlights.append(f"+{counted(flushes, 'ORM flush', 'ORM flushes')}")
    entity_highlights, entity_rows = _orm_entity_diff(target, base)
    highlights.extend(entity_highlights)
    rows.extend(entity_rows)
    return highlights, rows


def _flushes_known(metrics: _Metrics) -> bool:
    return not (metrics.orm_incomplete or metrics.orm_unknown_flushes)


def _flush_counts(metrics: _Metrics) -> str:
    return f"{metrics.orm_flushes} / {metrics.orm_auto_flushes}" if _flushes_known(metrics) else UNKNOWN


def _entity_peak(metrics: _Metrics) -> str:
    return f"{'at least ' if metrics.orm_entities_bound else ''}{metrics.orm_max_entities}"


def _orm_entity_diff(target: _Metrics, base: _Metrics) -> tuple[list[str], list[list[str]]]:
    highlights: list[str] = []
    rows: list[list[str]] = []
    if (
        not target.orm_entities_unmeasured
        and not base.orm_entities_unmeasured
        and (target.orm_entities_measured or base.orm_entities_measured)
    ):
        delta = target.orm_max_entities - base.orm_max_entities
        if delta:
            bound = target.orm_entities_bound or base.orm_entities_bound  # the difference of two bounds bounds nothing
            rows.append(
                [
                    "Peak entities in context",
                    _entity_peak(target),
                    _entity_peak(base),
                    UNKNOWN if bound else _signed(delta),
                ]
            )
            if delta > 0 and not bound:
                highlights.append(f"+{counted(delta, 'entity', 'entities')} in context")
    return highlights, rows


def _slowest_successful(warm: list[Request], max_count: int) -> list[Request]:
    top: list[Request] = []
    for req in warm:
        if req.status is None or not (200 <= req.status < 400):
            continue
        dur = req.duration_nanos or 0
        insert_at = len(top)
        while insert_at > 0 and dur >= (top[insert_at - 1].duration_nanos or 0):
            insert_at -= 1
        if insert_at < max_count:
            top.insert(insert_at, req)
            if len(top) > max_count:
                top.pop()
    return top


def _slowest_across_cohorts(warm: list[Request], max_per_cohort: int, writing: set[str]) -> list[Request]:
    by_cohort: dict[int, list[Request]] = {}
    for req in warm:
        if req.status is None or not (200 <= req.status < 400):
            continue
        key = (req.status // 100) * 10 + (req.request_id in writing)
        by_cohort.setdefault(key, []).append(req)
    candidates: list[Request] = []
    for cohort in by_cohort.values():
        candidates.extend(_slowest_successful(cohort, max_per_cohort))
    candidates.sort(key=lambda r: r.duration_nanos or 0, reverse=True)
    return candidates


def _comparable_cohort(candidate: Request, warm: list[Request], writing: set[str]) -> list[Request] | None:
    status_class = (candidate.status or 0) // 100
    status_cohort = [r for r in warm if r.status is not None and r.status // 100 == status_class]
    if len(status_cohort) < MIN_PRELIMINARY_WARM_REQUESTS:
        return None
    if _safe_method(candidate):
        return status_cohort
    has_sql_writes = candidate.request_id in writing
    matching = [r for r in status_cohort if (r.request_id in writing) == has_sql_writes]
    if len(matching) >= MIN_PRELIMINARY_WARM_REQUESTS:
        return matching
    return None if has_sql_writes else status_cohort


def _evaluate_candidate(
    candidate: Request, warm: list[Request], writing: set[str], snapshot: Snapshot
) -> _SelectedOutlier | None:
    cohort = _comparable_cohort(candidate, warm, writing)
    if cohort is None:
        return None
    p50 = sorted(r.duration_nanos or 0 for r in cohort)[(len(cohort) - 1) // 2]
    threshold = max(p50 * MIN_OUTLIER_MULTIPLIER, p50 + MIN_OUTLIER_DELTA_NANOS)
    if (candidate.duration_nanos or 0) < threshold:
        return None
    others = [r for r in cohort if r is not candidate]
    if not others:
        return None
    baseline = min(enumerate(others), key=lambda pair: (abs((pair[1].duration_nanos or 0) - p50), -pair[0]))[1]
    target_metrics, baseline_metrics = _Metrics.of(candidate), _Metrics.of(baseline)
    highlights, rows, unattributed = _compare(candidate, baseline, p50, target_metrics, baseline_metrics, snapshot)
    if not highlights:
        return None
    outlier_count = sum((r.duration_nanos or 0) >= threshold for r in cohort)
    return _SelectedOutlier(
        outlier=candidate,
        baseline=baseline,
        target_metrics=target_metrics,
        baseline_metrics=baseline_metrics,
        highlights=highlights,
        rows=rows,
        unattributed_nanos=unattributed,
        cohort_count=len(cohort),
        outlier_count=outlier_count,
        warm_p50_nanos=p50,
        status_class=(candidate.status or 0) // 100,
    )


def evaluate(snapshot: Snapshot) -> Evaluation:
    by_route: dict[str, list[Request]] = defaultdict(list)
    eligible = 0
    for request in project_requests(snapshot, "sql", "connection", "cache", "rest-client", "orm", "ai", "messaging"):
        by_route[request.route].append(request)
    findings: list[Finding] = []
    for route, requests in by_route.items():
        if len(requests) <= 1:
            continue
        warm = requests[1:]
        eligible += len(warm)
        writing = _writing_requests(warm)
        top_slow = _slowest_across_cohorts(warm, MAX_OUTLIER_CANDIDATES, writing)
        if not top_slow:
            continue
        selected = next(
            (hit for candidate in top_slow if (hit := _evaluate_candidate(candidate, warm, writing, snapshot))), None
        )
        if selected is None:
            continue
        overall_max = max(
            (r.duration_nanos or 0 for r in warm if r.status is not None and 200 <= r.status < 400), default=0
        )
        findings.append(_route_finding(route, warm, selected, overall_max, snapshot))
    return Evaluation(eligible, findings)


def _route_finding(
    route: str,
    warm: list[Request],
    selected: _SelectedOutlier,
    overall_max_warm_nanos: int,
    snapshot: Snapshot,
) -> Finding:
    slowest = selected.outlier
    baseline = selected.baseline
    limitations = _limitations(snapshot, selected.target_metrics, selected.baseline_metrics)
    sufficient = selected.cohort_count >= MIN_WARM_REQUESTS
    cohort_label = "warm 3xx request" if selected.status_class == 3 else "warm 2xx request"
    request_noun = "slowest request" if (slowest.duration_nanos or 0) >= overall_max_warm_nanos else "slow request"
    sentence = _finding_sentence(
        route,
        slowest,
        baseline,
        selected.warm_p50_nanos,
        selected.cohort_count,
        cohort_label,
        request_noun,
        selected.highlights,
        sufficient,
    )
    checks = list(CHECKS)
    if selected.unattributed_nanos >= MIN_UNATTRIBUTED_GAP_NANOS:
        checks.append(UNATTRIBUTED_CHECK if snapshot.available("rest-client") else UNATTRIBUTED_CHECK_NO_HTTP)
    return Finding(
        route,
        route,
        sufficient,
        sentence,
        len(warm),
        selected.outlier_count,
        checks,
        [slowest.request_id, baseline.request_id],
        COLUMNS,
        selected.rows,
        limitations,
    )


def _limitations(snapshot: Snapshot, target: _Metrics, baseline: _Metrics) -> list[str]:
    result: list[str] = []
    if int(snapshot.status.get("evictedEvents", 0)) != 0:
        result.append(
            "Events were evicted or cleared, so the route's first retained request may not be its cold first "
            "request in this run."
        )
    if target.unverified_sql or baseline.unverified_sql:
        result.append("Unverified SQL preparations do not establish DBAPI execution counts or database time.")
    if not snapshot.available("rest-client"):
        result.append("Outbound HTTP calls are not recorded, so their time is not compared here.")
    return result


def _finding_sentence(
    route: str,
    slowest: Request,
    baseline: Request,
    p50: int,
    count: int,
    cohort_label: str,
    request_noun: str,
    highlights: list[str],
    sufficient: bool,
) -> str:
    if sufficient:
        return (
            f"On `{route}`, {request_noun} `{slowest.request_id}` took "
            f"{millis(slowest.duration_nanos or 0)} ms against "
            f"{millis(baseline.duration_nanos or 0)} ms in warm baseline `{baseline.request_id}` "
            f"(warm median {millis(p50)} ms across {counted(count, cohort_label)}): {', '.join(highlights)}."
        )
    return (
        f"On `{route}`, request `{slowest.request_id}` took {millis(slowest.duration_nanos or 0)} ms against "
        f"{millis(baseline.duration_nanos or 0)} ms in `{baseline.request_id}` ({', '.join(highlights)}), over "
        f"{counted(count, cohort_label)}; comparing against a warm baseline needs {MIN_WARM_REQUESTS}."
    )
