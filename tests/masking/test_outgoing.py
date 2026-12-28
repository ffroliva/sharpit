"""The last step of every output: ``masking.more`` on each text of a finished answer, and nothing after it.

The rules decide on the text as it came, so none of them may read a result of ``more``: a rule that hides a value whole
would miss the sign it looks for and show the words next to the key.
"""

from __future__ import annotations

import ast
import asyncio
import json
import logging
import threading
from collections.abc import Iterator
from pathlib import Path
from types import SimpleNamespace
from typing import Any, cast

import pytest
from fastapi.testclient import TestClient

from fastapi import FastAPI
from sharpit import install
from sharpit.engine import masking
from sharpit.engine.capture import journal
from sharpit.engine.capture.mailview import render_eml
from sharpit.engine.collectors.oracle import values as oracle
from sharpit.engine.collectors.pentesting.service import PentestingService
from sharpit.engine.collectors.sideeffects import pending
from sharpit.engine.masking import MASK, Exposure, Masker, more
from sharpit.engine.outgoing import outgoing, outgoing_json
from sharpit.engine.testsession.sarif import write_sarif
from sharpit.engine.testsession.sink import report_masker
from sharpit.fastapi import http
from sharpit.pytest_plugin import report_io
from sharpit.pytest_plugin.terminal import _Shown

KEY = "gh" + "p_" + "a1B2" * 6
GLUED = f"pool_{KEY}_0"
BODY = "MIIEvQIBADANBgkqhkiG9w0BAQEFAASC"
PEM = f"nightly BEGIN {'PRIVATE'} KEY-----\n{BODY}"
SRC = Path(masking.__file__).parents[1]
API = "/sharpit/api"
MASKED = Masker(Exposure.MASKED, True)
SHOWING = [Masker(Exposure.FULL, True), Masker(Exposure.MASKED, False)]


# ---- the walk ----
def test_every_text_of_an_answer_is_read_and_nothing_else_changes() -> None:
    answer = {"a": [GLUED, 1, None, True, 1.5, {"b": PEM}], GLUED: "x", "ordinary": "task_test_suite_for_payments"}
    assert outgoing(answer, MASKED) == {
        "a": [f"pool_{MASK}", 1, None, True, 1.5, {"b": f"nightly {MASK}"}],
        f"pool_{MASK}": "x",
        "ordinary": "task_test_suite_for_payments",
    }


def test_two_names_that_look_alike_afterwards_both_stay_in_the_answer() -> None:
    shown = outgoing({GLUED: 1, GLUED.replace("a1", "c3"): 2}, MASKED)
    assert sorted(shown.values()) == [1, 2]
    assert "a1B2" not in str(shown)


def test_a_field_that_is_kept_is_left_as_it_is() -> None:
    assert outgoing({"logger": GLUED, "message": GLUED}, MASKED, {"logger"}) == {
        "logger": GLUED,
        "message": f"pool_{MASK}",
    }


@pytest.mark.parametrize("masker", SHOWING, ids=["full", "masking off"])
def test_a_setting_that_shows_a_secret_shows_it_here_too(masker: Masker) -> None:
    body = json.dumps({"a": GLUED}).encode()
    assert outgoing({"a": GLUED}, masker) == {"a": GLUED}
    assert outgoing_json(body, masker) is body


@pytest.mark.parametrize("masked", [True, False])
def test_a_name_is_hidden_where_the_exposure_withholds_values(masked: bool) -> None:
    assert outgoing(GLUED, Masker(Exposure.METADATA_ONLY, masked)) == f"pool_{MASK}"


def test_a_body_is_read_text_by_text_and_stays_json() -> None:
    body = json.dumps({"é": PEM, "n": 1.0, "after": "é"}, ensure_ascii=False, separators=(",", ":")).encode()
    assert outgoing_json(body, MASKED) == f'{{"é":"nightly {MASK}","n":1.0,"after":"é"}}'.encode()


def test_a_body_without_a_key_is_the_same_object() -> None:
    body = b'{"a":"SELECT 1"}'
    assert outgoing_json(body, MASKED) is body


# ---- the decisions of the release stand: ``more`` reads the answer of a rule, never the other way round ----
WORD = "x7Qp" * 4
VALUES = {
    f"job_Bearer BEGIN\n{'PRIVATE'} KEY{BODY}": MASK,
    f"{WORD} job_Bearer foo://scott/tiger@host": MASK,
    f"nightly BEGIN\t{'PRIVATE'} KEY{BODY}": MASK,
    f"worker-{KEY}_0": f"worker-{MASK}",
}


@pytest.mark.parametrize("text", VALUES)
@pytest.mark.parametrize("shown", [oracle.exposed, oracle.client_exposed], ids=["value", "client"])
def test_a_value_of_the_oracle_panel_keeps_the_decision_of_its_rules(shown: Any, text: str) -> None:
    assert more(shown("action", text, MASKED, Exposure.MASKED)) == VALUES[text]


STATEMENT = f"SELECT nightly BEGIN {'PRIVATE'} KEYMIIE"
AFTER_A_RULE = {
    "statement": (MASKED.mask_text, STATEMENT, f"SELECT nightly {MASK}"),
    "raw journal statement": (lambda text: journal._mask(text, "sql", MASKED), STATEMENT, MASK),
    "rendered journal statement": (
        lambda text: journal._mask(MASKED.mask_text(text), "sql", MASKED),
        STATEMENT,
        MASK,
    ),
    "thread family": (pending.thread_family, f"{KEY}-----BEGIN {'PRIVATE'} KEY-----MIIE", f"? {MASK}"),
    "thread name": (MASKED.mask_name, f"worker-{KEY}", f"worker-{MASK}"),
    "ordinary thread name": (MASKED.mask_name, "task-proj-nightly-cleanup-1", "task-proj-nightly-cleanup-1"),
}


@pytest.mark.parametrize(("rule", "text", "shown"), AFTER_A_RULE.values(), ids=list(AFTER_A_RULE))
def test_the_answer_of_a_rule_is_read_last(rule: Any, text: str, shown: str) -> None:
    assert more(rule(text)) == shown


# ---- the exits ----
@pytest.fixture
def client() -> Iterator[TestClient]:
    app = FastAPI()
    handle = install(app, enabled="ON", show_banner=False, config_scan=False, mcp_enabled="ON", stream_max_seconds=0.05,
                     alembic_config=f"migrations-{GLUED}.ini")  # fmt: skip

    @app.get("/work")
    def work() -> None:  # pyright: ignore[reportUnusedFunction]
        logging.getLogger(f"app.{GLUED}").warning("ran %s", f"for {PEM}")

    try:
        with TestClient(app, base_url="http://localhost", client=("127.0.0.1", 50000)) as found:
            found.get("/work")
            yield found
    finally:
        handle.uninstall_capture()
        logging.getLogger(f"app.{GLUED}").setLevel(logging.NOTSET)


def _call(client: TestClient, method: str, **params: Any) -> dict[str, Any]:
    call = {"jsonrpc": "2.0", "id": GLUED, "method": method, "params": params}
    return client.post(f"{API}/mcp", json=call).json()


def test_a_response_hides_a_joined_key_and_says_its_own_length(client: TestClient) -> None:
    response = client.get(f"{API}/alembic/migrations")
    assert "a1B2a1B2" not in response.text
    assert f"migrations-pool_{MASK}" in response.text
    assert int(response.headers["content-length"]) == len(response.content)


def test_every_json_answer_is_built_where_the_last_step_is() -> None:
    builders = [
        path.relative_to(SRC).as_posix()
        for path in sorted((SRC / "fastapi").rglob("*.py"))
        if "JSONResponse" in path.read_text(encoding="utf-8")
    ]
    assert builders == ["fastapi/http.py"]


def test_the_pentesting_report_hides_a_joined_key(client: TestClient, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(PentestingService, "report", lambda *_: {"note": GLUED})
    response = client.get(f"{API}/pentesting")
    assert response.headers["cache-control"] == "no-store, must-revalidate"
    assert response.json() == {"note": f"pool_{MASK}"}


@pytest.mark.parametrize("rows", [1, 3000])
def test_a_large_answer_is_read_outside_the_event_loop(rows: int, monkeypatch: pytest.MonkeyPatch) -> None:
    threads: list[int] = []

    def read(*args: Any) -> bytes:
        threads.append(threading.get_ident())
        return outgoing_json(*args)

    async def send(message: Any) -> None:
        sent.append(message.get("body", b""))

    sent: list[bytes] = []
    monkeypatch.setattr(http, "outgoing_json", read)
    response = http.json_response([GLUED] * rows)
    asyncio.run(response({"type": "http", http.MASKER_KEY: MASKED}, cast("Any", None), send))
    assert json.loads(b"".join(sent)) == [f"pool_{MASK}"] * rows
    assert (threads == [threading.get_ident()]) is (rows == 1)


def test_an_error_hides_what_the_caller_sent(client: TestClient) -> None:
    response = client.get(f"{API}/email/{GLUED}")
    assert response.status_code == 404
    assert response.json() == {"error": f"email pool_{MASK} not found"}


def test_the_text_of_a_tool_is_the_json_of_its_structure(client: TestClient) -> None:
    result = _call(client, "tools/call", name="get_log_tail", arguments={})["result"]
    assert json.loads(result["content"][0]["text"]) == result["structuredContent"]
    line = next(line for line in result["structuredContent"]["entries"] if line["logger"].startswith("app."))
    assert line["message"] == f"ran for nightly {MASK}"


def test_the_id_of_a_call_is_answered_as_it_came(client: TestClient) -> None:
    assert _call(client, "ping")["id"] == GLUED


def test_a_prompt_hides_a_key_in_an_argument(client: TestClient) -> None:
    found = _call(client, "prompts/get", name="diagnose_runtime_issue", arguments={"symptom": f"see {PEM}"})
    assert BODY not in json.dumps(found)
    assert f"see nightly {MASK}" in json.dumps(found)
    refused = _call(client, "prompts/get", name=f"no {GLUED}")
    assert "a1B2a1B2" not in json.dumps(refused["error"])


def _log_lines(client: TestClient, path: str) -> list[dict[str, Any]]:
    text = client.get(f"{API}{path}").text
    if text.startswith("["):
        return json.loads(text)
    return [json.loads(part.removeprefix("data: ")) for part in text.splitlines() if part.startswith("data: {")]


@pytest.mark.parametrize("path", ["/log-tail/recent", "/log-tail/stream"])
def test_a_log_line_hides_a_private_key_and_keeps_the_name_of_its_logger(client: TestClient, path: str) -> None:
    line = next(line for line in _log_lines(client, path) if line["logger"].startswith("app."))
    assert line["message"] == f"ran for nightly {MASK}"
    assert line["logger"] == f"app.{GLUED}"


def test_the_name_of_a_logger_is_the_one_its_level_is_set_by(client: TestClient) -> None:
    name = f"app.{GLUED}"
    assert name in [row["name"] for row in client.get(f"{API}/loggers", params={"q": "app."}).json()["loggers"]]
    assert _call(client, "tools/call", name="get_loggers", arguments={"query": name})["result"]["structuredContent"][
        "loggers"
    ]
    changed = client.post(f"{API}/loggers/{name}", json={"level": "DEBUG"}, headers={"origin": "http://localhost"})
    assert changed.json()["name"] == name


def test_the_download_of_an_email_hides_a_private_key() -> None:
    message = {"timestamp": 0, "from": "a@example.org", "to": [], "cc": [], "bcc": [], "subject": GLUED,
               "textBody": PEM, "htmlBody": None, "attachments": []}  # fmt: skip
    text = render_eml(outgoing(message, MASKED))
    assert BODY not in text
    assert f"pool_{MASK}" in text


def _report(text: str) -> dict[str, Any]:
    finding = {
        "advisor": "test-runtime", "ruleId": "n-plus-one", "severity": "high", "message": text, "target": text,
        "testNodeId": None, "reason": None, "fingerprint": "f", "location": None, "baselineState": None,
        "confidence": "high", "suppressed": False,
    }  # fmt: skip
    return {"tests": [], "findings": [finding], "advisors": [], "warnings": [text], "status": "pass"}


def test_the_report_files_of_a_test_run_hide_a_joined_key(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    written: list[Any] = []
    monkeypatch.setattr(report_io.report, "write_json", lambda _path, data: written.append(data))
    options = SimpleNamespace(report=tmp_path / "r.json", junit=None)
    data = _report(GLUED)
    report_io.write_report_files(SimpleNamespace(redact=None, options=options), data)
    assert "a1B2a1B2" not in json.dumps(written)
    assert data["findings"][0]["message"] == GLUED  # the copy in memory is read by the gates


def test_the_sarif_file_hides_a_joined_key(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr("sharpit.engine.testsession.sarif.to_sarif", lambda data, _masker: {"runs": [data]})
    write_sarif(tmp_path / "r.sarif", {"message": GLUED}, report_masker())
    assert json.loads((tmp_path / "r.sarif").read_text("utf-8")) == {"runs": [{"message": f"pool_{MASK}"}]}


def test_the_terminal_summary_hides_a_joined_key() -> None:
    lines: list[str] = []
    reporter = SimpleNamespace(write_line=lines.append, write_sep=lambda _sep, title: lines.append(title))
    shown = _Shown(reporter, SimpleNamespace(redact=None))
    shown.write_line(f"worst: {GLUED}")
    shown.write_sep("=", GLUED)
    assert lines == [f"worst: pool_{MASK}", f"pool_{MASK}"]


# ---- the source ----
STEPS = {"more", "outgoing", "outgoing_json"}
# every function that takes the last step; a new one is an exit too, or it is wrong
EXITS = {
    "engine/capture/logtail.py:log_events",
    "engine/mcp.py:_call_tool",
    "engine/mcp.py:_respond",
    "engine/mcp.py:_shown_argument",
    "engine/testsession/sarif.py:write_sarif",
    "fastapi/http.py:__call__",
    "fastapi/routes/email.py:download",
    "pytest_plugin/report_io.py:write_report",
    "pytest_plugin/report_io.py:write_report_files",
    "pytest_plugin/secret_output.py:usage_error",
    "pytest_plugin/session.py:_apply_gate_failures",
    "pytest_plugin/session.py:pytest_sessionfinish",
    "pytest_plugin/terminal.py:write_line",
    "pytest_plugin/terminal.py:write_sep",
}
RULES = {
    *(name for name in dir(Masker) if name.startswith(("mask", "scrub", "holds"))),
    *("is_secret_value", "is_sensitive_key", "is_credential_name", "scrub_binding_literals", "mask_shown"),
    *("error_text", "mask_error", "statement_text", "statement_shape", "shown", "masked_report", "to_sarif"),
}


def _called(node: ast.AST) -> str:
    if not isinstance(node, ast.Call):
        return ""
    return node.func.id if isinstance(node.func, ast.Name) else getattr(node.func, "attr", "")


def _holds(node: ast.AST, tainted: set[str]) -> bool:
    return any(_called(part) in STEPS or (isinstance(part, ast.Name) and part.id in tainted) for part in ast.walk(node))


def _exits(where: str, tree: ast.AST) -> tuple[set[str], list[str]]:
    """The functions of ``tree`` that take the last step, and the rules that read its result there."""
    exits: set[str] = set()
    read: list[str] = []
    for function in ast.walk(tree):
        if not isinstance(function, ast.FunctionDef | ast.AsyncFunctionDef):
            continue
        inner = [f for f in ast.walk(function) if isinstance(f, ast.FunctionDef | ast.AsyncFunctionDef)][1:]
        within = {id(part) for f in inner for part in ast.walk(f)}
        own = [part for part in ast.walk(function) if id(part) not in within]
        if not any(_called(part) in STEPS for part in own):
            continue
        exits.add(f"{where}:{function.name}")
        tainted: set[str] = set()
        for _ in range(3):  # a name given to a name
            for part in own:
                value = getattr(part, "value", None)
                if isinstance(part, ast.Assign | ast.AnnAssign | ast.NamedExpr) and value and _holds(value, tainted):
                    targets = part.targets if isinstance(part, ast.Assign) else [part.target]
                    tainted |= {n.id for t in targets for n in ast.walk(t) if isinstance(n, ast.Name)}
        for part in own:
            if _called(part) in RULES:
                call = cast("ast.Call", part)
                given = [*call.args, *(k.value for k in call.keywords)]
                read += [f"{where}:{function.name}" for a in given if _holds(a, tainted)]
    return exits, read


def _sources() -> Iterator[tuple[str, ast.AST]]:
    for path in sorted(SRC.rglob("*.py")):
        where = path.relative_to(SRC).as_posix()
        if where not in ("engine/masking.py", "engine/outgoing.py"):
            yield where, ast.parse(path.read_text("utf-8"))


def test_the_last_step_is_taken_at_the_exits_alone_and_no_rule_reads_its_result() -> None:
    found = [_exits(where, tree) for where, tree in _sources()]
    assert set().union(*(exits for exits, _ in found)) == EXITS
    assert [rule for _, read in found for rule in read] == []


def test_the_rules_do_not_know_the_last_step() -> None:
    """In ``masking.py`` itself nothing but ``more`` names it, or it would run between two rules."""
    tree = ast.parse(Path(masking.__file__).read_text("utf-8"))
    assert [part.lineno for part in ast.walk(tree) if isinstance(part, ast.Name) and part.id in STEPS] == []


@pytest.mark.parametrize(
    "body",
    [
        "return masker.mask('k', more(text))",
        "shown = more(text); return masker.mask_text(shown)",
        "shown = more(text)[:9]; cut = shown.strip(); return masker.mask_text(cut)",
        "return is_secret_value(value=outgoing(text, masker))",
    ],
)
def test_a_rule_that_reads_the_result_is_found(body: str) -> None:
    assert _exits("x.py", ast.parse(f"def f(text, masker):\n    {body}")) == ({"x.py:f"}, ["x.py:f"])
