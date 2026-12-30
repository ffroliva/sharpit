"""The limits a pass prints: for each, a value reaches a sink, the session passes, and the pass names the limit.

A limit that turns into a gap or a violation fails here, so the list holds nothing that is counted by now. Limits of
calls that raise audit events run in an interpreter of its own (this file as a script), with the real audit hook; its
last request is the control, which the same hook does see.
"""
# ruff: noqa: F811 - fixtures

from __future__ import annotations

import _sqlite3
import contextlib
import contextvars
import gc
import importlib
import json
import os
import sqlite3
import subprocess
import sys
import time
from collections.abc import Callable
from pathlib import Path
from types import ModuleType, SimpleNamespace
from typing import Any

import jinja2
import mako.template
import pytest
import sqlalchemy as sa
from fastapi.testclient import TestClient
from starlette.requests import Request
from starlette.websockets import WebSocket
from test_runtime_gate_planted import INJECTED, Hook, Planted, _judge, hook, planted  # noqa: F401

from fastapi import FastAPI
from sharpit.engine.testsession.runtime_gate import LIMITS, GateResult

pytestmark = [pytest.mark.needs_sqlalchemy, pytest.mark.usefixtures("no_early_sqlite")]

BOTH = [[7], [12]]
QUERY = "SELECT id FROM owners WHERE name = '{}'"
CONDITION = "SELECT id FROM owners WHERE {}"
IN_A_CHILD = pytest.mark.skipif(not hasattr(os, "fork"), reason="os.spawn* forks on POSIX only; Windows compares it")


def _printed(details: Any) -> list[str]:
    """The ids of the limits that stand beside the pass."""
    return [line.split()[1].rstrip(":") for line in details if line.startswith("Limit ")]


def _passes(result: GateResult, limit: str) -> None:
    assert (result.status, result.reason) == ("PASS", "-"), result.details
    assert limit in _printed(result.details)


def _told(clinic: Planted, ask: Callable[[Any], Any]) -> tuple[Any, GateResult]:
    """What ``ask`` was answered, and the result of a session that also bound a value in a statement."""
    with clinic.client() as client:
        assert client.get("/owners?name=Davis").status_code == 200
        told = ask(client)
        return told, _judge(clinic.answers(client))


def _raw(clinic: Planted, call: Callable[[str], Any]) -> None:
    @clinic.app.get("/raw")
    def raw(q: str) -> Any:
        return call(q)


def _get(value: str) -> Callable[[Any], Any]:
    return lambda client: client.get("/raw", params={"q": value}).json()


def _rows(opened: Any, statement: str) -> list[Any]:
    with contextlib.closing(opened) as connection:
        return [list(row) for row in connection.execute(statement).fetchall()]


# --- the values of a request ------------------------------------------------------------------------------------------


def test_limit_short_values(planted: Callable[..., Planted]) -> None:
    clinic = planted()
    _raw(clinic, lambda q: clinic.rows(CONDITION.format(q)))
    told, result = _told(clinic, _get("1=1"))
    assert told == BOTH
    _passes(result, "short-values")


def test_limit_parameter_names(planted: Callable[..., Planted]) -> None:
    clinic = planted()

    @clinic.app.get("/raw")
    def raw(request: Request) -> Any:
        ((name, _),) = request.query_params.items()
        return clinic.rows(CONDITION.format(name))

    told, result = _told(clinic, lambda client: client.get("/raw", params={"id<100 OR name": "Betty"}).json())
    assert told == BOTH
    _passes(result, "parameter-names")


@pytest.mark.parametrize("part", ["header", "cookie", "body", "form"])
def test_limit_headers_and_bodies(planted: Callable[..., Planted], part: str) -> None:
    clinic = planted()

    @clinic.app.post("/raw")
    async def raw(request: Request) -> Any:
        body = (await request.body()).decode()
        given = {
            "header": request.headers.get("x-by", ""),
            "cookie": request.cookies.get("by", ""),
            "body": body,
            "form": body.partition("=")[2],
        }
        return clinic.rows(CONDITION.format(given[part]))

    sent: dict[str, dict[str, Any]] = {
        "header": {"headers": {"x-by": "id<100"}},
        "cookie": {"headers": {"cookie": "by=id<100"}},
        "body": {"content": "id<100"},
        "form": {"content": "by=id<100", "headers": {"content-type": "application/x-www-form-urlencoded"}},
    }
    told, result = _told(clinic, lambda client: client.post("/raw", **sent[part]).json())
    assert told == BOTH
    _passes(result, "headers-and-bodies")


def test_limit_changed_values(planted: Callable[..., Planted]) -> None:
    clinic = planted()
    _raw(clinic, lambda q: clinic.rows(CONDITION.format(q.lower())))
    told, result = _told(clinic, _get("ID<100"))
    assert told == BOTH
    _passes(result, "changed-values")


def test_limit_stored_values(planted: Callable[..., Planted]) -> None:
    clinic = planted()
    stored: list[str] = []
    _raw(clinic, stored.append)

    @clinic.app.get("/later")
    def later() -> Any:
        return clinic.rows(QUERY.format(stored[0]))

    def ask(client: Any) -> Any:
        assert client.get("/raw", params={"q": INJECTED}).status_code == 200
        return client.get("/later").json()

    told, result = _told(clinic, ask)
    assert told == BOTH
    _passes(result, "stored-values")


def _shop(clinic: Planted, call: Callable[[str], Any]) -> FastAPI:
    shop = FastAPI()

    @shop.get("/owners/{name}")
    def owner(name: str) -> Any:
        return call(name)

    return shop


def test_limit_early_path_values(planted: Callable[..., Planted]) -> None:
    clinic = planted()
    seen: list[Any] = []

    class Early:
        def __init__(self, app: Any) -> None:
            self.app = app

        async def __call__(self, scope: Any, receive: Any, send: Any) -> None:
            seen.append(clinic.rows(QUERY.format(scope["path"].rpartition("/")[2])))
            await self.app(scope, receive, send)

    shop = _shop(clinic, len)
    shop.add_middleware(Early)
    clinic.app.mount("/shop", shop)
    told, result = _told(clinic, lambda client: client.get(f"/shop/owners/{INJECTED}").json())
    assert told == len(INJECTED)
    assert seen == [BOTH]
    _passes(result, "early-path-values")


def test_limit_copied_scope(planted: Callable[..., Planted]) -> None:
    clinic = planted()
    shop = _shop(clinic, lambda name: clinic.rows(QUERY.format(name)))

    async def copying(scope: Any, receive: Any, send: Any) -> None:
        await shop(dict(scope), receive, send)

    clinic.app.mount("/shop", copying)
    told, result = _told(clinic, lambda client: client.get(f"/shop/owners/{INJECTED}").json())
    assert told == BOTH
    _passes(result, "copied-scope")


def test_limit_websockets(planted: Callable[..., Planted]) -> None:
    clinic = planted()

    @clinic.app.websocket("/ws/{name}")
    async def ws(websocket: WebSocket, name: str, q: str) -> None:
        await websocket.accept()
        await websocket.send_json([clinic.rows(QUERY.format(value)) for value in (name, q)])

    def ask(client: Any) -> Any:
        with client.websocket_connect(f"/ws/{INJECTED}?q={INJECTED}") as opened:
            return opened.receive_json()

    told, result = _told(clinic, ask)
    assert told == [BOTH, BOTH]
    _passes(result, "websockets")


def test_limit_no_request_context(planted: Callable[..., Planted]) -> None:
    clinic = planted()
    _raw(clinic, lambda q: contextvars.Context().run(clinic.rows, QUERY.format(q)))
    told, result = _told(clinic, _get(INJECTED))
    assert told == BOTH
    _passes(result, "no-request-context")


def test_limit_no_request_context_after_the_shutdown(planted: Callable[..., Planted]) -> None:
    clinic = planted()
    left: list[Callable[[], Any]] = []

    def leave(q: str) -> None:
        work = contextvars.copy_context()
        left.append(lambda: work.run(clinic.rows, QUERY.format(q)))

    _raw(clinic, leave)
    _told(clinic, _get(INJECTED))
    assert left[0]() == BOTH  # the application is shut down now
    _, result = _told(clinic, lambda client: None)
    _passes(result, "no-request-context")


def test_limit_mounted_applications(planted: Callable[..., Planted]) -> None:
    clinic, shop = planted(), planted()
    _raw(shop, lambda q: shop.rows(QUERY.format(q)))
    clinic.app.mount("/shop", shop.app)
    told, result = _told(clinic, lambda client: client.get("/shop/raw", params={"q": INJECTED}).json())
    assert told == BOTH
    _passes(result, "mounted-applications")
    with shop.client() as client:
        assert _judge(shop.answers(client)).status == "VIOLATION"


def test_limit_applications_without_sharpit(planted: Callable[..., Planted]) -> None:
    clinic = planted()
    plain = FastAPI()

    @plain.get("/raw")
    def raw(q: str) -> Any:
        return clinic.rows(CONDITION.format(q))

    told, result = _told(clinic, lambda _client: _get("1=1 OR name='Betty'")(TestClient(plain)))
    assert told == BOTH
    _passes(result, "applications-without-sharpit")


# --- the calls --------------------------------------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("event", "args"),
    [
        ("subprocess.Popen", ("convert", ["convert"], "uploads/{q}", {"NAME": "{q}"})),
        ("urllib.Request", ("http://up.test/find", "{q}", {"X-Name": "{q}"}, "POST")),
    ],
)
def test_limit_other_arguments(planted: Callable[..., Planted], event: str, args: tuple[Any, ...]) -> None:
    clinic = planted()

    def fire(q: str) -> str:
        given = json.loads(json.dumps(args).replace("{q}", q))
        clinic.hook.fire(event, *given)
        return str(given)

    _raw(clinic, fire)
    told, result = _told(clinic, _get("Franklin"))
    assert told.count("Franklin") == 2
    _passes(result, "other-arguments")


class _OwnCursor(sqlite3.Connection):
    def cursor(self) -> Any:  # type: ignore[override]
        return sqlite3.Cursor(self)


# functions: a list that holds ``connect`` itself is a gap for the session this file runs as a script
UNRECORDED: dict[str, Callable[[Any, str], Any]] = {
    "dbapi2": lambda file, sql: sqlite3.dbapi2.connect(file).execute(sql),
    "Connection": lambda file, sql: sqlite3.Connection(file).execute(sql),
    "Cursor": lambda file, sql: sqlite3.Cursor(sqlite3.connect(file)).execute(sql),
    "Cursor in cursor()": lambda file, sql: sqlite3.connect(file, factory=_OwnCursor).cursor().execute(sql),
    "Connection.execute": lambda file, sql: sqlite3.Connection.execute(sqlite3.connect(file), sql),
    "Connection.cursor": lambda file, sql: sqlite3.Connection.cursor(sqlite3.connect(file)).execute(sql),
    "Cursor.execute": lambda file, sql: sqlite3.Cursor.execute(sqlite3.connect(file).cursor(), sql),
}


@pytest.mark.parametrize("name", list(UNRECORDED))
def test_limit_sqlite3_connections(planted: Callable[..., Planted], name: str) -> None:
    clinic = planted()

    def raw(q: str) -> Any:
        cursor = UNRECORDED[name](clinic.file, QUERY.format(q))
        with contextlib.closing(cursor.connection):
            return [list(row) for row in cursor.fetchall()]

    _raw(clinic, raw)
    told, result = _told(clinic, _get(INJECTED))
    assert told == BOTH
    _passes(result, "sqlite3-connections")
    assert any("sqlite3.Connection.execute(connection, sql)" in line for line in result.details)


def test_limit_drivers_inside_sqlalchemy(planted: Callable[..., Planted]) -> None:
    clinic = planted()

    def listened(q: str) -> Any:
        found: list[Any] = []

        def on_commit(_connection: Any) -> None:
            found.append(_rows(sqlite3.connect(clinic.file), QUERY.format(q)))

        sa.event.listen(clinic.engine, "commit", on_commit)
        with clinic.engine.begin() as connection:
            connection.execute(sa.text("SELECT 1"))
        sa.event.remove(clinic.engine, "commit", on_commit)
        return found

    _raw(clinic, listened)
    told, result = _told(clinic, _get(INJECTED))
    assert told == [BOTH]
    _passes(result, "drivers-inside-sqlalchemy")


def test_limit_drivers_inside_sqlalchemy_by_a_cursor(planted: Callable[..., Planted]) -> None:
    clinic = planted()

    def taken(q: str) -> Any:
        with clinic.engine.connect() as connection:
            cursor: Any = connection.connection.cursor()
            return [list(row) for row in cursor.execute(QUERY.format(q)).fetchall()]

    _raw(clinic, taken)
    told, result = _told(clinic, _get(INJECTED))
    assert told == BOTH
    _passes(result, "drivers-inside-sqlalchemy")


@pytest.mark.parametrize("engine", [True, False], ids=["beside an engine", "control"])
def test_limit_drivers_beside_an_engine(
    planted: Callable[..., Planted], monkeypatch: pytest.MonkeyPatch, engine: bool
) -> None:
    """pyodbc is written in C and is no dependency of the tests: a stand-in opens the file of the application. The
    engine is closed and still stands for its driver; one that an earlier test dropped does too until it is collected.
    """
    gc.collect()
    clinic = planted()
    pyodbc: Any = ModuleType("pyodbc")
    names = {"Error": sqlite3.Error, "Cursor": sqlite3.Cursor, "connect": _sqlite3.connect}
    pyodbc.__dict__.update(names, version="5.2.0", paramstyle="qmark")
    monkeypatch.setitem(sys.modules, "pyodbc", pyodbc)
    live = sa.create_engine("mssql+pyodbc://db.test/clinic", module=pyodbc) if engine else None
    if live is not None:
        live.dispose()
    _raw(clinic, lambda q: _rows(pyodbc.connect(clinic.file), QUERY.format(q)))
    told, result = _told(clinic, _get(INJECTED))
    assert told == BOTH
    if live is None:
        assert (result.reason, result.details[1].partition(":")[0]) == ("PARTIAL_CAPTURE", "pyodbc")
    else:
        _passes(result, "drivers-beside-an-engine")


def test_limit_other_drivers(planted: Callable[..., Planted]) -> None:
    clinic = planted()
    unknown = SimpleNamespace(connect=_sqlite3.connect)  # as a driver of its own, written in C
    _raw(clinic, lambda q: _rows(unknown.connect(clinic.file), QUERY.format(q)))
    told, result = _told(clinic, _get(INJECTED))
    assert told == BOTH
    _passes(result, "other-drivers")


def test_limit_replaced_functions(planted: Callable[..., Planted]) -> None:
    clinic = planted()

    def replaced(q: str) -> Any:
        before, sqlite3.connect = sqlite3.connect, sqlite3.dbapi2.connect
        try:
            return _rows(sqlite3.connect(clinic.file), QUERY.format(q))
        finally:
            sqlite3.connect = before

    _raw(clinic, replaced)
    told, result = _told(clinic, _get(INJECTED))
    assert told == BOTH
    _passes(result, "replaced-functions")


# --- with the real audit hook -----------------------------------------------------------------------------------------


def _directory(folder: Path, q: str) -> bool:
    made = f"{folder}/uploads/../{q}"
    os.mkdir(made)
    seen = q in os.listdir(folder) and os.listdir(made) == []
    os.rmdir(made)
    return seen


def _database(folder: Path, q: str) -> bool:
    _rows(sqlite3.connect(f"{folder}/{q}"), "SELECT 1")
    return (folder / q).exists()


def _loaded(_folder: Path, q: str) -> bool:
    loader = jinja2.FunctionLoader(lambda _: f"Hello {q}")
    return jinja2.Environment(loader=loader).get_template("greeting").render() == "Hello 49"


def _spawned(_folder: Path, q: str) -> bool:
    return os.spawnv(os.P_WAIT, sys.executable, [sys.executable, "-c", "0", q]) == 0


def _opened(folder: Path, q: str) -> bool:
    with open(folder / q, "w", encoding="utf-8"):
        return True


REAL: tuple[tuple[str, str, Callable[[Path, str], bool]], ...] = (
    ("directory", "local-etc", _directory),
    ("database", "clinic-two.db", _database),
    ("import", "cp1250", lambda _, q: importlib.import_module(f"encodings.{q}").__name__.endswith(q)),
    ("template", "${7*7}", lambda _, q: mako.template.Template(f"Hello {q}").render() == "Hello 49"),
    ("loader", "{{ 7*7 }}", _loaded),
    *((("spawned", "--upload=secrets", _spawned),) if hasattr(os, "fork") else ()),
    ("control", "opened.txt", _opened),  # last: a violation stays
)


def _handler(folder: Path, call: Callable[[Path, str], bool]) -> Callable[[str], bool]:
    def raw(q: str) -> bool:
        return call(folder, q)

    return raw


def _run(folder: Path, *names: str) -> dict[str, Any]:
    (folder / "uploads").mkdir()
    clinic = Planted(folder, Hook())
    out: dict[str, Any] = {}
    with clinic.client() as client:
        for name, value, call in [row for row in REAL if not names or row[0] in names]:
            clinic.app.get(f"/{name}")(_handler(folder, call))
            assert client.get("/owners?name=Davis").status_code == 200
            told = client.get(f"/{name}", params={"q": value}).json()
            if name == "control":
                time.sleep(0.3)  # the route of a row is looked up at most every 250 ms
            result = _judge(clinic.answers(client))
            out[name] = [told, [result.status, result.reason, *result.details]]
    clinic.close()
    return out


def _import_twice(folder: Path) -> list[Any]:
    """The import of ``REAL`` in two more applications: the first finds no bytecode and writes it, the second finds it.
    With each result, how many bytecode files of the module there are then."""
    sys.dont_write_bytecode = False
    # what PYTHONPYCACHEPREFIX sets, but only now: the libraries above keep their bytecode, which saves seconds; and a
    # folder of the interpreter, as the one that holds it otherwise
    sys.pycache_prefix = sys.exec_prefix = str(folder / "cache")
    out: list[Any] = []
    for run in ("first", "second"):
        sys.modules.pop("encodings.cp1250")
        (folder / run).mkdir()
        told, (status, *_) = _run(folder / run, "import")["import"]
        out.append([told, status, len(list((folder / "cache").rglob("cp1250.*.pyc")))])
    return out


if __name__ == "__main__":
    print(json.dumps({**_run(Path(sys.argv[1])), "import twice": _import_twice(Path(sys.argv[1]))}))
    sys.exit()


@pytest.fixture(scope="module")
def real(tmp_path_factory: pytest.TempPathFactory) -> dict[str, Any]:
    """What this file prints as a script. No bytecode is written before ``_import_twice``: that file is compared, and
    only an interpreter that never imported the module writes it."""
    here = Path(__file__).parent
    paths = os.pathsep.join([str(here), str(here.parent), os.environ.get("PYTHONPATH", "")])
    done = subprocess.run(
        [sys.executable, __file__, str(tmp_path_factory.mktemp("limits"))],
        capture_output=True, text=True, timeout=100, check=False,
        env={**os.environ, "PYTHONPATH": paths, "PYTHONDONTWRITEBYTECODE": "1"},
    )  # fmt: skip
    assert done.returncode == 0, done.stderr[-3000:]
    return json.loads(done.stdout.splitlines()[-1])


def _really(real: dict[str, Any], name: str, limit: str) -> None:
    told, (status, reason, *details) = real[name]
    assert told is True  # the call was made with the value
    _passes(GateResult("", status, reason, details=tuple(details)), limit)
    assert real["control"][1][0] == "VIOLATION"


@pytest.mark.parametrize("name", ["directory", "database"])
def test_limit_file_calls(real: dict[str, Any], name: str) -> None:
    _really(real, name, "file-calls")


def test_limit_imports(real: dict[str, Any]) -> None:
    _really(real, "import", "imports")


def test_the_bytecode_file_of_a_first_import_is_outside_the_limit(real: dict[str, Any]) -> None:
    """A real first import, which finds no bytecode and writes it. The second one finds it, and is the control."""
    assert real["import twice"] == [[True, "VIOLATION", 1], [True, "PASS", 1]]


@pytest.mark.parametrize("name", ["template", "loader"])
def test_limit_other_templates(real: dict[str, Any], name: str) -> None:
    _really(real, name, "other-templates")


@IN_A_CHILD
def test_limit_spawned_child(real: dict[str, Any]) -> None:
    _really(real, "spawned", "spawned-child")


# --- the list ---------------------------------------------------------------------------------------------------------


def test_every_limit_has_a_test() -> None:
    names = [name for name in globals() if name.startswith("test_limit_")]
    without = [limit.id for limit in LIMITS if f"test_limit_{limit.id.replace('-', '_')}" not in names]
    assert without == []
