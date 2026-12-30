"""Ways past the runtime gate: each is a reason in the ledger of the session, a violation, or a limit that is stated.

Every test runs twice: ``gap`` has the special condition, ``control`` is the same application without it. What needs a
first import or real audit events runs in another interpreter (this file as a script), with nothing replaced; the others
use the planted application of ``test_runtime_gate_planted.py``. An ordinary application passes the same way. One
interpreter runs most of those applications one after the other, each in a folder of its own and uninstalled before the
next; the ledger of each is compared whole, so what one leaves behind is a gap in the next.
"""
# ruff: noqa: E402, F811

from __future__ import annotations

import asyncio
import contextlib
import functools
import importlib
import json
import os
import pkgutil
import shutil
import sqlite3
import subprocess
import sys
from collections.abc import Callable
from pathlib import Path
from typing import Any
from urllib.parse import urlencode

INJECTED = "x' OR '1'='1"
FILLERS = 40  # more arguments than are compared


class AsgiClient:
    """One lifespan and its requests, without ``TestClient``: that one imports httpx."""

    def __init__(self, app: Any) -> None:
        self.app = app

    async def __aenter__(self) -> AsgiClient:
        self._in: asyncio.Queue[Any] = asyncio.Queue()
        self._out: asyncio.Queue[Any] = asyncio.Queue()
        scope = {"type": "lifespan", "asgi": {"version": "3.0"}, "state": {}}
        self._task = asyncio.create_task(self.app(scope, self._in.get, self._out.put))
        await self._in.put({"type": "lifespan.startup"})
        assert (await self._out.get())["type"] == "lifespan.startup.complete"
        return self

    async def __aexit__(self, *_: object) -> None:
        await self._in.put({"type": "lifespan.shutdown"})
        await self._task

    async def send(self, method: str, path: str, query: dict[str, str] | None = None, body: bytes = b"") -> Any:
        scope = {
            "type": "http", "asgi": {"version": "3.0"}, "http_version": "1.1", "method": method, "scheme": "http",
            "path": path, "raw_path": path.encode(), "root_path": "", "query_string": urlencode(query or {}).encode(),
            "headers": [(b"host", b"localhost"), (b"content-type", b"application/json")],
            "client": ("127.0.0.1", 50000), "server": ("localhost", 80), "state": {},
        }  # fmt: skip
        messages = [{"type": "http.request", "body": body, "more_body": False}]
        sent: list[Any] = []

        async def receive() -> Any:
            return messages.pop() if messages else await asyncio.Event().wait()

        async def keep(message: Any) -> None:
            sent.append(message)

        await self.app(scope, receive, keep)
        return json.loads(b"".join(message.get("body", b"") for message in sent))

    async def tool(self, name: str, query: str) -> Any:
        call = {"name": name, "arguments": {"query": query}}
        rpc = {"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": call}
        answer = await self.send("POST", "/sharpit/api/mcp", body=json.dumps(rpc).encode())
        return answer["result"]["structuredContent"]


class Child:
    """One application in another interpreter: ``/owners`` binds its value, ``/raw`` is the scenario's."""

    def __init__(self, folder: Path, scenario: str, gap: bool) -> None:
        self.folder, self.scenario, self.gap = folder, scenario, gap
        self.file = str(folder / "clinic.db")
        self.value = INJECTED
        self.engine: Any = None
        with contextlib.closing(sqlite3.connect(self.file)) as connection:
            connection.execute("CREATE TABLE owners (id INTEGER PRIMARY KEY, name TEXT)")
            connection.execute("INSERT INTO owners VALUES (7, 'Betty Davis'), (12, 'Jeff Black')")
            connection.commit()

    def connect(self) -> Any:
        import sqlalchemy as sa

        self.engine = self.engine or sa.create_engine(f"sqlite:///{self.file}")
        return self.engine

    def rows(self, statement: str, **values: Any) -> list[Any]:
        engine = self.connect()
        import sqlalchemy as sa

        with engine.connect() as connection:
            return [list(row) for row in connection.execute(sa.text(statement), values)]

    def _prepare(self) -> None:
        """What the gap variant finds in the process before sharpit is installed."""
        if self.scenario == "own-prefix" and self.gap:
            sys.prefix = str(self.folder / "local")  # /usr/local in a Python image
        if self.scenario == "hook-refused" and self.gap:
            sys.addaudithook(_no_more_hooks)
        if self.scenario == "kept-connect" and self.gap:
            self.kept = functools.partial(sqlite3.connect, self.file)

    async def run(self) -> dict[str, Any]:
        early = {"lazy-sqlalchemy": "sqlalchemy", "lazy-jinja2": "jinja2", "lazy-httpx": "httpx"}.get(self.scenario)
        if self.scenario != "lazy-sqlalchemy":
            import sqlalchemy  # noqa: F401
        if early and not self.gap:
            __import__(early)
        prefix = sys.prefix
        self._prepare()

        from fastapi import FastAPI
        from sharpit import install
        from sharpit.engine.testsession.runtime_gate import SINK_KIND, evaluate

        app = FastAPI()
        handle = install(
            app,
            enabled="ON",
            show_banner=False,
            config_scan=False,
            mcp_enabled="ON",
            state_dir=str(self.folder / "state"),
            agent_sensors=("processes", "files", "security-sinks"),
            agent_security_sinks_request_values=True,
        )

        @app.get("/owners")
        def owners(name: str) -> list[Any]:
            return self.rows("SELECT id FROM owners WHERE name LIKE :name", name=f"%{name}%")

        app.get("/raw")(getattr(self, "_" + self.scenario.replace("-", "_"))())
        loaded = early in sys.modules  # only the control may have it before the first request
        steps = [("/owners", "Davis"), ("/raw", self.value)]
        if self.scenario == "ordinary":
            app.mount("/shop", self._shop())
            steps.append(("/shop/owners/Black", "last-week"))
        sessions = [steps]
        if self.scenario == "lazy-sqlalchemy":  # in both variants: the first client only injects
            sessions = [steps[1:], steps[:1]]
        elif self.scenario == "untraced-factory" and self.gap:
            sessions = [steps, steps[:1]]
        told: dict[str, Any] = {}
        answers: tuple[Any, Any] = ({}, {})
        for session in sessions:
            async with AsgiClient(app) as client:
                for path, value in session:
                    told[path] = await client.send("GET", path, {"name" if path == "/owners" else "q": value})
                answers = await self.answers(client, SINK_KIND)
        handle.uninstall_capture()
        self.connect().dispose()
        sys.prefix = prefix
        assert told["/owners"] == [[7]]
        result = evaluate([SINK_KIND], *answers)[0]
        return {
            "status": result.status, "reason": result.reason, "details": result.details, "told": told,
            "raw": told["/raw"], "loaded": loaded, "gaps": _gaps(answers[0]), "limitations": answers[0]["limitations"],
        }  # fmt: skip

    @staticmethod
    async def answers(client: AsgiClient, kind: str) -> tuple[Any, Any]:
        return await client.tool("get_side_effects", "security-sinks"), await client.tool("get_runtime_insights", kind)

    def _shop(self) -> Any:
        from fastapi import FastAPI

        shop = FastAPI()

        @shop.get("/owners/{name}")
        def owner(name: str) -> list[Any]:
            return self.rows("SELECT id FROM owners WHERE name LIKE :name", name=f"%{name}%")

        return shop

    # The handlers of /raw

    def _ordinary(self) -> Callable[..., Any]:
        """A template and an outbound call that bind their value, and a first import of many modules, none a sink."""
        self.value = "Franklin"
        import encodings

        import httpx
        import jinja2

        greeting = jinja2.Environment(autoescape=True).from_string("Hello {{ name }}")
        echo = httpx.MockTransport(lambda request: httpx.Response(200, text=request.url.path))
        lazy = [f"encodings.{module.name}" for module in pkgutil.iter_modules(encodings.__path__)]

        def raw(q: str) -> Any:
            before = len(sys.modules)
            for name in lazy:
                with contextlib.suppress(ImportError):  # mbcs and oem are for Windows only
                    importlib.import_module(name)
            jinja2.Environment(autoescape=True).from_string("Bye {{ name }}").render(name=q)
            with httpx.Client(transport=echo) as client:
                stock = client.get("http://up.test/stock").text
            return [greeting.render(name=q), stock, len(sys.modules) - before > 50]

        return raw

    def _lazy_sqlalchemy(self) -> Callable[..., Any]:
        def raw(q: str) -> Any:
            return self.rows(f"SELECT id FROM owners WHERE name = '{q}'")

        return raw

    def _untraced_factory(self) -> Callable[..., Any]:
        def raw(q: str) -> Any:
            factory: Any = lambda *args, **kwargs: sqlite3.Connection(*args, **kwargs)  # noqa: E731 - no class
            made: sqlite3.Connection = sqlite3.connect(self.file, factory=factory)
            with contextlib.closing(made) as connection:
                return connection.execute(f"SELECT id FROM owners WHERE name = '{q}'").fetchall()

        return raw

    def _kept_connect(self) -> Callable[..., Any]:
        opened = self.kept if self.gap else functools.partial(sqlite3.connect, self.file)

        def raw(q: str) -> Any:
            with contextlib.closing(opened()) as connection:
                return connection.execute(f"SELECT id FROM owners WHERE name = '{q}'").fetchall()

        return raw

    def _subclass_hook(self) -> Callable[..., Any]:
        class Counted(sqlite3.Connection):
            if self.gap:

                def __init_subclass__(cls) -> None: ...

        def raw(q: str) -> Any:
            with contextlib.closing(sqlite3.connect(self.file, factory=Counted)) as connection:
                return connection.execute(f"SELECT id FROM owners WHERE name = '{q}'").fetchall()

        return raw

    def _raw_connection(self) -> Callable[..., Any]:
        opened = self.connect().raw_connection() if self.gap else None

        def raw(q: str) -> Any:
            cursor = (opened or self.connect().raw_connection()).cursor()
            return cursor.execute(f"SELECT id FROM owners WHERE name = '{q}'").fetchall()

        return raw

    def _late_argument(self) -> Callable[..., Any]:
        self.value = "--upload=secrets"
        script, told = self.folder / "tool.py", self.folder / "told.txt"
        script.write_text("import sys\nopen(sys.argv[1], 'w').write(sys.argv[-1])\n", encoding="utf-8")

        def raw(q: str) -> Any:
            fillers = [f"f{n}" for n in range(FILLERS if self.gap else 2)]
            command = [sys.executable, str(script), str(told), *fillers, q]
            # the call that raises an event with the list of arguments here: on POSIX os.spawnv raises it in the child
            # only, and on Windows subprocess joins the arguments to one text, of which nothing is cut
            if hasattr(os, "fork"):
                subprocess.run(command, check=True)
            else:
                os.spawnv(os.P_WAIT, sys.executable, command)
            return told.read_text(encoding="utf-8")

        return raw

    def _outside(self, inner: str = "local/etc") -> str:
        """A folder beside the uploads, and the traversal that leads to it."""
        (self.folder / "srv" / "uploads").mkdir(parents=True)
        (self.folder / inner).mkdir(parents=True)
        self.value = f"../../{inner}"
        return str(self.folder / "srv" / "uploads")

    def _own_prefix(self) -> Callable[..., Any]:
        uploads = self._outside()
        (self.folder / "local" / "etc" / "app.conf").write_text("planted", encoding="utf-8")
        self.value += "/app.conf"

        def raw(q: str) -> Any:
            with open(f"{uploads}/{q}", encoding="utf-8") as file:
                return file.read()

        return raw

    def _hook_refused(self) -> Callable[..., Any]:
        return self._own_prefix()

    def _listing(self) -> Callable[..., Any]:
        uploads = self._outside()
        (self.folder / "local" / "etc" / "app.conf").write_text("planted", encoding="utf-8")

        def raw(q: str) -> Any:
            if self.gap:
                return os.listdir(f"{uploads}/{q}")
            with open(f"{uploads}/{q}/app.conf", encoding="utf-8"):
                return ["app.conf"]

        return raw

    def _rmtree(self) -> Callable[..., Any]:
        uploads = self._outside()
        target = self.folder / "local" / "etc"
        if not self.gap:
            target.rmdir()
            target.write_text("planted", encoding="utf-8")

        def raw(q: str) -> Any:
            (shutil.rmtree if self.gap else os.remove)(f"{uploads}/{q}")
            return target.exists()

        return raw

    def _lazy_jinja2(self) -> Callable[..., Any]:
        self.value = "{{ 7*7 }}"

        def raw(q: str) -> Any:
            import jinja2

            return jinja2.Environment().from_string(f"Hello {q}").render()

        return raw

    def _lazy_httpx(self) -> Callable[..., Any]:
        self.value = "Franklin"

        def raw(q: str) -> Any:
            import httpx

            echo = httpx.MockTransport(lambda request: httpx.Response(200, text=request.url.path))
            with httpx.Client(transport=echo) as client:
                return client.get(f"http://up.test/{q}").text

        return raw


def _no_more_hooks(event: str, _args: Any) -> None:
    """CPython drops the hook that is being added, and does not tell."""
    if event == "sys.addaudithook":
        raise RuntimeError


def _gaps(side_effects: Any) -> dict[str, int]:
    """The ledger of the session as the report tells it, without what did not happen."""
    return {reason: count for reason, count in (side_effects["requestValueGaps"] or {}).items() if count}


def _run(folder: Path, runs: list[str]) -> dict[str, Any]:
    """What each of ``runs``, a scenario and its variant, told; one after the other in this process."""
    out: dict[str, Any] = {}
    for run in runs:
        scenario, variant = run.split()
        own = folder / f"{scenario}-{variant}"
        own.mkdir()
        out[run] = asyncio.run(Child(own, scenario, variant == "gap").run())
    return out


if __name__ == "__main__":
    print(json.dumps(_run(Path(sys.argv[1]), sys.argv[2:])))
    sys.exit()

import dataclasses
import http.client

import httpx
import pytest
from starlette.requests import Request
from test_runtime_gate_planted import Hook, Planted, _judge, _worker, hook, planted  # noqa: F401

from fastapi import FastAPI
from sharpit.engine.sensors.sinks.matcher import SinkMatcher
from sharpit.engine.testsession.runtime_gate import SINK_KIND, judge, merge, read

pytestmark = [pytest.mark.needs_sqlalchemy, pytest.mark.usefixtures("no_early_sqlite")]

gap_and_control = pytest.mark.parametrize("gap", [True, False], ids=["gap", "control"])
BOTH = [[7], [12]]


LAZY = ("lazy-sqlalchemy", "lazy-jinja2", "lazy-httpx")
IN_ONE_PROCESS = (
    *(f"{scenario} gap" for scenario in LAZY),  # first: a library is imported for the first time only once
    *(f"{scenario} control" for scenario in (*LAZY, "hook-refused")),
    *(
        f"{scenario} {variant}"
        for scenario in ("untraced-factory", "raw-connection", "late-argument", "own-prefix", "listing", "rmtree")
        for variant in ("gap", "control")
    ),
)


@pytest.fixture(scope="module")
def child(tmp_path_factory: pytest.TempPathFactory) -> Callable[..., dict[str, Any]]:
    told: dict[str, Any] = {}

    def ask(scenario: str, gap: bool) -> dict[str, Any]:
        run = f"{scenario} {'gap' if gap else 'control'}"
        if run not in told:  # alone: the hook that no call removes, and the ordinary application, which imports first
            runs = IN_ONE_PROCESS if run in IN_ONE_PROCESS else (run,)
            command = [sys.executable, __file__, str(tmp_path_factory.mktemp("child")), *runs]
            done = subprocess.run(command, capture_output=True, text=True, timeout=100, check=False)
            assert done.returncode == 0, done.stderr[-3000:]
            told.update(json.loads(done.stdout.splitlines()[-1]))
        return told[run]

    return ask


def _in_ledger(status: str, reason: str, gaps: dict[str, int], *expected: str) -> None:
    """The session is refused for ``expected`` and for nothing else."""
    assert sorted(gaps) == sorted(expected)
    assert (status, reason) == ("NOT_ASSESSED", "PARTIAL_CAPTURE")


def _refused(side_effects: Any, insights: Any, expected: str) -> None:
    result = _judge((side_effects, insights))
    _in_ledger(result.status, result.reason, _gaps(side_effects), expected)


def _stated(side_effects_limitations: Any, *words: str) -> None:
    text = " ".join(side_effects_limitations).casefold()
    assert [word for word in words if word.casefold() not in text] == []


# --- an ordinary application passes -----------------------------------------------------------------------------------


def test_an_ordinary_application_passes_through_the_real_sensors(child: Callable[..., dict[str, Any]]) -> None:
    out = child("ordinary", gap=False)
    assert out["told"] == {"/owners": [[7]], "/raw": ["Hello Franklin", "/stock", True], "/shop/owners/Black": [[12]]}
    assert out["gaps"] == {}
    assert (out["status"], out["reason"]) == ("PASS", "-"), out["details"]


# --- the value reached the sink ---------------------------------------------------------------------------------------


@gap_and_control
@pytest.mark.parametrize(
    ("scenario", "reached", "gap_reason", "control_reason"),
    [
        ("lazy-sqlalchemy", BOTH, "sqlalchemy lateImport", None),
        ("untraced-factory", BOTH, "sqlite3", "sqlite3"),
        ("kept-connect", BOTH, "sqlite3", None),
        ("subclass-hook", BOTH, "sqlite3", None),
        ("raw-connection", BOTH, "sqlalchemy-raw-connection", "sqlalchemy-raw-connection"),
        ("late-argument", "--upload=secrets", "argumentsCut", None),
        ("lazy-jinja2", "Hello 49", "lateImport", None),
        ("lazy-httpx", "/Franklin", "lateImport", None),
        ("own-prefix", "planted", None, None),
        ("hook-refused", "planted", "sinksOff", None),
    ],
)
def test_a_value_that_was_not_compared_is_in_the_ledger(
    child: Callable[..., dict[str, Any]],
    scenario: str,
    reached: Any,
    gap_reason: str | None,
    control_reason: str | None,
    gap: bool,
) -> None:
    """Without a reason the value was compared: a violation, or a template that waits for a second value."""
    out = child(scenario, gap)
    assert out["raw"] == reached  # the value did reach the sink
    if scenario.startswith("lazy"):
        assert out["loaded"] is not gap
    if expected := gap_reason if gap else control_reason:
        _in_ledger(out["status"], out["reason"], out["gaps"], *expected.split())
    elif scenario == "lazy-jinja2":
        assert (out["status"], out["reason"]) == ("NOT_ASSESSED", "UNCONFIRMED")
    else:
        assert (out["status"], out["reason"]) == ("VIOLATION", "-")


@gap_and_control
def test_the_path_value_of_a_mounted_application_is_compared(planted: Callable[..., Planted], gap: bool) -> None:
    clinic = planted()

    class Audited:
        def __init__(self, app: Any) -> None:
            self.app = app

        async def __call__(self, scope: Any, receive: Any, send: Any) -> None:
            if gap and scope["type"] == "http":
                clinic.rows("SELECT 1")
            await self.app(scope, receive, send)

    shop = FastAPI()
    shop.add_middleware(Audited)

    @shop.get("/owners/{name}")
    def owner(name: str) -> list[Any]:
        return clinic.rows(f"SELECT id FROM owners WHERE name = '{name}'")

    clinic.app.mount("/shop", shop)
    with clinic.client() as client:
        assert client.get("/owners?name=Davis").status_code == 200
        assert client.get(f"/shop/owners/{INJECTED}?page=last-week").json() == BOTH
        result = _judge(clinic.answers(client))
    assert (result.status, result.affected) == ("VIOLATION", 1)


@gap_and_control
@pytest.mark.parametrize(
    ("broken", "event", "args"),
    [
        ("rows", "os.system", ("convert {q}",)),  # processes.py, a command line
        ("rows", "os.spawn", (0, "convert", ["convert", "{q}"], None)),  # processes.py, an argument vector
        ("rows", "open", ("uploads/{q}", "r", 0)),  # audit.py, record_flat
        ("check_url", "urllib.Request", ("http://up.test/{q}", None, {}, "GET")),  # audit.py, _deliver
    ],
    ids=["command-line", "argument-vector", "record_flat", "deliver"],
)
def test_a_check_that_fails_inside_sharpit_is_in_the_ledger(
    planted: Callable[..., Planted],
    monkeypatch: pytest.MonkeyPatch,
    broken: str,
    event: str,
    args: tuple[Any, ...],
    gap: bool,
) -> None:
    clinic = planted()
    called: list[int] = []

    def fill(value: Any, q: str) -> Any:
        if isinstance(value, list):
            return [fill(item, q) for item in value]
        return value.replace("{q}", q) if isinstance(value, str) else value

    @clinic.app.get("/raw")
    def raw(q: str) -> None:
        clinic.hook.fire(event, *(fill(arg, q) for arg in args))

    def fails(*_: Any, **__: Any) -> Any:
        called.append(1)
        raise RuntimeError

    with clinic.client() as client:
        assert client.get("/owners?name=Davis").status_code == 200
        with monkeypatch.context() as patched:
            if gap:
                patched.setattr(SinkMatcher, broken, fails)
            assert client.get("/raw?q=Franklin").status_code == 200
        answers = clinic.answers(client)
    assert bool(called) is gap  # a match was found, and its row was about to be built
    if gap:
        _refused(*answers, "errors")
    else:
        assert _judge(answers).status == "VIOLATION"


# --- a violation that is lost -----------------------------------------------------------------------------------------


@pytest.mark.parametrize("unsound", ["a list as JSON gives it", "a counter of -1", None])
def test_a_violation_outlives_evidence_that_is_not_sound(planted: Callable[..., Planted], unsound: str | None) -> None:
    """``None`` is the control: the same evidence, sound."""
    clinic = planted()

    @clinic.app.get("/raw")
    def raw(q: str) -> list[Any]:
        return clinic.rows(f"SELECT id FROM owners WHERE name = '{q}'")

    with clinic.client() as client:
        assert client.get("/raw", params={"q": INJECTED}).json() == BOTH
        found = read(*clinic.answers(client))
    assert judge([SINK_KIND], found)[0].status == "VIOLATION"
    changes: dict[str, Any] = {}
    if unsound == "a counter of -1":
        changes = {"counts": {**found.counts, "tooShort": -1}}
    elif unsound:
        changes = {"gaps": [*found.gaps]}
    sent = dataclasses.replace(found, **changes)
    result = judge([SINK_KIND], merge([sent, _worker(planted(), "Davis")]))[0]
    assert (result.status, result.affected) == ("VIOLATION", found.counts["affected"])


# --- what no session watches is a limit, and the report states it -----------------------------------------------------


@gap_and_control
def test_the_name_of_a_parameter_is_a_stated_limit(planted: Callable[..., Planted], gap: bool) -> None:
    clinic = planted()

    @clinic.app.get("/raw")
    def raw(request: Request) -> list[Any]:
        ((name, value),) = request.query_params.items()
        return clinic.rows(f"SELECT id FROM owners WHERE {name if gap else value} = 'none'")

    field = "1=1 OR name"
    with clinic.client() as client:
        assert client.get("/owners?name=Davis").status_code == 200
        assert client.get("/raw", params={field: "Betty"} if gap else {"by": field}).json() == BOTH
        answers = clinic.answers(client)
    assert _judge(answers).status == ("PASS" if gap else "VIOLATION")
    _stated(answers[0]["limitations"], "the name of a parameter")


@gap_and_control
@pytest.mark.parametrize("client_library", ["httpx", "urllib.Request", "http.client.send"])
def test_a_url_that_is_cut_is_in_the_ledger(planted: Callable[..., Planted], client_library: str, gap: bool) -> None:
    clinic = planted()
    asked: list[str] = []

    def answer(request: httpx.Request) -> httpx.Response:
        asked.append(str(request.url))
        return httpx.Response(200)

    @clinic.app.get("/raw")
    def raw(q: str) -> None:
        target = f"/find?pad={'p' * (9000 if gap else 10)}&name={q}"
        if client_library == "httpx":
            with httpx.Client(transport=httpx.MockTransport(answer)) as outbound:
                outbound.get(f"http://up.test{target}")
            return
        asked.append(target)
        if client_library == "urllib.Request":
            clinic.hook.fire(client_library, f"http://up.test{target}", None, {}, "GET")
        else:
            line = f"GET {target} HTTP/1.1\r\nHost: up.test\r\n\r\n".encode()
            clinic.hook.fire(client_library, http.client.HTTPConnection("up.test"), line)

    with clinic.client() as client:
        assert client.get("/owners?name=Davis").status_code == 200
        assert client.get("/raw?q=Franklin").status_code == 200
        answers = clinic.answers(client)
    assert asked[0].endswith("&name=Franklin")
    if gap:
        _refused(*answers, "urlsCut")
    else:
        assert _judge(answers).status == "VIOLATION"


@gap_and_control
@pytest.mark.parametrize(
    ("scenario", "reached", "word"),
    [("listing", ["app.conf"], "listing a directory"), ("rmtree", False, "removing a tree")],
)
def test_a_directory_that_is_listed_or_removed_is_a_stated_limit(
    child: Callable[..., dict[str, Any]], scenario: str, reached: Any, word: str, gap: bool
) -> None:
    out = child(scenario, gap)
    assert out["raw"] == reached
    # on POSIX rmtree opens the directory first, and the path of an open is compared
    opened = scenario == "rmtree" and shutil.rmtree.avoids_symlink_attacks
    assert out["status"] == ("PASS" if gap and not opened else "VIOLATION")
    _stated(out["limitations"], word)


# --- the sentence of a pass -------------------------------------------------------------------------------------------


@gap_and_control
def test_the_pass_counts_only_requests_that_held_a_value(planted: Callable[..., Planted], gap: bool) -> None:
    """The control has no request without a value: the sentence is right there, and nothing is refused."""
    clinic = planted()
    with clinic.client() as client:
        assert client.get("/owners?name=Davis").status_code == 200
        for _ in range(3 if gap else 0):
            assert client.get("/health").status_code == 200
        result = _judge(clinic.answers(client))
    assert result.status == "PASS"
    assert result.details[0].startswith(
        "1 held values (4 to 256 characters) of 1 requests were compared with 1 texts of their own request, 1 of them"
        " SQL statements; none of the compared texts contained one as it was sent. 0 shorter values were not compared."
    )
