"""What sharpit sees and does not compare is in the ledger, so it never stands behind a pass.

``control`` is the same application without the special condition: the value is compared there, or there is none.
"""
# ruff: noqa: F811 - fixtures

from __future__ import annotations

import contextlib
import sqlite3
import sys
from collections.abc import Callable
from typing import Any

import pytest
from test_runtime_gate_pass_gaps import _refused, gap_and_control
from test_runtime_gate_planted import INJECTED, Planted, _judge, hook, planted  # noqa: F401

from fastapi import Request
from sharpit.engine.sources import sqlite

pytestmark = [pytest.mark.needs_sqlalchemy, pytest.mark.usefixtures("no_early_sqlite")]

TOKEN = "planted-word"  # held for redaction only, and the only value of its request
FILLERS = [f"f{n}" for n in range(40)]  # more arguments than are compared


@gap_and_control
@pytest.mark.parametrize(
    ("event", "assigned", "named"),
    [
        ("os.system", ("A=$({q})",), ("echo $({q})",)),
        ("os.system", (b"A=1 B=`{q}`",), (b"A=1 echo `{q}`",)),
        ("os.posix_spawn", ("A=1", ["A=1", "{q}"], {}), ("echo", ["A=1", "{q}"], {})),
        ("subprocess.Popen", (None, "A=1 B={q}", None, None), (None, "A=1 echo {q}", None, None)),
    ],
    ids=["system", "system-bytes", "argument-vector", "command-line"],
)
def test_a_command_made_only_of_assignments_is_in_the_ledger(
    planted: Callable[..., Planted], event: str, assigned: tuple[Any, ...], named: tuple[Any, ...], gap: bool
) -> None:
    clinic = planted()

    def fill(value: Any, q: str) -> Any:
        if isinstance(value, list):
            return [fill(item, q) for item in value]
        if isinstance(value, bytes):
            return value.replace(b"{q}", q.encode())
        return value.replace("{q}", q) if isinstance(value, str) else value

    @clinic.app.get("/raw")
    def raw(q: str) -> None:
        clinic.hook.fire(event, *(fill(arg, q) for arg in (assigned if gap else named)))

    with clinic.client() as client:
        assert client.get("/owners?name=Davis").status_code == 200
        assert client.get("/raw", params={"q": "whoami"}).status_code == 200
        answers = clinic.answers(client)
    if gap:
        _refused(*answers, "unread")
    else:
        assert _judge(answers).status == "VIOLATION"


@pytest.mark.parametrize(("query", "command"), [({}, "NAME=value"), ({"q": "whoami"}, "A=1"), ({"q": "whoami"}, "")])
def test_a_command_that_can_hold_no_value_is_no_gap(
    planted: Callable[..., Planted], query: dict[str, str], command: str
) -> None:
    clinic = planted()

    @clinic.app.get("/raw")
    def raw() -> None:
        clinic.hook.fire("os.system", command)

    with clinic.client() as client:
        assert client.get("/owners?name=Davis").status_code == 200
        assert client.get("/raw", params=query).status_code == 200
        assert _judge(clinic.answers(client)).status == "PASS"


@gap_and_control
def test_a_replaced_sqlite3_connect_is_in_the_ledger(
    planted: Callable[..., Planted], monkeypatch: pytest.MonkeyPatch, gap: bool
) -> None:
    clinic = planted()

    @clinic.app.get("/raw")
    def raw(q: str) -> list[Any]:
        with contextlib.closing(sqlite3.connect(clinic.file)) as connection:
            return connection.execute(f"SELECT id FROM owners WHERE name = '{q}'").fetchall()

    with clinic.client() as client, monkeypatch.context() as patched:
        assert client.get("/owners?name=Davis").status_code == 200
        if gap:
            patched.setattr(sqlite3, "connect", sqlite3.dbapi2.connect)
        assert client.get("/raw", params={"q": INJECTED}).json() == [[7], [12]]
        answers = clinic.answers(client)
    if gap:
        _refused(*answers, "sqlite3")
    else:
        assert _judge(answers).status == "VIOLATION"


@gap_and_control
def test_a_count_that_was_used_again_is_in_the_ledger(
    planted: Callable[..., Planted], monkeypatch: pytest.MonkeyPatch, gap: bool
) -> None:
    """Only a holder without request values is left, and its count is of a scan that left a connection out.
    ``control``: that scan had counted every one."""
    clinic = planted()
    with clinic.client() as client:
        assert client.get("/owners?name=Davis").status_code == 200
        sqlite.detach_all()
        sqlite.attach("other", exact=False)
        sqlite.detach("other")
        monkeypatch.setattr(sqlite, "_left_out", gap)
        sqlite.attach("other", exact=False)
        answers = clinic.answers(client)
    if gap:
        _refused(*answers, "sqlite3")
    else:
        assert _judge(answers).status == "PASS"


@gap_and_control
def test_a_count_made_after_a_freeze_of_the_memory_is_in_the_ledger(
    planted: Callable[..., Planted], monkeypatch: pytest.MonkeyPatch, gap: bool
) -> None:
    clinic = planted()
    with clinic.client() as client:
        assert client.get("/owners?name=Davis").status_code == 200
        monkeypatch.setattr(sqlite, "_out_of_sight", gap)
        answers = clinic.answers(client)
    if gap:
        _refused(*answers, "sqlite3")
    else:
        assert _judge(answers).status == "PASS"


@gap_and_control
@pytest.mark.parametrize(
    ("event", "args", "reason"),
    [
        ("os.spawn", (0, "convert", ["convert", *FILLERS, TOKEN], None), "argumentsCut"),
        ("urllib.Request", (f"http://up.test/find?pad={'p' * 9000}&name={TOKEN}", None, {}, "GET"), "urlsCut"),
        ("open", (f"{sys.prefix}/etc/{TOKEN}", "r", 0), "notReported"),
    ],
    ids=["arguments", "url", "prefix"],
)
def test_a_text_past_the_bound_is_in_the_ledger_when_a_credential_is_the_only_value(
    planted: Callable[..., Planted], event: str, args: tuple[Any, ...], reason: str, gap: bool
) -> None:
    clinic = planted()

    @clinic.app.get("/raw")
    def raw(token: str = "") -> None:
        clinic.hook.fire(event, *args)

    with clinic.client() as client:
        assert client.get("/owners?name=Davis").status_code == 200
        assert client.get("/raw", params={"token": TOKEN} if gap else {}).status_code == 200
        answers = clinic.answers(client)
    if gap:
        _refused(*answers, reason)
        assert TOKEN not in repr((answers, _judge(answers)))
    else:
        assert _judge(answers).status == "PASS"


class _HostDict(dict[str, Any]):
    """A mapping of the application: sharpit does not read it, because reading it could run the application's code."""


@gap_and_control
def test_path_values_in_a_mapping_of_the_application_are_in_the_ledger(
    planted: Callable[..., Planted], gap: bool
) -> None:
    clinic = planted()

    @clinic.app.get("/read/{name}")
    def read(name: str, request: Request) -> None:
        request.scope["path_params"] = (_HostDict if gap else dict)(request.scope["path_params"])
        clinic.hook.fire("open", f"reports/{name}.txt", "r", 0)

    with clinic.client() as client:
        assert client.get("/owners?name=Davis").status_code == 200
        assert client.get("/read/quarterly").status_code == 200
        answers = clinic.answers(client)
    if gap:
        _refused(*answers, "pairsSkipped")
        assert answers[0]["requestValueGaps"] == {"pairsSkipped": 1}
    else:
        assert _judge(answers).status == "VIOLATION"
