"""What the runtime gate reads of the applications of a session: real installs, one judgment.

Only the process audit hook is a recorder: a hook that is added to the test process cannot be removed.
"""

from __future__ import annotations

import gc
import json
import weakref
from collections.abc import Callable, Iterator
from pathlib import Path
from typing import Any, get_args

import pytest
import sqlalchemy as sa
from fastapi.testclient import TestClient

from fastapi import FastAPI
from sharpit import install
from sharpit.engine.capture.activity import clear_recording
from sharpit.engine.sources import dispatch
from sharpit.engine.testsession.gate_apps import NOTES, judge_session
from sharpit.engine.testsession.redact import Redactor
from sharpit.engine.testsession.runtime_gate import COUNTS, SINK_KIND, GateResult, Reason
from sharpit.engine.testsession.sink import TestSessionSink
from sharpit.fastapi.handle import SharpitHandle

pytestmark = [pytest.mark.needs_sqlalchemy, pytest.mark.usefixtures("no_early_sqlite")]

SENSORS = {
    "agent_sensors": ("processes", "files", "security-sinks"),
    "agent_security_sinks_request_values": True,
}
OFF = {"enabled": False}
CLEAN, INJECTED = "/bound/Davis", "/injected/Davis"
COUNTED = sorted(COUNTS)  # the order a process sends the counts in


def with_count(sent: dict[str, Any], name: str, count: int) -> dict[str, Any]:
    """What a process sent, with another number for one count."""
    counts = [count if at == name else given for at, given in zip(COUNTED, sent["evidence"]["counts"], strict=True)]
    return {**sent, "evidence": {**sent["evidence"], "counts": counts}}


class Session:
    """A test session that asked for the gate, and the applications it runs."""

    def __init__(self, tmp_path: Path) -> None:
        self.tmp_path = tmp_path
        self.handles: list[SharpitHandle] = []
        self.engines: list[sa.Engine] = []
        self.sink = TestSessionSink("master")

    def begin(self) -> None:
        self.sink = TestSessionSink("master", runtime_gate=True)
        dispatch.set_session_sink(self.sink)

    def app(self, **options: Any) -> FastAPI:
        app = self.plain()
        settings = {"enabled": "ON", "show_banner": False, "config_scan": False, "state_dir": str(self.tmp_path / "s")}
        self.handles.append(install(app, **{**settings, **SENSORS, **options}))
        return app

    def plain(self) -> FastAPI:
        app = FastAPI()
        engine = sa.create_engine(f"sqlite:///{self.tmp_path / 'clinic.db'}")
        self.engines.append(engine)

        @app.get("/bound/{name}")
        def bound(name: str) -> list[Any]:
            with engine.connect() as connection:
                return [list(row) for row in connection.execute(sa.text("SELECT :name"), {"name": name})]

        @app.get("/injected/{name}")
        def injected(name: str) -> list[Any]:
            with engine.connect() as connection:
                return [list(row) for row in connection.execute(sa.text(f"SELECT '{name}'"))]

        return app

    def client(self, app: FastAPI) -> TestClient:
        return TestClient(app, base_url="http://localhost", client=("127.0.0.1", 50000))

    def run(self, app: FastAPI, *paths: str) -> None:
        with self.client(app) as client:
            for path in paths:
                assert client.get(path).status_code == 200

    def sent(self) -> dict[str, Any]:
        """What a worker sends, after the JSON of xdist's channel."""
        assert self.sink.runtime_gate is not None
        return json.loads(json.dumps(self.sink.runtime_gate.facts()))

    def count(self, name: str) -> int:
        return self.sent()["evidence"]["counts"][COUNTED.index(name)]

    def result(self, *others: object, missing: int = 0) -> GateResult:
        return judge_session([SINK_KIND], [self.sent(), *others], missing)[0]


@pytest.fixture
def session(tmp_path: Path, recorded_audit_hook: list[Any]) -> Iterator[Session]:
    dispatch.clear_contexts()
    session = Session(tmp_path)
    yield session
    dispatch.set_session_sink(None)
    for handle in session.handles:
        handle.uninstall_capture()
    for engine in session.engines:
        engine.dispose()


@pytest.fixture
def running(session: Session) -> Session:
    session.begin()
    return session


def test_the_reports_are_read_before_the_lifespan_ends(running: Session) -> None:
    running.run(running.app(), CLEAN)

    assert running.result().status == "PASS"


def test_an_application_started_twice_is_counted_once(running: Session) -> None:
    app = running.app()
    running.run(app, CLEAN)
    running.run(app, CLEAN)

    assert running.count("requests") == 2
    assert running.result().status == "PASS"


def test_the_applications_of_a_session_are_added(running: Session) -> None:
    running.run(running.app(), CLEAN)
    running.run(running.app(), CLEAN, CLEAN)

    assert running.count("requests") == 3


def test_an_application_without_a_lifespan_is_read_at_the_end(running: Session) -> None:
    assert running.client(running.app()).get(CLEAN).status_code == 200

    assert running.result().status == "PASS"


def test_an_application_that_runs_again_at_the_end_is_read_then(running: Session) -> None:
    app = running.app()
    running.run(app, CLEAN)
    with running.client(app) as client:
        client.get(INJECTED)

        assert running.result().status == "VIOLATION"


def test_a_session_without_an_application_is_not_assessed(running: Session) -> None:
    result = running.result()

    assert (result.status, result.reason) == ("NOT_ASSESSED", "NO_REQUESTS")
    assert NOTES["noApplication"] in result.details


@pytest.mark.parametrize(
    ("options", "reason", "setting"),
    [
        ({"enabled": "OFF"}, "UNAVAILABLE", "SHARPIT_ENABLED=ON"),
        ({"agent_sensors": ("processes", "files")}, "SENSOR_NOT_RECORDING", "SHARPIT_AGENT_SENSORS="),
        ({"agent_sensors": ()}, "UNAVAILABLE", "SHARPIT_AGENT_SENSORS="),
        ({"agent_security_sinks_request_values": False}, "REQUEST_VALUES_OFF", "_SINKS_REQUEST_VALUES=true"),
        ({"runtime_journal_enabled": False}, "UNAVAILABLE", "SHARPIT_RUNTIME_JOURNAL_ENABLED"),
        ({"panels": {"side-effects": OFF}}, "UNAVAILABLE", "SHARPIT_PANELS_SIDE_EFFECTS_ENABLED"),
        ({"panels": {"runtime-insights": OFF}}, "UNAVAILABLE", "SHARPIT_PANELS_RUNTIME_INSIGHTS_ENABLED"),
    ],
    ids=["sharpit", "sinks", "every sensor", "request values", "journal", "side effects", "insights"],
)
def test_what_is_switched_off_is_not_assessed_and_names_the_setting(
    running: Session, options: dict[str, Any], reason: str, setting: str
) -> None:
    running.run(running.app(), CLEAN)  # an application that passes does not hide it
    running.run(running.app(**options), CLEAN)

    result = running.result()

    assert (result.status, result.reason) == ("NOT_ASSESSED", reason)
    assert setting in "\n".join(result.details)


def test_an_application_uninstalled_before_the_end_is_not_assessed(running: Session) -> None:
    app = running.app()
    running.run(app, CLEAN)
    running.handles[0].uninstall_capture()

    result = running.result()

    assert (result.status, result.reason) == ("NOT_ASSESSED", "PARTIAL_CAPTURE")
    assert NOTES["uninstalled"] in result.details


def test_a_violation_in_one_application_is_enough(running: Session) -> None:
    running.run(running.app(), CLEAN)
    running.run(running.app(), INJECTED)
    running.run(running.app(enabled="OFF"), CLEAN)

    result = running.result()

    assert (result.status, result.affected) == ("VIOLATION", 1)
    assert [site.rpartition(".")[2] for site in result.call_sites] == ["injected"]


def test_a_violation_outlives_a_clear(running: Session) -> None:
    app = running.app()
    running.run(app, INJECTED)
    clear_recording(running.handles[0].context, True)
    running.run(app, CLEAN)

    assert running.result().status == "VIOLATION"


def test_a_clear_during_the_session_is_not_assessed(running: Session) -> None:
    app = running.app()
    with running.client(app) as client:
        client.get(CLEAN)
        clear_recording(running.handles[0].context, True)
        client.get(CLEAN)

    result = running.result()

    assert (result.status, result.reason) == ("NOT_ASSESSED", "PARTIAL_CAPTURE")


def test_evidence_of_before_the_session_is_not_assessed(session: Session) -> None:
    app = session.app()
    with session.client(app) as client:
        client.get(CLEAN)
        session.begin()
        client.get(CLEAN)

    result = session.result()

    assert (result.status, result.reason) == ("NOT_ASSESSED", "PREEXISTING_EVIDENCE")


def test_an_application_installed_before_the_session_without_a_request_passes(session: Session) -> None:
    app = session.app()
    with session.client(app) as client:
        session.begin()
        client.get(CLEAN)

    assert session.result().status == "PASS"


def test_an_application_that_starts_after_its_requests_of_before_is_not_assessed(session: Session) -> None:
    app = session.app()
    session.run(app, CLEAN)
    session.begin()
    session.run(app, CLEAN)

    assert session.result().reason == "PREEXISTING_EVIDENCE"


@pytest.mark.parametrize(
    ("options", "reason", "note"),
    [
        ({"enabled": "OFF"}, "UNAVAILABLE", "disabled"),
        ({"sql_trace_enabled": False}, "PARTIAL_CAPTURE", None),
        ({"sql_trace_enabled": False, "agent_sensors": ()}, "UNAVAILABLE", "unavailable"),
    ],
    ids=["sharpit off", "SQL trace off", "SQL trace and sensors off"],
)
def test_an_application_of_before_that_routes_no_sql_is_seen(
    session: Session, options: dict[str, Any], reason: str, note: str | None
) -> None:
    """It has no lifespan, so nothing tells of it once the session has begun."""
    earlier = session.app(**options)
    session.begin()
    session.client(earlier).get(INJECTED)
    session.run(session.app(), CLEAN)  # an application that passes does not hide it

    result = session.result()

    assert (result.status, result.reason) == ("NOT_ASSESSED", reason)
    assert note is None or NOTES[note] in result.details
    assert NOTES["installedAtStart"] not in result.details


@pytest.mark.parametrize(
    ("options", "path", "status"),
    [({}, CLEAN, "NOT_ASSESSED"), ({}, INJECTED, "VIOLATION"), ({"enabled": "OFF"}, INJECTED, "NOT_ASSESSED")],
    ids=["compared", "violation", "sharpit off"],
)
def test_an_application_installed_while_the_gate_starts_is_not_passed_over(
    session: Session, options: dict[str, Any], path: str, status: str
) -> None:
    """Another thread installs it after the gate looked at the register and before an install tells the gate."""
    sink = TestSessionSink("master", runtime_gate=True)
    between = session.app(**options)
    dispatch.set_session_sink(sink)
    session.sink = sink
    session.client(between).get(path)
    session.run(session.app(), CLEAN)  # an application that passes does not hide it

    result, again = session.result(), session.result()

    assert result.status == status
    assert NOTES["installedAtStart"] in result.details
    assert again == result


def test_an_application_installed_while_the_gate_starts_and_gone_at_the_end_is_not_passed_over(
    session: Session,
) -> None:
    """Only one with sharpit off can be gone: the capture of another holds its context."""
    sink = TestSessionSink("master", runtime_gate=True)
    between = FastAPI()
    install(between, enabled="OFF", show_banner=False)
    dispatch.set_session_sink(sink)
    session.sink = sink
    session.client(between).get("/")
    gone = weakref.ref(between)
    del between
    gc.collect()
    session.run(session.app(), CLEAN)  # an application that passes does not hide it

    result = session.result()

    assert gone() is None
    assert result.status == "NOT_ASSESSED"


def test_an_application_whose_capture_ended_before_the_session_is_not_assessed(session: Session) -> None:
    session.run(session.app(), CLEAN)
    session.begin()
    session.run(session.app(), CLEAN)

    result = session.result()

    assert (result.status, result.reason) == ("NOT_ASSESSED", "PARTIAL_CAPTURE")
    assert NOTES["ended"] in result.details


def test_an_application_that_ended_without_a_request_and_starts_in_the_session_passes(session: Session) -> None:
    app = session.app()
    session.run(app)
    session.begin()
    session.run(app, CLEAN)

    assert session.result().status == "PASS"


def test_a_pass_names_that_an_application_without_sharpit_is_not_seen(running: Session) -> None:
    plain = running.plain()
    assert running.client(plain).get(INJECTED).json() == [["Davis"]]
    running.run(running.app(), CLEAN)

    result = running.result()

    assert result.status == "PASS"
    assert "Limit applications-without-sharpit" in [detail.partition(":")[0] for detail in result.details]


def test_an_installation_keeps_no_application_alive() -> None:
    app = FastAPI()
    install(app, enabled="OFF", show_banner=False)
    known = weakref.ref(app)
    del app
    gc.collect()

    assert known() is None


def test_a_request_after_the_lifespan_is_not_assessed(running: Session) -> None:
    app = running.app()
    running.run(app, CLEAN)
    running.client(app).get(INJECTED)

    result = running.result()

    assert (result.status, result.reason) == ("NOT_ASSESSED", "PARTIAL_CAPTURE")


def test_another_session_in_the_same_process_is_not_assessed(running: Session) -> None:
    running.run(running.app(), CLEAN)
    dispatch.set_session_sink(TestSessionSink("nested"))
    running.app()  # one of the other session

    result = running.result()

    assert result.status == "NOT_ASSESSED"
    assert NOTES["captureStopped"] in result.details
    assert NOTES["installedAtStart"] not in result.details


def test_a_report_that_cannot_be_read_is_an_error_and_not_one_of_the_host(
    running: Session, monkeypatch: pytest.MonkeyPatch
) -> None:
    app = running.app()

    def broken(*_args: object) -> object:
        raise RuntimeError("Davis")

    monkeypatch.setattr(running.handles[0].context.capture.side_effects, "agent_report", broken)
    running.run(app, CLEAN)  # the shutdown of the application is not disturbed

    result = running.result()

    assert (result.status, result.reason) == ("NOT_ASSESSED", "ERROR")
    assert "Davis" not in json.dumps(running.sent())


def test_a_worker_without_an_application_does_not_block(running: Session) -> None:
    running.run(running.app(), CLEAN)

    assert running.result({"evidence": None, "notes": []}).status == "PASS"


def test_a_missing_worker_is_an_error(running: Session) -> None:
    running.run(running.app(), CLEAN)

    result = running.result(missing=1)

    assert (result.status, result.reason) == ("NOT_ASSESSED", "ERROR")
    assert NOTES["workerMissing"] in result.details


@pytest.mark.parametrize(
    "sent",
    [
        None,
        [],
        {},
        {"evidence": {}},
        {"evidence": {"callSites": [], "gaps": [], "counts": [1]}, "notes": []},
        {"evidence": {"callSites": [], "gaps": [], "counts": None}, "notes": []},
        {"evidence": {"callSites": [], "gaps": [], "counts": [None] * len(COUNTS)}, "notes": []},
    ],
)
def test_a_worker_that_sends_no_evidence_blocks(running: Session, sent: object) -> None:
    running.run(running.app(), CLEAN)

    assert running.result(sent).reason == "ERROR"


def test_the_counts_of_the_workers_are_added_before_the_judgment(running: Session) -> None:
    running.run(running.app(), CLEAN)
    clean = running.sent()
    without_sql = with_count(clean, "sqlChecks", 0)

    assert judge_session([SINK_KIND], [without_sql], 0)[0].reason == "NO_SINK_CHECKS"
    assert judge_session([SINK_KIND], [without_sql, clean], 0)[0].status == "PASS"


def test_a_sink_beside_the_swallowed_exception_gate_names_that_gate(running: Session) -> None:
    running.run(running.app(), CLEAN)
    result = judge_session([SINK_KIND], [with_count(running.sent(), "sinksOff", 1)], 0)[0]

    assert (result.status, result.reason) == ("NOT_ASSESSED", "PARTIAL_CAPTURE")
    assert NOTES["sinksOff"] in result.details


@pytest.mark.parametrize("position", [-1, 1000, "ERROR", True, None])
@pytest.mark.parametrize("field", ["gaps", "notes"])
def test_a_position_that_names_nothing_is_an_error(running: Session, field: str, position: object) -> None:
    """Negative positions and booleans are an index of a Python list too."""
    running.run(running.app(), CLEAN)
    clean = running.sent()
    sent = {**clean, "notes": [position]}
    if field == "gaps":
        sent = {**clean, "evidence": {**clean["evidence"], "gaps": [position]}}

    assert judge_session([SINK_KIND], [sent], 0)[0].reason == "ERROR"


def test_masking_what_a_process_sends_does_not_change_the_verdict(running: Session) -> None:
    """Every name of the closed lists is a declared secret here, and so is the call site."""
    names = [*COUNTS, *get_args(Reason.__value__), *NOTES, "injected"]
    masked = Redactor((f"x{name}x" for name in names), "evidence callSites")
    running.run(running.app(), CLEAN)
    passed = masked(running.sent())
    running.run(running.app(enabled="OFF"), CLEAN)
    off = masked(running.sent())
    running.run(running.app(), INJECTED)
    violated = masked(running.sent())

    results = [judge_session([SINK_KIND], [sent], 0)[0] for sent in (passed, off, violated)]

    assert [result.status for result in results] == ["PASS", "NOT_ASSESSED", "VIOLATION"]
    assert results[1].reason == "UNAVAILABLE"
    assert NOTES["disabled"] in results[1].details
    assert results[2].affected == 1
    assert "injected" not in json.dumps(violated)


def test_no_value_and_no_statement_is_sent(running: Session) -> None:
    running.run(running.app(), INJECTED)

    sent = json.dumps(running.sent())

    assert "Davis" not in sent
    assert "SELECT" not in sent


@pytest.mark.parametrize("asked", [False, True])
def test_the_gate_costs_a_request_nothing(
    session: Session, monkeypatch: pytest.MonkeyPatch, asked: bool, *, requests: int = 5
) -> None:
    session.sink = TestSessionSink("master", runtime_gate=asked)
    dispatch.set_session_sink(session.sink)
    looked: list[object] = []
    look: Callable[[], object] = dispatch.runtime_gate
    monkeypatch.setattr(dispatch, "runtime_gate", lambda: looked.append(1) or look())
    with session.client(session.app()) as client:
        client.get(CLEAN)
        before = len(looked)
        for _ in range(requests):
            client.get(CLEAN)

        assert len(looked) == before


def test_a_session_without_the_gate_keeps_and_sends_nothing(session: Session) -> None:
    dispatch.set_session_sink(session.sink)
    session.run(session.app(), CLEAN)

    assert session.sink.runtime_gate is None
    assert "runtimeGate" not in session.sink.facts.to_json()
