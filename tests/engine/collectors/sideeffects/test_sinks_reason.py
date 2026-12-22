"""The security-sinks coverage sentence: every case is one sentence that starts with "Checks"."""

import pytest

from sharpit.engine.collectors.sideeffects.service import _sinks_reason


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
