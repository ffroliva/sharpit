"""Requests that adaptive sampling left out, in the counts of Side Effects and before the runtime gate.

The application, its sampler and its two tools are the installed ones; only the process audit hook is a recorder.
"""
# ruff: noqa: F811

from __future__ import annotations

from collections.abc import Callable
from typing import Any

import pytest
from fastapi.testclient import TestClient
from test_runtime_gate_planted import API, Planted, _judge, hook, planted  # noqa: F401

from sharpit.engine.testsession.runtime_gate import GateResult

pytestmark = [pytest.mark.needs_sqlalchemy, pytest.mark.usefixtures("no_early_sqlite")]

SAMPLED = {
    "runtime_journal_sampling_enabled": True,
    "runtime_journal_sampling_threshold_per_second": 1,
    "runtime_journal_sampling_target_per_second": 1,
    "runtime_journal_sampling_per_route_floor_per_second": 0,
}
BURST = 20  # far above the threshold, on a slow machine too


def _client(clinic: Planted) -> TestClient:
    """The application with a route whose only sink text, an expression, is checked for a sampled request only."""

    @clinic.app.get("/rule")
    def rule(name: str) -> list[Any]:
        clinic.hook.fire("compile", b"1 + 1", "<string>")
        return clinic.rows("SELECT id FROM owners WHERE name LIKE :name", name=f"%{name}%")

    @clinic.app.get("/plain")
    def plain() -> str:
        return "no text reaches a sink"

    return TestClient(
        clinic.app, base_url="http://localhost", client=("127.0.0.1", 50000), raise_server_exceptions=False
    )


def _burst(client: TestClient, path: str = "/rule?name=Davis") -> None:
    assert {client.get(path).status_code for _ in range(BURST)} == {200}


def _not_sampled(client: TestClient) -> int | None:
    answer = client.get(f"{API}/side-effects")
    assert answer.status_code == 200
    return answer.json()["requestsNotSampled"]


def _lane(clinic: Planted) -> Any:
    return clinic.handle.context.capture.sensors


def _clear(clinic: Planted, _client: TestClient) -> None:
    effects = clinic.handle.context.capture.side_effects
    assert effects is not None
    effects.clear_recording()


def _files_off(clinic: Planted, client: TestClient) -> None:
    _lane(clinic).switch("files", False)
    assert client.get("/plain").status_code == 200
    _lane(clinic).switch("files", True)


def _sinks_off(clinic: Planted, _client: TestClient) -> None:
    _lane(clinic).switch("security-sinks", False)
    _lane(clinic).switch("security-sinks", True)


def _capture_off(clinic: Planted, client: TestClient) -> None:
    _lane(clinic).detach()
    _lane(clinic).request_missed()
    _lane(clinic).attach()


@pytest.mark.parametrize("event", [_clear, _files_off])
def test_the_count_stays_known_when_the_sinks_sensor_missed_nothing(
    planted: Callable[..., Planted], event: Callable[[Planted, TestClient], None]
) -> None:
    clinic = planted(**SAMPLED)
    with _client(clinic) as client:
        _burst(client)
        before = _not_sampled(client)
        event(clinic, client)
        after = _not_sampled(client)
    assert _lane(clinic).gaps["interrupted"] == 1
    assert before is not None
    assert before > 0
    assert after == before


@pytest.mark.parametrize("event", [_sinks_off, _capture_off])
def test_the_count_is_unknown_after_the_sinks_sensor_was_off(
    planted: Callable[..., Planted], event: Callable[[Planted, TestClient], None]
) -> None:
    clinic = planted(**SAMPLED)
    with _client(clinic) as client:
        _burst(client)
        event(clinic, client)
        assert _not_sampled(client) is None


def test_a_request_left_out_without_a_skipped_check_is_a_known_zero(planted: Callable[..., Planted]) -> None:
    clinic = planted(**SAMPLED)
    with _client(clinic) as client:
        _burst(client, "/plain")
        journal = clinic.handle.context.capture.journal
        assert journal is not None
        assert journal.sampler is not None
        assert journal.sampler.unsampled > 0
        assert _not_sampled(client) == 0


# --- the gate ---------------------------------------------------------------------------------------------------------

SWITCH = "set SHARPIT_RUNTIME_JOURNAL_SAMPLING_ENABLED=false."


def _told(result: GateResult) -> list[str]:
    """The sentences of the result that say what to do about the sampling."""
    return [line for line in result.details if line.endswith(SWITCH)]


@pytest.mark.parametrize("options", [{}, {"runtime_journal_sampling_enabled": True}], ids=["off", "on, none left out"])
def test_the_gate_passes_when_the_sampling_left_no_request_out(
    planted: Callable[..., Planted], options: dict[str, Any]
) -> None:
    clinic = planted(**options)
    with _client(clinic) as client:
        _burst(client)
        answers = clinic.answers(client)
    assert answers[0].get("requestsNotSampled", "no such key") == 0
    result = _judge(answers)
    assert (result.status, result.reason) == ("PASS", "-"), result.details


def test_the_gate_says_what_to_do_about_requests_that_the_sampling_left_out(planted: Callable[..., Planted]) -> None:
    clinic = planted(**SAMPLED)
    with _client(clinic) as client:
        _burst(client)
        answers = clinic.answers(client)
    result = _judge(answers)
    assert (result.status, result.reason) == ("NOT_ASSESSED", "PARTIAL_CAPTURE")
    left_out = answers[0].get("requestsNotSampled", 0)
    assert left_out > 0
    assert _told(result) == [
        f"requestsNotSampled: {left_out} requests that the request sampling did not select were not checked in full;"
        f" {SWITCH}"
    ]


def test_the_gate_says_what_to_do_when_the_number_left_out_is_unknown(planted: Callable[..., Planted]) -> None:
    clinic = planted(**SAMPLED)
    with _client(clinic) as client:
        _burst(client, "/plain")
        _sinks_off(clinic, client)
        answers = clinic.answers(client)
    result = _judge(answers)
    assert (result.status, result.reason) == ("NOT_ASSESSED", "PARTIAL_CAPTURE")
    (told,) = _told(result) or ["nothing"]
    assert told.startswith("samplingUnknown: ")
    assert answers[0].get("requestsNotSampled", "no such key") is None
