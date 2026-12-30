"""The runtime gate over two real applications: one that injects request input past each hole, one that is clean.

Both run through the real capture with a SQLAlchemy engine on a SQLite file and ``TestClient``. Only the process audit
hook is a recorder, which the applications fire where CPython would.
"""

from __future__ import annotations

import contextlib
import contextvars
import http.client
import sqlite3
import tempfile
from collections.abc import Callable, Iterator
from pathlib import Path
from typing import Any

import aiosqlite
import pytest
import sqlalchemy as sa
from fastapi.testclient import TestClient
from pydantic import BaseModel
from sqlalchemy.ext.asyncio import create_async_engine
from sqlalchemy.pool import NullPool

from _gate_reports import row, shape, view
from _gate_reports import sinks as sinks_report
from fastapi import FastAPI
from sharpit import install
from sharpit.engine.sensors import audit
from sharpit.engine.sensors.sinks.matcher import SinkMatcher
from sharpit.engine.sources import dispatch
from sharpit.engine.testsession.runtime_gate import SINK_KIND, Evidence, GateResult, evaluate, judge, merge, read
from sharpit.fastapi.capture import HOOK_SQLA_LISTENERS, HOOK_SQLITE_LISTENERS

pytestmark = [pytest.mark.needs_sqlalchemy, pytest.mark.usefixtures("no_early_sqlite")]

API = "/sharpit/api"
SENSORS = ("processes", "files", "security-sinks")


class Hook:
    def __init__(self) -> None:
        self.hooks: list[Any] = []

    def fire(self, event: str, *args: Any) -> None:
        for hook in self.hooks:
            hook(event, args)


@pytest.fixture
def hook(monkeypatch: pytest.MonkeyPatch) -> Iterator[Hook]:
    recorder = Hook()
    monkeypatch.setattr(audit.hub, "_add_hook", recorder.hooks.append)
    monkeypatch.setattr(audit.hub, "_installed", False)
    yield recorder
    audit.hub.release()


class Pet(BaseModel):
    name: str
    owner: int


class Planted:
    """One application, its console and the answers the gate reads."""

    def __init__(self, tmp_path: Path, hook: Hook, **options: Any) -> None:
        self.hook = hook
        tmp_path = Path(tempfile.mkdtemp(dir=tmp_path))  # one each: two applications stand for two processes
        self.file = str(tmp_path / "clinic.db")
        self.engine = sa.create_engine(f"sqlite:///{self.file}")
        with self.engine.begin() as connection:
            connection.exec_driver_sql("CREATE TABLE owners (id INTEGER PRIMARY KEY, name TEXT)")
            connection.exec_driver_sql("INSERT INTO owners VALUES (7, 'Betty Davis'), (12, 'Jeff Black')")
        self.app = FastAPI()
        self.later: list[Callable[[], Any]] = []  # work a request leaves for after its response
        sensors: dict[str, Any] = {"agent_sensors": SENSORS, "agent_security_sinks_request_values": True}
        self.handle = install(
            self.app,
            enabled="ON",
            show_banner=False,
            config_scan=False,
            mcp_enabled="ON",
            state_dir=str(tmp_path / "state"),
            **{**sensors, **options},
        )
        self._routes()

    def _routes(self) -> None:
        rows = self.rows

        @self.app.get("/owners/{owner_id}")
        def owner(owner_id: int) -> list[Any]:
            return rows("SELECT id, name FROM owners WHERE id = :id", id=owner_id)

        @self.app.get("/owners")
        def search(name: str = "") -> list[Any]:
            return rows("SELECT id, name FROM owners WHERE name LIKE :name", name=f"%{name}%")

        @self.app.post("/pets")
        def pet(pet: Pet) -> list[Any]:
            return rows("SELECT id, name FROM owners WHERE id = :id", id=pet.owner)

        @self.app.get("/health")
        def health() -> list[Any]:
            return rows("SELECT 1")

    def rows(self, statement: str, **values: Any) -> list[Any]:
        with self.engine.connect() as connection:
            return [list(row) for row in connection.execute(sa.text(statement), values)]

    def client(self) -> TestClient:
        return TestClient(self.app, base_url="http://localhost", client=("127.0.0.1", 50000))

    def tool(self, client: TestClient, name: str, query: str) -> Any:
        call = {"name": name, "arguments": {"query": query}}
        rpc = {"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": call}
        return client.post(f"{API}/mcp", json=rpc).json().get("result", {}).get("structuredContent")

    def answers(self, client: TestClient) -> tuple[Any, Any]:
        return self.tool(client, "get_side_effects", "security-sinks"), self.tool(
            client, "get_runtime_insights", SINK_KIND
        )

    def close(self) -> None:
        self.handle.uninstall_capture()
        self.engine.dispose()


@pytest.fixture
def planted(tmp_path: Path, hook: Hook) -> Iterator[Callable[..., Planted]]:
    made: list[Planted] = []

    def make(**options: Any) -> Planted:
        made.append(Planted(tmp_path, hook, **options))
        return made[-1]

    yield make
    for one in made:
        one.close()


def _judge(answers: tuple[Any, Any]) -> GateResult:
    return evaluate([SINK_KIND], *answers)[0]


def test_an_ordinary_clean_application_passes(planted: Callable[..., Planted]) -> None:
    clinic = planted()
    with clinic.client() as client:
        assert client.get("/owners/7").json() == [[7, "Betty Davis"]]
        assert client.get("/owners?name=Davis").json() == [[7, "Betty Davis"]]
        assert client.get("/owners?name=Black").json() == [[12, "Jeff Black"]]
        assert client.post("/pets", json={"name": "Leo", "owner": 7}).status_code == 200
        assert client.post("/pets", json={"name": "Leo"}).status_code == 422
    with clinic.client() as client:
        assert client.get("/owners/12").status_code == 200
        assert client.get("/health").status_code == 200
        answers = clinic.answers(client)
    assert _judge(answers).status == "PASS"


@pytest.mark.parametrize("times", [1, 2], ids=["one client", "a second client"])
def test_a_client_started_again_is_no_gap(planted: Callable[..., Planted], times: int) -> None:
    clinic = planted()
    for _ in range(times):
        with clinic.client() as client:
            assert client.get("/owners?name=Davis").status_code == 200
            answers = clinic.answers(client)
    assert _judge(answers).status == "PASS"


def test_a_request_without_sql_does_not_block_the_others(planted: Callable[..., Planted]) -> None:
    clinic = planted()
    with clinic.client() as client:
        assert client.get("/owners?name=Davis").status_code == 200
        assert client.post("/pets", json={"name": "Leo"}).status_code == 422
        answers = clinic.answers(client)
    assert _judge(answers).status == "PASS"


def _worker(clinic: Planted, *names: str) -> Evidence:
    """The evidence of one process that searched for ``names`` and always had a request refused before its handler."""
    with clinic.client() as client:
        for name in names:
            assert client.get(f"/owners?name={name}").status_code == 200
        assert client.post("/pets", json={"name": "Leo"}).status_code == 422
        return read(*clinic.answers(client))


def test_a_worker_whose_requests_ran_no_sql_does_not_block_the_others(planted: Callable[..., Planted]) -> None:
    parts = [_worker(planted(), "Davis"), _worker(planted())]
    assert judge([SINK_KIND], merge(parts))[0].status == "PASS"
    assert judge([SINK_KIND], parts[1])[0].status == "NOT_ASSESSED"


def test_a_worker_that_does_not_record_sql_blocks_the_others(planted: Callable[..., Planted]) -> None:
    parts = [_worker(planted(), "Davis"), _worker(planted(sql_trace_enabled=False), "Davis")]
    assert judge([SINK_KIND], merge(parts))[0].status == "NOT_ASSESSED"


def test_a_request_between_two_clients_never_passes(planted: Callable[..., Planted]) -> None:
    clinic = planted()
    with clinic.client() as client:
        assert client.get("/owners?name=Davis").status_code == 200
    assert clinic.client().get("/owners?name=Black").status_code == 200  # no lifespan: the capture is detached
    with clinic.client() as client:
        assert client.get("/owners?name=Davis").status_code == 200
        answers = clinic.answers(client)
    assert _judge(answers).status != "PASS"


INJECTED = "x' OR '1'='1"


def _raw_sqlite(clinic: Planted) -> None:
    @clinic.app.get("/raw")
    def raw(q: str) -> list[Any]:
        with contextlib.closing(sqlite3.connect(clinic.file)) as connection:
            return connection.execute(f"SELECT id FROM owners WHERE name = '{q}'").fetchall() + clinic.rows("SELECT 1")


def _raw_aiosqlite(clinic: Planted) -> None:
    engine = create_async_engine(f"sqlite+aiosqlite:///{clinic.file}", poolclass=NullPool)

    @clinic.app.get("/raw")
    async def raw(q: str) -> list[Any]:
        async with engine.connect() as connection:
            await connection.execute(sa.text("SELECT 1"))
        async with aiosqlite.connect(clinic.file) as connection:
            found = await connection.execute(f"SELECT id FROM owners WHERE name = '{q}'")
            return [list(row) for row in await found.fetchall()]


def _fixed_text(clinic: Planted) -> None:
    """The framework reads the source of a handler: that is the only compared text of a request with a value."""

    @clinic.app.get("/raw")
    def raw(q: str) -> int:
        clinic.hook.fire("open", "clinic/views.py", "r", 0)
        return len(q)


def _injected(clinic: Planted) -> None:
    @clinic.app.get("/raw")
    def raw(token: str) -> list[Any]:
        return clinic.rows(f"SELECT id FROM owners WHERE name = '{token}'")


def _expression(clinic: Planted) -> None:
    @clinic.app.get("/raw")
    def raw(access_token: str) -> list[Any]:
        clinic.hook.fire("compile", access_token.encode(), "<string>")
        return clinic.rows("SELECT 1")


def _after_response(clinic: Planted) -> None:
    @clinic.app.get("/raw")
    def raw(q: str) -> list[Any]:
        work = contextvars.copy_context()
        clinic.later.append(lambda: work.run(clinic.rows, f"SELECT id FROM owners WHERE name = '{q}'"))
        return clinic.rows("SELECT 1")


def _raw_connection(clinic: Planted) -> None:
    @clinic.app.get("/raw")
    def raw(q: str) -> list[Any]:
        with contextlib.closing(clinic.engine.raw_connection()) as connection:
            found = connection.cursor()
            found.execute(f"SELECT id FROM owners WHERE name = '{q}'")
            return found.fetchall() + clinic.rows("SELECT 1")


@pytest.mark.parametrize(
    ("plant", "query", "options"),
    [
        (_raw_sqlite, "q", {"sql_trace_sqlite3_enabled": False}),
        (_raw_aiosqlite, "q", {}),
        (_injected, "token", {}),
        (_expression, "access_token", {}),
        (_after_response, "q", {}),
        (_raw_connection, "q", {}),
    ],
)
def test_injected_input_the_capture_does_not_report_never_passes(
    planted: Callable[..., Planted], plant: Callable[[Planted], None], query: str, options: dict[str, Any]
) -> None:
    clinic = planted(**options)
    plant(clinic)
    with clinic.client() as client:
        assert client.get("/owners?name=Davis").status_code == 200
        assert client.get("/raw", params={query: INJECTED}).status_code == 200
        for work in clinic.later:
            work()
        answers = clinic.answers(client)
    assert _judge(answers).status != "PASS"
    assert INJECTED not in repr(_judge(answers))


@pytest.mark.parametrize("event", ["urllib.Request", "http.client.send"])
def test_a_url_requested_after_the_response_is_counted_and_not_listed(
    planted: Callable[..., Planted], event: str
) -> None:
    clinic = planted()

    @clinic.app.get("/fetch")
    def fetch(q: str) -> list[Any]:
        work = contextvars.copy_context()
        line = b"GET /owners/%s HTTP/1.1\r\nHost: up.test\r\n\r\n" % q.encode()
        connection = http.client.HTTPConnection("up.test")
        args = (f"http://up.test/{q}",) if event == "urllib.Request" else (connection, line)
        clinic.later.append(lambda: work.run(clinic.hook.fire, event, *args))
        return clinic.rows("SELECT name FROM owners WHERE name = :name", name=q)

    with clinic.client() as client:
        assert client.get("/fetch", params={"q": "Franklin"}).status_code == 200
        before = clinic.answers(client)[0]
        for work in clinic.later:
            work()
        after, insights = clinic.answers(client)
    assert before["requestValueGaps"] == {}
    assert after["requestValueGaps"] == {"late": 1}
    assert after["rows"] == before["rows"] == []
    assert "Franklin" not in repr((after, insights))
    assert _judge((after, insights)).reason == "PARTIAL_CAPTURE"


def test_three_requests_do_not_make_one_that_carried_input_to_sql(planted: Callable[..., Planted]) -> None:
    clinic = planted()
    _fixed_text(clinic)
    with clinic.client() as client:
        assert client.get("/raw?q=Davis").status_code == 200
        assert client.get("/health").status_code == 200
        answers = clinic.answers(client)
    assert _judge(answers).status != "PASS"


@pytest.mark.parametrize("sensor", SENSORS)
def test_a_request_while_a_sensor_was_off_never_passes(planted: Callable[..., Planted], sensor: str) -> None:
    clinic = planted()
    lane = clinic.handle.context.capture.sensors
    assert lane is not None
    with clinic.client() as client:
        assert client.get("/owners?name=Davis").status_code == 200
        lane.pause(sensor)
        assert client.get("/owners?name=Black").status_code == 200
        lane.unpause(sensor)
        answers = clinic.answers(client)
    assert _judge(answers).status != "PASS"


@pytest.mark.parametrize("listeners", [HOOK_SQLA_LISTENERS, HOOK_SQLITE_LISTENERS])
def test_a_sql_source_that_was_suspended_stays_in_the_ledger(planted: Callable[..., Planted], listeners: str) -> None:
    clinic = planted()
    wiring = clinic.handle.context.capture.wiring
    with clinic.client() as client:
        assert client.get("/owners?name=Davis").status_code == 200
        before = clinic.answers(client)[0]["requestValueGaps"]
        wiring.suspend_hook(listeners)
        wiring.resume_hook(listeners)
        after = clinic.answers(client)[0]["requestValueGaps"]
    assert before == {}
    assert after == {"sqlalchemy" if listeners == HOOK_SQLA_LISTENERS else "sqlite3": 1}


@pytest.mark.parametrize("broken", ["check_sql", "event_dialect", "_record"])
def test_a_check_that_fails_inside_sharpit_never_passes(
    planted: Callable[..., Planted], monkeypatch: pytest.MonkeyPatch, broken: str
) -> None:
    clinic = planted()
    holder: Any = SinkMatcher if broken == "check_sql" else dispatch
    check = getattr(holder, broken)

    def fails_for_one_route(*args: Any, **kwargs: Any) -> Any:
        event = args[1] if broken == "check_sql" else args[0].sql
        if "name LIKE" in event:
            raise RuntimeError
        return check(*args, **kwargs)

    with clinic.client() as client:
        assert client.get("/owners/1234").status_code == 200
        with monkeypatch.context() as patched:
            patched.setattr(holder, broken, fails_for_one_route)
            assert client.get("/owners", params={"name": "Franklin"}).status_code == 200
        result = _judge(clinic.answers(client))
    assert (result.status, result.reason) == ("NOT_ASSESSED", "PARTIAL_CAPTURE")


def test_a_violation_outlives_a_key_the_gate_does_not_know(planted: Callable[..., Planted]) -> None:
    clinic = planted()

    @clinic.app.get("/raw")
    def raw(q: str) -> list[Any]:
        return clinic.rows(f"SELECT id FROM owners WHERE name = '{q}'")

    with clinic.client() as client:
        assert client.get("/raw", params={"q": INJECTED}).status_code == 200
        assert client.get("/raw", params={"q": INJECTED[::-1].replace("'", "") + "' OR '1"}).status_code in {200, 500}
        sinks, insights = clinic.answers(client)
    assert _judge((sinks | {"later": 1}, insights)).status == "VIOLATION"
    # the entries the evaluator's own tests write out have the keys a running application answers
    assert shape(sinks, insights) == shape(sinks_report(row()), view())
