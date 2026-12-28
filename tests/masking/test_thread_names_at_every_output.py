"""A thread name is metadata of the host: every output that carries one hides in it what ``Masker.mask_name`` hides,
then what ``masking.more`` hides.

One application is captured per exposure and thread name, then each output is read. ``FULL`` is the control that the raw
name reaches the output. An ordinary name is shown as it is everywhere. The password in the name is hidden by the rule
for names alone, so an output that does not apply it fails here; a planted one per module proves it.
"""

from __future__ import annotations

import asyncio
import functools
import json
import logging
import sys
import threading
from collections.abc import Callable, Iterator
from typing import Any, cast

import pytest

sa = pytest.importorskip("sqlalchemy")

from fastapi.testclient import TestClient  # noqa: E402

from fastapi import FastAPI  # noqa: E402
from sharpit import install  # noqa: E402
from sharpit.engine import sqla  # noqa: E402
from sharpit.engine.capture.mail import MailRecorder  # noqa: E402
from sharpit.engine.capture.sqltrace import SqlTraceRecorder  # noqa: E402
from sharpit.engine.collectors.sideeffects import pending  # noqa: E402
from sharpit.engine.masking import Exposure, Masker, more  # noqa: E402
from sharpit.engine.sensors import audit  # noqa: E402
from sharpit.engine.sqltext import Dialect  # noqa: E402

pytestmark = pytest.mark.needs_sqlalchemy

# letters only: Side Effects shows a digit as ``{n}``, and a key it changed would be missed
KEY = "sk_" + "live_" + "aBcD" * 6
AWS_KEY = "AK" + "IA" + "QRST" * 4
PASSWORD = "hunter" + "ZqXw"
SECRET_NAME = f"pool{AWS_KEY}7 worker-{KEY}_0 password={PASSWORD}"
MATERIAL = "MIIEvQIBADANBgkqhkiG"
PEM_NAME = f"nightly BEGIN {'PRIVATE'} KEY-----{MATERIAL}"
TOKEN = "console-token-" + "0123456789"
ORDINARY = ("MainThread", "AnyIO worker thread", "Task-12", "flask-request-1", "ThreadPoolExecutor-0_1")
EXPOSURES = ("FULL", "MASKED", "METADATA_ONLY")
API = "/sharpit/api"

Reader = Callable[[TestClient, str, str], Any]


def _get(path: str) -> Reader:
    return lambda client, request, group: client.get(API + path.format(request=request, group=group)).json()


def _cli(tool: str, **arguments: str) -> Reader:
    def read(client: TestClient, request: str, group: str) -> Any:
        body = {key: value.format(request=request, group=group) for key, value in arguments.items()}
        return client.post(f"{API}/cli/tools/{tool}", json=body).json()

    return read


def _mcp(tool: str, **arguments: str) -> Reader:
    def read(client: TestClient, request: str, group: str) -> Any:
        given = {key: value.format(request=request, group=group) for key, value in arguments.items()}
        call = {"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": {"name": tool, "arguments": given}}
        return json.loads(client.post(f"{API}/mcp", json=call).json()["result"]["content"][0]["text"])

    return read


def _log_stream(client: TestClient, _request: str, _group: str) -> Any:
    lines = client.get(f"{API}/log-tail/stream").text.splitlines()
    return [json.loads(line.removeprefix("data:")) for line in lines if line.startswith("data:") and "{" in line]


OUTPUTS: dict[str, Reader] = {
    "sql trace": _get("/sql-trace"),
    "sql trace, mcp": _mcp("get_sql_traces"),
    "sql trace, cli": _cli("get_sql_traces"),
    "transactions": _get("/transactions"),
    "transactions, mcp": _mcp("get_transactions"),
    "transactions, cli": _cli("get_transactions"),
    "emails": _get("/email"),
    "email": _get("/email/email-1"),
    "emails, mcp": _mcp("get_emails"),
    "emails, cli": _cli("get_emails"),
    "exceptions": _get("/exceptions"),
    "exception": _get("/exceptions/{group}"),
    "exceptions, mcp": _mcp("get_exceptions"),
    "exception, mcp": _mcp("get_exception_detail", id="{group}"),
    "exception, cli": _cli("get_exception_detail", id="{group}"),
    "log tail": _get("/log-tail/recent"),
    "log tail, stream": _log_stream,
    "log tail, mcp": _mcp("get_log_tail"),
    "log tail, cli": _cli("get_log_tail"),
    "activity buffers": _get("/activity?source=buffers"),
    "activity journal": _get("/activity?source=journal"),
    "request profile": _get("/activity/request/{request}"),
    "request profile, mcp": _mcp("get_request_profile", id="{request}"),
    "request profile, cli": _cli("get_request_profile", id="{request}"),
    "request timeline": _get("/activity/request/{request}/journal"),
    "threads": _get("/threads"),
    "threads, mcp": _mcp("get_threads"),
    "threads, cli": _cli("get_threads"),
    "side effects": _get("/side-effects/sensor?sensor=files"),
    "side effects, mcp": _mcp("get_side_effects"),
    "side effects, cli": _cli("get_side_effects"),
}
SIDE_EFFECTS = {output for output in OUTPUTS if output.startswith("side effects")}  # masks at every exposure


def _host(name: str) -> FastAPI:
    app = FastAPI()
    tasks: list[asyncio.Task[None]] = []
    engine = sa.create_engine("sqlite://", poolclass=sa.pool.StaticPool, connect_args={"check_same_thread": False})

    @app.get("/work")
    async def work() -> None:  # pyright: ignore[reportUnusedFunction]
        threading.current_thread().name = name  # the loop's thread, which lives as long as the client
        tasks.append(asyncio.create_task(asyncio.sleep(600), name=name))
        with engine.begin() as connection:
            connection.exec_driver_sql("select 1")
        cast(MailRecorder, app.state.sharpit_context.capture.mail).record(
            "a@example.org", ["b@example.org"], "Subject: hello\r\n\r\nbody", True
        )
        logging.getLogger("host").warning("working")
        raise ValueError("the work failed")

    return app


def _capture(exposure: str, name: str) -> dict[str, Any]:
    """Every output after one request, and one file opened outside a request, on a thread named ``name``."""
    app = _host(name)
    hooks: list[Any] = []
    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(audit.hub, "_add_hook", hooks.append)  # never the real hook: it cannot be removed
        patch.setattr(audit.hub, "_installed", False)
        handle = install(
            app, enabled="ON", show_banner=False, config_scan=False, expose_values=exposure, mcp_enabled="ON",
            stream_max_seconds=0.05, authentication_token=TOKEN, agent_sensors=("files",),
        )  # fmt: skip
        app.state.sharpit_context = handle.context
        try:
            with TestClient(
                app, base_url="http://localhost", client=("127.0.0.1", 50000), raise_server_exceptions=False
            ) as client:
                client.get("/work")
                opened = threading.Thread(target=hooks[0], args=("open", ("reports/daily.csv", "w", 0)), name=name)
                opened.start()
                opened.join()
                exchanges = client.get(f"{API}/http-exchanges").json()["exchanges"]
                request = next(e["id"] for e in exchanges if e["path"] == "/work")
                group = client.get(f"{API}/exceptions").json()["groups"][0]["id"]
                return {output: read(client, request, group) for output, read in OUTPUTS.items()}
        finally:
            handle.uninstall_capture()
            audit.hub.release()
            sqla.detach_all()


_captured = functools.cache(_capture)


def _names(value: Any) -> Iterator[str]:
    if isinstance(value, dict):
        for key, item in cast("dict[str, Any]", value).items():
            if key in ("thread", "lastThread", "name", "attribution") and isinstance(item, str):
                yield item
            else:
                yield from _names(item)
    elif isinstance(value, list):
        for item in cast("list[Any]", value):
            yield from _names(item)


def _withheld(output: str, exposure: str) -> bool:
    return exposure == "METADATA_ONLY" and output == "request timeline"  # the journal withholds the event's texts


def _shown(output: str, exposure: str, name: str) -> str | None:
    if output in SIDE_EFFECTS:
        shown = pending.thread_family(name) or ""
    else:
        shown = Masker(Exposure(exposure), True).mask_name(name)
    return shown if exposure == "FULL" else more(shown)


def _shows_the_password(found: dict[str, Any]) -> set[str]:
    return {output for output, value in found.items() if PASSWORD in json.dumps(value)}


@pytest.mark.parametrize("key", [KEY, AWS_KEY, PASSWORD], ids=["joined", "glued", "password"])
@pytest.mark.parametrize("exposure", EXPOSURES)
@pytest.mark.parametrize("output", OUTPUTS)
def test_a_key_in_a_thread_name_is_hidden(output: str, exposure: str, key: str):
    raw = exposure == "FULL" and output not in SIDE_EFFECTS
    assert (key in json.dumps(_captured(exposure, SECRET_NAME)[output])) is raw


@pytest.mark.parametrize("exposure", ["MASKED", "METADATA_ONLY"])
@pytest.mark.parametrize("output", OUTPUTS)
def test_a_private_key_in_a_thread_name_is_hidden(output: str, exposure: str):
    assert MATERIAL not in json.dumps(_captured(exposure, PEM_NAME)[output])
    assert MATERIAL in json.dumps(_captured("FULL", PEM_NAME)["sql trace"])


@pytest.mark.parametrize("exposure", EXPOSURES)
@pytest.mark.parametrize("output", OUTPUTS)
def test_a_thread_name_is_shown_as_the_masker_shows_a_name(output: str, exposure: str):
    names = set(_names(_captured(exposure, SECRET_NAME)[output]))
    assert (_shown(output, exposure, SECRET_NAME) in names) is not _withheld(output, exposure)


# the module that masks the name, and the outputs that show the password when it does not
PLANTS: dict[str, set[str]] = {
    "engine.capture.sqltrace": {
        "sql trace", "sql trace, mcp", "sql trace, cli",
        "request profile", "request profile, mcp", "request profile, cli",
    },
    "engine.capture.transactions": {"transactions", "transactions, mcp", "transactions, cli"},
    "engine.capture.mailview": {"emails", "email", "emails, mcp", "emails, cli"},
    "engine.capture.exceptions": {
        "exceptions", "exception", "exceptions, mcp", "exception, mcp", "exception, cli", "activity buffers",
        "request profile", "request profile, mcp", "request profile, cli",
    },
    "engine.capture.logtail": {"log tail", "log tail, stream", "log tail, mcp", "log tail, cli"},
    "engine.capture.activity": {"activity buffers"},
    "engine.collectors.threads": {"threads", "threads, mcp", "threads, cli"},
}  # fmt: skip
MASKED_BEFORE = SIDE_EFFECTS | {"activity journal", "request timeline"}  # when a row or an event is read or stored


@pytest.mark.parametrize("module", PLANTS)
def test_a_module_that_shows_a_name_as_it_is_is_found(module: str, monkeypatch: pytest.MonkeyPatch):
    right = Masker.mask_name

    def planted(self: Masker, name: str) -> str:
        wrong = sys._getframe(1).f_globals["__name__"] == f"sharpit.{module}"
        return name if wrong else right(self, name)

    monkeypatch.setattr(Masker, "mask_name", planted)
    assert _shows_the_password(_capture("MASKED", SECRET_NAME)) == PLANTS[module]


def test_a_wrong_module_is_planted_for_every_output():
    assert MASKED_BEFORE.union(*PLANTS.values()) == set(OUTPUTS)


@pytest.mark.parametrize("exposure", EXPOSURES)
@pytest.mark.parametrize("output", OUTPUTS)
def test_the_token_of_the_console_is_in_no_thread_name(output: str, exposure: str):
    assert TOKEN not in json.dumps(_captured(exposure, f"worker-{TOKEN}")[output])


@pytest.mark.parametrize("name", ORDINARY)
@pytest.mark.parametrize("exposure", EXPOSURES)
def test_an_ordinary_thread_name_is_unchanged(exposure: str, name: str):
    found = _captured(exposure, name)
    shown = {output for output in OUTPUTS if _shown(output, exposure, name) in set(_names(found[output]))}
    assert shown == {output for output in OUTPUTS if not _withheld(output, exposure)}


def test_two_threads_whose_names_are_masked_alike_stay_apart_in_the_store():
    """A name is masked when it is read, never when it is stored: what joins rows by thread tells the two apart."""
    recorder = SqlTraceRecorder(Masker(Exposure.MASKED, True))
    for number in range(2):
        thread = f"{SECRET_NAME}{number}"
        recorder.record("select 1", dialect=Dialect.SQLITE, duration_ns=1, thread=thread, connection_id=None)
    assert len({row["thread"] for row in recorder.rows()}) == 2
