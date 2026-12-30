"""What the wrap of an HTTP client adds to one call of the host."""

from __future__ import annotations

import time
from collections.abc import Callable, Iterator
from types import SimpleNamespace
from typing import Any

import pytest
from tests.overhead import check_budget, paired

from fastapi import FastAPI
from sharpit import install
from sharpit.engine.capture import outbound

US = 1e-6
RECORDED_BUDGET = 75 * US
PASSED_BUDGET = 1 * US  # another tool keeps our wrapper in place after an uninstall
ROUNDS, TIMES = 101, 100


@pytest.fixture
def journal(monkeypatch: pytest.MonkeyPatch) -> Iterator[Any]:
    monkeypatch.setattr(outbound, "_refs", ())
    handle = install(FastAPI(), enabled="ON", show_banner=False, config_scan=False)
    yield handle.context.capture.journal
    handle.uninstall_capture()


def _send(_session: object, _request: object) -> object:
    return ANSWER


ANSWER = SimpleNamespace(status_code=200)
REQUEST = SimpleNamespace(method="GET", url="https://api.example.test/v1/users/42/orders?page=2")
CLIENT = next(client for client in outbound._CLIENTS if client.label == "requests")


def _timed(call: Callable[[object, object], object]) -> Callable[[], float]:
    session = object()

    def _round() -> float:
        started = time.perf_counter()
        for _ in range(TIMES):
            call(session, REQUEST)
        return (time.perf_counter() - started) / TIMES

    return _round


def test_a_recorded_call_costs_little(journal: Any) -> None:
    result = paired(_timed(_send), _timed(outbound._sync(CLIENT, _send)), ROUNDS)
    status = journal.status()
    assert status["retainedEvents"] + status["evictedEvents"] >= ROUNDS * TIMES
    check_budget("outbound HTTP call, recorded", result, RECORDED_BUDGET, "us", US)


def test_a_call_after_the_last_uninstall_costs_almost_nothing(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(outbound, "_refs", ())
    result = paired(_timed(_send), _timed(outbound._sync(CLIENT, _send)), ROUNDS)
    check_budget("outbound HTTP call, no recorder", result, PASSED_BUDGET, "us", US)
