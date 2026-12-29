"""``--sharpit-runtime-gate`` in real sessions: the option, the exit code and every report.

The session that passes runs in a process of its own, with the audit hook and the captures a real session has. It and
the session with a violation in a worker use ``TestClient``; the others drive their application over ASGI. One run
serves several assertions, because each costs a few seconds.
"""

from __future__ import annotations

import json
import re
import xml.etree.ElementTree as ET
from importlib.util import find_spec
from pathlib import Path
from typing import Any, NamedTuple

import jsonschema
import pytest

from sharpit import pytest_plugin
from sharpit.engine.masking import MASK
from sharpit.engine.sources import dispatch
from sharpit.engine.testsession import report, sarif
from sharpit.engine.testsession.redact import Redactor
from sharpit.engine.testsession.runtime_gate import LIMITS, SINK_KIND, WATCHED
from sharpit.engine.testsession.sink import report_masker

pytestmark = pytest.mark.needs_sqlalchemy

GATE = ("--sharpit", "--sharpit-runtime-gate", SINK_KIND)
SCHEMA = Path(report.__file__).with_name("report.schema.json")
FORBIDDEN = re.compile(r"\b(?:safe|clean|secure)\b", re.IGNORECASE)
APP = """
import asyncio

import sqlalchemy as sa
from fastapi import FastAPI

from sharpit import install

SENSORS = {"agent_sensors": ("processes", "files", "security-sinks"), "agent_security_sinks_request_values": True}
VALUE = "".join(("Zeb", "ulon", "77"))  # never written as one word, so an output that shows it took it from a request


def build(folder, **options):
    engine = sa.create_engine(f"sqlite:///{folder / 'clinic.db'}")
    app = FastAPI()
    settings = {"enabled": "ON", "show_banner": False, "config_scan": False, "state_dir": str(folder), **SENSORS}
    install(app, **{**settings, **options})

    def rows(statement, **values):
        with engine.connect() as connection:
            return [list(row) for row in connection.execute(sa.text(statement), values)]

    @app.get("/bound/{name}")
    def bound(name: str):
        return rows("SELECT :name", name=name)

    @app.get("/injected/{name}")
    def injected(name: str):
        return rows(f"SELECT '{name}'")

    return app


async def _drive(app, paths):
    told = asyncio.Queue()
    started = asyncio.Event()

    async def lifespan_send(message):
        started.set()

    lifespan = asyncio.create_task(app({"type": "lifespan", "asgi": {"version": "3.0"}}, told.get, lifespan_send))
    await told.put({"type": "lifespan.startup"})
    await started.wait()
    for path in paths:
        answers = []

        async def receive():
            return {"type": "http.request", "body": b"", "more_body": False}

        async def send(message):
            answers.append(message)

        scope = {
            "type": "http", "asgi": {"version": "3.0"}, "http_version": "1.1", "method": "GET", "scheme": "http",
            "path": path, "raw_path": path.encode(), "query_string": b"", "root_path": "",
            "headers": [(b"host", b"localhost")], "client": ("127.0.0.1", 50000), "server": ("localhost", 80),
        }
        await app(scope, receive, send)
        assert answers[0]["status"] == 200
    await told.put({"type": "lifespan.shutdown"})
    await lifespan


def drive(app, *paths):
    asyncio.run(_drive(app, paths))
"""
# an ordinary suite: TestClient is imported with the test module, before the first request
CLIENT = """
from fastapi.testclient import TestClient

def client(app):
    return TestClient(app, base_url="http://localhost", client=("127.0.0.1", 50000))
"""
# A plugin module that installs applications before the session. Two without request values use one scan for the sqlite3
# connections that exist, and one that it left out as closed is opened again: only a new scan counts it.
EARLY = """
import sqlite3
from pathlib import Path

from clinic import build, drive
from sharpit.engine.sources import sqlite


def counted():
    return sqlite.preexisting_connections(), sqlite.is_scan_used_again()


held = sqlite3.dbapi2.connect(":memory:")
held.close()
off = build(Path(), enabled="OFF")
drive(build(Path(), agent_security_sinks_request_values=False))
beside = build(Path(), agent_security_sinks_request_values=False)
held.__init__(":memory:")
used_again = counted()
judged = build(Path())
scanned = counted()
"""
# keeps what each worker sends, which no report shows
CONFTEST = """
import json
import pytest

@pytest.hookimpl(optionalhook=True)
def pytest_testnodedown(node, error):
    with open("sent.txt", "a", encoding="utf-8") as sent:
        sent.write(json.dumps(getattr(node, "workeroutput", {})) + "\\n")
"""


class Run(NamedTuple):
    code: int
    terminal: str
    data: dict[str, Any]
    junit: ET.Element
    sarif: dict[str, Any]
    everything: str  # each text the run wrote or sent

    @property
    def gate(self) -> dict[str, Any]:
        return self.data["runtimeGate"][0]

    @property
    def case(self) -> ET.Element:
        case = self.junit.find("testcase[@classname='sharpit.runtime-gate']")
        assert case is not None
        return case

    @property
    def invocation(self) -> dict[str, Any]:
        return self.sarif["runs"][0]["invocations"][0]

    def notes(self, descriptor: str) -> list[dict[str, Any]]:
        return [n for n in self.invocation["toolExecutionNotifications"] if n["descriptor"]["id"] == descriptor]


def session(pytester: pytest.Pytester, tests: str, *options: str, ini: str = "", own_process: bool = False) -> Run:
    """The run of ``tests``; ``ini`` replaces the options of the gate."""
    folder = pytester.path
    (folder / "clinic.py").write_text(APP, encoding="utf-8")
    (folder / "conftest.py").write_text(CONFTEST, encoding="utf-8")
    (folder / "pytest.ini").write_text(f"[pytest]\n{ini}", encoding="utf-8")
    (folder / "test_clinic.py").write_text(f"import os\nfrom clinic import VALUE, build, drive\n{tests}", "utf-8")
    files = ("--sharpit-report=r.json", "--sharpit-junit=j.xml", "--sharpit-sarif=s.sarif", "--junit-xml=own.xml")
    arguments = ("-q", *(("--sharpit",) if ini else GATE), *files, *options)
    done = pytester.runpytest_subprocess(*arguments) if own_process else pytester.runpytest_inprocess(*arguments)
    terminal = done.stdout.str() + done.stderr.str()
    written = [folder / name for name in ("r.json", "j.xml", "s.sarif", "own.xml", "sent.txt")]
    texts = [path.read_text(encoding="utf-8") for path in written if path.exists()]
    assert (folder / "r.json").exists(), terminal
    run = Run(
        int(done.ret),
        terminal,
        json.loads(texts[0]),
        ET.fromstring(texts[1]),
        json.loads(texts[2]),
        "\n".join([terminal, *texts]),
    )
    assert not FORBIDDEN.search(json.dumps(run.data["runtimeGate"]))
    return run


@pytest.fixture(autouse=True)
def _own_session(recorded_audit_hook: list[Any]) -> None:
    """A run in this process adds no audit hook to it, and sees no application that another test left."""
    dispatch.clear_contexts()


def test_a_session_whose_texts_held_no_request_value_passes(pytester: pytest.Pytester) -> None:
    run = session(
        pytester,
        CLIENT
        + """
import pytest

@pytest.mark.sharpit(allow_n_plus_one=True)
def test_sampled(tmp_path):  # the session records every request, whatever the application's sampling says
    sampling = {f"runtime_journal_sampling_{name}": 1 for name in (
        "threshold_per_second", "target_per_second", "per_route_floor_per_second")}
    app = build(tmp_path, runtime_journal_sampling_enabled=True, **sampling)
    drive(app, *[f"/bound/{VALUE}{number}" for number in range(30)])

def test_started_twice(tmp_path):
    app = build(tmp_path)
    drive(app, f"/bound/{VALUE}")
    drive(app, f"/bound/{VALUE}")

def test_client(tmp_path):
    with client(build(tmp_path)) as http:
        assert http.get(f"/bound/{VALUE}").json() == [[VALUE]]
""",
        "--sharpit-runtime-gate",
        SINK_KIND,  # a repeated kind is one kind
        own_process=True,
    )

    assert run.code == 0, run.terminal
    assert run.data["status"] == "pass"
    assert len(run.data["runtimeGate"]) == 1
    assert (run.gate["status"], run.gate["reason"], run.gate["affected"]) == ("PASS", "-", 0)
    assert run.gate["details"][0].startswith("33 held values (4 to 256 characters) of 33 requests were compared with")
    assert "33 of them SQL statements; none of the compared texts contained one as it was sent." in run.terminal
    for name in WATCHED:
        assert name in run.gate["details"][0]
    for detail in run.gate["details"]:
        assert f"  {detail}\n" in run.terminal.replace("\r\n", "\n")
        assert detail in (run.case.findtext("system-out") or "")
    assert [detail.partition(":")[0] for detail in run.gate["details"][1:]] == [f"Limit {item.id}" for item in LIMITS]
    assert run.case.find("failure") is None
    assert run.junit.get("failures") == "0"
    assert run.invocation["executionSuccessful"] is True
    assert run.sarif["runs"][0]["properties"]["runtimeGate"] == run.data["runtimeGate"]
    assert "Zebulon77" not in run.everything
    jsonschema.validate(run.data, json.loads(SCHEMA.read_text(encoding="utf-8")))


def test_a_violation_fails_a_session_whose_tests_passed(pytester: pytest.Pytester) -> None:
    run = session(
        pytester,
        """
def test_injected(tmp_path):
    drive(build(tmp_path), f"/injected/{VALUE}")

def test_bound(tmp_path):
    drive(build(tmp_path), f"/bound/{VALUE}")

def test_off(tmp_path):
    drive(build(tmp_path, enabled="OFF"), f"/bound/{VALUE}")
""",
        "--sharpit-allow-unknown",
    )

    assert "3 passed" in run.terminal
    assert run.code == 1
    assert run.data["status"] == "fail"
    assert f"runtime gate '{SINK_KIND}': request input reached a sink (affected: 1)" in run.data["statusReasons"]
    assert (run.gate["status"], run.gate["affected"]) == ("VIOLATION", 1)
    (site,) = run.gate["callSites"]
    assert site == "clinic:build.<locals>.rows"
    assert f"runtime gate {SINK_KIND}: VIOLATION (affected: 1)" in run.terminal
    assert f"  {site}" in run.terminal
    failure = run.case.find("failure")
    assert failure is not None
    assert failure.get("type") == "VIOLATION"
    assert site in (failure.text or "")
    (result,) = [r for r in run.sarif["runs"][0]["results"] if r["ruleId"] == SINK_KIND]
    assert result["level"] == "error"
    logical = {"name": site.partition(":")[2], "fullyQualifiedName": site, "kind": "function"}
    assert result["locations"] == [{"logicalLocations": [logical]}]
    assert run.sarif["runs"][0]["tool"]["driver"]["rules"][result["ruleIndex"]]["id"] == SINK_KIND
    assert run.invocation["executionSuccessful"] is True  # the run did assess the kind
    assert "Zebulon77" not in run.everything


def test_a_violation_in_a_worker_fails_a_session_gated_by_the_ini(pytester: pytest.Pytester) -> None:
    """A declared secret is the name of a function that runs a statement, which a worker reads, and of a file, which the
    controller reads. Another one holds the words that tell a baseline that cannot be read."""
    secret = "_".join(("acme", "ledger", "key"))
    run = session(
        pytester,
        CLIENT
        + """
import sqlalchemy as sa

def test_injected(tmp_path):
    with client(build(tmp_path)) as http:
        assert http.get(f"/injected/{VALUE}").json() == [[VALUE]]

def test_bound(tmp_path):
    with client(build(tmp_path)) as http:
        assert http.get(f"/bound/{VALUE}").json() == [[VALUE]]

def test_named(tmp_path):
    app, engine = build(tmp_path), sa.create_engine("sqlite://")

    def SECRET(statement):
        with engine.connect() as connection:
            return connection.execute(sa.text(statement)).scalar()

    @app.get("/named/{name}")
    def named(name: str):
        return SECRET(f"SELECT '{name}'")

    with client(app) as http:
        assert http.get(f"/named/{VALUE}").json() == VALUE
""".replace("SECRET", secret),
        "-n2",
        f"--sharpit-baseline={secret}.json",
        ini=f"sharpit_runtime_gate =\n    {SINK_KIND}\n"
        f"sharpit_canaries =\n    name={secret}\n    words=zz-unusable-zz\n",
    )

    assert "3 passed" in run.terminal
    assert run.code == 1
    assert run.data["status"] == "fail"
    assert (run.gate["status"], run.gate["affected"]) == ("VIOLATION", 2)
    assert run.gate["callSites"] == ["clinic:build.<locals>.rows"]  # the other one names the secret
    assert f"runtime gate {SINK_KIND}: VIOLATION (affected: 2)" in run.terminal
    failure = run.case.find("failure")
    assert failure is not None
    assert failure.get("type") == "VIOLATION"
    assert SINK_KIND in [result["ruleId"] for result in run.sarif["runs"][0]["results"]]
    assert (pytester.path / "sent.txt").read_text(encoding="utf-8").count('"runtimeGate"') == 2
    assert "Zebulon77" not in run.everything
    assert secret not in run.everything
    assert run.invocation["executionSuccessful"] is False
    (note,) = run.notes(sarif.BASELINE_UNUSABLE)
    assert note["level"] == "error"


def test_workers_whose_texts_held_no_request_value_pass(pytester: pytest.Pytester) -> None:
    run = session(
        pytester,
        CLIENT
        + """
def test_client(tmp_path):
    with client(build(tmp_path)) as http:
        assert http.get(f"/bound/{VALUE}").json() == [[VALUE]]

def test_bound(tmp_path):
    drive(build(tmp_path), f"/bound/{VALUE}")
""",
        "-n2",
    )

    assert run.code == 0, run.terminal
    assert run.data["status"] == "pass"
    assert run.gate["status"] == "PASS"
    assert run.gate["details"][0].startswith("2 held values (4 to 256 characters) of 2 requests were compared with")
    assert (pytester.path / "sent.txt").read_text(encoding="utf-8").count('"runtimeGate"') == 2
    assert run.invocation["executionSuccessful"] is True


NO_REQUEST = "def test_nothing():\n    pass\n"


def assert_not_assessed(run: Run, reason: str) -> None:
    assert (run.gate["status"], run.gate["reason"]) == ("NOT_ASSESSED", reason)
    assert f"runtime gate '{SINK_KIND}' was not assessed ({reason})" in run.data["unknownReasons"]
    assert f"runtime gate {SINK_KIND}: NOT_ASSESSED ({reason})" in run.terminal
    failure = run.case.find("failure")
    assert failure is not None
    assert failure.get("type") == "NOT_ASSESSED"
    status = run.junit.find("testcase[@name='sharpit.status']/failure")
    assert status is not None
    (note,) = run.notes("SHARPIT-RUNTIME-GATE-NOT-ASSESSED")
    assert note["level"] == "warning"
    assert reason in note["message"]["text"]
    assert run.invocation["executionSuccessful"] is False
    assert not [result for result in run.sarif["runs"][0]["results"] if result["ruleId"] == SINK_KIND]


def test_not_assessed_fails_a_session_whose_tests_passed_by_the_flag(pytester: pytest.Pytester) -> None:
    tests = """
def test_off(tmp_path):
    drive(build(tmp_path, agent_security_sinks_request_values=False), f"/bound/{VALUE}")

def test_bound(tmp_path):
    drive(build(tmp_path), f"/bound/{VALUE}")
"""
    # a declared secret holds the name of a count: what a worker sends is masked, and the reason is read all the same
    ini = "sharpit_canaries =\n    token=q-requestsWithValues-q\n"
    run = session(pytester, tests, "-n2", "--sharpit-allow-unknown", *GATE[1:], ini=ini)

    assert "2 passed" in run.terminal
    assert run.code == 1
    assert_not_assessed(run, "REQUEST_VALUES_OFF")
    assert "SHARPIT_AGENT_SECURITY_SINKS_REQUEST_VALUES=true" in run.terminal


def test_not_assessed_fails_a_session_whose_tests_passed_by_the_ini(pytester: pytest.Pytester) -> None:
    ini = f"sharpit_allow_unknown = true\nsharpit_report_only = true\nsharpit_runtime_gate =\n    {SINK_KIND}\n"
    run = session(pytester, NO_REQUEST, ini=ini)

    assert "1 passed" in run.terminal
    assert run.code == 1
    assert_not_assessed(run, "NO_REQUESTS")
    assert "sharpit.install(app)" in run.terminal


def test_applications_a_plugin_installed_before_the_session_are_judged(pytester: pytest.Pytester) -> None:
    """One with sharpit off is seen, and one with request values has the memory scanned for itself: a scan that another
    application used again misses a connection. So does one that is installed in the session."""
    pytester.syspathinsert()
    pytester.makepyfile(early=EARLY)
    tests = """
import early

def test_off():
    drive(early.off, f"/injected/{VALUE}")

def test_the_scan_an_application_used_again_missed_a_connection():
    assert early.used_again == (0, True)

def test_judged():
    assert early.scanned == (1, False)

def test_bound(tmp_path):
    drive(build(tmp_path), f"/bound/{VALUE}")
    assert early.counted() == (1, False)
"""
    run = session(pytester, tests, "-p", "early", own_process=True)

    assert "4 passed" in run.terminal
    assert run.code == 1
    assert_not_assessed(run, "UNAVAILABLE")
    assert "SHARPIT_ENABLED=ON" in run.terminal
    assert "connections that are not recorded: sqlite3" in "\n".join(run.gate["details"])


@pytest.mark.skipif(find_spec("aiohttp") is None, reason="needs aiohttp, which no extra of sharpit installs")
def test_a_session_that_imports_aiohttp_is_not_assessed(pytester: pytest.Pytester) -> None:
    tests = """
import aiohttp

def test_bound(tmp_path):
    drive(build(tmp_path), f"/bound/{VALUE}")
"""
    run = session(pytester, tests, own_process=True)  # an import in this process would stay for the other sessions

    assert "1 passed" in run.terminal
    assert run.code == 1
    assert_not_assessed(run, "PARTIAL_CAPTURE")
    assert "sinksOff: 1 sinks could not be watched" in run.terminal
    assert "A session that imports aiohttp cannot pass." in run.terminal


def test_a_gate_that_cannot_start_fails_the_session(pytester: pytest.Pytester, monkeypatch: pytest.MonkeyPatch) -> None:
    def broken(*_args: object) -> object:
        raise RuntimeError("planted text")

    monkeypatch.setattr(pytest_plugin, "DismissalStore", broken)
    pytester.makepyfile("def test_nothing(): pass")

    result = pytester.runpytest_inprocess(*GATE)

    assert result.ret == pytest.ExitCode.USAGE_ERROR
    assert "sharpit: the runtime gate could not start (RuntimeError)" in result.stderr.str()
    assert "planted text" not in result.stderr.str()


def test_a_crashed_worker_is_not_assessed_and_shows_no_value(pytester: pytest.Pytester) -> None:
    run = session(
        pytester,
        """
def test_fails(tmp_path):
    drive(build(tmp_path), f"/bound/{VALUE}")
    raise AssertionError("planned")

def test_crashes(tmp_path):
    drive(build(tmp_path), f"/bound/{VALUE}")
    os._exit(3)
""",
        "-n2",
        "--max-worker-restart=0",
        "--tb=line",
        "--sharpit-allow-unknown",
    )

    assert run.code == 1
    assert_not_assessed(run, "ERROR")
    assert '"runtimeGate"' in run.everything  # what the workers sent was searched too
    assert "A worker ended without sending what it recorded" in run.terminal
    assert "Zebulon77" not in run.everything


@pytest.mark.parametrize(
    ("options", "message"),
    [
        (("--sharpit", "--sharpit-runtime-gate=other"), "cannot gate on other; supported kinds: request-input-in-sink"),
        (("--sharpit", "--sharpit-runtime-gate="), "supported kinds: request-input-in-sink"),
        (
            ("--sharpit", "--sharpit-runtime-gate=anonymous-data-reach"),
            "cannot gate on anonymous-data-reach: sharpit observes no authorization decision",
        ),
        (("--sharpit", "-osharpit_runtime_gate=other"), "cannot gate on other"),
        ((f"--sharpit-runtime-gate={SINK_KIND}",), "--sharpit-runtime-gate requires --sharpit"),
    ],
    ids=["unknown", "empty", "refused", "ini", "without sharpit"],
)
def test_a_kind_that_cannot_be_gated_is_a_usage_error_before_any_test(
    pytester: pytest.Pytester, options: tuple[str, ...], message: str
) -> None:
    pytester.makepyfile("open('ran', 'w').close()\ndef test_nothing(): pass")

    result = pytester.runpytest_inprocess(*options)

    assert result.ret == pytest.ExitCode.USAGE_ERROR
    assert message in result.stderr.str()
    assert not (pytester.path / "ran").exists()


def test_the_ini_kind_is_ignored_without_sharpit(pytester: pytest.Pytester) -> None:
    pytester.makeini("[pytest]\nsharpit_runtime_gate = other\n")
    pytester.makepyfile("def test_nothing(): pass")

    assert pytester.runpytest_inprocess().ret == 0


def test_without_the_option_no_output_mentions_the_gate(pytester: pytest.Pytester) -> None:
    pytester.makepyfile("def test_nothing(): pass")

    result = pytester.runpytest_inprocess(
        "--sharpit", "--sharpit-report=r.json", "--sharpit-junit=j.xml", "--sharpit-sarif=s.sarif"
    )

    written = [(pytester.path / name).read_text(encoding="utf-8") for name in ("r.json", "j.xml", "s.sarif")]
    assert not re.search(r"runtime.?gate(?!s)", "\n".join([result.stdout.str(), *written]), re.IGNORECASE)


def _violation(mode: str) -> dict[str, Any]:
    gate = {
        "kind": SINK_KIND, "status": "VIOLATION", "reason": "-", "affected": 2, "callSites": ["clinic:find"],
        "details": ["Request input reached a sink."],
    }  # fmt: skip
    return {
        "tool": {"version": "0"}, "mode": mode, "status": "fail", "statusReasons": ["a"], "unknownReasons": [],
        "gates": {"failOnSeverity": "HIGH"}, "advisors": [], "findings": [], "warnings": [], "runtimeGate": [gate],
    }  # fmt: skip


@pytest.mark.parametrize(("mode", "failures"), [("gate", "2"), ("report-only", "0")])
def test_a_violation_is_listed_and_does_not_fail_a_report_only_run(tmp_path: Path, mode: str, failures: str) -> None:
    report.write_junit(tmp_path / "j.xml", _violation(mode), allow_unknown=False)

    suite = ET.parse(tmp_path / "j.xml").getroot()
    assert suite.get("failures") == failures
    assert "clinic:find" in ET.tostring(suite, encoding="unicode")


@pytest.mark.parametrize("status", ["VIOLATION", "NOT_ASSESSED"])
def test_a_masked_status_is_still_a_failure_in_every_file(tmp_path: Path, status: str) -> None:
    """The files are made of a masked copy, and a declared secret can hold the name of a status."""
    data = _violation("gate")
    if status == "NOT_ASSESSED":
        data["runtimeGate"][0] |= {"status": status, "reason": "ERROR", "affected": 0, "callSites": []}
    masked = Redactor([f"x{status}x"], "runtimeGate callSites affected statusReasons unknownReasons advisors")(data)
    assert masked["runtimeGate"][0]["status"] == MASK

    report.write_junit(tmp_path / "j.xml", masked, allow_unknown=False)
    run = sarif.to_sarif(masked, report_masker())["runs"][0]

    assert ET.parse(tmp_path / "j.xml").getroot().get("failures") == "2"
    assert ("affected: 2" in (tmp_path / "j.xml").read_text(encoding="utf-8")) is (status == "VIOLATION")
    assert [result["level"] for result in run["results"]] == (["error"] if status == "VIOLATION" else [])
    assert run["invocations"][0]["executionSuccessful"] is (status == "VIOLATION")


def test_a_baseline_that_cannot_be_read_is_a_failed_execution(pytester: pytest.Pytester) -> None:
    pytester.makepyfile("def test_nothing(): pass")
    (pytester.path / "baseline.json").write_text("{", encoding="utf-8")

    pytester.runpytest_inprocess("--sharpit", "--sharpit-baseline=baseline.json", "--sharpit-sarif=s.sarif")

    log = json.loads((pytester.path / "s.sarif").read_text(encoding="utf-8"))
    invocation = log["runs"][0]["invocations"][0]
    assert invocation["executionSuccessful"] is False
    notes = [n for n in invocation["toolExecutionNotifications"] if n["descriptor"]["id"] == sarif.BASELINE_UNUSABLE]
    assert [note["level"] for note in notes] == ["error"]
    assert "--sharpit-baseline unusable" in notes[0]["message"]["text"]


def test_a_run_with_gaps_and_no_gate_stays_a_successful_execution() -> None:
    data = {**_violation("gate"), "unknownReasons": ["no SQL source attached"]}
    del data["runtimeGate"]

    log = sarif.to_sarif(data, report_masker())

    assert log["runs"][0]["invocations"][0]["executionSuccessful"] is True
