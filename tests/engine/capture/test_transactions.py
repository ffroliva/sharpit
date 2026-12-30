from __future__ import annotations

import inspect
import threading
from collections.abc import Callable
from typing import Any

import pytest

from sharpit.engine.capture.sqltrace import SqlTraceRecorder
from sharpit.engine.capture.transactions import TransactionRecorder
from sharpit.engine.masking import Masker
from sharpit.engine.sqltext import Dialect


# ported: TransactionRecorderTests.recordsACommittedRootTransaction
def test_records_committed_root() -> None:
    recorder = TransactionRecorder(Masker("MASKED", True, None), application=lambda: None)
    entry_id = recorder.begin(
        parent=None, method="orders:create", thread="MainThread", trace_id=None, connection_id="db-1"
    )
    assert entry_id > 0, "a captured transaction must receive a positive id"
    recorder.end(entry_id, "COMMITTED")
    report = recorder.report()
    assert report["entries"][0]["status"] == "COMMITTED", "committing a root transaction must retain its status"


# ported: TransactionRecorderTests.recordsARolledBackTransactionWithErrorMessage
def test_records_rolled_back() -> None:
    recorder = _recorder()
    entry_id = _begin(recorder)
    recorder.end(entry_id, "ROLLED_BACK", RuntimeError("rolled back"))
    assert recorder.report()["entries"][0]["status"] == "ROLLED_BACK", (
        "rolling back a root transaction must retain its status"
    )


def _recorder(**options: object) -> TransactionRecorder:
    return TransactionRecorder(Masker("MASKED", True, None), application=lambda: None, **options)  # type: ignore[arg-type]


def _begin(recorder: TransactionRecorder, connection_id: str | None = "db-1", **options: bool) -> int:
    return recorder.begin(
        parent=None,
        method="orders:create",
        thread="MainThread",
        trace_id=None,
        connection_id=connection_id,
        **options,
    )


# ported: TransactionRecorderTests.evictsOldestEntryOnceBufferIsFull
def test_bounded_entries_report_stats() -> None:
    recorder = _recorder(max_entries=1)
    first = _begin(recorder)
    recorder.end(first, "COMMITTED")
    second = _begin(recorder)
    recorder.end(second, "ROLLED_BACK")
    report = recorder.report()
    assert report["bufferSize"] == 1, "the transaction ring must respect max_entries"
    assert report["totalCaptured"] == 2, "totalCaptured must include evicted transactions"
    assert report["stats"]["evicted"] == 1, "the report must count evicted transactions"
    assert report["stats"]["rolledBackCount"] == 1, "retained rolled back transactions must be counted"
    assert report["entries"][0]["status"] == "ROLLED_BACK", "the ring must retain its newest transaction"


def test_buffer_size_reports_capacity_when_empty() -> None:
    recorder = _recorder(max_entries=7)
    assert recorder.report()["bufferSize"] == 7, "bufferSize must report the configured ring capacity"


def test_flags_slow_and_held() -> None:
    recorder = _recorder(slow_threshold_ms=0, hold_threshold_ms=0)
    entry_id = _begin(recorder)
    recorder.end(entry_id, "COMMITTED")
    row = recorder.report()["entries"][0]
    assert row["slow"] is False, "a zero slow threshold must disable slow transaction flags"
    assert row["connectionHeld"] is False, "a zero hold threshold must disable held connection flags"


# ported: TransactionRecorderTests.clearEmptiesTheBufferWithoutResettingTotalCaptured
# ported: TransactionRecorderTests.beginTransactionReturnsSentinelWhenPaused
def test_paused_records_nothing() -> None:
    recorder = _recorder(recording=False)
    entry_id = _begin(recorder)
    assert entry_id == -1, "a paused recorder must return the sentinel id"
    assert recorder.report()["entries"] == [], "a paused recorder must not retain transactions"


# ported: TransactionRecorderTests.clearEmptiesTheBufferWithoutResettingTotalCaptured
def test_clear_empties_the_buffer_without_resetting_total_captured() -> None:
    recorder = _recorder()
    recorder.end(_begin(recorder), "COMMITTED")
    recorder.clear()
    report = recorder.report()
    assert report["entries"] == [], "clear must empty the transaction buffer"
    assert report["totalCaptured"] == 1, "clear must not reset totalCaptured"


# ported: TransactionRecorderTests.completeTransactionIgnoresSentinelAndUnknownIds
def test_unknown_end_ignored() -> None:
    recorder = _recorder()
    entry_id = _begin(recorder)
    recorder.end(-1, "COMMITTED")
    recorder.end(entry_id + 1, "COMMITTED")
    assert recorder.report()["entries"][0]["id"] == entry_id, "an unknown completion must leave entries unchanged"


# derived: masked transaction error message
def test_error_message_is_masked() -> None:
    recorder = _recorder()
    entry_id = _begin(recorder)
    recorder.end(entry_id, "UNKNOWN", RuntimeError("failed postgresql://user:secret@db.local/app"))
    message = recorder.report()["entries"][0]["errorMessage"]
    assert "secret" not in message, "transaction errors must not expose connection passwords"
    assert "******" in message, "masked transaction errors must show the configured mask"


def test_sql_trace_unavailable_warning() -> None:
    recorder = _recorder()
    entry_id = _begin(recorder)
    recorder.end(entry_id, "COMMITTED")
    warnings = recorder.report()["warnings"]
    assert warnings == ["SQL Trace is not active, so SQL statement/connection counts are not correlated."], (
        "missing SQL Trace must explain why statement counts are unavailable"
    )


@pytest.mark.parametrize(
    ("statements", "warnings"),
    [
        (1000, []),
        (
            1001,
            [
                "The SQL statement count of at least one transaction is unknown: since it began, more than 1,000 "
                "statements of any connection were recorded, one of them left the SQL Trace buffer, SQL Trace was "
                "paused, the connection could not be identified, or request sampling left out its request."
            ],
        ),
    ],
)
def test_the_report_says_why_a_statement_count_is_unknown(statements: int, warnings: list[str]) -> None:
    trace = SqlTraceRecorder(Masker("MASKED", True, None), max_entries=2000)
    recorder = _recorder(sql_trace=trace)
    entry_id = _begin(recorder)
    for _ in range(statements):
        trace.record("select 1", duration_ns=1, thread="job", connection_id="db-2", dialect=Dialect.SQLITE)
    recorder.end(entry_id, "COMMITTED")
    assert recorder.report()["warnings"] == warnings


def test_only_a_listed_row_takes_the_place_of_another_in_a_full_buffer() -> None:
    recorder = _recorder(max_entries=2)

    def listed() -> list[object]:
        return [entry["id"] for entry in recorder.report()["entries"]]

    first, second = (_begin(recorder) for _ in range(2))
    recorder.end(first, "COMMITTED")
    _begin(recorder, sampled=False)
    assert sorted(listed()) == [first, second]
    third = _begin(recorder)
    assert sorted(listed()) == [second, third]


def test_the_statement_count_is_unknown_without_sql_trace() -> None:
    recorder = _recorder()
    recorder.end(_begin(recorder), "COMMITTED")
    assert recorder.report()["entries"][0]["sqlStatementCount"] is None


# ported: TransactionRecorderTests.tracksParentChildNestingOnTheSameThread
def test_savepoint_is_a_child_entry(monkeypatch) -> None:
    from types import SimpleNamespace

    from sharpit.engine.capture.transactions import tx_begin, tx_commit, tx_release_savepoint, tx_savepoint
    from sharpit.engine.sources import dispatch

    recorder = _recorder()
    context = SimpleNamespace(
        context_id="test-context",
        capture=SimpleNamespace(transactions=recorder, wiring=SimpleNamespace(hook_failed=lambda *_: None)),
        settings=SimpleNamespace(
            transactions_enabled=True,
            panels={"transactions": SimpleNamespace(enabled=True)},
            sql_trace_capture_call_site=False,
        ),
    )
    connection = SimpleNamespace(info={}, engine=object(), connection=SimpleNamespace(dbapi_connection=object()))
    monkeypatch.setattr(dispatch, "_targets", lambda _engine: [context])
    tx_begin(connection)
    outer_id = connection.info["sharpit_tx"][0][1]
    tx_savepoint(connection, "sa_savepoint_1")
    tx_release_savepoint(connection, "sa_savepoint_1", None)
    tx_commit(connection)
    rows = recorder.report()["entries"]
    assert len(rows) == 2, "a savepoint must be represented as a child transaction entry"
    child = next(row for row in rows if row["parentId"] is not None)
    assert child["parentId"] == outer_id, "the savepoint entry must point to its outer transaction"
    outer = next(row for row in rows if row["id"] == outer_id)
    assert outer["status"] == "COMMITTED", "releasing a savepoint must not close its outer transaction"


def test_kept_savepoint_clears_parent_id_when_outer_was_left_out_by_sampling() -> None:
    recorder = _recorder()
    outer_id = recorder.begin(
        parent=None,
        method="outer",
        thread="worker",
        trace_id="req-unsampled",
        connection_id=None,
        request_id="req-unsampled",
        sampled=False,
    )
    savepoint_id = recorder.begin(
        parent=outer_id,
        method="inner",
        thread="worker",
        trace_id="req-unsampled",
        connection_id=None,
        request_id="req-unsampled",
        savepoint=True,
        sampled=False,
    )
    recorder.end(savepoint_id, "ROLLED_BACK", error=ValueError("savepoint failed"), settle=False)
    recorder.end(outer_id, "COMMITTED", settle=True)
    recorder.settle(outer_id)

    report = recorder.report()
    entries = report["entries"]
    assert [entry["id"] for entry in entries] == [savepoint_id]
    assert entries[0]["parentId"] is None
    assert entries[0]["propagation"] == "PARTICIPATING"
    assert report["stats"]["nestedCount"] == 0


def test_evicted_outer_row_clears_savepoint_parent_id_without_calling_it_new() -> None:
    recorder = _recorder(max_entries=2)
    outer_id = recorder.begin(parent=None, method="outer", thread="worker", trace_id=None, connection_id=None)
    savepoint_id = recorder.begin(
        parent=outer_id, method="inner", thread="worker", trace_id=None, connection_id=None, savepoint=True
    )
    recorder.end(savepoint_id, "COMMITTED")
    recorder.end(outer_id, "COMMITTED")
    before = recorder.report()
    before_sp = next(entry for entry in before["entries"] if entry["id"] == savepoint_id)
    assert before_sp["parentId"] == outer_id
    assert before_sp["propagation"] == "PARTICIPATING"
    assert before["stats"]["nestedCount"] == 1

    third_id = recorder.begin(parent=None, method="third", thread="worker", trace_id=None, connection_id=None)
    recorder.end(third_id, "COMMITTED")
    after = recorder.report()
    assert [entry["id"] for entry in after["entries"]] == [third_id, savepoint_id]
    after_sp = next(entry for entry in after["entries"] if entry["id"] == savepoint_id)
    assert after_sp["parentId"] is None
    assert after_sp["propagation"] == "PARTICIPATING"
    assert after["stats"]["nestedCount"] == 0


def test_connection_event_slot_records_real_sqlite_transaction(monkeypatch) -> None:
    from types import SimpleNamespace

    import pytest

    from sharpit.engine.capture.transactions import attach
    from sharpit.engine.sources import dispatch

    sa = pytest.importorskip("sqlalchemy")
    recorder = _recorder()
    context = SimpleNamespace(
        context_id="sqlite-context",
        capture=SimpleNamespace(transactions=recorder, wiring=SimpleNamespace(hook_failed=lambda *_: None)),
        settings=SimpleNamespace(
            transactions_enabled=True,
            panels={"transactions": SimpleNamespace(enabled=True)},
            sql_trace_capture_call_site=False,
        ),
    )
    monkeypatch.setattr(dispatch, "_targets", lambda _engine: [context])
    engine = sa.create_engine("sqlite://")
    remove = attach()
    assert remove is not None, "the connection event slot should attach when SQLAlchemy is loaded"
    try:
        with engine.connect() as connection:
            transaction = connection.begin()
            transaction.commit()
    finally:
        remove()
        engine.dispose()
    report = recorder.report()
    assert report["totalCaptured"] == 1, "the real SQLite begin event must be captured once"
    assert report["entries"][0]["status"] == "COMMITTED", "the real SQLite commit event must close the entry"


def test_failed_commit_is_unknown_with_masked_error_and_commit_duration(monkeypatch) -> None:
    import time
    from types import SimpleNamespace

    import pytest

    from sharpit.engine.capture.transactions import attach
    from sharpit.engine.sources import dispatch

    sa = pytest.importorskip("sqlalchemy")
    recorder = _recorder()
    context = SimpleNamespace(
        context_id="failed-commit-context",
        capture=SimpleNamespace(transactions=recorder, wiring=SimpleNamespace(hook_failed=lambda *_: None)),
        settings=SimpleNamespace(
            transactions_enabled=True,
            panels={"transactions": SimpleNamespace(enabled=True)},
            sql_trace_capture_call_site=False,
        ),
    )
    monkeypatch.setattr(dispatch, "_targets", lambda _engine: [context])

    class FailingCommitConnection:
        def __init__(self, connection) -> None:
            self.connection = connection

        def __getattr__(self, name: str):
            return getattr(self.connection, name)

        def commit(self) -> None:
            time.sleep(0.01)
            raise RuntimeError("failed postgresql://user:secret@db.local/app")

    base_engine = sa.create_engine("sqlite://")
    engine = sa.create_engine("sqlite://", creator=lambda: FailingCommitConnection(base_engine.pool._creator()))
    remove = attach()
    assert remove is not None, "the connection event slot should attach when SQLAlchemy is loaded"
    try:
        with engine.connect() as connection:
            transaction = connection.begin()
            with pytest.raises(RuntimeError):
                transaction.commit()
    finally:
        remove()
        engine.dispose()
        base_engine.dispose()

    row = recorder.report()["entries"][0]
    assert row["status"] == "UNKNOWN", "a failed DBAPI commit must never be reported as committed"
    assert "secret" not in row["errorMessage"], "a failed commit must not expose connection passwords"
    assert row["durationMillis"] >= 10, "failed transaction duration must include time spent in DBAPI commit"


def test_savepoint_closes_one_child_per_context(monkeypatch) -> None:
    from types import SimpleNamespace

    from sharpit.engine.capture.transactions import tx_begin, tx_release_savepoint, tx_savepoint
    from sharpit.engine.sources import dispatch

    contexts = []
    for context_id in ("first", "second"):
        recorder = _recorder()
        contexts.append(
            SimpleNamespace(
                context_id=context_id,
                capture=SimpleNamespace(transactions=recorder, wiring=SimpleNamespace(hook_failed=lambda *_: None)),
                settings=SimpleNamespace(
                    transactions_enabled=True,
                    panels={"transactions": SimpleNamespace(enabled=True)},
                    sql_trace_capture_call_site=False,
                ),
            )
        )
    connection = SimpleNamespace(info={}, engine=object(), connection=SimpleNamespace(dbapi_connection=object()))
    monkeypatch.setattr(dispatch, "_targets", lambda _engine: contexts)
    tx_begin(connection)
    tx_savepoint(connection, "sa_savepoint_1")
    tx_release_savepoint(connection, "sa_savepoint_1", None)
    assert len(connection.info["sharpit_tx"]) == 2, "a savepoint event must close its child entry in each context"


def test_untracked_savepoint_end_does_not_close_root(monkeypatch) -> None:
    from types import SimpleNamespace

    from sharpit.engine.capture.transactions import tx_begin, tx_commit, tx_rollback_savepoint
    from sharpit.engine.sources import dispatch

    recorder = _recorder()
    context = SimpleNamespace(
        context_id="untracked-savepoint-context",
        capture=SimpleNamespace(transactions=recorder, wiring=SimpleNamespace(hook_failed=lambda *_: None)),
        settings=SimpleNamespace(
            transactions_enabled=True,
            panels={"transactions": SimpleNamespace(enabled=True)},
            sql_trace_capture_call_site=False,
        ),
    )
    connection = SimpleNamespace(info={}, engine=object(), connection=SimpleNamespace(dbapi_connection=object()))
    monkeypatch.setattr(dispatch, "_targets", lambda _engine: [context])
    tx_begin(connection)
    root_id = connection.info["sharpit_tx"][0][1]
    tx_rollback_savepoint(connection, "not-tracked", None)
    tx_commit(connection)
    row = recorder.report()["entries"][0]
    assert row["id"] == root_id, "an untracked savepoint event must leave the root transaction on the stack"
    assert row["status"] == "COMMITTED", "an untracked savepoint release must not close the root transaction"


def test_begin_over_open_entry_closes_it_unknown(monkeypatch) -> None:
    from types import SimpleNamespace

    from sharpit.engine.capture.transactions import tx_begin
    from sharpit.engine.sources import dispatch

    recorder = _recorder()
    context = SimpleNamespace(
        context_id="orphan-context",
        capture=SimpleNamespace(transactions=recorder, wiring=SimpleNamespace(hook_failed=lambda *_: None)),
        settings=SimpleNamespace(
            transactions_enabled=True,
            panels={"transactions": SimpleNamespace(enabled=True)},
            sql_trace_capture_call_site=False,
        ),
    )
    connection = SimpleNamespace(info={}, engine=object(), connection=SimpleNamespace(dbapi_connection=object()))
    monkeypatch.setattr(dispatch, "_targets", lambda _engine: [context])
    tx_begin(connection)
    first_id = connection.info["sharpit_tx"][0][1]
    tx_begin(connection)
    rows = {row["id"]: row for row in recorder.report()["entries"]}
    assert rows[first_id]["status"] == "UNKNOWN", "a new begin must close an orphaned open entry as unknown"
    assert rows[max(rows)]["status"] == "OPEN", "an in-flight transaction must be reported as open"


def test_oldest_open_entry_is_not_evicted() -> None:
    recorder = _recorder(max_entries=1)
    first_id = _begin(recorder)
    second_id = _begin(recorder)
    rows = {row["id"]: row for row in recorder.report()["entries"]}
    assert first_id in rows, "the oldest open transaction must remain retained"
    assert second_id in rows, "a newly opened transaction must be retained even when the ring is full"


def test_internal_transaction_callbacks_are_skipped(monkeypatch) -> None:
    from types import SimpleNamespace

    from sharpit.engine.capture.correlation import internal
    from sharpit.engine.capture.transactions import tx_begin, tx_commit
    from sharpit.engine.sources import dispatch

    recorder = _recorder()
    context = SimpleNamespace(
        context_id="internal-context",
        capture=SimpleNamespace(transactions=recorder, wiring=SimpleNamespace(hook_failed=lambda *_: None)),
        settings=SimpleNamespace(
            transactions_enabled=True,
            panels={"transactions": SimpleNamespace(enabled=True)},
            sql_trace_capture_call_site=False,
        ),
    )
    connection = SimpleNamespace(info={}, engine=object(), connection=SimpleNamespace(dbapi_connection=object()))
    monkeypatch.setattr(dispatch, "_targets", lambda _engine: [context])
    with internal():
        tx_begin(connection)
        tx_commit(connection)
    assert recorder.report()["entries"] == [], (
        "sharpit's internal database reads must stay out of the transaction report"
    )


def test_listener_raising_recorder_is_swallowed(monkeypatch) -> None:
    from types import SimpleNamespace

    from sharpit.engine.capture.transactions import TransactionRecorder, tx_begin
    from sharpit.engine.sources import dispatch

    recorder = _recorder()
    hook_errors: list[BaseException] = []
    context = SimpleNamespace(
        context_id="raising-recorder-context",
        capture=SimpleNamespace(
            transactions=recorder,
            wiring=SimpleNamespace(hook_failed=lambda _hook, exc: hook_errors.append(exc)),
        ),
        settings=SimpleNamespace(
            transactions_enabled=True,
            panels={"transactions": SimpleNamespace(enabled=True)},
            sql_trace_capture_call_site=False,
        ),
    )
    connection = SimpleNamespace(info={}, engine=object(), connection=SimpleNamespace(dbapi_connection=object()))

    def raising_begin(*_args, **_kwargs):
        raise RuntimeError("recorder failed")

    monkeypatch.setattr(TransactionRecorder, "begin", raising_begin)
    monkeypatch.setattr(dispatch, "_targets", lambda _engine: [context])
    tx_begin(connection)
    assert len(hook_errors) == 1, "a recorder failure must be reported through the capture hook"


def test_listener_never_executes_sql() -> None:
    import pytest

    sa = pytest.importorskip("sqlalchemy")
    from fastapi import FastAPI
    from sharpit import install

    engine = sa.create_engine("sqlite://")
    statements: list[str] = []
    sa.event.listen(engine, "before_cursor_execute", lambda *_args: statements.append("sql"))
    handle = install(FastAPI(), enabled="ON", show_banner=False, engines=[engine])
    try:
        with engine.connect() as connection:
            transaction = connection.begin()
            transaction.commit()
        assert statements == [], "transaction listeners must not execute SQL themselves"
    finally:
        handle.uninstall_capture()
        engine.dispose()


@pytest.mark.asyncio
async def test_subscriber_signalled() -> None:
    import asyncio

    recorder = _recorder()
    subscription = recorder.changes.subscribe(asyncio.get_running_loop())
    recorder.set_recording(False)
    event = await asyncio.wait_for(subscription.__anext__(), timeout=1)
    assert event is None, "recording changes must notify transaction subscribers"
    subscription.close()


def _fresh_attach_state(monkeypatch, transactions) -> None:
    """Fake a never-attached panel without touching the real class listeners a leaked install() still owns.

    Patching only the counter let ``attach()`` arm and then remove the real ``Pool`` checkin listener while the
    restored counter still claimed it, so later installs in the same xdist worker ran without it.
    """
    monkeypatch.setattr(transactions, "_attach_count", 0)
    monkeypatch.setattr(transactions, "_attach_removers", [])
    monkeypatch.setattr(transactions, "add_pool_listener", lambda _event, _callback: lambda: None)


def test_attacher_retries_late_sqlalchemy_and_removes_partial_listeners(monkeypatch) -> None:
    from sharpit.engine import sqla
    from sharpit.engine.capture import transactions
    from sharpit.engine.capture.transactions import attach

    removed: list[str] = []
    installed: list[str] = []
    _fresh_attach_state(monkeypatch, transactions)

    def late(event, _callback):
        installed.append(event)
        if event == "rollback":
            return None
        return lambda: removed.append(event)

    monkeypatch.setattr(sqla, "add_connection_listener", late)
    assert attach() is None, "late SQLAlchemy import must leave the lane attacher retryable"
    assert removed == ["commit", "begin"], "a partial attachment must remove every listener it armed"
    installed.clear()
    removed.clear()
    monkeypatch.setattr(sqla, "add_connection_listener", lambda event, _callback: lambda: removed.append(event))
    remove = attach()
    assert remove is not None, "the attacher must succeed when SQLAlchemy becomes available"
    assert len(removed) == 0, "successful attach must keep listeners until the remover runs"
    remove()
    assert len(removed) == 7, "one remover must detach all seven transaction events"


def test_listener_remover_releases_attachments_when_called(monkeypatch) -> None:
    from sharpit.engine import sqla
    from sharpit.engine.capture import transactions
    from sharpit.engine.capture.transactions import attach

    removed: list[str] = []
    _fresh_attach_state(monkeypatch, transactions)
    monkeypatch.setattr(sqla, "add_connection_listener", lambda event, _callback: lambda: removed.append(event))
    remove = attach()
    assert remove is not None, "the transaction listener must attach for this context"
    remove()
    assert len(removed) == 7, "calling the owning teardown must release all class-level listeners"


def test_listener_release_never_runs_under_attach_lock(monkeypatch) -> None:
    import gc

    from sharpit.engine import sqla
    from sharpit.engine.capture import transactions
    from sharpit.engine.capture.transactions import attach

    _fresh_attach_state(monkeypatch, transactions)
    monkeypatch.setattr(sqla, "add_connection_listener", lambda _event, _callback: lambda: None)
    remover = attach()
    assert remover is not None, "the transaction listener must attach for this context"
    lock_held = threading.Event()
    completed = threading.Event()

    def collect() -> None:
        nonlocal remover
        transactions._attach_lock.acquire()
        lock_held.set()
        remover = None
        gc.collect()
        completed.set()

    thread = threading.Thread(target=collect, daemon=True)
    thread.start()
    assert lock_held.wait(timeout=0.2), "the collector thread must acquire the attach lock"
    thread.join(timeout=0.2)
    blocked = not completed.is_set()
    transactions._attach_lock.release()
    thread.join(timeout=0.2)
    assert not blocked, "listener release must not block while the attach lock is held"


class _WeakContext:
    """A fake sharpit context that, unlike SimpleNamespace, can be weakly referenced."""

    def __init__(self, recorder: TransactionRecorder, context_id: str = "sqlite-context") -> None:
        from types import SimpleNamespace

        self.context_id = context_id
        self.capture = SimpleNamespace(transactions=recorder, wiring=SimpleNamespace(hook_failed=lambda *_: None))
        self.settings = SimpleNamespace(
            transactions_enabled=True,
            panels={"transactions": SimpleNamespace(enabled=True)},
            sql_trace_capture_call_site=False,
        )


def _attached_sqlite(monkeypatch, recorder: TransactionRecorder):
    """A real SQLite engine whose connection events route to one fake context holding ``recorder``."""
    from sharpit.engine.capture.transactions import attach
    from sharpit.engine.sources import dispatch

    sa = pytest.importorskip("sqlalchemy")
    targets = [_WeakContext(recorder)]
    monkeypatch.setattr(dispatch, "_targets", lambda _engine: targets)
    remove = attach()
    assert remove is not None, "the connection event slot should attach when SQLAlchemy is loaded"
    return sa.create_engine("sqlite://"), remove, targets


def test_nested_unnamed_savepoint_rollback_is_rolled_back(monkeypatch) -> None:
    recorder = _recorder()
    engine, remove, _targets = _attached_sqlite(monkeypatch, recorder)
    try:
        with engine.connect() as connection:
            outer = connection.begin()
            first = connection.begin_nested()
            first_id = connection.info["sharpit_tx"][-1][1]
            second = connection.begin_nested()
            second_id = connection.info["sharpit_tx"][-1][1]
            second.commit()
            first.rollback()
            outer.commit()
    finally:
        remove()
        engine.dispose()
    rows = {row["id"]: row for row in recorder.report()["entries"]}
    assert rows[first_id]["status"] == "ROLLED_BACK", "a rolled-back outer savepoint must never be reported committed"
    assert rows[second_id]["status"] == "COMMITTED", "the released inner savepoint must be reported committed"


def test_transaction_and_savepoint_method_name_is_the_application_call_site(monkeypatch: pytest.MonkeyPatch) -> None:
    recorder = _recorder()
    engine, remove, targets = _attached_sqlite(monkeypatch, recorder)
    targets[0].settings.sql_trace_capture_call_site = True
    try:
        with engine.connect() as connection:
            frame = inspect.currentframe()
            assert frame is not None
            root_line = frame.f_lineno + 1
            with connection.begin():
                root_id = connection.info["sharpit_tx"][-1][1]
                savepoint_line = frame.f_lineno + 1
                with connection.begin_nested():
                    savepoint_id = connection.info["sharpit_tx"][-1][1]
    finally:
        remove()
        engine.dispose()

    rows = {row["id"]: row for row in recorder.report()["entries"]}
    method = f"{__name__}:{test_transaction_and_savepoint_method_name_is_the_application_call_site.__name__}"
    assert rows[root_id]["methodName"] == f"{method}:{root_line}"
    assert rows[savepoint_id]["methodName"] == f"{method}:{savepoint_line}"


def test_untracked_inner_savepoint_does_not_close_tracked_outer(monkeypatch) -> None:
    recorder = _recorder()
    engine, remove, _targets = _attached_sqlite(monkeypatch, recorder)
    try:
        with engine.connect() as connection:
            outer = connection.begin()
            tracked = connection.begin_nested()
            tracked_id = connection.info["sharpit_tx"][-1][1]
            recorder.set_recording(False)
            untracked = connection.begin_nested()
            recorder.set_recording(True)
            untracked.commit()
            status_after_inner = {row["id"]: row for row in recorder.report()["entries"]}[tracked_id]["status"]
            tracked.rollback()
            outer.commit()
    finally:
        remove()
        engine.dispose()
    assert status_after_inner == "OPEN", "releasing an untracked inner savepoint must not close the tracked outer one"


def test_ring_stays_bounded_when_every_entry_is_open() -> None:
    recorder = _recorder(max_entries=3)
    for _ in range(30):
        _begin(recorder)
    assert len(recorder.report()["entries"]) <= 6, "open transactions must not grow the ring past twice its capacity"


def test_evicted_open_row_counts_unknown() -> None:
    recorder = _recorder(max_entries=1)
    for _ in range(3):
        _begin(recorder)
    stats = recorder.report()["stats"]
    assert stats["evicted"] == 1, "an open row evicted past the hard cap must be counted as evicted"
    assert stats["unknownCount"] == 1, "an open row evicted past the hard cap must be counted as unknown"


def test_savepoint_depth_reset_after_error_and_checkin(monkeypatch) -> None:
    recorder = _recorder()
    engine, remove, _targets = _attached_sqlite(monkeypatch, recorder)

    def failing_savepoint(_connection, _name) -> None:
        raise RuntimeError("savepoint failed")

    try:
        with engine.connect() as connection:
            connection.begin()
            with monkeypatch.context() as patch:
                patch.setattr(engine.dialect, "do_savepoint", failing_savepoint)
                with pytest.raises(RuntimeError):
                    connection.begin_nested()
        with engine.connect() as connection:
            connection.begin()
            connection.begin_nested()
            depth = len(connection.info["sharpit_tx_savepoints"])
    finally:
        remove()
        engine.dispose()
    assert depth == 1, "a savepoint left open by an error must not survive the connection's return to the pool"


def test_commit_duration_includes_dbapi_commit(monkeypatch) -> None:
    import time

    from sharpit.engine.capture.transactions import attach
    from sharpit.engine.sources import dispatch

    sa = pytest.importorskip("sqlalchemy")
    recorder = _recorder()
    targets = [_WeakContext(recorder)]
    monkeypatch.setattr(dispatch, "_targets", lambda _engine: targets)

    class SlowCommitConnection:
        def __init__(self, connection) -> None:
            self.connection = connection

        def __getattr__(self, name: str):
            return getattr(self.connection, name)

        def commit(self) -> None:
            time.sleep(0.05)
            self.connection.commit()

    base_engine = sa.create_engine("sqlite://")
    engine = sa.create_engine("sqlite://", creator=lambda: SlowCommitConnection(base_engine.pool._creator()))
    remove = attach()
    assert remove is not None, "the connection event slot should attach when SQLAlchemy is loaded"
    try:
        with engine.connect() as connection:
            connection.begin().commit()
    finally:
        remove()
        engine.dispose()
        base_engine.dispose()
    row = recorder.report()["entries"][0]
    assert row["durationMillis"] >= 50, "a committed transaction's duration must include the DBAPI commit"


def test_later_non_statement_error_does_not_rewrite_committed_row(monkeypatch) -> None:
    recorder = _recorder()
    engine, remove, _targets = _attached_sqlite(monkeypatch, recorder)

    def failing_isolation_level(_dbapi_connection) -> str:
        raise RuntimeError("isolation level unavailable")

    try:
        with engine.connect() as connection:
            connection.begin().commit()
            monkeypatch.setattr(engine.dialect, "get_isolation_level", failing_isolation_level)
            with pytest.raises(RuntimeError):
                connection.get_isolation_level()
    finally:
        remove()
        engine.dispose()
    row = recorder.report()["entries"][0]
    assert row["status"] == "COMMITTED", "an error after a successful commit must not rewrite the row to UNKNOWN"


def test_two_attachments_one_remove_keeps_routing(monkeypatch) -> None:
    from sharpit.engine import sqla
    from sharpit.engine.capture import transactions

    _fresh_attach_state(monkeypatch, transactions)
    monkeypatch.setattr(sqla, "add_connection_listener", lambda _event, _callback: lambda: None)
    context = _WeakContext(_recorder(), context_id="attached-twice")
    first = transactions.attach(context)  # type: ignore[arg-type]
    second = transactions.attach(context)  # type: ignore[arg-type]
    assert first is not None, "the first attachment must succeed"
    assert second is not None, "the second attachment must succeed"
    first()
    routed = "attached-twice" in transactions._contexts
    second()
    assert routed, "removing one of two attachments must keep routing to the still-attached context"


def test_conn_info_holds_no_strong_context_reference(monkeypatch) -> None:
    import gc
    import weakref

    recorder = _recorder()
    engine, remove, targets = _attached_sqlite(monkeypatch, recorder)
    try:
        with engine.connect() as connection:
            connection.begin()
            context_ref = weakref.ref(targets[0])
            targets.clear()
            gc.collect()
            alive = context_ref() is not None
    finally:
        remove()
        engine.dispose()
    assert not alive, "a pooled connection's info must not keep a dropped sharpit context alive"


# derived: Task 27 review 9 (transaction errorMessage falls back to class name when error_text returns None); owner
# ruling 2026-11-07, structured driver codes: a driver with a SQLSTATE shows it; one without shows its class name
TRANSACTION_ROWS = {
    "code": ("InvalidTextRepresentation", "(psycopg.errors.InvalidTextRepresentation) 22P02"),
    "no_code": ("Error", "Error"),
}


@pytest.mark.parametrize("case", sorted(TRANSACTION_ROWS))
def test_classified_driver_exception_in_transaction_falls_back_to_class_name(case: str) -> None:
    psycopg_errors = pytest.importorskip("psycopg.errors")
    kind, wanted = TRANSACTION_ROWS[case]
    recorder = _recorder()
    entry_id = _begin(recorder)
    exc = getattr(psycopg_errors, kind)('invalid input syntax for type integer: "hunter2secret"')
    recorder.end(entry_id, "ROLLED_BACK", exc)
    message = recorder.report()["entries"][0]["errorMessage"]
    assert message == wanted


def test_begin_stamps_a_perf_counter_start_and_the_request_id(monkeypatch: pytest.MonkeyPatch) -> None:
    import time
    from types import SimpleNamespace

    from sharpit.engine import otel
    from sharpit.engine.capture import transactions
    from sharpit.engine.capture.correlation import REQUEST, RequestInfo
    from sharpit.engine.capture.transactions import tx_begin

    recorder = _recorder()
    context = _WeakContext(recorder, context_id="req-context")
    connection = SimpleNamespace(info={}, engine=object(), connection=SimpleNamespace(dbapi_connection=object()))
    import weakref

    monkeypatch.setitem(transactions._contexts, context.context_id, context)  # type: ignore[arg-type]  # noqa: SLF001
    monkeypatch.setattr(transactions, "_context_refs", (weakref.ref(context),))  # noqa: SLF001
    monkeypatch.setattr(otel, "current_trace_id", lambda: "0" * 31 + "1")
    token = REQUEST.set(RequestInfo("req-1", "req-context", "GET", "/orders", None, 0, None))
    try:
        before = time.perf_counter_ns()
        tx_begin(connection)
        after = time.perf_counter_ns()
    finally:
        REQUEST.reset(token)

    entry_id = connection.info["sharpit_tx"][0][1]
    row = recorder._open[entry_id]  # noqa: SLF001
    start_ns = row.get("_startNanos")
    assert isinstance(start_ns, int)
    assert before <= start_ns <= after
    assert row.get("_requestId") == "req-1"
    assert row.get("_otelTraceId") == "0" * 31 + "1"


# ported: TransactionRecorderTests.beginTransactionReturnsSentinelWhenPaused
def test_paused_recorder_with_a_journal_accepting_transaction_creates_a_journal_only_row() -> None:
    from types import SimpleNamespace

    from sharpit.engine.capture.journal import RuntimeJournal
    from sharpit.engine.capture.transactions import _enabled

    journal = RuntimeJournal(sources=("transaction",))
    recorder = _recorder(recording=False)
    recorder.journal = journal
    ctx = SimpleNamespace(
        capture=SimpleNamespace(transactions=recorder),
        settings=SimpleNamespace(transactions_enabled=True, panels={"transactions": SimpleNamespace(enabled=True)}),
    )
    assert _enabled(ctx) is recorder  # type: ignore[arg-type]
    entry_id = _begin(recorder)
    assert entry_id > 0
    recorder.end(entry_id, "COMMITTED")
    report = recorder.report()
    assert report["totalCaptured"] == 0
    assert report["entries"] == []


def test_paused_recorder_without_an_accepting_journal_returns_the_sentinel() -> None:
    from types import SimpleNamespace

    from sharpit.engine.capture.journal import RuntimeJournal
    from sharpit.engine.capture.transactions import _enabled

    journal = RuntimeJournal(sources=("http",))
    recorder = _recorder(recording=False)
    recorder.journal = journal
    ctx = SimpleNamespace(
        capture=SimpleNamespace(transactions=recorder),
        settings=SimpleNamespace(transactions_enabled=True, panels={"transactions": SimpleNamespace(enabled=True)}),
    )
    assert _enabled(ctx) is None  # type: ignore[arg-type]
    assert _begin(recorder) == -1


def test_panel_disabled_installs_no_recorder() -> None:
    from fastapi import FastAPI
    from sharpit import install

    handle = install(
        FastAPI(),
        enabled="ON",
        show_banner=False,
        config_scan=False,
        panels={"transactions": {"enabled": False}},
    )
    try:
        assert handle.context.capture.transactions is None
    finally:
        handle.uninstall_capture()


# ported: TransactionPlacementObservationsTests.aFailedBeginDoesNotEstablishATransactionWindow
def test_failed_dbapi_begin_is_offered_once_as_not_begun() -> None:
    import json

    from fastapi import FastAPI
    from sharpit import install

    sa = pytest.importorskip("sqlalchemy")
    engine = sa.create_engine("sqlite://")

    def failing_begin(_dbapi_conn: object) -> None:
        raise RuntimeError("begin failed postgresql://user:secret@db.local/app")

    engine.dialect.do_begin = failing_begin  # type: ignore[method-assign]
    handle = install(
        FastAPI(),
        enabled="ON",
        show_banner=False,
        config_scan=False,
        engines=[engine],
        runtime_journal_sources=("transaction",),
    )
    try:
        with engine.connect() as conn, pytest.raises(RuntimeError):
            conn.begin()
        journal = handle.context.capture.journal
        assert journal is not None
        records = journal.records("transaction")
        assert len(records) == 1
        record = records[0]
        assert record["begun"] is False
        assert record["boundaryKnown"] is False
        assert record["propagation"] == "UNKNOWN"
        assert record["failureClass"] == "RuntimeError"
        assert record["rolledBack"] is False
        assert record["failedOrSlow"] is True
        assert "secret" not in json.dumps(record)
    finally:
        handle.uninstall_capture()
        engine.dispose()


def test_failed_begin_never_becomes_a_window_of_a_later_transaction() -> None:
    import time

    from fastapi import FastAPI
    from sharpit import install

    sa = pytest.importorskip("sqlalchemy")
    engine = sa.create_engine("sqlite://")
    original_begin = engine.dialect.do_begin

    def failing_begin(_dbapi_conn: object) -> None:
        raise RuntimeError("begin failed")

    engine.dialect.do_begin = failing_begin  # type: ignore[method-assign]
    handle = install(
        FastAPI(),
        enabled="ON",
        show_banner=False,
        config_scan=False,
        engines=[engine],
        runtime_journal_sources=("transaction",),
    )
    try:
        conn = engine.connect()
        try:
            with pytest.raises(RuntimeError):
                conn.begin()
            time.sleep(0.02)
            engine.dialect.do_begin = original_begin  # type: ignore[method-assign]
            tx = conn.begin()
            conn.execute(sa.text("SELECT 1"))
            tx.commit()
        finally:
            conn.close()
        journal = handle.context.capture.journal
        assert journal is not None
        records = journal.records("transaction")
        assert len(records) == 2
        failed, second = records
        assert failed["begun"] is False
        assert failed["propagation"] == "UNKNOWN"
        assert isinstance(failed["durationNanos"], int)
        assert failed["durationNanos"] < 15_000_000
        assert second["begun"] is True
        assert second["propagation"] == "REQUIRED"
        assert second["rolledBack"] is False
        assert second["failureClass"] is None
    finally:
        handle.uninstall_capture()
        engine.dispose()


def test_failed_begin_closes_the_panel_row_unknown_with_a_masked_message() -> None:
    from fastapi import FastAPI
    from sharpit import install

    sa = pytest.importorskip("sqlalchemy")
    engine = sa.create_engine("sqlite://")

    def failing_begin(_dbapi_conn: object) -> None:
        raise RuntimeError("begin failed postgresql://user:secret@db.local/app")

    engine.dialect.do_begin = failing_begin  # type: ignore[method-assign]
    handle = install(
        FastAPI(),
        enabled="ON",
        show_banner=False,
        config_scan=False,
        engines=[engine],
    )
    try:
        conn = engine.connect()
        try:
            with pytest.raises(RuntimeError):
                conn.begin()
        finally:
            conn.close()
        recorder = handle.context.capture.transactions
        assert recorder is not None
        entries = recorder.report()["entries"]  # type: ignore[attr-defined]
        assert len(entries) == 1
        row = entries[0]
        assert row["status"] == "UNKNOWN"
        assert "secret" not in row["errorMessage"]
        assert "******" in row["errorMessage"]
    finally:
        handle.uninstall_capture()
        engine.dispose()


def test_targets_reads_snapshot_without_taking_contexts_lock(monkeypatch: pytest.MonkeyPatch) -> None:
    from types import SimpleNamespace

    from sharpit.engine import sqla
    from sharpit.engine.capture import transactions

    _fresh_attach_state(monkeypatch, transactions)
    monkeypatch.setattr(sqla, "add_connection_listener", lambda _event, _callback: lambda: None)
    engine_obj = object()
    ctx1 = _WeakContext(_recorder(), context_id="lock-free-1")
    ctx1.capture.engine_registry = SimpleNamespace(holds=lambda e: e is engine_obj)
    ctx2 = _WeakContext(_recorder(), context_id="lock-free-2")
    ctx2.capture.engine_registry = SimpleNamespace(holds=lambda e: e is engine_obj)

    remove1 = transactions.attach(ctx1)  # type: ignore[arg-type]
    assert remove1 is not None
    snapshot_before = transactions._context_refs  # noqa: SLF001
    assert isinstance(snapshot_before, tuple)
    assert len(snapshot_before) == 1
    remove2 = None
    try:
        found: list[object] = []
        with transactions._contexts_lock:  # noqa: SLF001
            worker = threading.Thread(
                target=lambda: found.extend(transactions._targets(SimpleNamespace(engine=engine_obj))),  # noqa: SLF001
            )
            worker.start()
            worker.join(timeout=0.3)
            still_blocked = worker.is_alive()
        worker.join(timeout=1.0)
        assert still_blocked is False
        assert found == [ctx1]

        remove2 = transactions.attach(ctx2)  # type: ignore[arg-type]
        assert remove2 is not None
        snapshot_both = transactions._context_refs  # noqa: SLF001
        assert snapshot_both is not snapshot_before
        assert len(snapshot_before) == 1
        assert set(transactions._targets(SimpleNamespace(engine=engine_obj))) == {ctx1, ctx2}  # noqa: SLF001
        remove2()
        remove2 = None
        assert transactions._targets(SimpleNamespace(engine=engine_obj)) == [ctx1]  # noqa: SLF001
    finally:
        if remove2 is not None:
            remove2()
        remove1()


def test_released_savepoint_does_not_linger_in_unsettled() -> None:
    from fastapi import FastAPI
    from sharpit import install

    sa = pytest.importorskip("sqlalchemy")
    engine = sa.create_engine("sqlite://")
    handle = install(FastAPI(), enabled="ON", show_banner=False, config_scan=False, engines=[engine])
    try:
        recorder = handle.context.capture.transactions
        assert isinstance(recorder, TransactionRecorder)
        with engine.connect() as conn:
            outer = conn.begin()
            sp = conn.begin_nested()
            sp.commit()
            assert recorder._unsettled == {}  # noqa: SLF001
            outer.commit()
        assert recorder._unsettled == {}  # noqa: SLF001
    finally:
        handle.uninstall_capture()
        engine.dispose()


def test_failed_savepoint_statement_does_not_stay_on_savepoint_stack() -> None:
    from fastapi import FastAPI
    from sharpit import install
    from sharpit.engine.capture import transactions

    sa = pytest.importorskip("sqlalchemy")
    engine = sa.create_engine("sqlite://")

    def fail_savepoint(conn: object, _name: str) -> None:
        conn.exec_driver_sql("SAVEPOINT bad syntax !!!")  # type: ignore[attr-defined]

    engine.dialect.do_savepoint = fail_savepoint  # type: ignore[method-assign]
    handle = install(
        FastAPI(),
        enabled="ON",
        show_banner=False,
        config_scan=False,
        engines=[engine],
        runtime_journal_sources=("transaction",),
    )
    try:
        with engine.connect() as conn, conn.begin():
            with pytest.raises(sa.exc.OperationalError):
                conn.begin_nested()
            assert transactions._savepoints(conn.info) == []  # noqa: SLF001
            assert len(transactions._stack(conn.info)) == 1  # noqa: SLF001
        journal = handle.context.capture.journal
        assert journal is not None
        records = journal.records("transaction")
        assert len(records) == 2
        assert records[0]["savepoint"] is True
        assert records[0]["begun"] is False
        assert records[1]["savepoint"] is False
        assert records[1]["begun"] is True
    finally:
        handle.uninstall_capture()
        engine.dispose()


@pytest.mark.parametrize(
    ("listener", "end"),
    [("_begin", "commit"), ("_end", "commit"), ("_end", "rollback")],
    ids=["begin", "commit", "rollback"],
)
def test_an_error_in_a_listener_never_reaches_the_host(
    monkeypatch: pytest.MonkeyPatch, listener: str, end: str
) -> None:
    from sharpit.engine.capture import transactions

    def failing(*_args: object, **_options: object) -> None:
        raise RuntimeError("listener failed")

    recorder = _recorder()
    engine, remove, _targets = _attached_sqlite(monkeypatch, recorder)
    escaped: RuntimeError | None = None
    try:
        with engine.connect() as connection:
            with monkeypatch.context() as patch:
                patch.setattr(transactions, listener, failing)
                try:
                    getattr(connection.begin(), end)()
                except RuntimeError as exc:
                    escaped = exc
            assert escaped is None, "the application must not see an error of a transaction listener"
            before = recorder.report()["totalCaptured"]
            connection.begin().commit()
    finally:
        remove()
        engine.dispose()
    report = recorder.report()
    assert report["totalCaptured"] == before + 1, "the next transaction must be recorded"
    assert report["entries"][0]["status"] == "COMMITTED", "the next transaction must end as usual"


def test_an_error_in_the_end_of_one_recorder_stays_there(monkeypatch: pytest.MonkeyPatch) -> None:
    def failing(*_args: object, **_options: object) -> None:
        raise RuntimeError("end failed")

    broken, healthy = _recorder(), _recorder()
    engine, remove, targets = _attached_sqlite(monkeypatch, broken)
    targets.append(_WeakContext(healthy, context_id="healthy"))
    try:
        with engine.connect() as connection:
            with monkeypatch.context() as patch:
                patch.setattr(broken, "end", failing)
                connection.begin().commit()
            status = healthy.report()["entries"][0]["status"]
            connection.begin().commit()
    finally:
        remove()
        engine.dispose()
    assert status == "COMMITTED", "an error in one recorder must not keep another from ending its row"
    assert broken.report()["entries"][0]["status"] == "COMMITTED", "the next transaction must be recorded as usual"


def test_a_begin_forgets_what_a_transaction_that_ended_unseen_left_on_its_connection(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """``uninstall_capture`` detaches the listeners, so a transaction can end between two installs without an event."""
    from sharpit.engine.capture import transactions

    sa = pytest.importorskip("sqlalchemy")
    recorder = _recorder()
    engine, remove, _targets = _attached_sqlite(monkeypatch, recorder)
    try:
        with engine.connect() as connection:
            unseen = connection.begin()
            connection.begin_nested()
            with pytest.raises(sa.exc.OperationalError):
                connection.exec_driver_sql("no statement")
            remove()
            unseen.rollback()
            attached = transactions.attach()
            assert attached is not None
            remove = attached
            following = connection.begin()
            frames = list(connection.info["sharpit_tx_savepoints"])
            following.rollback()
    finally:
        remove()
        engine.dispose()
    assert frames == [], "a savepoint of the earlier transaction must not stay open in this one"
    row = recorder.report()["entries"][0]
    assert row["status"] == "ROLLED_BACK"
    assert row["errorMessage"] is None, "the error of the earlier transaction is not this one's"


class _Rival:
    """A second thread that runs ``work`` while the first is inside ``recorder``'s lock: ``interrupt`` returns once the
    rival waits for that lock or, when the lock is not held, has finished. No sleep decides the order."""

    def __init__(self, recorder: TransactionRecorder, work: Callable[[], object]) -> None:
        self._held = recorder._lock  # noqa: SLF001
        self._decided = threading.Event()
        self._thread = threading.Thread(target=self._run, args=(work,), daemon=True)
        recorder._lock = self  # type: ignore[assignment]  # noqa: SLF001

    def _run(self, work: Callable[[], object]) -> None:
        try:
            work()
        finally:
            self._decided.set()

    def __enter__(self) -> None:
        if not self._held.acquire(blocking=False):
            self._decided.set()
            self._held.acquire()

    def __exit__(self, *_exc: object) -> None:
        self._held.release()

    def interrupt(self) -> None:
        if self._thread.ident is None:
            self._thread.start()
            assert self._decided.wait(10), "the rival neither waited for the lock nor finished"

    def join(self) -> None:
        self._thread.join(10)
        assert not self._thread.is_alive()


def test_a_begin_in_another_thread_waits_for_this_one() -> None:
    trace = SqlTraceRecorder(Masker("MASKED", True, None))
    recorder = _recorder(sql_trace=trace)
    rival = _Rival(recorder, lambda: recorder.end(_begin(recorder), "COMMITTED"))
    cursor = trace.checkout_cursor

    def interrupted() -> int:  # read inside ``begin``, between the row's id and its place in the ring
        rival.interrupt()
        return cursor()

    trace.checkout_cursor = interrupted  # type: ignore[method-assign]
    recorder.end(_begin(recorder), "COMMITTED")
    rival.join()
    report = recorder.report()
    assert [row["id"] for row in report["entries"]] == [2, 1], "the rows must be listed in the order they began"
    assert report["totalCaptured"] == 2


@pytest.mark.parametrize("work", ["report", "clear"])
def test_a_read_or_a_clear_in_another_thread_waits_for_the_end_of_a_row(
    monkeypatch: pytest.MonkeyPatch, work: str
) -> None:
    from sharpit.engine.capture import transactions

    recorder = _recorder()
    seen: list[dict[str, Any] | None] = []
    rival = _Rival(recorder, lambda: seen.append(getattr(recorder, work)()))

    def interrupted(*_args: object) -> str:  # the last field that ``end`` writes
        rival.interrupt()
        return "failed"

    monkeypatch.setattr(transactions, "error_text", interrupted)
    recorder.end(_begin(recorder), "UNKNOWN", RuntimeError(), settle=True)
    rival.join()
    if work == "report":
        assert seen[0] is not None
        assert seen[0]["entries"][0]["errorMessage"] == "failed", "a report must not show a row that is half ended"
    else:
        assert recorder._unsettled == {}, "a cleared row must not stay behind, waiting for its commit"  # noqa: SLF001
