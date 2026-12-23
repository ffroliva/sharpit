"""What the security playbook, the report, SECURITY.md and the deviation rows say of request-value matching."""

from __future__ import annotations

from pathlib import Path

import pytest

from sharpit.engine.collectors.sideeffects.agent_report import REQUEST_VALUE_KEYS
from sharpit.engine.collectors.sideeffects.service import SideEffectsService, _sinks_reason

ROOT = Path(__file__).resolve().parents[2]
PLAYBOOKS = [
    ROOT / skill / "references" / "playbooks" / "security-review.md"
    for skill in ("skills/sharpit", "plugins/sharpit/skills/sharpit")
]
FRAGMENTS = ROOT / "docs" / "reference" / "matrix-updates"
NOT_WATCHED = _sinks_reason(processes=True, files=False).rsplit("; ", 1)[1].removesuffix(".")


def _prose(path: Path) -> str:
    return " ".join(path.read_text(encoding="utf-8").split())


@pytest.mark.parametrize("path", PLAYBOOKS, ids=["skill", "plugin"])
@pytest.mark.parametrize(
    "said",
    [
        f"`{NOT_WATCHED}`",
        "`processes` (commands) and `files` (file paths) must have the `state` `recording`",
        "`get_sql_traces` lists the statement",
        "The request that first imports Jinja2, `httpx`, `httpx2`, or `aiohttp` is not checked",
    ],
)
def test_the_playbook_ties_an_empty_report_to_the_sensor_that_watched_the_sink(path: Path, said: str) -> None:
    assert said in _prose(path)


def test_the_report_says_that_the_request_importing_jinja2_is_not_checked() -> None:
    sinks = next(line for line in SideEffectsService(None).limitations() if line.startswith("Security sinks: "))
    assert "from the first request after its import (the request that imports it is not checked)" in sinks


def test_security_md_says_that_a_value_a_client_rewrites_is_shown() -> None:
    assert "`token=../Geheim` is sent as `/Geheim/`" in _prose(ROOT / "SECURITY.md")


def test_the_deviation_row_says_what_a_held_credential_takes_from_another_parameter() -> None:
    rows = (FRAGMENTS / "0.13.0-request-values.tsv").read_text(encoding="utf-8").splitlines()
    row = next(row for row in rows if row.startswith("security-sinks:credential-names-held\t"))
    assert "q after 32 other token values is not held" in row


def test_no_deviation_row_names_a_figure_of_the_report_as_missing() -> None:
    rows = [row for path in FRAGMENTS.glob("*.tsv") for row in path.read_text(encoding="utf-8").splitlines()]
    assert [row for row in rows if any(f"not a {key} field" in row for key in REQUEST_VALUE_KEYS)] == []
