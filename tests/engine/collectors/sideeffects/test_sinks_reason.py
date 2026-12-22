"""The security-sinks coverage sentence: every case is one sentence that starts with "Checks"."""

import pytest

from sharpit.engine.collectors.sideeffects.service import _sinks_reason
from sharpit.engine.sensors.sinks.checks import GroupStatus


@pytest.mark.parametrize(
    ("processes", "files", "text"),
    [
        (
            True,
            True,
            "Checks SQL text where SQL Trace captures it and outbound URLs through audit events"
            " (urllib, http.client, urllib3, requests); expressions given to eval, exec, and compile;"
            " commands through the processes sensor;"
            " file paths through the files sensor.",
        ),
        (
            False,
            True,
            "Checks SQL text where SQL Trace captures it and outbound URLs through audit events"
            " (urllib, http.client, urllib3, requests); expressions given to eval, exec, and compile;"
            " not commands: the processes sensor is off;"
            " file paths through the files sensor.",
        ),
        (
            True,
            False,
            "Checks SQL text where SQL Trace captures it and outbound URLs through audit events"
            " (urllib, http.client, urllib3, requests); expressions given to eval, exec, and compile;"
            " commands through the processes sensor;"
            " not file paths: the files sensor is off.",
        ),
        (
            False,
            False,
            "Checks SQL text where SQL Trace captures it and outbound URLs through audit events"
            " (urllib, http.client, urllib3, requests); expressions given to eval, exec, and compile;"
            " not commands: the processes sensor is off;"
            " not file paths: the files sensor is off.",
        ),
    ],
)
def test_sinks_reason_is_one_sentence_starting_with_checks(processes: bool, files: bool, text: str) -> None:
    assert _sinks_reason(processes, files) == text


@pytest.mark.parametrize(
    ("reason", "waiting", "text"),
    [
        (None, (), "; templates given to Jinja2 as text; "),
        (None, ("jinja2.environment",), "; templates given to Jinja2 as text (waiting for jinja2.environment); "),
        ("no such function", (), "; not templates given to Jinja2 as text (no such function); "),
    ],
)
def test_the_reason_names_the_state_of_the_template_sink(
    reason: str | None, waiting: tuple[str, ...], text: str
) -> None:
    sink = GroupStatus("templates given to Jinja2 as text", reason, waiting, 0, 0, 0)
    assert text in _sinks_reason(True, True, (sink,))
