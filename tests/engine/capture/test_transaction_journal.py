"""Runtime journal producer for ``transaction`` events (BootUI ``TransactionPayload`` / ``TransactionRecorder``)."""

from __future__ import annotations

import contextlib
import json
import threading
import time
from collections.abc import Iterator
from typing import Any

import pytest

sa = pytest.importorskip("sqlalchemy")

from fastapi import FastAPI  # noqa: E402
from sharpit import install  # noqa: E402
from sharpit.engine import otel, sqla  # noqa: E402
from sharpit.engine.capture import transactions  # noqa: E402
from sharpit.engine.capture.correlation import REQUEST, RequestInfo, internal  # noqa: E402

pytestmark = pytest.mark.needs_sqlalchemy

FIELDS = {
    "source",
    "epochMillis",
    "durationNanos",
    "traceId",
    "requestId",
    "thread",
    "endThread",
    "dataSource",
    "failedOrSlow",
    "method",
    "rolledBack",
    "nested",
    "savepoint",
    "startNanos",
    "readOnly",
    "isolation",
    "rollbackOnly",
    "failureClass",
    "begun",
    "boundaryKnown",
    "propagation",
    "ormSession",
}


@pytest.fixture(autouse=True)
def clean_listeners() -> Iterator[None]:
    sqla.detach_all()
    yield
    sqla.detach_all()


def _install(
    sources: tuple[str, ...] = ("transaction", "http", "sql"),
    engine: Any = None,
    **options: Any,
) -> tuple[Any, Any]:
    engine = engine or sa.create_engine("sqlite://")
    handle = install(
        FastAPI(),
        enabled="ON",
        show_banner=False,
        config_scan=False,
        engines=[engine],
        runtime_journal_sources=sources,
        **options,
    )
    return handle, engine


def _records(handle: Any) -> tuple[dict[str, object], ...]:
    journal = handle.context.capture.journal
    assert journal is not None
    return journal.records("transaction")


def _only(handle: Any) -> dict[str, object]:
    records = _records(handle)
    assert len(records) == 1
    return records[0]


# ported: TransactionRecorderTests.recordsACommittedRootTransaction
def test_transaction_journal_event_offered_once_per_transaction_with_bootui_fields() -> None:
    import inspect

    handle, engine = _install(transactions_slow_transaction_threshold_millis=60_000)
    try:
        frame = inspect.currentframe()
        assert frame is not None
        before_ns = time.perf_counter_ns()
        begin_line = frame.f_lineno + 1
        with engine.begin():
            pass
        after_ns = time.perf_counter_ns()
        record = _only(handle)
        assert set(record) == FIELDS
        assert record["source"] == "transaction"
        assert isinstance(record["epochMillis"], int)
        assert record["epochMillis"] > 0
        assert isinstance(record["durationNanos"], int)
        assert record["durationNanos"] >= 0
        assert isinstance(record["startNanos"], int)
        assert before_ns <= record["startNanos"] <= after_ns
        assert record["thread"] == threading.current_thread().name
        assert record["endThread"] == threading.current_thread().name
        assert record["dataSource"] is None
        assert record["failedOrSlow"] is False
        assert record["method"] == (
            f"{__name__}:{test_transaction_journal_event_offered_once_per_transaction_with_bootui_fields.__name__}"
            f":{begin_line}"
        )
        assert record["rolledBack"] is False
        assert record["nested"] is False
        assert record["savepoint"] is False
        assert record["readOnly"] is False
        assert record["isolation"] is None
        assert record["rollbackOnly"] is False
        assert record["failureClass"] is None
        assert record["begun"] is True
        assert record["boundaryKnown"] is True
        assert record["propagation"] == "REQUIRED"
    finally:
        handle.uninstall_capture()
        engine.dispose()


def test_commit_is_offered_at_the_commit_event_with_the_window_complete() -> None:
    class SlowCommitConnection:
        def __init__(self, connection: Any) -> None:
            self.connection = connection
            self.offered_before_dbapi_commit = False

        def __getattr__(self, name: str) -> Any:
            return getattr(self.connection, name)

        def commit(self) -> None:
            self.offered_before_dbapi_commit = len(_records(handle)) == 1
            time.sleep(0.03)
            self.connection.commit()

    base = sa.create_engine("sqlite://")
    engine = sa.create_engine("sqlite://", creator=lambda: SlowCommitConnection(base.pool._creator()))  # noqa: SLF001
    handle, engine = _install(engine=engine)
    try:
        with engine.connect() as conn:
            raw = conn.connection.dbapi_connection
            tx = conn.begin()
            conn.execute(sa.text("SELECT 1"))
            tx.commit()
            assert raw.offered_before_dbapi_commit is True
            record = _only(handle)
            assert isinstance(record["durationNanos"], int)
            assert record["durationNanos"] < 25_000_000
    finally:
        handle.uninstall_capture()
        engine.dispose()
        base.dispose()


def test_failed_dbapi_commit_offers_no_second_event() -> None:
    class FailingCommitConnection:
        def __init__(self, connection: Any) -> None:
            self.connection = connection

        def __getattr__(self, name: str) -> Any:
            return getattr(self.connection, name)

        def commit(self) -> None:
            raise RuntimeError("commit failure secret-token-value")

    base = sa.create_engine("sqlite://")
    engine = sa.create_engine("sqlite://", creator=lambda: FailingCommitConnection(base.pool._creator()))  # noqa: SLF001
    handle, engine = _install(engine=engine)
    try:
        with engine.connect() as conn:
            tx = conn.begin()
            with pytest.raises(RuntimeError):
                tx.commit()
        record = _only(handle)
        assert record["propagation"] == "REQUIRED"
        assert record["rolledBack"] is False
    finally:
        handle.uninstall_capture()
        engine.dispose()
        base.dispose()


def test_journal_trace_id_is_the_otel_id_and_request_id_is_the_requests(monkeypatch: pytest.MonkeyPatch) -> None:
    otel_id = "1" * 32
    handle, engine = _install()
    monkeypatch.setattr(otel, "current_trace_id", lambda: otel_id)
    token = REQUEST.set(RequestInfo("req-abc", handle.context.context_id, "GET", "/orders", None, 0, None))
    try:
        with engine.begin():
            pass
        record = _only(handle)
        assert record["requestId"] == "req-abc"
        assert record["traceId"] == otel_id
    finally:
        REQUEST.reset(token)
        handle.uninstall_capture()
        engine.dispose()


def test_offer_happens_outside_the_recorder_lock(monkeypatch: pytest.MonkeyPatch) -> None:
    handle, engine = _install()
    recorder = handle.context.capture.transactions
    journal = handle.context.capture.journal
    assert recorder is not None
    assert journal is not None
    original = journal.offer_flat
    lock_free: list[bool] = []

    def probe_lock(*args: Any, **kwargs: Any) -> bool:
        acquired: list[bool] = []

        def check() -> None:
            got = recorder._lock.acquire(blocking=False)  # noqa: SLF001
            acquired.append(got)
            if got:
                recorder._lock.release()  # noqa: SLF001

        thread = threading.Thread(target=check)
        thread.start()
        thread.join(timeout=2)
        lock_free.extend(acquired)
        return original(*args, **kwargs)

    monkeypatch.setattr(journal, "offer_flat", probe_lock)
    recorder.journal = journal  # the recorder keeps the method it finds when the journal is set
    try:
        with engine.begin():
            pass
        assert len(_records(handle)) == 1
        assert lock_free == [True]
    finally:
        handle.uninstall_capture()
        engine.dispose()


def test_transaction_event_carries_failure_class_never_error_text() -> None:
    class SampleTxFailure(RuntimeError):
        pass

    handle, engine = _install()
    try:
        recorder = handle.context.capture.transactions
        assert isinstance(recorder, transactions.TransactionRecorder)
        entry_id = recorder.begin(
            parent=None,
            method="orders:save",
            thread="MainThread",
            trace_id=None,
            connection_id="db-1",
            request_id="req-1",
            otel_trace_id=None,
        )
        recorder.end(entry_id, "UNKNOWN", SampleTxFailure("postgresql://admin:sensitive-text-99@db.local/app"))
        record = _only(handle)
        assert record["failureClass"] == f"{__name__}.{SampleTxFailure.__qualname__}"
        assert "sensitive-text-99" not in json.dumps(record)
    finally:
        handle.uninstall_capture()
        engine.dispose()


def test_listener_never_executes_sql_with_the_journal_producer() -> None:
    engine = sa.create_engine("sqlite://")
    statements: list[str] = []
    sa.event.listen(engine, "before_cursor_execute", lambda *_args: statements.append("sql"))
    handle, engine = _install(engine=engine)
    try:
        with engine.begin():
            pass
        assert statements == []
        assert len(_records(handle)) == 1
    finally:
        handle.uninstall_capture()
        engine.dispose()


def test_internal_transactions_are_not_journaled() -> None:
    handle, engine = _install()
    try:
        with internal(), engine.begin():
            pass
        assert _records(handle) == ()
        with engine.begin():
            pass
        assert len(_records(handle)) == 1
    finally:
        handle.uninstall_capture()
        engine.dispose()


def test_two_contexts_offer_to_their_own_journals() -> None:
    engine_one = sa.create_engine("sqlite://")
    engine_two = sa.create_engine("sqlite://")
    handle_one, engine_one = _install(engine=engine_one)
    handle_two, engine_two = _install(engine=engine_two)
    try:
        with engine_one.begin():
            pass
        assert len(_records(handle_one)) == 1
        assert _records(handle_two) == ()
        with engine_two.begin():
            pass
        assert len(_records(handle_one)) == 1
        assert len(_records(handle_two)) == 1
    finally:
        handle_two.uninstall_capture()
        handle_one.uninstall_capture()
        engine_two.dispose()
        engine_one.dispose()


def test_offer_failure_never_reaches_the_host(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    handle, engine = _install()
    journal = handle.context.capture.journal
    recorder = handle.context.capture.transactions
    assert journal is not None
    assert recorder is not None

    def boom(*_args: Any, **_kwargs: Any) -> bool:
        raise RuntimeError("journal failure")

    try:
        with monkeypatch.context() as patch:
            patch.setattr(journal, "offer_flat", boom)
            recorder.journal = journal  # the recorder keeps the method it finds when the journal is set
            with caplog.at_level("WARNING", logger="sharpit"), engine.begin():
                pass
        assert "transaction journal" in caplog.text
        assert _records(handle) == ()
        recorder.journal = journal
        with engine.begin():
            pass
        assert len(_records(handle)) == 1
    finally:
        handle.uninstall_capture()
        engine.dispose()


def test_autocommit_connection_offers_no_transaction_event() -> None:
    engine_level = sa.create_engine("sqlite://", isolation_level="AUTOCOMMIT")
    handle_engine, engine_level = _install(engine=engine_level)
    try:
        with engine_level.connect() as conn:
            conn.execute(sa.text("SELECT 1"))
        assert _records(handle_engine) == ()
    finally:
        handle_engine.uninstall_capture()
        engine_level.dispose()

    plain_engine = sa.create_engine("sqlite://")
    handle_opt, plain_engine = _install(engine=plain_engine)
    try:
        with plain_engine.connect().execution_options(isolation_level="AUTOCOMMIT") as conn:
            conn.execute(sa.text("SELECT 1"))
        assert _records(handle_opt) == ()
    finally:
        handle_opt.uninstall_capture()
        plain_engine.dispose()


def test_autocommit_connection_keeps_its_panel_row() -> None:
    engine = sa.create_engine("sqlite://", isolation_level="AUTOCOMMIT")
    handle, engine = _install(engine=engine)
    try:
        with engine.connect() as conn:
            conn.execute(sa.text("SELECT 1"))
        recorder = handle.context.capture.transactions
        assert isinstance(recorder, transactions.TransactionRecorder)
        assert recorder.report()["totalCaptured"] == 1
        assert _records(handle) == ()
    finally:
        handle.uninstall_capture()
        engine.dispose()


@pytest.mark.parametrize(
    ("engine_level", "connection_level", "events"),
    [("AUTOCOMMIT", "SERIALIZABLE", 1), ("SERIALIZABLE", "AUTOCOMMIT", 0)],
)
def test_the_isolation_level_of_a_connection_overrides_that_of_its_engine(
    engine_level: str, connection_level: str, events: int
) -> None:
    handle, engine = _install(engine=sa.create_engine("sqlite://", isolation_level=engine_level))
    try:
        with engine.connect().execution_options(isolation_level=connection_level) as conn, conn.begin():
            pass
        assert len(_records(handle)) == events
    finally:
        handle.uninstall_capture()
        engine.dispose()


def test_undetectable_autocommit_degrades_to_no_claim(monkeypatch: pytest.MonkeyPatch) -> None:
    engine = sa.create_engine("sqlite://")
    handle, engine = _install(engine=engine)
    try:
        monkeypatch.delattr(engine.dialect, "_on_connect_isolation_level", raising=False)
        with engine.connect() as conn:
            monkeypatch.setattr(conn, "get_execution_options", lambda: (_ for _ in ()).throw(RuntimeError("drift")))
            with conn.begin():
                conn.execute(sa.text("SELECT 1"))
        record = _only(handle)
        assert record["boundaryKnown"] is True
        assert record["propagation"] == "REQUIRED"
    finally:
        handle.uninstall_capture()
        engine.dispose()


def test_transaction_journal_source_not_produced_when_the_listener_cannot_run() -> None:
    from sharpit.engine.collectors.insights.service import insights_service
    from sharpit.engine.collectors.insights.snapshot import PRODUCED_SOURCES
    from sharpit.fastapi.capture import HOOK_TRANSACTIONS

    not_recorded = "The runtime journal does not record the {} source (SHARPIT_RUNTIME_JOURNAL_SOURCES)."
    not_armed = (
        "The {} source is enabled in the runtime journal, but its listener is not armed here "
        "(SQLAlchemy is not imported or its listeners are suspended): nothing is recorded."
    )
    assert "transaction" in PRODUCED_SOURCES
    handle, engine = _install()
    try:
        kind = "transaction-across-remote-call"
        armed = next(c for c in insights_service(handle.context).report()["checks"] if c["kind"] == kind)
        assert armed["reason"] != not_recorded.format("transaction")
        assert armed["reason"] != not_armed.format("transaction")

        handle.context.capture.wiring.suspend_hook(HOOK_TRANSACTIONS)
        suspended = next(c for c in insights_service(handle.context).report()["checks"] if c["kind"] == kind)
        assert suspended["status"] == "NOT_APPLICABLE"
        assert suspended["reason"] == not_armed.format("transaction")

        handle.context.capture.wiring.resume_hook(HOOK_TRANSACTIONS)
        with engine.begin():
            pass
        assert len(_records(handle)) == 1
    finally:
        handle.uninstall_capture()
        engine.dispose()

    disabled_capture, engine_two = _install(
        sources=("transaction", "http", "sql", "exception"), transactions_enabled=False
    )
    try:
        journal_two = disabled_capture.context.capture.journal
        assert journal_two is not None
        journal_two.offer({"source": "http", "requestId": "r1", "status": 200, "route": "GET /a"})
        journal_two.offer({"source": "exception", "exceptionClass": "x.B", "requestId": "r1"})
        checks = {c["kind"]: c for c in insights_service(disabled_capture.context).report()["checks"]}
        check = checks["transaction-across-remote-call"]
        assert check["status"] == "NOT_APPLICABLE"
        assert check["reason"] != not_armed.format("transaction")
        assert "SHARPIT_TRANSACTIONS_ENABLED=false" in str(check["reason"])
        errors_check = checks["errors-behind-2xx"]
        assert "SHARPIT_TRANSACTIONS_ENABLED=false" in str(errors_check["reason"])
        assert "not armed" not in str(errors_check["reason"])
    finally:
        disabled_capture.uninstall_capture()
        engine_two.dispose()


def test_panel_disabled_reports_hidden_not_no_eligible_work() -> None:
    from sharpit.engine.collectors.insights.service import insights_service

    handle, engine = _install(panels={"transactions": {"enabled": False}})
    try:
        report = insights_service(handle.context).report()
        checks = {c["kind"]: c for c in report["checks"]}
        for kind in ("split-transaction-writes", "transaction-across-remote-call"):
            assert checks[kind]["status"] == "NOT_APPLICABLE"
            assert checks[kind]["reason"] == "The transactions panel, whose evidence this reads, is disabled."
    finally:
        handle.uninstall_capture()
        engine.dispose()


# ported: TransactionRecorderTests.distinguishesPhysicalChildrenSavepointsAndFailedBeginsInBothReports
def test_savepoint_without_a_recorded_root_is_not_independent() -> None:
    engine = sa.create_engine("sqlite://")
    handle = None
    try:
        with engine.connect() as conn:
            outer = conn.begin()
            handle, engine = _install(engine=engine)
            sp = conn.begin_nested()
            sp.commit()
            record = _only(handle)
            assert record["savepoint"] is True
            assert record["nested"] is False
            assert record["propagation"] == "NESTED"
            assert record["begun"] is True
            assert record["boundaryKnown"] is True
            assert record["rolledBack"] is False
            outer.rollback()
    finally:
        if handle is not None:
            handle.uninstall_capture()
        engine.dispose()


# ported: TransactionRecorderTests.tracksParentChildNestingOnTheSameThread
def test_savepoint_inside_a_root_is_nested_and_commits_with_it() -> None:
    handle, engine = _install()
    try:
        with engine.connect() as conn:
            outer = conn.begin()
            sp = conn.begin_nested()
            sp.commit()
            outer.commit()
        records = _records(handle)
        assert len(records) == 2
        sp_event, root_event = records
        assert sp_event["savepoint"] is True
        assert sp_event["nested"] is True
        assert sp_event["propagation"] == "NESTED"
        assert sp_event["rolledBack"] is False
        assert root_event["savepoint"] is False
        assert root_event["nested"] is False
        assert root_event["propagation"] == "REQUIRED"
        assert root_event["rolledBack"] is False
    finally:
        handle.uninstall_capture()
        engine.dispose()


def test_rollback_is_offered_with_rolled_back_true() -> None:
    handle, engine = _install(transactions_slow_transaction_threshold_millis=60_000)
    try:
        with engine.connect() as conn:
            tx = conn.begin()
            tx.rollback()
        record = _only(handle)
        assert record["rolledBack"] is True
        assert record["failedOrSlow"] is False
        assert record["boundaryKnown"] is True
        assert record["begun"] is True
        assert record["propagation"] == "REQUIRED"
    finally:
        handle.uninstall_capture()
        engine.dispose()


def test_rolled_back_transaction_is_failed_or_slow_only_with_error_or_slow() -> None:
    class RollbackCause(RuntimeError):
        pass

    handle, engine = _install(transactions_slow_transaction_threshold_millis=10)
    try:
        recorder = handle.context.capture.transactions
        assert isinstance(recorder, transactions.TransactionRecorder)
        err_id = recorder.begin(
            parent=None, method="orders:err", thread="MainThread", trace_id=None, connection_id="c1"
        )
        recorder.end(err_id, "ROLLED_BACK", RollbackCause("secret"))
        slow_id = recorder.begin(
            parent=None, method="orders:slow", thread="MainThread", trace_id=None, connection_id="c1"
        )
        time.sleep(0.02)
        recorder.end(slow_id, "ROLLED_BACK")
        err_rec, slow_rec = _records(handle)
        assert err_rec["rolledBack"] is True
        assert err_rec["failureClass"] == f"{__name__}.{RollbackCause.__qualname__}"
        assert err_rec["failedOrSlow"] is True
        assert slow_rec["rolledBack"] is True
        assert slow_rec["failureClass"] is None
        assert slow_rec["failedOrSlow"] is True
    finally:
        handle.uninstall_capture()
        engine.dispose()


def test_unknown_outcome_is_offered_with_an_unknown_boundary() -> None:
    handle, engine = _install()
    try:
        recorder = handle.context.capture.transactions
        assert isinstance(recorder, transactions.TransactionRecorder)
        entry_id = recorder.begin(
            parent=None,
            method="orders:orphan",
            thread="MainThread",
            trace_id=None,
            connection_id="db-1",
            request_id="req-1",
            otel_trace_id=None,
        )
        recorder.end(entry_id, "UNKNOWN")
        record = _only(handle)
        assert record["rolledBack"] is False
        assert record["boundaryKnown"] is False
        assert record["failedOrSlow"] is True
        assert record["begun"] is True
        assert record["propagation"] == "UNKNOWN"
    finally:
        handle.uninstall_capture()
        engine.dispose()


def test_evicted_open_row_offers_nothing() -> None:
    from sharpit.engine.capture.journal import RuntimeJournal
    from sharpit.engine.masking import Masker

    journal = RuntimeJournal(sources=("transaction",))
    recorder = transactions.TransactionRecorder(
        Masker("MASKED", True, None),
        application=lambda: None,
        max_entries=1,
        journal=journal,
    )
    first_id = recorder.begin(parent=None, method="m1", thread="MainThread", trace_id=None, connection_id="c1")
    second_id = recorder.begin(parent=None, method="m2", thread="MainThread", trace_id=None, connection_id="c1")
    _ = recorder.begin(parent=None, method="m3", thread="MainThread", trace_id=None, connection_id="c1")
    assert journal.records("transaction") == ()
    recorder.end(first_id, "COMMITTED")
    assert journal.records("transaction") == ()
    recorder.end(second_id, "COMMITTED")
    assert len(journal.records("transaction")) == 1


def test_paused_panel_bounds_open_rows_and_counts_evicted_journal_drops() -> None:
    from sharpit.engine.capture.journal import RuntimeJournal
    from sharpit.engine.masking import Exposure, Masker

    journal = RuntimeJournal(sources=("transaction",))
    recorder = transactions.TransactionRecorder(
        Masker(Exposure.MASKED, True, None),
        application=lambda: None,
        max_entries=2,
        recording=False,
        journal=journal,
    )
    for i in range(6):
        recorder.begin(parent=None, method=f"m{i}", thread="MainThread", trace_id=None, connection_id=f"c{i}")

    assert len(recorder._open) <= 4  # noqa: SLF001
    assert journal.status()["dropped"].get("transaction", 0) == 2


def test_evicted_open_row_exceeding_bound_counts_dropped_and_clear_does_not() -> None:
    from sharpit.engine.capture.journal import RuntimeJournal
    from sharpit.engine.masking import Exposure, Masker

    journal = RuntimeJournal(sources=("transaction",))
    recorder = transactions.TransactionRecorder(
        Masker(Exposure.MASKED, True, None),
        application=lambda: None,
        max_entries=1,
        journal=journal,
    )
    recorder.begin(parent=None, method="m1", thread="MainThread", trace_id=None, connection_id="c1")
    second_id = recorder.begin(parent=None, method="m2", thread="MainThread", trace_id=None, connection_id="c2")
    recorder.begin(
        parent=None, method="m3", thread="MainThread", trace_id=None, connection_id="c3", journal_offer=False
    )
    assert journal.status()["dropped"].get("transaction", 0) == 1

    recorder.clear()
    assert journal.status()["dropped"].get("transaction", 0) == 1
    recorder.end(second_id, "COMMITTED")
    assert [r["method"] for r in journal.records("transaction")] == ["m2"]


def test_clear_empties_finished_buffer_and_records_in_flight_rows_in_panel_on_end() -> None:
    from sharpit.engine.capture.journal import RuntimeJournal
    from sharpit.engine.masking import Exposure, Masker

    journal = RuntimeJournal(sources=("transaction",))
    recorder = transactions.TransactionRecorder(
        Masker(Exposure.MASKED, True, None),
        application=lambda: None,
        max_entries=2,
        journal=journal,
    )
    t0 = recorder.begin(parent=None, method="m0", thread="MainThread", trace_id=None, connection_id="c0")
    recorder.end(t0, "COMMITTED")
    t1 = recorder.begin(parent=None, method="m1", thread="MainThread", trace_id=None, connection_id="c1")
    t2 = recorder.begin(
        parent=None, method="m2", thread="MainThread", trace_id=None, connection_id="c2", journal_offer=False
    )
    recorder.clear()
    assert recorder.report()["entries"] == []
    assert journal.status()["dropped"] == {}

    recorder.end(t1, "COMMITTED")
    recorder.end(t2, "COMMITTED")
    records = journal.records("transaction")
    assert [r["method"] for r in records] == ["m0", "m1"]
    entries = recorder.report()["entries"]
    assert [(e["methodName"], e["status"]) for e in entries] == [("m2", "COMMITTED"), ("m1", "COMMITTED")]
    assert journal.status()["dropped"] == {}


def test_suspended_journal_with_active_panel_offers_no_transaction_event(monkeypatch: pytest.MonkeyPatch) -> None:
    handle, engine = _install()
    journal = handle.context.capture.journal
    assert journal is not None
    offered: list[object] = []
    original = journal.offer_flat
    monkeypatch.setattr(journal, "offer_flat", lambda *a, **kw: offered.append(a) or original(*a, **kw))
    try:
        journal.suspend()
        with engine.begin():
            pass
        assert offered == []
        assert _records(handle) == ()
        assert journal.status()["dropped"] == {}
    finally:
        handle.uninstall_capture()
        engine.dispose()


def test_build_event_size_and_started_match_journal_accounting() -> None:
    from sharpit.engine.capture import journal as journal_module
    from sharpit.engine.capture import transaction_journal

    cases = [
        (None, None, None, True, True, False, False),
        ("0" * 32, "req-1", RuntimeError("boom"), False, False, False, False),
        (None, "req-2", ValueError("bad"), True, False, True, True),
        ("a" * 16, None, None, True, True, True, False),
    ]
    for trace_id, request_id, error, begun, boundary_known, nested, savepoint in cases:
        event, size, started = transaction_journal.event_packet(
            epoch_millis=1_700_000_000_123,
            duration_nanos=45_000,
            trace_id=trace_id,
            request_id=request_id,
            thread="worker-1",
            end_thread=None,
            failed_or_slow=not begun,
            method="orders:save",
            rolled_back=False,
            nested=nested,
            savepoint=savepoint,
            start_nanos=123_456,
            fail_cls=transaction_journal.failure_class(error),
            begun=begun,
            boundary_known=boundary_known,
        )
        assert size == journal_module._flat(event)[1]  # noqa: SLF001
        assert started == journal_module._started(event, 0)  # noqa: SLF001


def test_begin_skips_metadata_when_untargeted_and_avoids_duplicate_accepts(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from sharpit.fastapi.capture import HOOK_TRANSACTIONS

    metadata_calls: list[str] = []
    handle, engine = _install()
    try:
        handle.context.capture.wiring.suspend_hook(HOOK_TRANSACTIONS)
        monkeypatch.setattr(otel, "current_trace_id", lambda: metadata_calls.append("otel") or None)
        monkeypatch.setattr(transactions, "_connection_id", lambda _c: metadata_calls.append("conn") or None)
        monkeypatch.setattr(transactions, "_is_autocommit", lambda _c: metadata_calls.append("auto") or False)
        with engine.begin():
            pass
        assert metadata_calls == []
    finally:
        handle.uninstall_capture()
        engine.dispose()

    handle_paused, engine_paused = _install()
    try:
        recorder = handle_paused.context.capture.transactions
        journal = handle_paused.context.capture.journal
        assert isinstance(recorder, transactions.TransactionRecorder)
        assert journal is not None
        recorder.set_recording(False)
        accept_calls: list[str] = []
        original_accepts = journal.accepts

        def spy_accepts(source: str) -> bool:
            accept_calls.append(source)
            return original_accepts(source)

        monkeypatch.setattr(journal, "accepts", spy_accepts)
        with engine_paused.connect() as conn:
            tx = conn.begin()
            assert accept_calls == ["transaction"]
            tx.commit()
    finally:
        handle_paused.uninstall_capture()
        engine_paused.dispose()


def test_rollback_after_integrity_error_sets_failed_or_slow_and_failure_class() -> None:
    from sqlalchemy.orm import Session

    engine = sa.create_engine("sqlite://")
    with engine.begin() as conn:
        conn.execute(sa.text("create table orders (id integer primary key)"))
    handle, engine = _install(engine=engine, transactions_slow_transaction_threshold_millis=60_000)
    try:
        with Session(engine) as db:
            db.execute(sa.text("insert into orders (id) values (1)"))
            try:
                db.execute(sa.text("insert into orders (id) values (1)"))
            except sa.exc.IntegrityError:
                db.rollback()
        with Session(engine) as db:
            db.execute(sa.text("insert into orders (id) values (2)"))
            try:
                db.execute(sa.text("insert into orders (id) values (2)"))
            except sa.exc.IntegrityError:
                db.commit()
        records = _records(handle)
        assert len(records) == 2
        rolled_back, committed = records
        assert rolled_back["rolledBack"] is True
        assert rolled_back["failedOrSlow"] is True
        assert rolled_back["failureClass"] == "sqlalchemy.exc.IntegrityError"
        assert committed["rolledBack"] is False
        assert committed["failedOrSlow"] is False
        assert committed["failureClass"] is None
    finally:
        handle.uninstall_capture()
        engine.dispose()


def test_offer_journal_resolves_offer_flat_once_when_journal_is_bound(monkeypatch: pytest.MonkeyPatch) -> None:
    handle, engine = _install()
    journal = handle.context.capture.journal
    assert journal is not None
    lookups: list[str] = []
    real_getattr = getattr

    def spy_getattr(obj: object, name: str, *default: object) -> object:
        if obj is journal and name == "offer_flat":
            lookups.append(name)
        return real_getattr(obj, name, *default)

    monkeypatch.setattr(transactions, "getattr", spy_getattr, raising=False)
    try:
        for _ in range(5):
            with engine.begin():
                pass
        assert len(_records(handle)) == 5
        assert lookups == []
    finally:
        handle.uninstall_capture()
        engine.dispose()


def test_evicted_open_row_with_request_id_offers_incomplete_stub_and_counts_drop() -> None:
    from sharpit.engine.capture.journal import RuntimeJournal
    from sharpit.engine.masking import Exposure, Masker

    journal = RuntimeJournal(sources=("transaction",))
    recorder = transactions.TransactionRecorder(
        Masker(Exposure.MASKED, True, None),
        application=lambda: None,
        max_entries=1,
        journal=journal,
    )
    recorder.begin(
        parent=None,
        method="hold",
        thread="MainThread",
        trace_id="req-hold",
        connection_id="c1",
        request_id="req-hold",
    )
    recorder.begin(parent=None, method="open1", thread="MainThread", trace_id=None, connection_id="c2")
    recorder.begin(parent=None, method="open2", thread="MainThread", trace_id=None, connection_id="c3")

    assert journal.status()["dropped"].get("transaction", 0) == 1
    records = journal.records("transaction")
    assert len(records) == 1
    stub = records[0]
    assert stub["requestId"] == "req-hold"
    assert stub["durationNanos"] == -1
    assert stub["begun"] is True
    assert stub["boundaryKnown"] is False
    assert int(stub["startNanos"]) >= 0


def test_transaction_journal_event_records_end_thread_when_completed_on_another_thread() -> None:
    import threading

    engine = sa.create_engine("sqlite://", connect_args={"check_same_thread": False})
    handle, engine = _install(engine=engine)
    main_thread = threading.current_thread().name
    try:
        with engine.connect() as conn:
            tx = conn.begin()

            def finish() -> None:
                tx.commit()

            t = threading.Thread(target=finish, name="tx-finisher")
            t.start()
            t.join()

        record = _only(handle)
        assert record["thread"] == main_thread
        assert record.get("endThread") == "tx-finisher"
    finally:
        handle.uninstall_capture()
        engine.dispose()


def test_outer_rollback_keeps_error_after_inner_savepoint_release_and_clears_last_error() -> None:
    engine = sa.create_engine("sqlite://")
    with engine.begin() as conn:
        conn.execute(sa.text("create table t (id integer primary key)"))
    handle, engine = _install(engine=engine, transactions_slow_transaction_threshold_millis=60_000)
    try:
        with engine.connect() as conn:
            tx = conn.begin()
            conn.execute(sa.text("insert into t (id) values (1)"))
            with contextlib.suppress(sa.exc.IntegrityError):
                conn.execute(sa.text("insert into t (id) values (1)"))
            sp = conn.begin_nested()
            conn.execute(sa.text("insert into t (id) values (2)"))
            sp.commit()
            tx.rollback()
            assert transactions.LAST_ERROR not in conn.info

            tx2 = conn.begin()
            conn.execute(sa.text("insert into t (id) values (1)"))
            sp2 = conn.begin_nested()
            try:
                conn.execute(sa.text("insert into t (id) values (1)"))
            except sa.exc.IntegrityError:
                sp2.rollback()
            assert transactions.LAST_ERROR not in conn.info
            tx2.rollback()
            assert transactions.LAST_ERROR not in conn.info

        records = _records(handle)
        assert len(records) == 4
        sp_rec, outer_rec, sp2_rec, outer2_rec = records
        assert sp_rec["savepoint"] is True
        assert sp_rec["failedOrSlow"] is False
        assert sp_rec["failureClass"] is None
        assert outer_rec["savepoint"] is False
        assert outer_rec["rolledBack"] is True
        assert outer_rec["failedOrSlow"] is True
        assert outer_rec["failureClass"] == "sqlalchemy.exc.IntegrityError"
        assert sp2_rec["savepoint"] is True
        assert sp2_rec["rolledBack"] is True
        assert sp2_rec["failedOrSlow"] is True
        assert sp2_rec["failureClass"] == "sqlalchemy.exc.IntegrityError"
        assert outer2_rec["savepoint"] is False
        assert outer2_rec["rolledBack"] is True
        assert outer2_rec["failedOrSlow"] is False
        assert outer2_rec["failureClass"] is None
    finally:
        handle.uninstall_capture()
        engine.dispose()


def test_rebind_journal_mid_finish_keeps_offer_flat_consistent_with_captured_journal() -> None:
    from sharpit.engine.masking import Exposure, Masker

    class PlainJournal:
        def __init__(self, on_accepts: Any = None) -> None:
            self.offered: list[object] = []
            self._on_accepts = on_accepts

        def accepts(self, _source: str) -> bool:
            if self._on_accepts is not None:
                self._on_accepts()
            return True

        def offer(self, event: object) -> bool:
            self.offered.append(event)
            return True

        def records(self, _source: str) -> tuple[dict[str, object], ...]:
            return ()

        def count_dropped(self, _key: str) -> None:
            return None

    class FlatJournal(PlainJournal):
        def offer_flat(self, event: object, _size: int, _started: int, _flagged: bool) -> bool:
            self.offered.append(event)
            return True

    recorder = transactions.TransactionRecorder(Masker(Exposure.MASKED, True, None), application=lambda: None)
    j2 = FlatJournal()
    j1 = PlainJournal(on_accepts=lambda: setattr(recorder, "journal", j2))
    recorder.journal = j1
    entry_id = recorder.begin(parent=None, method="m1", thread="MainThread", trace_id=None, connection_id="c1")
    recorder.end(entry_id, "COMMITTED")

    assert len(j1.offered) == 1
    assert j2.offered == []
