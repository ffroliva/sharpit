"""Live Activity rows rendered from journal events (scenarios S2b, S12, S17, S18, S29, S30, S32, S35b).

Each row is rendered from the masked event and its decision (shown values only); the raw event never reaches a
renderer. Port of BootUI ``JournalActivityFeed.toEntry`` and ``entry``.
"""

from __future__ import annotations

import dataclasses
from collections.abc import Mapping
from typing import Any

import pytest

from sharpit.engine.capture.activity_decision import Decision, ShownValues, decide
from sharpit.engine.capture.activity_rows import RENDERERS, RowContext, base_row, render
from sharpit.engine.capture.activity_shape import ENTRY_KEYS
from sharpit.engine.capture.journal import RuntimeJournal
from sharpit.engine.capture.request_journal.timeline import timeline_item
from sharpit.engine.masking import Exposure, Masker

TOKEN = "sharpit-test-token-" + "4f1c9a"  # sharpit's own token: never shown, the canary of these tests
STAMP = 1_700_000_009_999  # the ring's offered-at stamp of every rendered event
TRACE = "0af7651916cd43dd8448eb211c80319c"


def _http(**fields: object) -> dict[str, object]:
    return {
        "source": "http",
        "method": "GET",
        "path": "/owners/7",
        "routeTemplate": "/owners/{id}",
        "status": 200,
        "durationNanos": 2_000_000,
        "epochMillis": 1_700_000_000_000,
        "thread": "worker-1",
        "requestId": "r1",
        "traceId": None,
        **fields,
    }


def _sql(**fields: object) -> dict[str, object]:
    return {
        "source": "sql",
        "sql": "select a, b from owner where id = ?",
        "provenance": "EXECUTION",
        "failed": False,
        "durationNanos": 3_000_000,
        "startedAt": 1_700_000_000_001,
        "dataSource": None,
        "thread": "worker-1",
        "requestId": "r1",
        **fields,
    }


def _exception(**fields: object) -> dict[str, object]:
    return {
        "source": "exception",
        "exceptionClass": "ValueError",
        "groupId": "g1",
        "epochMillis": 1_700_000_000_002,
        "durationNanos": -1,
        "requestId": "r1",
        **fields,
    }


def _log(**fields: object) -> dict[str, object]:
    return {
        "source": "log",
        "level": "ERROR",
        "logger": "com.acme.Orders",
        "template": "Order {} failed",
        "exceptionClass": "java.io.IOException",
        "epochMillis": 1_700_000_000_003,
        "durationNanos": -1,
        "requestId": "r1",
        **fields,
    }


def _mail(**fields: object) -> dict[str, object]:
    return {
        "source": "mail",
        "recipients": 2,
        "attachments": 0,
        "sent": False,
        "failed": True,
        "durationNanos": -1,
        "requestId": "r1",
        **fields,
    }


def _ai(**fields: object) -> dict[str, object]:
    return {
        "source": "ai",
        "operation": "chat",
        "model": "m1",
        "provider": "p",
        "finishReason": "length",
        "inputTokens": 10,
        "outputTokens": 20,
        "durationNanos": 5_000_000,
        "requestId": "r1",
        **fields,
    }


EVENTS = {"http": _http, "sql": _sql, "exception": _exception, "log": _log, "mail": _mail, "ai": _ai}


def _journal() -> RuntimeJournal:
    return RuntimeJournal(masker=Masker(Exposure.MASKED, True, token=TOKEN))


def _decided(journal: RuntimeJournal, event: dict[str, object]) -> tuple[Decision | None, dict[str, object]]:
    decision = decide(event, ShownValues(journal.masked_events, {}, journal.masker))
    return decision, journal.masked_events(str(event["source"]), (event,))[0]


def _row(event: dict[str, object], journal: RuntimeJournal | None = None, **context: Any) -> dict[str, Any] | None:
    journal = journal or _journal()
    decision, shown = _decided(journal, event)
    assert decision is not None
    return render(decision, shown, RowContext(stamp=STAMP, masker=journal.masker, **context))


class _Recording(dict[str, object]):
    """A raw event that records every field read from it."""

    def __init__(self, event: Mapping[str, object]) -> None:
        super().__init__(event)
        self.reads: list[str] = []

    def get(self, key: str, default: object = None) -> object:  # type: ignore[override]
        self.reads.append(key)
        return super().get(key, default)

    def __getitem__(self, key: str) -> object:
        self.reads.append(key)
        return super().__getitem__(key)


# what the decision says, unlike the masked event, per source: the row must follow the decision
_OVERRIDES: dict[str, dict[str, object]] = {
    "http": {"status": 503},
    "sql": {"failed": True},
    "exception": {},
    "log": {"level": "WARN"},
    "mail": {"sent": True},
    "ai": {"failed": True},
}


@pytest.mark.parametrize("source", sorted(EVENTS))
def test_a_decision_is_made_once_and_the_renderer_receives_it(source: str) -> None:
    journal = _journal()
    raw = _Recording(EVENTS[source]())
    decision = decide(raw, ShownValues(journal.masked_events, {}, journal.masker))
    assert decision is not None
    assert raw.reads  # positive control: the decision read the raw event
    raw.reads.clear()
    shown = journal.masked_events(source, (dict(raw),))[0]
    told = dataclasses.replace(
        decision, epoch_millis=42, duration_nanos=7_000_000, trace_id="trace-9", **_OVERRIDES[source]
    )
    row = render(told, shown, RowContext(stamp=STAMP, masker=journal.masker))
    assert row is not None
    assert raw.reads == []
    assert row["type"] == told.type
    assert row["severity"] == told.severity
    assert row["timestamp"] == 42
    assert row["correlationId"] == "trace-9"
    if source in ("http", "sql", "ai"):
        assert row["durationMs"] == 7
    item = timeline_item(shown, 0, journal.masker)
    if item is not None:  # the request timeline renders every source but http: its text agrees with the decision
        assert item["severity"] == decision.severity
        assert _row(EVENTS[source](), journal) is not None
        assert item["label"] == (_row(EVENTS[source](), journal) or {})["summary"]


@pytest.mark.parametrize(
    ("status", "duration_ms", "threshold", "severity"),
    [
        (200, 2, 1000, "OK"),
        (500, 2, 1000, "ERROR"),
        (404, 2, 1000, "WARN"),
        (200, 1500, 1000, "SLOW"),
        (200, 1000, 1000, "SLOW"),
        (200, 1500, 0, "OK"),
    ],
)
def test_request_row_summary_detail_and_severity(status: int, duration_ms: int, threshold: int, severity: str) -> None:
    # no BootUI test; covers JournalActivityFeed.java:446-467,1200-1222
    row = _row(_http(status=status, durationNanos=duration_ms * 1_000_000), request_slow_ms=threshold)
    assert row is not None
    assert row["type"] == "REQUEST"
    assert row["summary"] == f"GET /owners/7 → {status}"
    assert row["detail"] == "/owners/{id}"
    assert row["severity"] == severity
    assert row["method"] == "GET"
    assert row["path"] == "/owners/7"
    assert row["status"] == status
    assert row["durationMs"] == duration_ms
    assert row["thread"] == "worker-1"
    assert row["profileable"] is True
    assert set(row) == set(ENTRY_KEYS)


def test_a_request_row_has_no_detail_when_the_template_is_its_path() -> None:
    # no BootUI test; covers JournalActivityFeed.java:1211-1218 (routeDetail)
    row = _row(_http(path="/owners", routeTemplate="/owners"))
    assert row is not None
    assert row["summary"] == "GET /owners → 200"
    assert row["detail"] is None
    untemplated = _row(_http(routeTemplate=None))
    assert untemplated is not None
    assert untemplated["detail"] is None


def test_a_summary_is_cut_at_160_characters_with_an_ellipsis() -> None:
    # no BootUI test; covers JournalActivityFeed.java:81,1278-1280
    columns = ", ".join(f"column_{i}" for i in range(40))
    long_sql = f"select {columns} from owner"
    sql = _row(_sql(sql=long_sql))
    assert sql is not None
    assert len(long_sql) > 160
    assert sql["summary"] == long_sql[:160] + "…"
    log = _row(_log(template="x" * 200))
    assert log is not None
    assert log["summary"] == "x" * 160 + "…"
    short = _row(_sql())
    assert short is not None
    assert short["summary"] == "select a, b from owner where id = ?"


@pytest.mark.parametrize(
    ("duration_ms", "failed", "threshold", "severity"),
    [
        (150, False, 100, "SLOW"),
        (100, False, 100, "SLOW"),
        (50, False, 100, "OK"),
        (150, False, 0, "OK"),
        (150, True, 100, "ERROR"),
    ],
)
def test_a_slow_sql_row_is_slow_by_the_configured_threshold(
    duration_ms: int, failed: bool, threshold: int, severity: str
) -> None:
    # no BootUI test; covers JournalActivityFeed.java:468-487 (the event carries no failedOrSlow: D-sqlslow)
    row = _row(_sql(durationNanos=duration_ms * 1_000_000, failed=failed), sql_slow_ms=threshold)
    assert row is not None
    assert row["type"] == "SQL"
    assert row["severity"] == severity
    assert row["durationMs"] == duration_ms
    assert row["detail"] is None


@pytest.mark.parametrize(
    ("provenance", "detail"),
    [("PREPARATION", "SQL preparation; execution not observed"), (None, "SQL capture; execution unverified")],
)
def test_a_sql_row_that_was_not_executed_has_no_duration_and_names_why(provenance: str | None, detail: str) -> None:
    # no BootUI test; covers JournalActivityFeed.java:476-481
    row = _row(_sql(executed=False, provenance=provenance), sql_slow_ms=1)
    assert row is not None
    assert row["detail"] == detail
    assert row["durationMs"] is None
    assert row["severity"] == "OK"


def test_exception_row_names_its_class_and_group() -> None:
    # no BootUI test; covers JournalActivityFeed.java:521-541
    row = _row(_exception())
    assert row is not None
    assert row["type"] == "EXCEPTION"
    assert row["summary"] == "ValueError"
    assert row["exceptionGroupId"] == "g1"
    assert row["severity"] == "ERROR"
    assert row["durationMs"] is None
    assert row["timestamp"] == 1_700_000_000_002
    assert row["method"] is None
    assert row["path"] is None
    unnamed = _row(_exception(exceptionClass=None))
    assert unnamed is not None
    assert unnamed["summary"] == "Exception"


def test_an_exception_row_names_the_method_and_masked_path_of_its_owner_request() -> None:
    # no BootUI test; covers JournalActivityFeed.java:521-540
    journal = _journal()
    _, owner = _decided(journal, _http(method="POST", path=f"/owners/{TOKEN}/pets"))
    row = _row(_exception(), journal, owner=owner)
    assert row is not None
    assert row["method"] == "POST"
    assert row["path"] == owner["path"]
    assert row["path"] is not None
    assert TOKEN not in str(row)
    _, clean_owner = _decided(journal, _http())
    clean = _row(_exception(), journal, owner=clean_owner)
    assert clean is not None
    assert clean["path"] == "/owners/7"


# ported: JournalActivityFeedTests.transactionsAndLogsAreRowsAndConnectionsAndCollectionsAreNot
def test_log_row_is_error_or_warn_with_logger_and_exception_class() -> None:
    row = _row(_log())
    assert row is not None
    assert row["type"] == "LOG"
    assert row["summary"] == "Order {} failed"
    assert row["detail"] == "com.acme.Orders · java.io.IOException"
    assert row["severity"] == "ERROR"
    warn = _row(_log(level="WARN", exceptionClass=None))
    assert warn is not None
    assert warn["severity"] == "WARN"
    assert warn["detail"] == "com.acme.Orders"
    journal = _journal()
    connection = {"source": "connection", "dataSource": "db", "epochMillis": 1}
    assert decide(connection, ShownValues(journal.masked_events, {}, journal.masker)) is None


# ported: JournalActivityFeedTests.emailsAndFaultToleranceOutcomesAreRowsCarryingOnlyMetadata
def test_mail_row_counts_recipients_and_marks_a_dev_trap() -> None:
    row = _row(_mail())
    assert row is not None
    assert row["type"] == "MAIL"
    assert row["summary"] == "Email to 2 recipients"
    assert row["detail"] == "dev-trap: not sent"
    assert row["severity"] == "WARN"
    assert row["durationMs"] is None
    sent = _row(_mail(recipients=1, attachments=1, sent=True, failed=False))
    assert sent is not None
    assert sent["summary"] == "Email to 1 recipient"
    assert sent["detail"] == "1 attachment"
    assert sent["severity"] == "OK"


@pytest.mark.parametrize(
    ("fields", "severity"),
    [({}, "WARN"), ({"failed": True}, "ERROR"), ({"finishReason": "stop"}, "OK"), ({"lengthLimited": True}, "WARN")],
)
def test_ai_row_summary_detail_and_severity(fields: dict[str, object], severity: str) -> None:
    # no BootUI test; covers JournalActivityFeed.java:751-765,1028-1052
    row = _row(_ai(**fields))
    assert row is not None
    assert row["type"] == "AI"
    assert row["summary"] == "chat m1 (p)"
    finish = fields.get("finishReason", "length")
    assert row["detail"] == f"10 input tokens · 20 output tokens · finish {finish}"
    assert row["severity"] == severity
    assert row["durationMs"] == 5


def test_mail_and_ai_rows_take_their_time_from_the_ring_stamp() -> None:
    # no BootUI test; the producers record no epoch (D-stamp)
    for event in (_mail(), _ai()):
        row = _row(event)
        assert row is not None
        assert row["timestamp"] == STAMP
    timed = _row(_ai(epochMillis=1_700_000_000_005))
    assert timed is not None
    assert timed["timestamp"] == 1_700_000_000_005


@pytest.mark.parametrize(("trace", "correlation"), [(TRACE, TRACE), (None, None), (TOKEN, None), ("  ", None)])
def test_correlation_id_is_the_masked_trace_id_or_null(trace: str | None, correlation: str | None) -> None:
    # no BootUI test; covers JournalActivityFeed.java:882-898 (event.traceId(); D-corr)
    for event in (_http(traceId=trace), _sql(traceId=trace), _log(traceId=trace)):
        row = _row(event)
        assert row is not None
        assert row["correlationId"] == correlation
        assert TOKEN not in str(row)


def test_connection_and_unknown_sources_have_no_renderer() -> None:
    journal = _journal()
    context = RowContext(stamp=STAMP, masker=journal.masker)
    http, shown = _decided(journal, _http())
    assert http is not None
    assert render(http, shown, context) is not None  # positive control
    assert set(RENDERERS) == {"http", "sql", "exception", "log", "mail", "ai"}
    for source in ("connection", "transaction", "gc", "unknown"):
        assert render(Decision(source=source, epoch_millis=1), {"source": source}, context) is None


def test_the_dispatch_table_takes_a_transaction_entry_without_other_edits() -> None:
    def transaction(decision: Decision, shown: Mapping[str, object], context: RowContext) -> dict[str, Any] | None:
        return base_row(decision, shown, context, type="TRANSACTION", severity="WARN", summary=str(shown["name"]))

    journal = _journal()
    table = {**RENDERERS, "transaction": transaction}
    decision = Decision(source="transaction", epoch_millis=5, trace_id=TRACE)
    shown = {"source": "transaction", "name": "OrderService.pay", "thread": "worker-2"}
    row = render(decision, shown, RowContext(stamp=STAMP, masker=journal.masker), table)
    assert row is not None
    assert set(row) == set(ENTRY_KEYS)
    assert row["type"] == "TRANSACTION"
    assert row["summary"] == "OrderService.pay"
    assert row["timestamp"] == 5
    assert row["correlationId"] == TRACE
    assert row["thread"] == "worker-2"
    assert "transaction" not in RENDERERS


def test_a_malformed_event_renders_no_row() -> None:
    journal = _journal()
    assert _row(_http(), journal) is not None  # positive control: the well-formed event renders
    assert _row(_http(status=None), journal) is None
    assert _row(_http(durationNanos="2000000"), journal) is None
    assert _row(_http(epochMillis=None), journal) is None
    assert _row(_sql(startedAt="soon"), journal) is None
    assert _row(_log(epochMillis=None), journal) is None
    assert decide({**_http(), "source": 7}, ShownValues(journal.masked_events, {}, journal.masker)) is None


# Task 8 removes these marks; applied after the definitions so each test's source is unchanged when they go
_TASK_8 = pytest.mark.xfail(strict=True, reason="Task 8")
test_a_decision_is_made_once_and_the_renderer_receives_it = _TASK_8(
    test_a_decision_is_made_once_and_the_renderer_receives_it
)
test_request_row_summary_detail_and_severity = _TASK_8(test_request_row_summary_detail_and_severity)
test_a_request_row_has_no_detail_when_the_template_is_its_path = _TASK_8(
    test_a_request_row_has_no_detail_when_the_template_is_its_path
)
test_a_summary_is_cut_at_160_characters_with_an_ellipsis = _TASK_8(
    test_a_summary_is_cut_at_160_characters_with_an_ellipsis
)
test_a_slow_sql_row_is_slow_by_the_configured_threshold = _TASK_8(
    test_a_slow_sql_row_is_slow_by_the_configured_threshold
)
test_a_sql_row_that_was_not_executed_has_no_duration_and_names_why = _TASK_8(
    test_a_sql_row_that_was_not_executed_has_no_duration_and_names_why
)
test_exception_row_names_its_class_and_group = _TASK_8(test_exception_row_names_its_class_and_group)
test_an_exception_row_names_the_method_and_masked_path_of_its_owner_request = _TASK_8(
    test_an_exception_row_names_the_method_and_masked_path_of_its_owner_request
)
test_log_row_is_error_or_warn_with_logger_and_exception_class = _TASK_8(
    test_log_row_is_error_or_warn_with_logger_and_exception_class
)
test_mail_row_counts_recipients_and_marks_a_dev_trap = _TASK_8(test_mail_row_counts_recipients_and_marks_a_dev_trap)
test_ai_row_summary_detail_and_severity = _TASK_8(test_ai_row_summary_detail_and_severity)
test_mail_and_ai_rows_take_their_time_from_the_ring_stamp = _TASK_8(
    test_mail_and_ai_rows_take_their_time_from_the_ring_stamp
)
test_correlation_id_is_the_masked_trace_id_or_null = _TASK_8(test_correlation_id_is_the_masked_trace_id_or_null)
test_connection_and_unknown_sources_have_no_renderer = _TASK_8(test_connection_and_unknown_sources_have_no_renderer)
test_the_dispatch_table_takes_a_transaction_entry_without_other_edits = _TASK_8(
    test_the_dispatch_table_takes_a_transaction_entry_without_other_edits
)
test_a_malformed_event_renders_no_row = _TASK_8(test_a_malformed_event_renders_no_row)
