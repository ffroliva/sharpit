"""The calls a pass names are the calls whose texts are compared: a value planted in each of them is a violation.

One application in an interpreter of its own (this file as a script), with the real audit hook. Each label has a route
that makes its call with the value of the request, asked twice, because an expression or a template waits for a second
value, and one that makes the same call with a fixed text. The rows name the route.
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import os
import shutil
import sqlite3
import subprocess
import sys
import urllib.request
from collections.abc import Callable
from http.client import HTTPConnection
from pathlib import Path
from types import ModuleType, SimpleNamespace
from typing import Any

import httpx
import jinja2
import pytest
from test_runtime_gate_planted import API, Hook, Planted

from sharpit.engine.sensors.sinks.checks import CHECK_GROUPS
from sharpit.engine.sensors.sinks.drivers import DRIVERS
from sharpit.engine.testsession.runtime_gate import SINK_KIND, WATCHED, evaluate

pytestmark = pytest.mark.needs_sqlalchemy  # as the module whose application it uses

HTTPX2 = """
class Client:
    def send(self, request): return request
class AsyncClient:
    async def send(self, request): return request
"""
YARL = """
class URL:
    def __init__(self, *parts):
        self._scheme, self._netloc, self._path, self._query = parts
"""
REQREP = """
class ClientRequest:
    def __init__(self, url): self.url = url
"""
CONNECTOR = """
class BaseConnector:
    async def connect(self, req, traces, timeout): return req
"""


def _stand_in(name: str, source: str, **names: Any) -> None:
    """httpx2 and aiohttp are no dependency of the tests: a module with the function that is watched, and its types."""
    module = ModuleType(name)
    module.__dict__.update(names)
    exec(compile(source, f"/venv/site-packages/{name}.py", "exec"), module.__dict__)
    sys.modules[name] = module


def _quiet(call: Callable[..., Any], *args: Any) -> None:
    with contextlib.suppress(OSError):  # there is no such file: the call was made
        call(*args)


def _path(clinic: Planted, text: str) -> str:
    return str(Path(clinic.file).with_name(text))


def _sqlite3(clinic: Planted, text: str) -> None:
    with contextlib.closing(sqlite3.connect(clinic.file)) as connection:
        connection.execute(f"SELECT '{text}'")


def _posix_spawn(_clinic: Planted, text: str) -> None:
    spawned = os.posix_spawn(sys.executable, [sys.executable, "-c", "0", text], os.environ)  # type: ignore[attr-defined]
    os.waitpid(spawned, 0)


class _Canned(urllib.request.HTTPHandler):
    def http_open(self, req: Any) -> Any:
        raise urllib.error.URLError("nothing is sent")


def _urllib(_clinic: Planted, text: str) -> None:
    urllib.request.install_opener(urllib.request.build_opener(_Canned))
    _quiet(urllib.request.urlopen, f"http://up.test/{text}")


def _http_client(_clinic: Planted, text: str) -> None:
    connection = HTTPConnection("up.test")
    connection.sock = SimpleNamespace(sendall=lambda data: None, close=lambda: None)
    connection.request("GET", f"/{text}")


def _httpx(_clinic: Planted, text: str) -> None:
    with httpx.Client(transport=httpx.MockTransport(lambda _: httpx.Response(200))) as client:
        client.get(f"http://up.test/{text}")


def _httpx_async(_clinic: Planted, text: str) -> None:
    async def get() -> None:
        async with httpx.AsyncClient(transport=httpx.MockTransport(lambda _: httpx.Response(200))) as client:
            await client.get(f"http://up.test/{text}")

    asyncio.run(get())


def _httpx2(_clinic: Planted, text: str) -> None:
    sys.modules["httpx2"].Client().send(httpx.Request("GET", f"http://up.test/{text}"))


def _httpx2_async(_clinic: Planted, text: str) -> None:
    asyncio.run(sys.modules["httpx2"].AsyncClient().send(httpx.Request("GET", f"http://up.test/{text}")))


def _aiohttp(_clinic: Planted, text: str) -> None:
    url = sys.modules["yarl"].URL("http", "up.test", f"/{text}", "")
    made = sys.modules["aiohttp.client_reqrep"].ClientRequest(url)
    asyncio.run(sys.modules["aiohttp.connector"].BaseConnector().connect(made, [], None))


PLANTS: dict[str, Callable[[Planted, str], Any]] = {
    "SQL through SQLAlchemy": lambda clinic, text: clinic.rows(f"SELECT '{text}'"),
    "SQL through sqlite3.connect": _sqlite3,
    "subprocess.Popen": lambda _, text: subprocess.run([sys.executable, "-c", "0", text], check=True),
    "os.system": lambda _, text: os.system(f"echo {text}"),
    "os.exec*": lambda clinic, text: _quiet(os.execv, _path(clinic, text), ["none"]),
    "os.spawn*": lambda _, text: os.spawnv(os.P_WAIT, sys.executable, [sys.executable, "-c", "0", text]),
    "os.posix_spawn": _posix_spawn,
    "open": lambda clinic, text: _quiet(open, _path(clinic, text)),
    "os.remove": lambda clinic, text: _quiet(os.remove, _path(clinic, text)),
    "os.rename": lambda clinic, text: _quiet(os.rename, _path(clinic, text), _path(clinic, "none")),
    "shutil.copyfile": lambda clinic, text: _quiet(shutil.copyfile, _path(clinic, text), _path(clinic, "none")),
    "urllib.request.urlopen": _urllib,
    "http.client": _http_client,
    "eval": lambda _, text: eval(f"'{text}'"),
    "exec": lambda _, text: exec(f"'{text}'"),
    'compile as "<string>"': lambda _, text: compile(f"'{text}'", "<string>", "eval"),
    "jinja2.environment.Environment.from_string": lambda _, text: jinja2.Environment().from_string(f"Hi {text}"),
    "jinja2.environment.Environment.compile_expression": (
        lambda _, text: jinja2.Environment().compile_expression(f"'{text}'")
    ),
    "httpx.Client.send": _httpx,
    "httpx.AsyncClient.send": _httpx_async,
    "httpx2.Client.send": _httpx2,
    "httpx2.AsyncClient.send": _httpx2_async,
    "aiohttp.connector.BaseConnector.connect": _aiohttp,
}
PLATFORM = {"os.spawn*", "os.posix_spawn"}  # one of the two is a call of this platform


def _route(clinic: Planted, path: str, plant: Callable[[Planted, str], Any], fixed: str | None) -> None:
    @clinic.app.get(path)
    def raw(q: str) -> int:
        plant(clinic, fixed or q)
        return len(q)


def _run(folder: str) -> dict[str, Any]:
    _stand_in("httpx2", HTTPX2, Request=httpx.Request, URL=httpx.URL)
    for name, source in (("yarl", YARL), ("aiohttp.client_reqrep", REQREP), ("aiohttp.connector", CONNECTOR)):
        _stand_in(name, source)
    clinic = Planted(Path(folder), Hook())
    for at, label in enumerate(WATCHED):
        _route(clinic, f"/planted-{at}", PLANTS[label], None)
        _route(clinic, f"/fixed-{at}", PLANTS[label], "fixed-text")
    with clinic.client() as client:
        for at, label in enumerate(WATCHED):
            for kind, value in (("fixed", "Franklin"), ("planted", "Franklin"), ("planted", "Escobar")):
                assert client.get(f"/{kind}-{at}", params={"q": value}).status_code == 200, label
        call = {"name": "get_side_effects", "arguments": {"query": "security-sinks", "limit": 500}}
        rpc = {"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": call}
        told = client.post(f"{API}/mcp", json=rpc).json()["result"]["structuredContent"]
    clinic.close()
    routes = {row["attribution"].rpartition("/")[2]: [] for row in told["rows"]}
    for row in told["rows"]:
        one = {**told, "rows": [row], "matched": 1}
        routes[row["attribution"].rpartition("/")[2]].append(evaluate([SINK_KIND], one, None)[0].status)
    return {"labels": list(WATCHED), "routes": routes, "omitted": told["omitted"]}


if __name__ == "__main__":
    print(json.dumps(_run(sys.argv[1])))
    sys.exit()


def test_a_value_planted_in_each_call_a_pass_names_is_a_violation(tmp_path: Path) -> None:
    here = Path(__file__).parent
    paths = os.pathsep.join([str(here), str(here.parent), os.environ.get("PYTHONPATH", "")])
    done = subprocess.run(
        [sys.executable, __file__, str(tmp_path)],
        capture_output=True, text=True, timeout=100, check=False, env={**os.environ, "PYTHONPATH": paths},
    )  # fmt: skip
    assert done.returncode == 0, done.stderr[-3000:]
    out = json.loads(done.stdout.splitlines()[-1])
    assert out["labels"] == list(WATCHED)
    assert out["omitted"] == 0
    proven = {f"planted-{at}": label for at, label in enumerate(WATCHED)}
    assert [label for route, label in proven.items() if "VIOLATION" not in out["routes"].get(route, ())] == []
    assert out["routes"].keys() - proven.keys() == set()


def test_every_plant_belongs_to_a_label_of_this_platform() -> None:
    assert set(WATCHED) - PLANTS.keys() == set()
    assert len(PLANTS.keys() - set(WATCHED)) == 1
    assert PLANTS.keys() - set(WATCHED) < PLATFORM


def test_a_call_that_is_watched_and_not_compared_has_no_label() -> None:
    names = {watch.name for group in (*DRIVERS, *CHECK_GROUPS) for watch in group.watches}
    assert names
    assert names & set(WATCHED) == set()
    assert {group.label for group in (*DRIVERS, *CHECK_GROUPS)} & set(WATCHED) == set()
