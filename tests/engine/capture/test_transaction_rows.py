"""What a transaction shows, value by value: its row in the report and its event in the journal."""

from __future__ import annotations

import threading
import weakref
from types import SimpleNamespace
from typing import Any

import pytest

from sharpit.engine.capture import transactions
from sharpit.engine.capture.correlation import REQUEST, RequestInfo
from sharpit.engine.capture.journal import RuntimeJournal
from sharpit.engine.capture.sqltrace import SqlTraceRecorder, call_site
from sharpit.engine.capture.transactions import TransactionRecorder
from sharpit.engine.masking import Exposure, Masker
from sharpit.engine.sqltext import Dialect

STARTED = 1_800_000_000_123


class _Clock:
    """Both clocks of the recorder, which stand still until a test moves them."""

    def __init__(self) -> None:
        self.wall = STARTED * 1_000_000 + 456_789
        self.monotonic = 5_000_000_000

    def time_ns(self) -> int:
        return self.wall

    def perf_counter_ns(self) -> int:
        return self.monotonic

    def move(self, millis: int) -> None:
        self.wall += millis * 1_000_000
        self.monotonic += millis * 1_000_000


@pytest.fixture
def clock(monkeypatch: pytest.MonkeyPatch) -> _Clock:
    clock = _Clock()
    monkeypatch.setattr(transactions, "time", clock)
    return clock


def _recorder(**options: Any) -> tuple[TransactionRecorder, RuntimeJournal]:
    journal = RuntimeJournal(sources=("transaction",))
    masker = Masker(Exposure.MASKED, True, None)
    options.setdefault("sql_trace", SqlTraceRecorder(masker))
    return TransactionRecorder(masker, application=lambda: None, journal=journal, **options), journal


def _begin(recorder: TransactionRecorder, parent: int | None = None, **options: Any) -> int:
    return recorder.begin(
        parent=parent, method="orders:create", thread="worker-1", trace_id="req-1", connection_id="db-1", **options
    )


def test_a_row_shows_every_field_of_the_report(clock: _Clock) -> None:
    recorder, _journal = _recorder()
    root = _begin(recorder)
    clock.move(7)
    child = _begin(recorder, parent=root, savepoint=True)
    clock.move(250)
    recorder.end(child, "ROLLED_BACK", RuntimeError("no table"))
    root_row = {
        "id": root,
        "methodName": "orders:create",
        "propagation": "NEW",
        "isolation": "UNKNOWN",
        "status": "OPEN",
        "startTimestamp": STARTED,
        "endTimestamp": None,
        "durationMillis": 0,
        "parentId": None,
        "thread": "worker-1",
        "traceId": "req-1",
        "sqlStatementCount": 0,
        "connectionCount": 1,
        "readOnly": None,
        "slow": False,
        "connectionHeld": False,
        "errorMessage": None,
    }
    child_row = root_row | {
        "id": child,
        "propagation": "PARTICIPATING",
        "status": "ROLLED_BACK",
        "startTimestamp": STARTED + 7,
        "endTimestamp": STARTED + 257,
        "durationMillis": 250,
        "parentId": root,
        "slow": True,
        "errorMessage": "no table",
    }
    entries = recorder.report()["entries"]
    assert entries == [child_row, root_row]
    assert [list(entry) for entry in entries] == [list(root_row)] * 2, "the keys must keep the order of the contract"


@pytest.mark.parametrize("recording", [True, False], ids=["panel", "paused"])
def test_an_event_shows_every_field_of_the_transaction(clock: _Clock, recording: bool) -> None:
    recorder, journal = _recorder(recording=recording)
    entry_id = _begin(recorder, request_id="req-1", otel_trace_id="a" * 32)
    clock.move(7)
    (still_open,) = recorder.open_journal_events()
    clock.move(250)
    recorder.end(entry_id, "ROLLED_BACK", RuntimeError("no table"), orm_session=True)
    (ended,) = journal.records("transaction")
    open_event = {
        "source": "transaction",
        "epochMillis": STARTED,
        "durationNanos": -1,
        "traceId": "a" * 32,
        "requestId": "req-1",
        "thread": "worker-1",
        "endThread": None,
        "dataSource": None,
        "failedOrSlow": False,
        "method": "orders:create",
        "rolledBack": False,
        "nested": False,
        "savepoint": False,
        "startNanos": 5_000_000_000,
        "readOnly": False,
        "isolation": None,
        "rollbackOnly": False,
        "failureClass": None,
        "begun": True,
        "boundaryKnown": False,
        "propagation": "UNKNOWN",
        "ormSession": None,
    }
    assert still_open == open_event
    assert ended == open_event | {
        "durationNanos": 257_000_000,
        "endThread": threading.current_thread().name,
        "failedOrSlow": True,
        "rolledBack": True,
        "failureClass": "RuntimeError",
        "boundaryKnown": True,
        "propagation": "REQUIRED",
        "ormSession": True,
    }


@pytest.mark.parametrize("recording", [True, False], ids=["panel", "paused"])
@pytest.mark.parametrize(
    ("millis", "slow", "held"), [(199, False, False), (200, True, False), (499, True, False), (500, True, True)]
)
def test_a_threshold_is_reached_at_its_own_value(
    clock: _Clock, recording: bool, millis: int, slow: bool, held: bool
) -> None:
    recorder, journal = _recorder(recording=recording, slow_threshold_ms=200, hold_threshold_ms=500)
    entry_id = _begin(recorder)
    clock.move(millis)
    recorder.end(entry_id, "COMMITTED")
    (event,) = journal.records("transaction")
    assert event["failedOrSlow"] is slow
    assert event["durationNanos"] == millis * 1_000_000
    rows = [(row["slow"], row["connectionHeld"]) for row in recorder.report()["entries"]]
    assert rows == ([(slow, held)] if recording else [])


def test_a_clock_that_was_set_back_gives_no_negative_duration(clock: _Clock) -> None:
    recorder, journal = _recorder()
    entry_id = _begin(recorder)
    clock.move(-5_000)
    recorder.end(entry_id, "COMMITTED")
    assert recorder.report()["entries"][0]["durationMillis"] == 0
    assert journal.records("transaction")[0]["durationNanos"] == 0


@pytest.mark.parametrize("recording", [True, False], ids=["panel", "paused"])
def test_an_outcome_that_is_not_known_is_unknown_in_the_row_and_in_the_event(recording: bool) -> None:
    recorder, journal = _recorder(recording=recording)
    recorder.end(_begin(recorder), "PREPARED")
    (event,) = journal.records("transaction")
    assert (event["boundaryKnown"], event["propagation"], event["failedOrSlow"]) == (False, "UNKNOWN", True)
    assert [row["status"] for row in recorder.report()["entries"]] == ["UNKNOWN"] * recording


def test_a_full_buffer_passes_over_what_is_open_and_drops_the_oldest_that_ended() -> None:
    recorder, _journal = _recorder(max_entries=3)
    still_open, first, second = (_begin(recorder) for _ in range(3))
    recorder.end(second, "COMMITTED")
    recorder.end(first, "COMMITTED")
    newest = _begin(recorder)
    report = recorder.report()
    assert [row["id"] for row in report["entries"]] == [newest, second, still_open]
    assert report["stats"]["evicted"] == 1


def test_a_row_dropped_before_its_commit_returned_is_not_kept_waiting_for_it() -> None:
    recorder, _journal = _recorder(max_entries=2)
    for _ in range(5):  # connections that never come back: nothing settles these
        recorder.end(_begin(recorder), "COMMITTED", settle=True)
    listed = [row["id"] for row in recorder.report()["entries"]]
    assert sorted(recorder._unsettled) == sorted(listed)  # noqa: SLF001


def test_a_row_listed_again_when_it_ends_takes_the_place_of_one_row() -> None:
    recorder, _journal = _recorder(max_entries=2)
    cleared = _begin(recorder)
    recorder.clear()
    first, second = (_begin(recorder) for _ in range(2))
    recorder.end(first, "COMMITTED")
    recorder.end(second, "COMMITTED")
    recorder.end(cleared, "COMMITTED")
    assert [row["id"] for row in recorder.report()["entries"]] == [cleared, second]


class _Application(SimpleNamespace):
    """A console context, which the listeners hold weakly (a plain ``SimpleNamespace`` takes no weak reference)."""

    def __init__(
        self, recorder: TransactionRecorder, context_id: str = "app", engines: tuple[object, ...] = ()
    ) -> None:
        super().__init__(
            context_id=context_id,
            capture=SimpleNamespace(
                transactions=recorder, engine_registry=SimpleNamespace(holds=lambda engine: engine in engines)
            ),
            settings=SimpleNamespace(
                transactions_enabled=True,
                panels={"transactions": SimpleNamespace(enabled=True)},
                sql_trace_capture_call_site=True,
            ),
        )


def _connection(engine: object = None) -> Any:
    return SimpleNamespace(
        info={},
        engine=engine,
        dialect=None,
        connection=SimpleNamespace(dbapi_connection=object()),
        get_execution_options=dict,
    )


def _route(monkeypatch: pytest.MonkeyPatch, *applications: _Application) -> None:
    """Attach ``applications``; SQL Trace knows none of their engines."""
    monkeypatch.setattr(transactions, "_context_refs", tuple(weakref.ref(app) for app in applications))
    monkeypatch.setattr(transactions.dispatch, "_targets", lambda _engine: [])


@pytest.mark.parametrize("end", [transactions.tx_commit, transactions.tx_rollback], ids=["commit", "rollback"])
def test_a_connection_whose_transaction_ended_holds_nothing_of_it(monkeypatch: pytest.MonkeyPatch, end: Any) -> None:
    recorder, _journal = _recorder()
    application, connection = _Application(recorder), _connection()
    _route(monkeypatch, application)
    transactions.tx_begin(connection)
    transactions.tx_savepoint(connection, "inner")
    end(connection)
    assert connection.info["sharpit_tx"] == []
    assert connection.info["sharpit_tx_savepoints"] == []
    transactions.tx_checkin(None, connection)
    assert recorder._unsettled == {}, "no event follows a rollback, so nothing may wait for one"  # noqa: SLF001


def test_a_begin_over_an_open_transaction_leaves_only_its_own_row_on_the_connection(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    recorder, _journal = _recorder()
    application, connection = _Application(recorder), _connection()
    _route(monkeypatch, application)
    transactions.tx_begin(connection)
    transactions.tx_begin(connection)
    newest = recorder.report()["entries"][0]["id"]
    assert [entry_id for _recorder_ref, entry_id in connection.info["sharpit_tx"]] == [newest]


def test_a_panel_resumed_while_a_transaction_begins_lists_it_with_its_count(monkeypatch: pytest.MonkeyPatch) -> None:
    recorder, _journal = _recorder(recording=False)
    application, connection = _Application(recorder), _connection()
    _route(monkeypatch, application)
    trace = recorder._sql_trace  # noqa: SLF001
    assert trace is not None

    def resumed(_frame: object) -> str:  # read between the look at the pause and the row
        recorder.set_recording(True)
        return "orders:create"

    monkeypatch.setattr(transactions, "call_site", resumed)
    for _ in range(2):
        transactions.tx_begin(connection)
        trace.record(
            "select 1",
            duration_ns=1,
            thread="worker-1",
            connection_id=hex(id(connection.connection.dbapi_connection)),
            dialect=Dialect.SQLITE,
        )
        transactions.tx_commit(connection)
    counts = [row["sqlStatementCount"] for row in recorder.report()["entries"]]
    assert counts == [1, 1], "the transaction that began in that instant is listed, and its statements are known"


@pytest.mark.parametrize("in_request", [True, False], ids=["request", "job"])
def test_only_a_transaction_outside_a_request_reaches_every_application_of_the_engine(
    monkeypatch: pytest.MonkeyPatch, in_request: bool
) -> None:
    engine = object()
    applications = [_Application(_recorder()[0], name, (engine,)) for name in ("first", "second")]
    _route(monkeypatch, *applications)
    token = REQUEST.set(RequestInfo("req-1", "second", "GET", "/orders", None, 0, None) if in_request else None)
    try:
        transactions.tx_begin(_connection(engine))
    finally:
        REQUEST.reset(token)
    recorded = [app.context_id for app in applications if app.capture.transactions.report()["entries"]]
    assert recorded == (["second"] if in_request else ["first", "second"])


@pytest.mark.parametrize("count", [1, 2])
def test_a_transaction_of_an_unknown_engine_is_recorded_only_when_one_application_can_own_it(
    monkeypatch: pytest.MonkeyPatch, count: int
) -> None:
    applications = [_Application(_recorder()[0], f"app-{n}") for n in range(count)]
    _route(monkeypatch, *applications)
    transactions.tx_begin(_connection(object()))
    recorded = [len(app.capture.transactions.report()["entries"]) for app in applications]
    assert recorded == ([1] if count == 1 else [0, 0])


def test_an_application_attached_while_a_transaction_is_routed_does_not_lose_it(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    engine = object()
    first, second = _Application(_recorder()[0], "first"), _Application(_recorder()[0], "second", (engine,))

    def attach_second(_engine: object) -> bool:  # asked while the owners of the engine are looked for
        _route(monkeypatch, first, second)
        return False

    first.capture.engine_registry.holds = attach_second
    _route(monkeypatch, first)
    transactions.tx_begin(_connection(engine))
    recorded = [app.context_id for app in (first, second) if app.capture.transactions.report()["entries"]]
    assert recorded == ["first"], "the applications attached when the transaction began decide who records it"


class _WatchedLock:
    """The recorder's lock, which tells when a thread has to wait for it."""

    def __init__(self, lock: Any, waited_for: threading.Event) -> None:
        self._lock, self._waited_for = lock, waited_for

    def __enter__(self) -> None:
        if not self._lock.acquire(blocking=False):
            self._waited_for.set()
            self._lock.acquire()

    def __exit__(self, *_exc: object) -> None:
        self._lock.release()


def test_a_report_read_while_a_failed_commit_is_settled_never_lacks_its_error(monkeypatch: pytest.MonkeyPatch) -> None:
    recorder, _journal = _recorder()
    rival_is_through = threading.Event()  # its report is read, or waits for the lock
    monkeypatch.setattr(recorder, "_lock", _WatchedLock(recorder._lock, rival_is_through))  # noqa: SLF001
    seen: list[tuple[str, str | None]] = []

    def read() -> None:
        seen.extend((row["status"], row["errorMessage"]) for row in recorder.report()["entries"])
        rival_is_through.set()

    rival = threading.Thread(target=read, daemon=True)

    def error_text(*_args: object) -> str:  # called between the status of the row and its error
        rival.start()
        assert rival_is_through.wait(10)
        return "disk full"

    monkeypatch.setattr(transactions, "error_text", error_text)
    entry_id = _begin(recorder)
    recorder.end(entry_id, "COMMITTED", settle=True)
    recorder.settle(entry_id, RuntimeError("disk full"))
    rival.join(10)
    assert seen == [("UNKNOWN", "disk full")]


def test_the_statement_count_of_a_request_that_is_not_sampled_is_unknown() -> None:
    trace = SqlTraceRecorder(Masker(Exposure.MASKED, True, None))
    recorder, _journal = _recorder(sql_trace=trace)
    trace.record("select 1", duration_ns=1, thread="worker-1", connection_id="db-1", dialect=Dialect.SQLITE)
    recorder.end(_begin(recorder, sampled=False), "UNKNOWN")
    assert [row["sqlStatementCount"] for row in recorder.report()["entries"]] == [None]


def test_a_paused_sql_trace_knows_no_statement_count() -> None:
    trace = SqlTraceRecorder(Masker(Exposure.MASKED, True, None))
    cursor = trace.checkout_cursor()
    assert trace.count_for_connection("db-1", cursor) == 0
    trace.set_recording(False)
    assert trace.count_for_connection("db-1", cursor) is None


def test_a_call_site_near_the_bottom_of_the_stack_is_the_caller() -> None:
    seen: list[str | None] = []

    def job() -> None:
        seen.append(call_site(None))

    thread = threading.Thread(target=job)
    thread.start()
    thread.join()
    assert seen == [f"{__name__}:job:{job.__code__.co_firstlineno + 1}"]


def test_open_journal_events_masks_secret_thread_name(clock: _Clock) -> None:
    secret = "sk_" + "live_" + "a1B2" * 6
    recorder, _journal = _recorder(recording=True)
    recorder.begin(
        parent=None,
        method="orders:create",
        thread=f"worker {secret}",
        trace_id="req-secret",
        connection_id="db-1",
        request_id="req-secret",
    )
    (still_open,) = recorder.open_journal_events()
    assert secret not in str(still_open["thread"])
    assert still_open["thread"] == "******"
