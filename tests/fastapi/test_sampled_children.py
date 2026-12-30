"""What a request that the sampler left out still records: its failed and slow work, and its evidence.

Each test puts its own sampler into the journal.
"""

from __future__ import annotations

import contextlib
import logging
import threading
import time
from collections.abc import Callable, Iterator
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
from fastapi.testclient import TestClient

from fastapi import FastAPI, HTTPException
from mailsink import harness, isolated_mail_registry
from sharpit import install
from sharpit.engine import sqla
from sharpit.engine.capture.correlation import REQUEST, RequestInfo
from sharpit.engine.capture.journal import RuntimeJournal
from sharpit.engine.capture.request_sampler import RequestSampler, SamplingSettings
from sharpit.engine.capture.traces import span_buffer
from sharpit.engine.capture.transactions import TransactionRecorder
from sharpit.engine.collectors.database_advisor import rules_runtime
from sharpit.engine.collectors.database_advisor.catalog import Source
from sharpit.engine.collectors.database_advisor.report import _with_app_facts  # pyright: ignore[reportPrivateUsage]
from sharpit.engine.masking import Exposure, Masker
from sharpit.engine.sensors.sinks.checks import WEAK_DIGEST, CheckRow
from sharpit.engine.sqla import leases
from sharpit.engine.tools import TOOLS

sa = pytest.importorskip("sqlalchemy")

pytestmark = pytest.mark.needs_sqlalchemy

SLOW_MS = 40
NEVER_SLOW_MS = 3_600_000  # a stalled machine does not turn routine work into slow work
QUERY = "SELECT name FROM owners WHERE id = :id"


class Fixed(RequestSampler):
    """Answers every request the same."""

    def __init__(self, answer: bool) -> None:
        super().__init__(SamplingSettings())
        self.answer = answer

    def sample(self, method: str, path: str) -> bool:
        del method, path
        self.unsampled += not self.answer
        return self.answer


class World:
    def __init__(self, tmp_path: Path, sampler: RequestSampler | None, slow_ms: int = NEVER_SLOW_MS, **options: Any):
        sqla.detach_all()
        self.engine = sa.create_engine(f"sqlite:///{tmp_path / 'owners.db'}", connect_args={"check_same_thread": False})
        with self.engine.begin() as conn:
            conn.execute(sa.text("CREATE TABLE owners (id INTEGER PRIMARY KEY, name TEXT)"))
        self.folder = tmp_path
        self.hooks: list[Any] = []
        _open.append(self)
        self.app = FastAPI()
        self._routine_routes()
        self._sink_routes()
        self._failing_routes()
        self._slow_routes()
        self.handle = install(
            self.app,
            enabled="ON",
            show_banner=False,
            config_scan=False,
            engines=[self.engine],
            state_dir=str(tmp_path / "state"),
            activity_request_slow_threshold_ms=NEVER_SLOW_MS,
            sql_trace_slow_query_threshold_millis=slow_ms,
            transactions_slow_transaction_threshold_millis=slow_ms,
            **options,
        )
        journal = self.handle.context.capture.journal
        assert journal is not None
        self.journal: RuntimeJournal = journal
        self.journal.sampler = sampler
        self.client = TestClient(
            self.app, base_url="http://localhost", client=("127.0.0.1", 50000), raise_server_exceptions=False
        )

    def _routine_routes(self) -> None:
        app, engine = self.app, self.engine

        @app.get("/owners/{owner_id}")
        def owner(owner_id: int) -> dict[str, bool]:  # pyright: ignore[reportUnusedFunction]
            with engine.begin() as conn:
                conn.execute(sa.text(QUERY), {"id": owner_id})
            if owner_id == 999:
                with engine.begin() as conn:
                    conn.execute(sa.text("SELECT nothing FROM nowhere"))
            return {"ok": True}

        @app.get("/vets")
        def vets() -> dict[str, bool]:  # pyright: ignore[reportUnusedFunction]
            return {"ok": True}

        @app.post("/owners/{owner_id}/pets")
        def pets(owner_id: int) -> int:  # pyright: ignore[reportUnusedFunction]
            return owner_id

        @app.get("/reads")
        def reads() -> dict[str, bool]:  # pyright: ignore[reportUnusedFunction]
            with engine.connect() as conn:  # closed without a commit, as a session that only read is
                conn.execute(sa.text(QUERY), {"id": 1})
            return {"ok": True}

        @app.get("/warns")
        def warns() -> dict[str, bool]:  # pyright: ignore[reportUnusedFunction]
            logging.getLogger("shop").warning("low stock")
            return {"ok": True}

    def _sink_routes(self) -> None:
        app, engine = self.app, self.engine

        @app.get("/file")
        def file(name: str) -> dict[str, bool]:  # pyright: ignore[reportUnusedFunction]
            self.audit("open", (str(self.folder / name), "w", 0))
            return {"ok": True}

        @app.get("/text")
        def text(q: str) -> dict[str, bool]:  # pyright: ignore[reportUnusedFunction]
            with engine.connect() as conn:
                conn.exec_driver_sql(f"SELECT name FROM owners WHERE name = '{q}'")
            return {"ok": True}

        @app.get("/expression")
        def expression(q: str) -> dict[str, bool]:  # pyright: ignore[reportUnusedFunction]
            self.audit("compile", (repr(q).encode(), "<string>"))
            self.audit("compile", (repr(q).encode(), "<string>"))
            return {"ok": True}

    def _failing_routes(self) -> None:
        app, engine = self.app, self.engine

        @app.get("/handled")
        def handled(q: str = "") -> dict[str, bool]:  # pyright: ignore[reportUnusedFunction]
            """A statement fails and the application answers 200 all the same."""
            try:
                with engine.begin() as conn:
                    conn.exec_driver_sql(f"SELECT '{q}' FROM nowhere")
            except sa.exc.OperationalError:
                pass
            return {"ok": True}

        @app.get("/undone")
        def undone() -> dict[str, bool]:  # pyright: ignore[reportUnusedFunction]
            """The application's own error rolls the transaction back; no statement failed."""
            try:
                with engine.begin() as conn:
                    conn.execute(sa.text(QUERY), {"id": 1})
                    raise ValueError("no")
            except ValueError:
                pass
            return {"ok": True}

    def _slow_routes(self) -> None:
        app, engine = self.app, self.engine

        @app.get("/slow-statement")
        def slow_statement() -> dict[str, bool]:  # pyright: ignore[reportUnusedFunction]
            with engine.connect() as conn:
                conn.connection.dbapi_connection.create_function("pause", 0, _pause)
                conn.exec_driver_sql("SELECT pause()").all()
            return {"ok": True}

        @app.get("/slow-transaction")
        def slow_transaction() -> dict[str, bool]:  # pyright: ignore[reportUnusedFunction]
            with engine.begin() as conn:
                conn.execute(sa.text(QUERY), {"id": 1})
                _pause()
            return {"ok": True}

    def audit(self, event: str, args: tuple[object, ...]) -> None:
        """Hand the audit hook an event: ``recorded_audit_hook`` keeps the hook from being armed in this process."""
        self.hooks[0](event, args)

    def statement(self) -> None:
        with self.engine.begin() as conn:
            conn.execute(sa.text(QUERY), {"id": 1})

    def events(self, source: str) -> list[dict[str, Any]]:
        return list(self.journal.records(source))

    def statements(self) -> list[dict[str, Any]]:
        """The rows of the SQL Trace panel."""
        return self.client.get("/sharpit/api/sql-trace").json()["entries"]

    def transactions(self) -> dict[str, Any]:
        return self.client.get("/sharpit/api/transactions").json()

    def activity(self) -> list[dict[str, Any]]:
        return self.client.get("/sharpit/api/activity").json()["entries"]


def _pause() -> int:
    time.sleep((SLOW_MS + 40) / 1_000)
    return 1


_open: list[World] = []


@pytest.fixture(autouse=True)
def _nothing_left() -> Iterator[None]:
    yield
    while _open:
        world = _open.pop()
        world.handle.uninstall_capture()
        world.engine.dispose()
    sqla.detach_all()


# ported: RateAdaptiveWholeRequestSamplingTests.unsampledRoutineRequestsSkipRecordersWhilePreservingRouteAggregatesNotExercisedAndZeroFalsePositives  # noqa: E501
def test_unsampled_routine_requests_skip_the_recorders_and_keep_the_route_counts(tmp_path: Path) -> None:
    # the clock stands still: the first ten requests are below the threshold, the pacer lets no other through, and a
    # route of its own slot still has its floor
    sampler = RequestSampler(SamplingSettings(10, 5, 2), clock=lambda: 0)
    sampler.slot = lambda method, path: int(path == "/vets")  # type: ignore[method-assign] - never one slot by chance
    world = World(tmp_path, sampler)
    for owner in range(50):
        assert world.client.get(f"/owners/{owner}").status_code == 200
    for _ in range(2):
        world.client.get("/vets")
    assert world.client.get("/owners/999").status_code == 500

    sampled = 10
    failed = [event for event in world.events("sql") if event["failed"]]
    assert len(world.events("sql")) == sampled + 1
    assert len(failed) == 1
    assert len(world.statements()) == sampled + 1
    assert world.transactions()["totalCaptured"] == sampled + 1
    assert len(world.events("transaction")) == sampled + 1
    assert len(world.events("connection")) == sampled
    assert len(world.events("exception")) >= 1
    assert world.journal.view(())[3] is None, "sampling never moves the loss horizon"
    totals = {row.route: (row.requests, row.sampled, row.server_errors) for row in world.journal.route_totals().routes}
    assert totals == {"GET /owners/{owner_id}": (51, sampled, 1), "GET /vets": (2, 2, 0)}
    report = world.client.get("/sharpit/api/runtime-insights").json()
    not_run = [label for label in report["notExercised"] if "owners" in label or "vets" in label]
    assert not_run == ["POST /owners/{owner_id}/pets"]


@pytest.mark.parametrize("source", ["sql", "transaction", "connection"])
def test_the_routine_work_of_an_unsampled_request_leaves_no_event(tmp_path: Path, source: str) -> None:
    world = World(tmp_path, Fixed(False))
    world.client.get("/owners/1")
    assert world.events(source) == []


def test_the_routine_work_of_an_unsampled_request_leaves_no_panel_row(tmp_path: Path) -> None:
    world = World(tmp_path, Fixed(False))
    world.client.get("/owners/1")
    assert world.statements() == []
    report = world.transactions()
    assert report["entries"] == []
    assert report["totalCaptured"] == 0


def test_a_read_that_ends_without_a_commit_is_routine(tmp_path: Path) -> None:
    """SQLAlchemy rolls back every connection that is closed without a commit: that alone is no failure."""
    world = World(tmp_path, Fixed(False))
    world.client.get("/reads")
    assert world.events("transaction") == []


def test_a_failed_statement_of_an_unsampled_request_is_kept(tmp_path: Path) -> None:
    world = World(tmp_path, Fixed(False))
    world.client.get("/handled")
    assert [event["failed"] for event in world.events("sql")] == [True]
    assert [row["success"] for row in world.statements()] == [False]


@pytest.mark.parametrize("path", ["/handled", "/undone"], ids=["statement-error", "application-error"])
def test_a_failed_transaction_of_an_unsampled_request_is_kept(tmp_path: Path, path: str) -> None:
    world = World(tmp_path, Fixed(False))
    world.client.get(path)
    assert [event["rolledBack"] for event in world.events("transaction")] == [True]
    report = world.transactions()
    assert [row["status"] for row in report["entries"]] == ["ROLLED_BACK"]
    assert report["totalCaptured"] == 1


@pytest.mark.parametrize(
    ("path", "source", "kept"),
    [
        ("/slow-statement", "sql", 1),
        ("/slow-transaction", "transaction", 1),
        ("/slow-transaction", "connection", 1),
        ("/slow-transaction", "sql", 0),
    ],
)
def test_slow_work_of_an_unsampled_request_is_kept(tmp_path: Path, path: str, source: str, kept: int) -> None:
    world = World(tmp_path, Fixed(False), slow_ms=SLOW_MS)
    world.client.get(path)
    assert len(world.events(source)) == kept


@pytest.mark.parametrize("path", ["/slow-transaction"])
def test_a_kept_row_whose_statements_were_left_out_does_not_know_their_number(tmp_path: Path, path: str) -> None:
    world = World(tmp_path, Fixed(False), slow_ms=SLOW_MS)
    world.client.get(path)
    assert [event["statements"] for event in world.events("connection")] == [None]
    assert [row["sqlStatementCount"] for row in world.transactions()["entries"]] == [None]


@pytest.mark.parametrize("answer", [True, False], ids=["sampled", "left-out"])
def test_a_commit_that_fails_after_a_clear_is_not_recorded(
    tmp_path: Path, answer: bool, monkeypatch: pytest.MonkeyPatch
) -> None:
    world = World(tmp_path, Fixed(answer))
    recorder = world.handle.context.capture.transactions
    assert recorder is not None

    def clear_and_commit(connection: Any) -> None:
        recorder.clear()
        connection.commit()

    @world.app.get("/commit")
    def commit() -> dict[str, bool]:  # pyright: ignore[reportUnusedFunction]
        with world.engine.connect() as conn:
            conn.exec_driver_sql("PRAGMA foreign_keys = ON")
            conn.exec_driver_sql(
                "CREATE TABLE pets (owner INTEGER REFERENCES owners(id) DEFERRABLE INITIALLY DEFERRED)"
            )
            conn.exec_driver_sql("INSERT INTO pets VALUES (12345)")
            monkeypatch.setattr(world.engine.dialect, "do_commit", clear_and_commit)
            with contextlib.suppress(sa.exc.IntegrityError):
                conn.commit()
        return {"ok": True}

    assert world.client.get("/commit").status_code == 200
    assert [row["status"] for row in world.transactions()["entries"]] == []


def test_a_commit_that_fails_in_an_unsampled_request_is_kept(tmp_path: Path) -> None:
    world = World(tmp_path, Fixed(False))

    @world.app.get("/commit")
    def commit() -> dict[str, bool]:  # pyright: ignore[reportUnusedFunction]
        with world.engine.connect() as conn:
            conn.exec_driver_sql("PRAGMA foreign_keys = ON")
            conn.exec_driver_sql(
                "CREATE TABLE pets (owner INTEGER REFERENCES owners(id) DEFERRABLE INITIALLY DEFERRED)"
            )
            conn.commit()
            conn.exec_driver_sql("INSERT INTO pets VALUES (12345)")
            try:
                conn.commit()
            except sa.exc.IntegrityError:
                conn.rollback()
        return {"ok": True}

    assert world.client.get("/commit").status_code == 200
    assert [row["status"] for row in world.transactions()["entries"]] == ["UNKNOWN"]
    assert [event["failureClass"] for event in world.events("transaction")] == ["sqlalchemy.exc.IntegrityError"]
    recorder = world.handle.context.capture.transactions
    assert recorder is not None
    assert recorder._committing == {}  # pyright: ignore[reportPrivateUsage] - nothing waits once the commits returned


def test_a_failed_transaction_is_kept_while_the_panel_is_paused(tmp_path: Path) -> None:
    world = World(tmp_path, Fixed(False))
    recorder = world.handle.context.capture.transactions
    assert recorder is not None
    recorder.set_recording(False)
    world.client.get("/undone")
    assert len(world.events("transaction")) == 1
    assert world.transactions()["totalCaptured"] == 0


def test_a_client_error_raised_over_an_open_connection_keeps_its_transaction(tmp_path: Path) -> None:
    world = World(tmp_path, Fixed(False))

    @world.app.get("/missing")
    def missing() -> None:  # pyright: ignore[reportUnusedFunction]
        with world.engine.connect() as conn:
            conn.execute(sa.text(QUERY), {"id": 1})
            raise HTTPException(404)

    world.client.get("/missing")
    assert len(world.events("transaction")) == 1


@pytest.mark.parametrize(("fails", "kept"), [(True, 1), (False, 0)], ids=["statement-error", "read"])
def test_an_async_transaction_is_kept_when_a_statement_failed(tmp_path: Path, fails: bool, kept: int) -> None:
    pytest.importorskip("aiosqlite")
    from sqlalchemy.ext.asyncio import create_async_engine

    world = World(tmp_path, Fixed(False))
    engine = create_async_engine(f"sqlite+aiosqlite:///{tmp_path / 'async.db'}")

    @world.app.get("/async")
    async def run() -> dict[str, bool]:  # pyright: ignore[reportUnusedFunction]
        with contextlib.suppress(sa.exc.OperationalError):
            async with engine.connect() as conn:
                await conn.execute(sa.text("SELECT 1 FROM nowhere" if fails else "SELECT 1"))
        await engine.dispose()
        return {"ok": True}

    world.client.get("/async")
    assert len(world.events("transaction")) == kept


def test_the_commits_that_are_waited_for_are_bounded() -> None:
    recorder = TransactionRecorder(Masker(Exposure.MASKED, True), application=lambda: None, max_entries=3)
    for _ in range(20):
        entry = recorder.begin(parent=None, method="m", thread="t", trace_id=None, connection_id=None, sampled=False)
        recorder.end(entry, "COMMITTED", settle=True)
    assert len(recorder._committing) == 6  # pyright: ignore[reportPrivateUsage]


def test_a_connect_that_fails_in_an_unsampled_request_is_kept_with_its_request(tmp_path: Path) -> None:
    world = World(tmp_path, Fixed(False))
    unreachable = sa.create_engine(f"sqlite:///{tmp_path / 'missing' / 'owners.db'}")

    @world.app.get("/unreachable")
    def connect() -> dict[str, bool]:  # pyright: ignore[reportUnusedFunction]
        with contextlib.suppress(sa.exc.OperationalError):
            unreachable.connect()
        return {"ok": True}

    world.client.get("/unreachable")
    assert [event["failed"] for event in world.events("connection")] == [True]
    assert len(world.events("http")) == 1


def test_every_checkout_of_an_unsampled_request_is_a_lease_until_it_is_released(tmp_path: Path) -> None:
    world = World(tmp_path, Fixed(False))
    seen: list[int] = []

    @world.app.get("/holds")
    def holds() -> dict[str, bool]:  # pyright: ignore[reportUnusedFunction]
        with world.engine.connect():
            seen.append(len(leases.open_connections(world.handle.context).leases))
        return {"ok": True}

    world.client.get("/holds")
    after = leases.open_connections(world.handle.context)
    assert seen == [1]
    assert len(after.leases) == 0
    assert after.leaked == {}


def test_a_connection_an_unsampled_request_never_closes_is_a_leak(tmp_path: Path) -> None:
    world = World(tmp_path, Fixed(False))

    @world.app.get("/leaks")
    def leak() -> dict[str, bool]:  # pyright: ignore[reportUnusedFunction]
        connection = world.engine.raw_connection()
        del connection  # collected at once: only this reference held it
        return {"ok": True}

    world.client.get("/leaks")
    assert list(leases.open_connections(world.handle.context).leaked.values()) == [1]


def test_a_warning_of_an_unsampled_request_is_kept(tmp_path: Path) -> None:
    # as BootUI RuntimeJournalLogAppender.append, which asks no sampling decision; a routine record is no journal event
    world = World(tmp_path, Fixed(False))
    world.client.get("/warns")
    assert [event["template"] for event in world.events("log")] == ["low stock"]


@pytest.mark.usefixtures(isolated_mail_registry.__name__)
def test_the_mail_of_an_unsampled_request_is_kept() -> None:
    with harness() as h:
        journal = h.handle.context.capture.journal
        assert journal is not None
        journal.sampler = Fixed(False)

        @h.app.get("/invite")
        def invite() -> dict[str, bool]:  # pyright: ignore[reportUnusedFunction]
            h.send(subject="Welcome")
            return {"ok": True}

        h.client.get("/invite")
        assert [message["subject"] for message in h.emails()["messages"]] == ["Welcome"]
        assert len(h.mail_records()) == 1


def test_the_security_event_of_an_unsampled_request_is_kept(tmp_path: Path) -> None:
    world = World(tmp_path, Fixed(False))

    @world.app.get("/login")
    def login() -> None:  # pyright: ignore[reportUnusedFunction]
        raise HTTPException(401)

    world.client.get("/login")
    report = world.client.get("/sharpit/api/security-logs").json()
    assert [event["type"] for event in report["events"]] == ["AUTHENTICATION_FAILURE"]


@pytest.mark.parametrize(("status", "kept"), [("OK", 0), ("ERROR", 1)])
def test_only_a_failed_ai_call_of_an_unsampled_request_is_kept(tmp_path: Path, status: str, kept: int) -> None:
    world = World(tmp_path, Fixed(False))
    span = SimpleNamespace(
        context=SimpleNamespace(trace_id=1, span_id=2),
        kind=SimpleNamespace(name="INTERNAL"),
        name="chat",
        start_time=1_000_000_000,
        end_time=2_000_000_000,
        status=SimpleNamespace(status_code=SimpleNamespace(name=status)),
        attributes={"gen_ai.operation.name": "chat", "gen_ai.provider.name": "openai"},
    )

    @world.app.get("/chat")
    def chat() -> dict[str, bool]:  # pyright: ignore[reportUnusedFunction]
        span_buffer(world.handle.context).add(span)  # as the span processor does, in the request that ran the call
        return {"ok": True}

    world.client.get("/chat")
    assert len(world.events("ai")) == kept


def test_work_outside_a_request_is_kept(tmp_path: Path) -> None:
    world = World(tmp_path, Fixed(False))
    worker = threading.Thread(target=world.statement)
    worker.start()
    worker.join()
    assert len(world.events("sql")) == 1
    assert len(world.events("transaction")) == 1
    assert len(world.events("connection")) == 1


@pytest.mark.parametrize("path", ["/handled", "/undone"])
def test_a_kept_row_keeps_the_request_it_belongs_to(tmp_path: Path, path: str) -> None:
    world = World(tmp_path, Fixed(False))
    world.client.get(path)
    assert [(event["status"], event.get("childrenSampled")) for event in world.events("http")] == [(200, False)]
    assert {event["requestId"] for event in world.events("transaction")} == {world.events("http")[0]["requestId"]}


def test_a_request_kept_for_its_work_takes_no_place_of_the_failed_ones(tmp_path: Path) -> None:
    world = World(tmp_path, Fixed(False))

    @world.app.get("/chat")
    def chat() -> dict[str, bool]:  # pyright: ignore[reportUnusedFunction]
        info = REQUEST.get()
        assert info is not None
        info.rescued = True
        return {"ok": True}

    world.client.get("/chat")
    assert len(world.events("http")) == 1
    assert world.journal.status()["reservedEvents"] == 0


def test_a_kept_statement_has_its_parent_in_live_activity(tmp_path: Path) -> None:
    world = World(tmp_path, Fixed(False))
    world.client.get("/handled")
    rows = world.activity()
    requests = [row["id"] for row in rows if row["type"] == "REQUEST"]
    assert len(requests) == 1
    assert [row["parentId"] for row in rows if row["type"] == "SQL"] == requests


LEFT_OUT_WARNING = (
    "Adaptive sampling kept 0 of 2 requests since the application started; of the others routine requests and their "
    "work are not listed, and the rates per minute are not known."
)


def test_live_activity_does_not_know_the_rates_once_requests_were_left_out(tmp_path: Path) -> None:
    world = World(tmp_path, Fixed(False))
    for path in ("/owners/1", "/handled"):
        world.client.get(path)
    report = world.client.get("/sharpit/api/activity").json()
    assert report["kpis"]["sqlPerMinute"] is None
    assert report["kpis"]["requestsPerMinute"] is None
    assert report["warnings"] == [LEFT_OUT_WARNING]


def test_live_activity_does_not_know_the_error_rate_when_every_request_was_left_out(tmp_path: Path) -> None:
    world = World(tmp_path, Fixed(False))
    before = world.client.get("/sharpit/api/activity").json()["kpis"]["errorRatePercent"]
    world.client.get("/owners/1")
    assert world.events("http") == []
    kpis = world.client.get("/sharpit/api/activity").json()["kpis"]
    assert (before, kpis["errorRatePercent"]) == (0.0, None)


@pytest.mark.parametrize("answer", [True, False], ids=["sampled", "left-out"])
def test_the_share_of_sql_in_a_request_is_unknown_when_its_routine_statements_were_left_out(
    tmp_path: Path, answer: bool
) -> None:
    world = World(tmp_path, Fixed(answer))

    @world.app.get("/late")
    def late() -> None:  # pyright: ignore[reportUnusedFunction]
        world.statement()
        time.sleep(0.002)
        raise HTTPException(503)

    world.client.get("/late")
    request_id = world.events("http")[0]["requestId"]
    profile = world.client.get(f"/sharpit/api/activity/request/{request_id}").json()
    assert (profile["timing"]["sqlPercent"] is None) is not answer
    assert (NOT_SAMPLED_NOTE in profile["notes"]) is not answer


def test_a_request_that_was_kept_does_not_move_the_percentiles_of_live_activity(tmp_path: Path) -> None:
    world = World(tmp_path, Fixed(True))
    world.client.get("/owners/1")
    before = world.client.get("/sharpit/api/activity").json()
    assert before["warnings"] == []
    assert before["kpis"]["requestsPerMinute"] is not None
    world.journal.sampler = Fixed(False)
    world.client.get("/owners/999")
    kpis = world.client.get("/sharpit/api/activity").json()["kpis"]
    assert (kpis["latencySampleCount"], kpis["errorRatePercent"]) == (1, 0.0)
    assert kpis["requestsPerMinute"] is None


@pytest.mark.parametrize(
    ("query", "options"),
    [("?source=buffers", {}), ("", {"expose_values": "METADATA_ONLY"})],
    ids=["source-buffers", "metadata-only-default"],
)
def test_live_activity_buffer_feed_applies_sampling_rules(tmp_path: Path, query: str, options: dict[str, Any]) -> None:
    class _OneThenDrop(RequestSampler):
        def __init__(self) -> None:
            super().__init__(SamplingSettings())
            self._left = 1

        def sample(self, method: str, path: str) -> bool:
            del method, path
            if self._left > 0:
                self._left -= 1
                self._sampled.add()
                return True
            self.unsampled += 1
            return False

    world = World(tmp_path, _OneThenDrop(), **options)
    world.client.get("/owners/1")
    world.client.get("/owners/999")
    report = world.client.get(f"/sharpit/api/activity{query}").json()
    kpis = report["kpis"]
    assert kpis["requestsPerMinute"] is None
    assert kpis["sqlPerMinute"] is None
    assert kpis["latencySampleCount"] == 1
    assert kpis["errorRatePercent"] == 0.0
    assert (
        "Adaptive sampling kept 1 of 2 requests since the application started; of the others routine requests and "
        "their work are not listed, and the rates per minute are not known."
    ) in report["warnings"]


NOT_SAMPLED_NOTE = (
    "Request sampling did not select this request: only its failed and slow work and its evidence were recorded, so "
    "the timeline and the touched resources are incomplete."
)


@pytest.mark.parametrize("answer", [True, False], ids=["sampled", "left-out"])
def test_the_profile_of_a_request_says_that_its_routine_work_was_not_recorded(tmp_path: Path, answer: bool) -> None:
    world = World(tmp_path, Fixed(answer))
    world.client.get("/owners/999")
    request_id = world.events("http")[0]["requestId"]
    notes = world.client.get(f"/sharpit/api/activity/request/{request_id}/journal").json()["notes"]
    assert (NOT_SAMPLED_NOTE in notes) is not answer


def test_looking_up_a_left_out_request_explains_sampling_while_evicted_keeps_buffer_text(tmp_path: Path) -> None:
    world = World(
        tmp_path,
        Fixed(True),
        http_exchanges_expose_request_id_header=True,
        http_exchanges_max_exchanges=1,
    )
    first = world.client.get("/vets")
    evicted_id = first.headers["x-sharpit-request-id"]
    world.client.get("/vets")
    world.journal.sampler = Fixed(False)
    left_out = world.client.get("/vets")
    left_out_id = left_out.headers["x-sharpit-request-id"]

    evicted_profile = world.client.get(f"/sharpit/api/activity/request/{evicted_id}").json()
    assert evicted_profile["available"] is False
    assert evicted_profile["unavailableReason"] == "Request is no longer in the buffer"

    left_out_profile = world.client.get(f"/sharpit/api/activity/request/{left_out_id}").json()
    assert left_out_profile["available"] is False
    assert left_out_profile["unavailableReason"] == "Request was not recorded because adaptive sampling left it out"

    journal_profile = world.client.get(f"/sharpit/api/activity/request/{left_out_id}/journal").json()
    assert journal_profile["available"] is False
    assert (
        journal_profile["unavailableReason"]
        == f"The runtime journal did not record request {left_out_id} because adaptive sampling left it out."
    )


def test_looking_up_a_left_out_request_under_metadata_only_does_not_echo_its_id(tmp_path: Path) -> None:
    world = World(
        tmp_path,
        Fixed(False),
        http_exchanges_expose_request_id_header=True,
        expose_values="METADATA_ONLY",
    )
    left_out_id = world.client.get("/vets").headers["x-sharpit-request-id"]
    journal_profile = world.client.get(f"/sharpit/api/activity/request/{left_out_id}/journal").json()
    assert journal_profile["available"] is False
    assert left_out_id not in journal_profile["unavailableReason"]
    assert (
        journal_profile["unavailableReason"]
        == "The runtime journal did not record this request because adaptive sampling left it out."
    )


@pytest.mark.parametrize("sampler", [None, Fixed(True)], ids=["no-sampler", "sampled"])
def test_a_sampled_request_records_its_work(tmp_path: Path, sampler: RequestSampler | None) -> None:
    world = World(tmp_path, sampler)
    world.client.get("/owners/1")
    assert len(world.events("sql")) == 1
    assert [event["statements"] for event in world.events("connection")] == [1]
    assert [row["sqlStatementCount"] for row in world.transactions()["entries"]] == [1]


# --- the request's values -------------------------------------------------------------------------------------------

SINKS: dict[str, Any] = {
    "agent_sensors": ("processes", "files", "security-sinks"),
    "agent_security_sinks_request_values": True,
}
VALUE = "canary-value"


def _rows(world: World, sensor: str) -> list[dict[str, Any]]:
    effects = world.handle.context.capture.side_effects
    if effects is not None and effects.store.pending is not None:
        effects.store.pending._last_read = 0  # pyright: ignore[reportPrivateUsage] - read now
    return world.client.get("/sharpit/api/side-effects/sensor", params={"sensor": sensor}).json()["rows"]


def _holder(world: World) -> dict[str, int]:
    sensors = world.handle.context.capture.sensors
    assert sensors is not None
    status = sensors.holder_status()
    assert status is not None
    return status


def test_a_statement_that_is_kept_is_checked_against_the_request_values(
    tmp_path: Path, recorded_audit_hook: list[Any]
) -> None:
    """BootUI does not check it; a row that a user sees would then say nothing of the input that reached it."""
    world = World(tmp_path, Fixed(False), **SINKS)
    world.hooks = recorded_audit_hook
    world.client.get("/handled", params={"q": VALUE})
    assert [(row["kind"], row["parameter"]) for row in _rows(world, "security-sinks")] == [("SQL text", "q")]
    assert _holder(world).get("requestsNotSampled") == 0


@pytest.mark.parametrize("path", ["/text", "/expression"])
def test_a_skipped_check_counts_its_request_once(tmp_path: Path, recorded_audit_hook: list[Any], path: str) -> None:
    world = World(tmp_path, Fixed(False), **SINKS)
    world.hooks = recorded_audit_hook
    for _ in range(2):
        world.client.get(path, params={"q": VALUE})
    assert _rows(world, "security-sinks") == []
    assert _holder(world).get("requestsNotSampled") == 2


def test_the_side_effects_report_says_how_many_requests_were_not_checked(
    tmp_path: Path, recorded_audit_hook: list[Any]
) -> None:
    world = World(tmp_path, Fixed(False), **SINKS)
    world.hooks = recorded_audit_hook
    world.client.get("/text", params={"q": VALUE})
    limitations = world.client.get("/sharpit/api/side-effects").json()["limitations"]
    text = " 1 requests that the request sampling did not select were not checked in full."
    assert [text in line for line in limitations].count(True) == 1


def test_the_file_of_an_unsampled_request_is_recorded_and_its_value_redacted(
    tmp_path: Path, recorded_audit_hook: list[Any]
) -> None:
    world = World(tmp_path, Fixed(False), **SINKS)
    world.hooks = recorded_audit_hook
    world.client.get("/file", params={"name": VALUE})
    rows = _rows(world, "files")
    targets = [row["target"] for row in rows if row["kind"] == "write"]
    assert any(target.endswith("{name}") for target in targets), targets
    assert {row["attribution"] for row in rows} == {"GET /file"}, "its row has its route at once"
    assert not any(VALUE in target for target in targets), targets


def test_a_file_without_a_request_value_does_not_keep_its_request(
    tmp_path: Path, recorded_audit_hook: list[Any]
) -> None:
    """Every static response opens a file. Its row is shown without a route once none can come, as in BootUI."""
    world = World(tmp_path, Fixed(False), **SINKS)
    world.hooks = recorded_audit_hook

    @world.app.get("/logo")
    def logo() -> dict[str, bool]:  # pyright: ignore[reportUnusedFunction]
        world.audit("open", (str(world.folder / "logo.png"), "r", 0))
        return {"ok": True}

    world.client.get("/logo")
    assert world.events("http") == []
    assert _rows(world, "files") == [], "it waits for its route"
    effects = world.handle.context.capture.side_effects
    assert effects is not None
    effects.store._clock = lambda: time.time_ns() // 1_000_000 + 60_000  # pyright: ignore[reportPrivateUsage]
    assert {row["attribution"] for row in _rows(world, "files")} == {"(unknown route)"}


def test_the_process_of_an_unsampled_request_is_recorded(tmp_path: Path, recorded_audit_hook: list[Any]) -> None:
    world = World(tmp_path, Fixed(False), **SINKS)
    world.hooks = recorded_audit_hook

    @world.app.get("/convert")
    def convert() -> dict[str, bool]:  # pyright: ignore[reportUnusedFunction]
        world.audit("os.system", ("convert out.png",))
        return {"ok": True}

    world.client.get("/convert")
    assert [row["attribution"] for row in _rows(world, "processes")] == ["GET /convert"]


def test_a_security_check_of_an_unsampled_request_keeps_its_request() -> None:
    request = RequestInfo("r1", "ctx", "GET", "/sign", None, 0, None, sampled=False)
    CheckRow(WEAK_DIGEST, "MD5", "application", None, None).journal_row(request)
    assert request.rescued


@pytest.mark.parametrize("sampler", [None, Fixed(True)], ids=["no-sampler", "sampled"])
def test_a_sampled_request_is_checked(
    tmp_path: Path, recorded_audit_hook: list[Any], sampler: RequestSampler | None
) -> None:
    world = World(tmp_path, sampler, **SINKS)
    world.hooks = recorded_audit_hook
    world.client.get("/expression", params={"q": VALUE})
    assert _holder(world)["checks"] > 0
    assert _holder(world).get("requestsNotSampled") == 0


# --- the status -----------------------------------------------------------------------------------------------------


def test_the_journal_status_counts_the_requests_the_sampler_left_out() -> None:
    sampler = RequestSampler(SamplingSettings(2, 1, 1), clock=lambda: 0)
    journal = RuntimeJournal(sampler=sampler)
    answers = [journal.sample_request("GET", "/x") for _ in range(5)]
    status = journal.status()
    assert answers.count(False) == 3
    assert status["unsampledRequests"] == 3
    assert status["sampledRequests"] == 2
    assert status["samplingThresholdPerSecond"] == 2
    assert status["adaptiveSamplingActive"] is True


def test_the_journal_status_without_a_sampler_says_that_none_runs() -> None:
    status = RuntimeJournal().status()
    keys = ("adaptiveSamplingActive", "samplingThresholdPerSecond", "sampledRequests", "unsampledRequests")
    assert [status[key] for key in keys] == [False, 0, 0, 0]


def _ten_sampled(left_out: int) -> RequestSampler:
    sampler = RequestSampler(SamplingSettings())
    for _ in range(10):
        sampler.sample("GET", "/vets")
    sampler.unsampled = left_out
    return sampler


_KEPT_PREFIX = "Adaptive sampling kept 10 of 100 requests since the application started"
_WORK_WARNING = (
    f"{_KEPT_PREFIX}; of the others only failed and slow work is listed, so totals can be incomplete, and averages, "
    "percentiles and shares can lean toward slow work."
)
_EXCHANGES_WARNING = (
    f"{_KEPT_PREFIX}; of the others only those kept for a reason such as a failure, a slow answer or a finding are "
    "listed."
)
_ROUTES_WARNING = (
    f"{_KEPT_PREFIX}; of the others only those kept for a reason such as a failure, a slow answer or a finding are "
    "listed. They count in the requests, the errors and the total time with its share, and are left out of the "
    "average and the percentiles."
)
_COUNTS_WARNING = (
    f"{_KEPT_PREFIX}; of the others only failed and slow statements are counted, so the counts are lower bounds and a "
    "repeated statement can be missing."
)
_TEXTS_WARNING = f"{_KEPT_PREFIX}; of the others only failed and slow statements were inspected."

REPORTS: dict[str, tuple[Callable[[dict[str, Any]], list[str]], str]] = {
    "sql-trace": (lambda report: report["warnings"], _WORK_WARNING),
    "sql-trace/insights": (lambda report: report["notes"], _WORK_WARNING),
    "transactions": (lambda report: report["warnings"], _WORK_WARNING),
    "http-exchanges": (lambda report: report.get("warnings", []), _EXCHANGES_WARNING),
    "http-exchanges/routes": (lambda report: report["notes"], _ROUTES_WARNING),
    "sqlalchemy-statistics": (lambda report: report["statistics"]["warnings"], _COUNTS_WARNING),
}


@pytest.mark.parametrize(
    ("sampler", "expected"),
    [(None, False), (_ten_sampled(0), False), (_ten_sampled(90), True)],
    ids=["off", "none-left-out", "some-left-out"],
)
@pytest.mark.parametrize("path", REPORTS)
def test_a_report_of_recorded_work_says_when_requests_were_left_out(
    tmp_path: Path, path: str, sampler: RequestSampler | None, expected: bool
) -> None:
    world = World(tmp_path, sampler)
    world.statement()
    report = world.client.get(f"/sharpit/api/{path}").json()
    reader, sentence = REPORTS[path]
    assert [text for text in reader(report) if "sampling" in text] == ([sentence] if expected else [])


def test_the_route_summary_of_an_agent_says_when_requests_were_left_out(tmp_path: Path) -> None:
    world = World(tmp_path, _ten_sampled(90))
    tool = next(t for t in TOOLS if t.name == "get_http_routes")
    notes = tool.handler(SimpleNamespace(ctx=world.handle.context), {"limit": None})["notes"]
    assert [text for text in notes if "sampling" in text] == [_ROUTES_WARNING]


@pytest.mark.parametrize("left_out", [0, 90])
def test_the_runtime_rule_of_the_database_advisor_is_not_clean_once_requests_were_left_out(
    tmp_path: Path, left_out: int
) -> None:
    world = World(tmp_path, _ten_sampled(left_out))
    world.statement()
    source = Source("db", "sqlite", "pysqlite", "AVAILABLE", None, {"tables": []})
    (read,) = _with_app_facts(world.handle.context, [source])
    outcome = rules_runtime.RULES[0].check(read)
    assert (_TEXTS_WARNING in str(outcome)) is (left_out > 0)


@pytest.mark.parametrize(
    ("path", "field"),
    [
        ("http-exchanges", lambda r: r["warnings"]),
        ("sql-trace/insights", lambda r: r["notes"]),
        ("sqlalchemy-statistics", lambda r: r["statistics"]["warnings"]),
    ],
    ids=["http-exchanges", "sql-trace-insights", "sqlalchemy-statistics"],
)
def test_unavailable_reports_emit_no_sampling_warning_with_sampler_active(
    tmp_path: Path, path: str, field: Callable[[dict[str, Any]], list[str]]
) -> None:
    world = World(tmp_path, _ten_sampled(90), sql_trace_enabled=False)
    world.handle.context.capture.exchanges = None
    report = world.client.get(f"/sharpit/api/{path}").json()
    assert report["unavailableReason"] is not None
    assert field(report) == []


@pytest.mark.parametrize("path", [*REPORTS, "activity", "activity?source=buffers"])
def test_sampling_warnings_state_that_counts_cover_the_run_since_startup_after_clear(tmp_path: Path, path: str) -> None:
    world = World(tmp_path, _ten_sampled(90))
    world.statement()
    world.client.post("/sharpit/api/sql-trace/clear")
    world.client.post("/sharpit/api/transactions/clear")
    world.client.post("/sharpit/api/activity/journal/clear", json={"confirm": True})
    world.client.get("/owners/1")
    report = world.client.get(f"/sharpit/api/{path}").json()
    warnings = REPORTS[path][0](report) if path in REPORTS else report["warnings"]
    sampling = [text for text in warnings if "Adaptive sampling kept" in text]
    assert len(sampling) == 1
    assert "since the application started" in sampling[0]
    assert "totals are incomplete" not in sampling[0]


def _subdir(root: Path, name: str) -> Path:
    path = root / name
    path.mkdir()
    return path


def test_activity_report_emits_sampling_state_null_when_off_and_current_state_when_on(tmp_path: Path) -> None:
    off = World(_subdir(tmp_path, "off"), None)
    off.client.get("/owners/1")
    off_report = off.client.get("/sharpit/api/activity").json()
    assert "sampling" in off_report
    assert off_report["sampling"] is None

    now = [1_000_000_000]
    sampler = RequestSampler(SamplingSettings(5, 2, 1), clock=lambda: now[0])
    world = World(_subdir(tmp_path, "on"), sampler)
    world.client.get("/owners/1")
    now[0] += 300_000_000
    world.client.get("/owners/2")
    quiet = world.client.get("/sharpit/api/activity").json()
    assert quiet["sampling"] == {
        "aboveThreshold": False,
        "thresholdPerSecond": 5,
        "sampledRequests": 2,
        "unsampledRequests": 0,
    }

    for i in range(12):
        now[0] += 1_000_000
        world.client.get(f"/owners/{i + 3}")
    under_load = world.client.get("/sharpit/api/activity").json()
    assert under_load["sampling"]["aboveThreshold"] is True
    assert under_load["sampling"]["thresholdPerSecond"] == 5
    assert under_load["sampling"]["unsampledRequests"] > 0
    assert under_load["sampling"] == world.client.get("/sharpit/api/activity?source=buffers").json()["sampling"]

    now[0] += 2_000_000_000  # idle past the rolling second
    fell = world.client.get("/sharpit/api/activity").json()
    assert fell["sampling"]["aboveThreshold"] is False
    assert fell["sampling"]["unsampledRequests"] == under_load["sampling"]["unsampledRequests"]


def test_request_profile_emits_children_sampled_for_sampled_rescued_left_out_and_evicted(tmp_path: Path) -> None:
    world = World(
        tmp_path,
        Fixed(True),
        http_exchanges_expose_request_id_header=True,
        http_exchanges_max_exchanges=3,
    )
    evicted_id = world.client.get("/vets").headers["x-sharpit-request-id"]
    sampled_id = world.client.get("/owners/1").headers["x-sharpit-request-id"]
    world.journal.sampler = Fixed(False)
    world.client.get("/owners/999")
    rescued_id = world.events("http")[-1]["requestId"]
    left_out_id = world.client.get("/vets").headers["x-sharpit-request-id"]
    world.journal.sampler = Fixed(True)
    world.client.get("/vets")  # evicts evicted_id from max_exchanges=3 buffer

    sampled = world.client.get(f"/sharpit/api/activity/request/{sampled_id}").json()
    rescued = world.client.get(f"/sharpit/api/activity/request/{rescued_id}").json()
    left_out = world.client.get(f"/sharpit/api/activity/request/{left_out_id}").json()
    evicted = world.client.get(f"/sharpit/api/activity/request/{evicted_id}").json()

    assert "childrenSampled" in sampled
    assert sampled["childrenSampled"] is True
    assert rescued["available"] is True
    assert rescued["childrenSampled"] is False
    assert left_out["available"] is False
    assert left_out["childrenSampled"] is False
    assert evicted["available"] is False
    assert "childrenSampled" in evicted
    assert evicted["childrenSampled"] is None


def test_side_effects_reports_emit_nullable_requests_not_sampled(
    tmp_path: Path, recorded_audit_hook: list[Any]
) -> None:
    no_agent = World(_subdir(tmp_path, "no-agent"), None)
    no_agent_summary = no_agent.client.get("/sharpit/api/side-effects").json()
    no_agent_sensor = no_agent.client.get("/sharpit/api/side-effects/sensor?sensor=security-sinks").json()
    assert "requestsNotSampled" in no_agent_summary
    assert no_agent_summary["requestsNotSampled"] is None
    assert "requestsNotSampled" in no_agent_sensor
    assert no_agent_sensor["requestsNotSampled"] is None

    off = World(_subdir(tmp_path, "off"), None, **SINKS)
    off.hooks = recorded_audit_hook
    off.client.get("/text", params={"q": VALUE})
    assert off.client.get("/sharpit/api/side-effects").json().get("requestsNotSampled") == 0
    assert (
        off.client.get("/sharpit/api/side-effects/sensor?sensor=security-sinks").json().get("requestsNotSampled") == 0
    )

    loaded = World(_subdir(tmp_path, "loaded"), Fixed(False), **SINKS)
    loaded.hooks = recorded_audit_hook
    loaded.client.get("/text", params={"q": VALUE})
    loaded.client.get("/text", params={"q": VALUE})
    loaded_sensor = loaded.client.get("/sharpit/api/side-effects/sensor?sensor=security-sinks").json()
    assert loaded.client.get("/sharpit/api/side-effects").json().get("requestsNotSampled") == 2
    assert loaded_sensor.get("requestsNotSampled") == 2

    sensors = loaded.handle.context.capture.sensors
    assert sensors is not None
    sensors.switch("security-sinks", False)
    sensors.switch("security-sinks", True)
    interrupted_summary = loaded.client.get("/sharpit/api/side-effects").json()
    interrupted_sensor = loaded.client.get("/sharpit/api/side-effects/sensor?sensor=security-sinks").json()
    assert "requestsNotSampled" in interrupted_summary
    assert interrupted_summary["requestsNotSampled"] is None
    assert "requestsNotSampled" in interrupted_sensor
    assert interrupted_sensor["requestsNotSampled"] is None

    quiet = World(_subdir(tmp_path, "quiet"), Fixed(True), **SINKS)
    quiet.hooks = recorded_audit_hook
    quiet.client.get("/text", params={"q": VALUE})
    quiet_sensors = quiet.handle.context.capture.sensors
    assert quiet_sensors is not None
    quiet_sensors.switch("security-sinks", False)
    quiet_sensors.switch("security-sinks", True)
    assert quiet.client.get("/sharpit/api/side-effects").json()["requestsNotSampled"] == 0  # none was left out

    no_matcher = World(_subdir(tmp_path, "no-matcher"), Fixed(False), agent_sensors=("files",))
    no_matcher.client.get("/owners/1")
    no_matcher_summary = no_matcher.client.get("/sharpit/api/side-effects").json()
    assert "requestsNotSampled" in no_matcher_summary
    assert no_matcher_summary["requestsNotSampled"] is None
