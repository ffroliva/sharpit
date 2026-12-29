"""Ordinary file and process events push a match out of the pending rows: its loss is counted, so no pass is claimed."""
# ruff: noqa: F811

from __future__ import annotations

from collections.abc import Callable
from typing import Any

import pytest
from test_runtime_gate_planted import Planted, _judge, hook, planted  # noqa: F401

from sharpit.engine.collectors.sideeffects import pending

pytestmark = [pytest.mark.needs_sqlalchemy, pytest.mark.usefixtures("no_early_sqlite")]

CAPACITY = 20
EVENTS: dict[str, Callable[[str], tuple[Any, ...]]] = {
    "files": lambda text: ("open", text, "r", 0),
    "processes": lambda text: ("subprocess.Popen", "convert", ["convert", text], None, None),
}


@pytest.mark.parametrize(
    ("carried", "status", "lost_matches"),
    [("uploads/{q}", "NOT_ASSESSED", 1), ("uploads/fixed", "PASS", 0)],
    ids=["match", "no match"],
)
@pytest.mark.parametrize("sensor", list(EVENTS))
def test_a_match_pushed_out_by_ordinary_events_never_passes(
    planted: Callable[..., Planted],
    monkeypatch: pytest.MonkeyPatch,
    sensor: str,
    carried: str,
    status: str,
    lost_matches: int,
) -> None:
    monkeypatch.setattr(pending, "MAX_PENDING", CAPACITY)
    clinic = planted()

    @clinic.app.get("/read")
    def read(q: str) -> list[Any]:
        clinic.hook.fire(*EVENTS[sensor](carried.format(q=q)))
        for number in range(CAPACITY + 5):
            clinic.hook.fire(*EVENTS[sensor](f"plain-{number}.txt"))
        return clinic.rows("SELECT id FROM owners WHERE id = :id", id=7)

    with clinic.client() as client:
        assert client.get("/read?q=zebra-crossing-77").status_code == 200
        answers = clinic.answers(client)
    lost = {entry["id"]: entry["dropped"] for entry in answers[0]["sensors"]}
    assert lost[sensor] > 0
    assert lost["security-sinks"] == lost_matches
    assert _judge(answers).status == status
