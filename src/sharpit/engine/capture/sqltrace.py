"""SQL Trace (F3, spec §7.3): the statement normaliser, the bounded recorder and its report. Framework-free.

Ports of BootUI ``SqlStatementNormalizer`` (verbatim), ``SqlTracingProxies.categoryOf`` and ``SqlTraceRecorder``.
Three changes from BootUI: top statements are cumulative since the last clear (capped at 500 keys, least recently
seen dropped first) instead of grouped over the ring, SQL is stored normalised unless parameter capture is on, so
inline literals never reach the buffer, and the statements of requests have a reserved share of their own.
"""

from __future__ import annotations

import functools
import itertools
import sys
import threading
import time
from collections import OrderedDict, deque
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field
from types import FrameType
from typing import Any, NamedTuple, cast

from sharpit.engine import sqltext
from sharpit.engine.capture.errortext import mask_error
from sharpit.engine.capture.frames import first_application_frame
from sharpit.engine.capture.sqlscan import Normalized, normalize, normalize_sql
from sharpit.engine.capture.streams import ChangeStream
from sharpit.engine.capture.tiered import TieredBuffer
from sharpit.engine.masking import MASK, Masker
from sharpit.engine.sqltext import Dialect, Effect, Shape, remembered_effect

__all__ = ["Normalized", "mask_error", "normalize", "normalize_sql"]

REPORT_KEYS = (
    "available", "unavailableReason", "capturing", "captureParameters", "bufferSize", "totalCaptured",
    "slowQueryThresholdMillis", "dataSources", "stats", "entries", "topStatements", "warnings", "retention",
)  # fmt: skip
STATS_KEYS = (
    "totalQueries", "totalDurationMillis", "maxDurationMillis", "avgDurationMillis", "slowQueries", "failedQueries",
    "batchExecutions", "selectCount", "insertCount", "updateCount", "deleteCount", "otherCount", "evicted",
)  # fmt: skip
ENTRY_KEYS = (
    "id", "timestamp", "sql", "statementType", "category", "durationMicros", "durationMillis", "success",
    "errorMessage", "affectedRows", "batchSize", "connectionId", "thread", "slow", "parameters", "traceId", "callSite",
    "requestId", "executionId", "threadKind", "requestPhase",
)  # fmt: skip
GROUP_KEYS = (
    "sql", "category", "executions", "totalDurationMillis", "maxDurationMillis", "potentialNPlusOne", "callSites",
)  # fmt: skip

MAX_AGGREGATES = 500
TOP_STATEMENTS_LIMIT = 20
MAX_CALL_SITES_PER_GROUP = 5
MAX_PARAMETER_SETS = 5
MAX_PARAMETERS_PER_SET = 5
MAX_CALL_SITE_FRAMES = 64
MAX_ROWCOUNT = 2**63 - 1  # Java's Long.MAX_VALUE: a driver reports this or more for "not known"
MAX_COUNTED_ROWS = 1000  # about 0.13 ms; a count over 20,000 rows took over 2 ms of the request
UNKNOWN_COUNT = (
    f"The SQL statement count of at least one transaction is unknown: since it began, more than {MAX_COUNTED_ROWS:,} "
    "statements of any connection were recorded, one of them left the SQL Trace buffer, SQL Trace was paused, the "
    "connection could not be identified, or request sampling left out its request."
)
PAUSED = "Recording is paused. Resume it to capture new queries."
PARAMETERS_SHOWN = (
    "Bound parameter values are captured in clear text. Set SHARPIT_SQL_TRACE_CAPTURE_PARAMETERS=false to hide them."
)


# --- SqlTracingProxies.categoryOf -----------------------------------------------------------------------------------

_CATEGORIES = {
    **dict.fromkeys(("SELECT", "WITH", "SHOW", "VALUES", "TABLE"), "SELECT"),
    "INSERT": "INSERT",
    **dict.fromkeys(("UPDATE", "MERGE", "UPSERT"), "UPDATE"),
    "DELETE": "DELETE",
    **dict.fromkeys(("CREATE", "ALTER", "DROP", "TRUNCATE", "COMMENT", "RENAME", "GRANT", "REVOKE"), "DDL"),
}


def category_of(sql: str) -> str:
    """Not cached: a cache here would keep raw statements, with their literals, after every recorder is cleared."""
    i, length = 0, len(sql)
    while i < length:  # skip leading whitespace, comments and opening parens
        c = sql[i]
        if c.isspace() or c == "(":
            i += 1
        elif sql.startswith("--", i):
            newline = sql.find("\n", i)
            i = length if newline < 0 else newline + 1
        elif sql.startswith("/*", i):
            end = sql.find("*/", i + 2)
            i = length if end < 0 else end + 2
        else:
            break
    start = i
    while i < length and sql[i].isalpha():
        i += 1
    return _CATEGORIES.get(sql[start:i].upper(), "OTHER")


# --- call site ------------------------------------------------------------------------------------------------------


def call_site(frame: FrameType | None) -> str | None:
    """The first application frame as ``module:function:line``, walking at most 64 frames; an ``AsyncSession``
    statement runs in a greenlet holding only SQLAlchemy frames, so the walk continues into its parent."""
    if frame is None:
        try:
            # The transaction path skips call_site, _begin, tx_begin/tx_savepoint, SQLAlchemy's event dispatcher
            # (__call__), and _begin_impl/_savepoint_impl.
            frame = sys._getframe(5)  # pyright: ignore[reportPrivateUsage]
        except ValueError:
            frame = sys._getframe(0).f_back  # pyright: ignore[reportPrivateUsage]
    app_frame = first_application_frame(frame, MAX_CALL_SITE_FRAMES)
    if app_frame is None:
        return None
    return f"{app_frame.f_globals.get('__name__', '?')}:{app_frame.f_code.co_name}:{app_frame.f_lineno}"


# --- SqlTraceRecorder -----------------------------------------------------------------------------------------------


def _empty_stats() -> dict[str, Any]:
    return dict.fromkeys(STATS_KEYS, 0)


def unavailable_report(reason: str) -> dict[str, Any]:
    """``SqlTraceReport.unavailable``."""
    return {
        "available": False,
        "unavailableReason": reason,
        "capturing": False,
        "captureParameters": False,
        "bufferSize": 0,
        "totalCaptured": 0,
        "slowQueryThresholdMillis": 0,
        "dataSources": [],
        "stats": _empty_stats(),
        "entries": [],
        "topStatements": [],
        "warnings": [],
        "retention": None,
    }


def entry_dto(row: dict[str, Any], masker: Masker) -> dict[str, Any]:
    """``SqlTraceEntryDto`` from a stored row: epoch ms, the thread name masked; ``traceId`` is sharpit's request id, so
    both carry it."""
    dto = {
        **row,
        "timestamp": row["timestamp"] // 1_000_000,
        "thread": masker.mask_name(row["thread"]),
        "requestId": row["traceId"],
        "executionId": None,
        "threadKind": None,
        "requestPhase": row.get("phase"),
    }
    dto.pop("shape", None)  # internal: kept for grouping without re-normalising
    dto.pop("phase", None)  # internal: the lifespan phase, shown as ``requestPhase``
    dto.pop("inRequest", None)  # internal: whether the row has the share of requests
    return dto


def _truncate(text: str, limit: int) -> str:
    text = text.strip()
    return text if len(text) <= limit else text[:limit] + "…"


def _batch_size(parameters: object, batch_size: int | None) -> int:
    return batch_size if batch_size is not None else len(cast_sequence(parameters))


def known_rowcount(rowcount: int) -> int | None:
    """``rowcount`` when the driver knows it: not -1, nor the 2**64 - 1 of an unbuffered PyMySQL cursor."""
    return rowcount if 0 <= rowcount < MAX_ROWCOUNT else None


def _statement_output(
    masker: Masker, max_sql_length: int, judge: Callable[[str, Dialect], Effect], sql: str, dialect: Dialect
) -> tuple[Shape, str, str, Effect]:
    shape = sqltext.statement_shape(masker, sql, dialect)
    return shape, _truncate(shape.text, max_sql_length), category_of(sql), judge(sql, dialect)


@dataclass(eq=False)
class _Aggregate:
    sql: str
    category: str
    executions: int = 0
    total_duration: int = 0
    max_duration: int = 0
    call_sites: dict[str, None] = field(default_factory=dict[str, None])


class SqlTotals(NamedTuple):
    """Statement counts survive ring eviction and ``clear()``; the slowest SELECT is reset by ``clear()``."""

    statements: int
    selects: int
    max_millis: int
    max_sql: str | None


class SqlTraceRecorder:
    """The bounded buffer of statements, newest last, with cumulative per-statement aggregates."""

    def __init__(
        self,
        masker: Masker,
        *,
        max_entries: int = 200,
        reserved_share_percent: int = 25,
        slow_query_threshold_millis: int = 100,
        max_sql_length: int = 2000,
        max_parameter_length: int = 200,
        n_plus_one_threshold: int = 5,
        capture_call_site: bool = True,
        recording: bool = True,
    ) -> None:
        self._masker = masker
        # the same statements repeat: per recorder, so one masker's results never reach another's
        self._statement_output = functools.lru_cache(maxsize=1024)(
            functools.partial(_statement_output, masker, max_sql_length, remembered_effect(1024))
        )
        self.max_entries = max_entries
        self.slow_query_threshold_millis = slow_query_threshold_millis
        self._max_sql_length = max_sql_length
        self._max_parameter_length = max_parameter_length
        self._n_plus_one_threshold = n_plus_one_threshold
        self.capture_call_site = capture_call_site
        self.recording = recording
        self.recording_epoch = int(not recording)  # moves on every pause and resume; odd while paused
        # STARTUP or SHUTDOWN while the adapter observes the host's lifespan in that phase; None (unknown) otherwise
        self.lifespan_phase: str | None = None
        self._entries = TieredBuffer[dict[str, Any]](max_entries, reserved_share_percent)
        self._aggregates: OrderedDict[str, _Aggregate] = OrderedDict()
        self._ids = itertools.count(1)
        self._total = 0
        self._selects = 0
        self._sqlite_seen = False
        self._slowest: tuple[int, str | None] = (-1, None)  # -1: no SELECT since the last clear; replaced whole
        # Writers only, and reentrant: a collection in a critical section can run a finalizer that runs SQL on this
        # thread. Readers take no lock, so they wait for no writer.
        self._lock = threading.RLock()
        self._storing = False
        self._pending: deque[tuple[dict[str, Any], Dialect, Shape, str, int, str | None] | None] = deque()
        self.changes = ChangeStream()

    def totals(self) -> SqlTotals:
        millis, sql = self._slowest
        return SqlTotals(self._total, self._selects, max(millis, 0), sql)

    @property
    def aggregate_count(self) -> int:
        return len(self._aggregates)

    def _slow(self, millis: int) -> bool:
        return 0 < self.slow_query_threshold_millis <= millis

    def slow_held(self, nanos: int) -> bool:
        """BootUI ``isSlow(heldNanos / 1_000)`` for a connection held ``nanos``: at least the slow-query threshold."""
        return 0 < self.slow_query_threshold_millis <= nanos // 1_000_000

    def checkout_cursor(self) -> int:
        """Return the rows recorded so far, at connection checkout."""
        return self._total

    def count_for_connection(self, connection_id: str | None, start_total: int) -> int | None:
        """Count the rows recorded for a connection since ``start_total``, or None when the buffer no longer holds them
        or they are more than ``MAX_COUNTED_ROWS``: the request waits for this count, and so does every writer.

        The last ``delta`` rows are exactly those recorded since the checkout while their ids have no gap. A reserve
        can hold older rows in the place of newer ones, which leaves a gap; a clear leaves fewer rows."""
        if self._total == start_total:  # no connection recorded a statement since: no row to count, so no lock
            return 0 if self.recording else None
        with self._lock:
            delta = self._total - start_total
            if connection_id is None or delta < 0 or delta > min(self._entries.capacity, MAX_COUNTED_ROWS):
                return None
            recent = self._entries.newest_first(delta)
            if len(recent) < delta or recent[0]["id"] - recent[-1]["id"] != delta - 1:
                return None
            return sum(row["connectionId"] == connection_id for row in recent)

    def _parameters(self, parameters: object, executemany: bool) -> list[str]:
        sets: Sequence[object] = cast_sets(parameters, executemany)
        rendered: list[str] = []
        for values in sets[:MAX_PARAMETER_SETS]:
            if isinstance(values, Mapping):
                pairs = list(cast_mapping(cast(object, values)).items())[:MAX_PARAMETERS_PER_SET]
                rendered += [f"{k}={self._parameter(str(k), v)}" for k, v in pairs]
            elif isinstance(values, Sequence) and not isinstance(values, str | bytes):
                rendered += [
                    self._parameter("", v) for v in list(cast_sequence(cast(object, values)))[:MAX_PARAMETERS_PER_SET]
                ]
            else:
                rendered.append(self._parameter("", values))
        return rendered

    def _parameter(self, name: str, value: object) -> str:
        shown, masked = self._masker.mask(name, value)
        return _truncate(MASK if masked else repr(shown), self._max_parameter_length)

    def _error_message(self, error: BaseException, dialect: Dialect) -> str | None:
        masker = self._masker
        masked = sqltext.error_text(masker, error, dialect, known=True, keep_frames=False) or masker.mask_text("")
        return _truncate(masked, self._max_sql_length) if masked is not None else None

    def _raw_sql(self, sql: str) -> str:
        return _truncate(self._masker.mask_text(sql) or "", self._max_sql_length)

    def record(
        self,  # NOSONAR - per-statement hot path; grouping parameters allocates per statement
        sql: str,
        *,
        duration_ns: int,
        thread: str,
        connection_id: str | None,
        dialect: Dialect,
        parameters: object = None,
        executemany: bool = False,
        success: bool = True,
        error: BaseException | None = None,
        rowcount: int = -1,
        request_id: str | None = None,
        call_site: str | None = None,
        batch_size: int | None = None,
        after_call: bool = False,
    ) -> str | None:
        """Build the masked row once, at capture time; a paused recorder returns before any work. ``after_call``:
        the request's ASGI call had returned, so the row keeps its request id and takes none of the share of requests.

        Returns the literal-free statement text (never the raw SQL), which the journal event carries; ``None`` paused.
        """
        if not self.recording:
            return None
        masker = self._masker
        shape, text, category, _ = self._statement_output(sql, dialect)
        # capture on shows the raw statement, but never one sharpit cannot read (owner, item 7)
        stored = self._raw_sql(sql) if masker.capture_parameters and dialect is not Dialect.UNSUPPORTED else text
        error_message = None if error is None else self._error_message(error, dialect)
        has_parameters = bool(parameters)
        millis = duration_ns // 1_000_000
        site = call_site if self.capture_call_site else None
        row = {
            "id": 0,
            "timestamp": time.time_ns(),  # epoch ns, for ordering; entry_dto converts to the contract's epoch ms
            "sql": stored,
            "statementType": ("STATEMENT", "PREPARED")[has_parameters],
            "category": category,
            "durationMicros": duration_ns // 1_000,
            "durationMillis": millis,
            "success": success and error is None,
            "errorMessage": error_message,
            "affectedRows": known_rowcount(rowcount) if error is None and rowcount >= 0 else None,
            "batchSize": _batch_size(parameters, batch_size) if executemany and has_parameters else 0,
            "connectionId": connection_id,
            "thread": thread,
            "slow": 0 < self.slow_query_threshold_millis <= millis,
            "parameters": self._parameters(parameters, executemany)
            if masker.capture_parameters and has_parameters
            else [],
            "traceId": request_id,
            "callSite": site,
            "shape": shape,
            "phase": self.lifespan_phase if request_id is None else None,
            "inRequest": request_id is not None and not after_call,
        }
        self._store(row, dialect, shape, category, millis, site)
        self.changes.signal()
        return text

    def _store(
        self, row: dict[str, Any], dialect: Dialect, shape: Shape, category: str, millis: int, site: str | None
    ) -> None:
        with self._lock:
            if self._storing:
                self._pending.append((row, dialect, shape, category, millis, site))
                return
            self._storing = True
            try:
                self._apply(row, dialect, shape, category, millis, site)
                while self._pending:
                    item = self._pending.popleft()
                    if item is None:
                        self._clear_now()
                    else:
                        self._apply(*item)
            finally:
                self._storing = False
                self._pending.clear()  # a failed store drops its queued work: a stale clear must not wipe the next row

    def _apply(
        self, row: dict[str, Any], dialect: Dialect, shape: Shape, category: str, millis: int, site: str | None
    ) -> None:
        row["id"] = next(self._ids)
        if dialect is Dialect.SQLITE:
            self._sqlite_seen = True
        self._entries.add(row, not row["success"] or row["slow"], row["inRequest"])
        self._total += 1
        if category == "SELECT":
            self._selects += 1
            if millis > self._slowest[0]:  # rare: only a new slowest SELECT pays to mask
                self._new_max(millis, shape.text)
        key = shape.fingerprint
        if key is None:
            return
        aggregate = self._aggregates.get(key)
        if aggregate is None:
            aggregate = self._aggregates[key] = _Aggregate(shape.text, category)
            if len(self._aggregates) > MAX_AGGREGATES:
                self._aggregates.popitem(last=False)
        else:
            try:
                self._aggregates.move_to_end(key)
            except KeyError:  # e.g. direct dict mutation in a test hook
                aggregate = self._aggregates[key] = _Aggregate(shape.text, category)
        aggregate.executions += 1
        aggregate.total_duration += millis
        aggregate.max_duration = max(aggregate.max_duration, millis)
        if site is not None and len(aggregate.call_sites) < MAX_CALL_SITES_PER_GROUP:
            aggregate.call_sites[site] = None

    def journal_text(self, sql: str, dialect: Dialect) -> str:
        """The literal-free text ``record`` returns, for the journal while the panel is paused (no row is kept)."""
        return self._statement_output(sql, dialect)[1]

    def effect(self, sql: str, dialect: Dialect) -> Effect:
        """What the statement does, judged on the raw text when its stored text was made: one look into that cache."""
        return self._statement_output(sql, dialect)[3]

    def _new_max(self, millis: int, sql: str) -> None:
        """Under the lock: the slowest SELECT since the last clear, masked like the ring rows."""
        shown = self._masker.mask_text(sql)
        self._slowest = (millis, _truncate(shown, self._max_sql_length) if shown is not None else None)

    def _clear_now(self) -> None:
        self._entries.clear()
        self._aggregates = OrderedDict()
        self._slowest = (-1, None)
        self._sqlite_seen = False
        self._statement_output.cache_clear()

    def clear(self) -> None:
        with self._lock:
            if self._storing:
                self._pending.append(None)
            else:
                self._clear_now()
        self.changes.signal()

    def set_recording(self, enabled: bool) -> None:
        with self._lock:
            if self.recording == enabled:
                return
            if not enabled:  # odd from before the first statement skipped until after the last: readers take no lock
                self.recording_epoch += 1
            self.recording = enabled
            if enabled:
                self.recording_epoch += 1
        self.changes.signal()

    def rows(self) -> list[dict[str, Any]]:
        """The rows as stored, oldest first (``timestamp`` in epoch ns); ``entry_dto`` builds one DTO."""
        return self._entries.oldest_first()

    @property
    def reserved_capacities(self) -> tuple[int, int]:
        """The rows reserved for failed or slow statements, and for the other statements of requests."""
        return self._entries.reserved_capacity, self._entries.request_reserved_capacity

    def _eviction_warning(self) -> str:
        """``SqlTraceRecorder.evictionWarning``, which also names the reserve for requests."""
        warning = f"Older queries were dropped; the buffer keeps up to {self.max_entries} executions"
        reserved, requests = self.reserved_capacities
        if reserved == 0:
            return f"{warning}, newest first."
        return (
            f"{warning}, reserving {reserved} for the most recent failed or slow ones and {requests} for the most "
            "recent ones run in an HTTP request before its ASGI call returned, so routine executions are dropped "
            "first. The counts and the average cover the executions left, so those kept longer weigh more in them than "
            "in the traffic."
        )

    def report(self, data_sources: list[str]) -> dict[str, Any]:
        """``SqlTraceReport``: entries newest first, stats over the ring, top statements since the last clear."""
        with self._lock:  # one view of the ring and the groups; a reader that spins here must yield to the writers
            rows = self._entries.oldest_first()
            retention = self._entries.retention(self.slow_query_threshold_millis)
            groups = [
                (a.sql, a.category, a.executions, a.total_duration, a.max_duration, list(a.call_sites))
                for a in list(self._aggregates.values())  # NOSONAR - RLock: a gc finalizer here can add a group
            ]
            total = self._total
            sqlite_seen = self._sqlite_seen
        stats = _empty_stats()
        for row in rows:
            millis = row["durationMillis"]
            stats["totalQueries"] += 1
            stats["totalDurationMillis"] += millis
            stats["maxDurationMillis"] = max(stats["maxDurationMillis"], millis)
            stats["slowQueries"] += self._slow(millis)
            stats["failedQueries"] += not row["success"]
            stats["batchExecutions"] += row["batchSize"] > 0
            counter = f"{row['category'].lower()}Count"
            stats[counter if counter in stats else "otherCount"] += 1
        stats["avgDurationMillis"] = stats["totalDurationMillis"] / len(rows) if rows else 0
        stats["evicted"] = retention["evicted"]
        groups.sort(key=lambda g: (-g[2], g[0]))
        top = [
            dict(
                zip(
                    GROUP_KEYS,
                    (
                        sql,
                        category,
                        n,
                        total_ms,
                        max_ms,
                        category == "SELECT" and n >= self._n_plus_one_threshold,
                        sites,
                    ),
                    strict=True,
                )
            )
            for sql, category, n, total_ms, max_ms, sites in groups[:TOP_STATEMENTS_LIMIT]
        ]
        warnings: list[str] = []
        if sqlite_seen and self._masker.identity_key is None:
            warnings.append("SQLite statement identities are unavailable because sharpit could not load a state key")
        if not self.recording:
            warnings.append(PAUSED)
        if self._masker.capture_parameters:
            warnings.append(PARAMETERS_SHOWN)
        if retention["evicted"] > 0:
            warnings.append(self._eviction_warning())
        return {
            "available": True,
            "unavailableReason": None,
            "capturing": self.recording,
            "captureParameters": self._masker.capture_parameters,
            "bufferSize": self.max_entries,
            "totalCaptured": total,
            "slowQueryThresholdMillis": self.slow_query_threshold_millis,
            "dataSources": data_sources,
            "stats": stats,
            "entries": [entry_dto(row, self._masker) for row in reversed(rows)],
            "topStatements": top,
            "warnings": warnings,
            "retention": retention,
        }


def unbroken(rows: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """The newest of ``rows`` (oldest first) back to the first gap in their ids. Before the gap only what a reserve kept
    is left, so a rate over those rows would not be one of the traffic."""
    start = len(rows) - 1
    while start > 0 and rows[start]["id"] - rows[start - 1]["id"] == 1:
        start -= 1
    return rows[max(start, 0) :]


def cast_sets(parameters: object, executemany: bool) -> Sequence[object]:
    """The parameter sets of one execution: several for ``executemany``, else the single set."""
    if executemany and isinstance(parameters, Sequence) and not isinstance(parameters, str | bytes):
        return cast_sequence(cast(object, parameters))
    return [parameters]


def cast_sequence(values: object) -> Sequence[object]:
    return values if isinstance(values, Sequence) else ()  # pyright: ignore[reportUnknownVariableType]


def cast_mapping(values: object) -> Mapping[object, object]:
    return values if isinstance(values, Mapping) else {}  # pyright: ignore[reportUnknownVariableType]
