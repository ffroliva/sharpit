"""What the security playbook, the report, SECURITY.md and the deviation rows say of request-value matching."""

from __future__ import annotations

from pathlib import Path

import pytest

from sharpit.engine.collectors.sideeffects.agent_report import REQUEST_VALUE_KEYS
from sharpit.engine.collectors.sideeffects.service import SideEffectsService, _sinks_reason, holder_line

ROOT = Path(__file__).resolve().parents[2]
PLAYBOOKS = [
    ROOT / skill / "references" / "playbooks" / "security-review.md"
    for skill in ("skills/sharpit", "plugins/sharpit/skills/sharpit")
]
SECURITY = ROOT / "SECURITY.md"
DECISION = ROOT / "docs" / "decisions" / "003-request-values-in-memory.md"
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
        "A value shorter than 4 characters is never matched, and only `requestValuesTooShort` counts it",
        "`requestValueSqlChecks` must be above 0",
        "`requestValueGaps` must be empty",
    ],
)
def test_the_playbook_ties_an_empty_report_to_the_sensor_that_watched_the_sink(path: Path, said: str) -> None:
    assert said in _prose(path)


def test_the_report_says_that_the_request_importing_jinja2_is_not_checked() -> None:
    sinks = next(line for line in SideEffectsService(None).limitations() if line.startswith("Security sinks: "))
    assert "from the first request after its import (the request that imports it is not checked)" in sinks


@pytest.mark.parametrize(
    ("path", "said"),
    [
        (SECURITY, "leaves out a value that was not read at all"),
        (SECURITY, "A process, file, SQL or outbound URL row can show a credential's value that was not held"),
        (SECURITY, "not looked for in the program name of a process or command row"),
        (SECURITY, "whether the URL was given as text or as an `httpx.URL` object"),
        (DECISION, "is in `requestValueChecksSkipped` and not in the count of credentials"),
        (DECISION, "A value shorter than 4 characters is counted in `requestValuesTooShort`"),
        (DECISION, "again when the sensor is switched off and on during its request"),
    ],
    ids=["not read", "rows", "program name", "rewritten URL", "which count", "short value", "counted again"],
)
def test_the_documents_name_what_matching_and_redaction_leave_out(path: Path, said: str) -> None:
    assert said in _prose(path)


def test_the_report_names_every_row_that_can_show_a_credential_value_not_held() -> None:
    sinks = next(line for line in SideEffectsService(None).limitations() if line.startswith("Security sinks: "))
    shown = "can be shown in a process, file, SQL, or outbound URL row"
    assert shown in sinks
    assert shown in holder_line({"credentialsNotHeld": 1})


def test_the_deviation_row_says_what_a_held_credential_takes_from_another_parameter() -> None:
    rows = (FRAGMENTS / "0.13.0-request-values.tsv").read_text(encoding="utf-8").splitlines()
    row = next(row for row in rows if row.startswith("security-sinks:credential-names-held\t"))
    assert "q after 32 other token values is not held" in row
    assert "not redacted either" not in row


def test_no_deviation_row_names_a_figure_of_the_report_as_missing() -> None:
    rows = [row for path in FRAGMENTS.glob("*.tsv") for row in path.read_text(encoding="utf-8").splitlines()]
    assert [row for row in rows if any(f"not a {key} field" in row for key in REQUEST_VALUE_KEYS)] == []
