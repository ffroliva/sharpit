"""Request values that reach evaluated text, end to end: one child application under the real audit hook.

The hook cannot be removed from a process, so the application runs in a child. Every route is requested twice, the
second time with other values; the rows are read after each round.
"""

from __future__ import annotations

import json
import secrets
import subprocess
import sys
from typing import Any

import pytest

HOST = """
import ast, asyncio, collections, contextlib, dataclasses, gettext, importlib, inspect, io, json, logging, sys, typing
from pathlib import Path

import jinja2, jinja2.sandbox, markupsafe
from fastapi import Depends, FastAPI
from fastapi.testclient import TestClient

from sharpit import install

SECRET, API = sys.argv[1], "/sharpit/api"
log = io.StringIO()
logging.basicConfig(stream=log, level=logging.DEBUG, force=True)
app = FastAPI()


def evaluate(text):
    with contextlib.suppress(Exception):
        return str(eval(text))


@app.get("/eval")
def eval_(q: str):
    evaluate(q)


@app.get("/exec")
def exec_(q: str):
    exec("total = " + q)


@app.get("/compile")
def compile_(q: str):
    compile(q, "<string>", "eval")


@app.get("/async/{q}")
async def async_(q: str):
    evaluate(q)


def dependency(q: str):
    evaluate(q)


@app.get("/dependency", dependencies=[Depends(dependency)])
def dependency_():
    return None


@app.get("/secret")
def secret_(q: str):
    evaluate(f"'{SECRET}' + '{q}'")


@app.get("/credential")
def credential_(access_token: str, q: str):
    evaluate(f"'{access_token}' + '{q}'")


@app.get("/only-credential")
def only_credential(api_key: str):
    evaluate(f"'{api_key}'")


@app.get("/ordinary")
def ordinary_(expression: str, passenger: str, compass: str):
    evaluate(f"'{expression}' + '{passenger}' + '{compass}'")


@app.get("/keyword")
def keyword_(keyword: str, author: str, sort_key: str):
    evaluate(f"'{keyword}' + '{author}' + '{sort_key}'")
    templates.from_string("Hi " + keyword).render()


@app.get("/constant")
def constant_(field: str, q: str):
    evaluate(f"'{field}' + '{q}'")


@app.get("/short")
def short_(q: str):
    evaluate(q)


@app.get("/literal")
def literal_(q: str):
    ast.literal_eval(q)


@app.get("/tree")
def tree_(q: str):
    compile(ast.parse(q, mode="eval"), "<string>", "eval")


@app.get("/import")
def import_(q: str):
    Path(__file__).with_name(q + ".py").write_text(f"{q} = 1")
    importlib.invalidate_caches()
    importlib.import_module(q)


@app.get("/generated")
def generated_(q: str):
    dataclasses.make_dataclass("Row", [q])
    collections.namedtuple("Row", [q])
    typing.NamedTuple("Row", [(q, int)])
    named = type("Named", (), {"__annotations__": {"field": f"typing.Literal['{q}']"}})
    typing.get_type_hints(named)
    inspect.get_annotations(named, eval_str=True)
    gettext.c2py("n != " + str(len(q) * 1111))


@app.get("/budget")
def budget_(q: str):
    for position in range(300):
        collections.namedtuple("Row", [f"field_{position}"])
    evaluate(q)


@app.get("/thread")
async def thread_(q: str):
    await asyncio.to_thread(evaluate, q)


templates = jinja2.Environment(loader=jinja2.FileSystemLoader(Path(__file__).parent))
Path(__file__).with_name("page.html").write_text("Hi {{ name }}")


@app.get("/from-string")
def from_string(q: str):
    templates.from_string("Hi " + q).render()


@app.get("/template")
async def template_(q: str):
    jinja2.Template("Hi " + q).render()


@app.get("/sandbox")
def sandbox_(q: str):
    jinja2.sandbox.SandboxedEnvironment().from_string("Hi " + q)


@app.get("/template-expression")
def template_expression(q: str):
    templates.compile_expression("lower == " + q)()


@app.get("/template-secret")
def template_secret(api_key: str, q: str):
    templates.from_string(f"{SECRET} {api_key} {q}").render()


@app.get("/context")
def context_(q: str):
    templates.from_string("Hi {{ name }}").render(name=q)


@app.get("/context-and-source")
def context_and_source(name: str, q: str):
    templates.from_string("Hi {{ name }} " + q).render(name=name)


@app.get("/file")
def file_(q: str):
    templates.get_template("page.html").render(name=q)


@app.get("/markup")
def markup_(q: str):
    templates.from_string(markupsafe.Markup("Hi ") + q).render()

@app.get("/template-task")
async def template_task(q: str):
    async def render():
        return templates.from_string("Hi " + q).render()

    await asyncio.create_task(render())


# escaped, so that the HTTP client's own log line does not hold it
CANARY = "".join(f"%{ord(char):02X}" for char in reversed(SECRET))
ROUNDS = {
    "/eval?q=1111%2B1": "/eval?q=2222%2B2",
    "/exec?q=1111%2B1": "/exec?q=2222%2B2",
    "/compile?q=1111%2B1": "/compile?q=2222%2B2",
    "/async/1111-1": "/async/2222-2",
    "/dependency?q=1111%2B1": "/dependency?q=2222%2B2",
    "/secret?q=alice": "/secret?q=bobby",
    "/credential?access_token=first-one&q=alice": "/credential?access_token=second-one&q=bobby",
    "/only-credential?api_key=first-one": "/only-credential?api_key=second-one",
    "/ordinary?expression=alice&passenger=carol&compass=erika":
        "/ordinary?expression=bobby&passenger=david&compass=frank",
    f"/keyword?keyword={CANARY}1&author=carol&sort_key=erika":
        f"/keyword?keyword={CANARY}2&author=david&sort_key=frank",
    "/constant?field=name&q=alice": "/constant?field=name&q=bobby",
    "/short?q=1%2B1": "/short?q=2%2B2",
    "/literal?q=[1111]": "/literal?q=[2222]",
    "/tree?q=1111%2B1": "/tree?q=2222%2B2",
    "/import?q=first_module": "/import?q=second_module",
    "/generated?q=user_name": "/generated?q=user_mail",
    "/budget?q=1111%2B1": "/budget?q=2222%2B2",
    "/thread?q=1111%2B1": "/thread?q=2222%2B2",
    "/from-string?q=alice": "/from-string?q=bobby",
    "/template?q=alice": "/template?q=bobby",
    "/sandbox?q=alice": "/sandbox?q=bobby",
    "/template-expression?q=alice": "/template-expression?q=bobby",
    "/template-secret?api_key=first-one&q=alice": "/template-secret?api_key=second-one&q=bobby",
    "/context?q=alice": "/context?q=bobby",
    "/context-and-source?name=carol&q=alice": "/context-and-source?name=david&q=bobby",
    "/file?q=alice": "/file?q=bobby",
    "/markup?q=alice": "/markup?q=bobby",
    "/template-task?q=alice": "/template-task?q=bobby",
}

handle = install(
    app, enabled="ON", show_banner=False, config_scan=False, state_dir=sys.argv[2], mcp_enabled="ON", cli_enabled="ON",
    agent_sensors=("security-sinks",), agent_security_sinks_request_values=True,
)
eval("'alice' + 'outside a request'")


def sensor(client):
    handle.context.capture.side_effects.store.pending._last_read = 0
    return client.get(f"{API}/side-effects/sensor?sensor=security-sinks&limit=500").json()


with TestClient(app, base_url="http://localhost", client=("127.0.0.1", 50000)) as client:
    statuses = [client.get(url).status_code for url in ROUNDS]
    first = sensor(client)
    statuses += [client.get(url).status_code for url in ROUNDS.values()]
    second = sensor(client)
    call = {"name": "get_side_effects", "arguments": {"query": "security-sinks", "limit": 100}}
    surfaces = {
        "sensor": json.dumps(second),
        "report": client.get(f"{API}/side-effects").text,
        "mcp": client.post(f"{API}/mcp", json={"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": call}).text,
        "cli": client.post(f"{API}/cli/tools/get_side_effects", json=call["arguments"]).text,
    }
journal = handle.context.capture.journal.records("security-sinks")
surfaces["journal"] = json.dumps(journal)
surfaces["log"] = log.getvalue()
print(json.dumps({"statuses": statuses, "first": first, "second": second, "journal": journal, "surfaces": surfaces}))
"""


@pytest.fixture(scope="module")
def secret() -> str:
    return secrets.token_hex(12)


@pytest.fixture(scope="module")
def seen(tmp_path_factory: pytest.TempPathFactory, secret: str) -> dict[str, Any]:
    host = tmp_path_factory.mktemp("host") / "host_app.py"
    host.write_text(HOST, encoding="utf-8")
    command = [sys.executable, str(host), secret, str(host.with_name("state"))]
    done = subprocess.run(command, capture_output=True, text=True, timeout=90, check=False)
    assert done.returncode == 0, done.stderr[-4000:]
    answer = json.loads(done.stdout.splitlines()[-1])
    assert set(answer["statuses"]) == {200}
    return answer


def _rows(report: dict[str, Any], route: str) -> list[tuple[str, str, str]]:
    return [
        (row["kind"], row["target"], row["parameter"])
        for row in report["rows"]
        if row["attribution"].partition(" ")[2].split("/")[1].partition("?")[0] == route
    ]


@pytest.mark.parametrize("route", ["eval", "exec", "compile", "async", "dependency", "budget"])
def test_an_evaluated_request_value_gives_a_row(seen: dict[str, Any], route: str) -> None:
    assert _rows(seen["second"], route) == [("expression", "{q}", "q")]


def test_expression_needs_a_second_varied_request(seen: dict[str, Any]) -> None:
    held = [row for row in seen["journal"] if row["kind"] == "expression"]
    assert held != []
    assert seen["first"]["rows"] == []


def test_the_expression_row_says_what_to_check(seen: dict[str, Any]) -> None:
    details = {row["detail"] for row in seen["second"]["rows"] if row["attribution"] == "GET /eval"}
    assert details == {
        "Request input reached this expression unchanged: the value of `q` appeared in it. Check that untrusted input"
        " is bound as a variable rather than parsed as expression text."
    }


def test_expression_row_keeps_only_placeholders(seen: dict[str, Any]) -> None:
    assert _rows(seen["second"], "secret") == [("expression", "{q}", "q")]


@pytest.mark.parametrize("surface", ["sensor", "report", "mcp", "cli", "journal", "log"])
def test_expression_literals_and_values_never_leave(seen: dict[str, Any], secret: str, surface: str) -> None:
    text = seen["surfaces"][surface]
    assert _rows(seen["second"], "secret") != []
    assert [held for held in (secret, "1111+1", "2222+2") if held in text] == []


@pytest.mark.parametrize("route", ["from-string", "template", "sandbox", "template-expression", "context-and-source"])
def test_a_request_value_in_a_template_source_gives_one_row(seen: dict[str, Any], route: str) -> None:
    # ported: SideEffectsSensorTests.quteEngineImplThreeArgParseWeavesTemplateEvaluatedCall
    rows = [row for row in seen["second"]["rows"] if row["attribution"] == f"GET /{route}"]
    assert [(row["kind"], row["target"], row["parameter"], row["count"]) for row in rows] == [
        ("template", "{q}", "q", 2)
    ]


def test_template_needs_a_second_varied_request(seen: dict[str, Any]) -> None:
    assert [row for row in seen["journal"] if row["kind"] == "template"] != []
    assert seen["first"]["rows"] == []


def test_the_template_row_says_what_to_check(seen: dict[str, Any]) -> None:
    details = {row["detail"] for row in seen["second"]["rows"] if row["attribution"] == "GET /from-string"}
    assert details == {
        "Request input reached this dynamic template unchanged: the value of `q` appeared in it. Check that untrusted"
        " input is passed into the template's context rather than parsed as template syntax."
    }


@pytest.mark.parametrize("surface", ["sensor", "report", "mcp", "cli", "journal", "log"])
def test_template_literal_secret_never_leaves(seen: dict[str, Any], secret: str, surface: str) -> None:
    assert _rows(seen["second"], "template-secret") == [("template", "{q}", "q")]
    assert secret not in seen["surfaces"][surface]


@pytest.mark.parametrize("route", ["context", "file", "template-task"])
def test_a_value_that_is_not_template_source_of_the_endpoint_gives_no_row(seen: dict[str, Any], route: str) -> None:
    assert _rows(seen["second"], "from-string") != []
    assert _rows(seen["second"], route) == []


def test_the_sensor_says_that_templates_are_read(seen: dict[str, Any]) -> None:
    assert "; templates given to Jinja2 as text" in seen["second"]["sensor"]["reason"]


@pytest.mark.parametrize("surface", ["sensor", "report", "mcp", "cli"])
def test_a_template_source_that_was_not_checked_is_said_to_be(seen: dict[str, Any], surface: str) -> None:
    assert _rows(seen["second"], "markup") == []
    assert "templates given to Jinja2 as text (2 not checked: not a plain str)" in seen["surfaces"][surface]


def test_a_credential_named_parameter_gives_no_row(seen: dict[str, Any]) -> None:
    assert _rows(seen["second"], "credential") == [("expression", "{q}", "q")]


def test_a_credential_alone_leaves_nothing_in_the_journal(seen: dict[str, Any]) -> None:
    assert _rows(seen["second"], "ordinary") != []
    assert {row["parameter"] for row in seen["journal"]} & {"access_token", "api_key"} == set()


def test_parameters_with_ordinary_names_are_reported(seen: dict[str, Any]) -> None:
    assert sorted(row[2] for row in _rows(seen["second"], "ordinary")) == ["compass", "expression", "passenger"]


def test_a_parameter_that_only_resembles_a_credential_is_reported(seen: dict[str, Any]) -> None:
    assert sorted((row[0], row[2]) for row in _rows(seen["second"], "keyword")) == [
        ("expression", "author"),
        ("expression", "keyword"),
        ("expression", "sort_key"),
        ("template", "keyword"),
    ]


@pytest.mark.parametrize("surface", ["sensor", "report", "mcp", "cli", "journal", "log"])
def test_the_value_of_a_reported_parameter_never_leaves(seen: dict[str, Any], secret: str, surface: str) -> None:
    assert "keyword" in {row[2] for row in _rows(seen["second"], "keyword")}
    assert secret[::-1] not in seen["surfaces"][surface]


def test_a_constant_parameter_is_not_confirmed_by_the_one_that_varies(seen: dict[str, Any]) -> None:
    assert _rows(seen["second"], "constant") == [("expression", "{field}, {q}", "q")]


@pytest.mark.parametrize("route", ["short", "literal", "tree", "import", "generated", "thread"])
def test_other_compiled_text_gives_no_row(seen: dict[str, Any], route: str) -> None:
    assert _rows(seen["second"], "eval") != []
    assert _rows(seen["second"], route) == []


def test_code_outside_a_request_gives_no_row(seen: dict[str, Any]) -> None:
    requested = [row["requestId"] for row in seen["journal"]]
    assert requested != []
    assert None not in requested
