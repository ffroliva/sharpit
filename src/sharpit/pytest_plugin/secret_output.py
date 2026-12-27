"""Declared made-up secrets (``sharpit_canaries``): the search for them in the output pytest captured of a test, and
the one boundary that takes them out of everything the plugin writes or sends (``shown``, ``usage_error``)."""

from __future__ import annotations

import re
from collections.abc import Iterable
from pathlib import Path
from typing import Any

import pytest

from sharpit.engine.advisors.registry import ADVISORS
from sharpit.engine.sources import sqlite
from sharpit.engine.testsession import baseline, gates, outcome, redact, sink
from sharpit.engine.testsession.facts import SessionFacts
from sharpit.engine.testsession.redact import Redactor

INI = "sharpit_canaries"
MIN_LENGTH = 12  # a shorter value would match ordinary output by accident


def parse_canaries(lines: Iterable[str]) -> tuple[tuple[str, str], ...]:
    """``label=value`` lines. An error names the line only: a secret that holds "=" can end up in the label."""
    found: dict[str, str] = {}
    for number, line in enumerate(lines, 1):
        label, _, value = (part.strip() for part in line.partition("="))
        if not re.fullmatch(r"[\w.-]+", label) or not value:  # the report masks text such as "bearer token"
            raise ValueError(
                f"{INI}: line {number} is not label=value, with a label of letters, digits, '.', '_' or '-'"
            )
        if len(value) < MIN_LENGTH:
            raise ValueError(f"{INI}: the value on line {number} needs at least {MIN_LENGTH} characters")
        if re.search(r"\s[#;]", value) or re.search(r"[^ -~]|[\"'\\]", value):
            raise ValueError(
                f"{INI}: line {number} has a comment, a quote, a backslash or a non-ASCII character in the value;"
                " output can write these differently"
            )
        if label in found:
            raise ValueError(f"{INI}: the label on line {number} is declared twice")
        found[label] = value
    return tuple(found.items())


def leaks(report: Any, canaries: tuple[tuple[str, str], ...], start: int = 0) -> list[tuple[str, str]]:
    """``(label, sink)`` of each declared value in the captured output, which includes the setup's; never the value.

    A rerun's report repeats the sections of the attempts before it: ``start`` skips them."""
    # pytest names a section "Captured <stdout|stderr|log> <phase>"
    return sorted(
        {
            (label, name.split()[1])
            for name, text in report.sections[start:]
            if name.startswith("Captured ")
            for label, value in canaries
            if value in text
        }
    )


# keys of the worker payload and of an advisor's evidence that are read back; the report's own are in its schema
_KEYS = (
    "completed allowSwallowed allowUnboundedRead unboundedReadFactor unrelaxed exceptionGroups relationshipLoads "
    "relationshipOf relationshipSites swallowed unboundedReads statementSites secretOutputs location identity "
    "programmingError legacyLocation testDouble statement template pageSize hasLimit exchanges incomplete unobservable "
    "notFound overflow topUnattributed unattributedExceptions untracedDrivers engineDrivers preexisting aliases "
    "advisorRuns exceptionsSourceOk sqliteSeen httpUnassociated deselected selection uncollected interrupted snapshot "
    "coverageComplete limitations autodetect detectedFrom detectedBy unbounded-read swallowed-exceptions pytest-plugin"
)


def redactor(canaries: tuple[tuple[str, str], ...]) -> Redactor | None:
    """The boundary's function for this run, or None when nothing is declared."""
    if not canaries:
        return None
    own = (
        Path(redact.__file__).with_name("report.schema.json").read_text(encoding="utf-8"),
        _KEYS,
        *(label for label, _ in canaries),
        *(f"{gates.ADVISOR}:{gate}:" for gate in gates.GATE_IDS),
        *(spec.id for spec in ADVISORS),
        *outcome.DRIVER_DIALECTS,
        *(sqlite.EARLY_CONNECTIONS, sqlite.COUNT_FAILED, sqlite.FACTORY_PASSED_THROUGH),
        *(gates.DECLARED_PREFIX, gates.TEST_DOUBLE_NOTE, sink.HOOK_FAILURE_WARNING),
    )
    return Redactor((value for _, value in canaries), "\n".join(own))


def shown(state: Any, value: Any) -> Any:
    """``value``, any nested structure, as the plugin may write or send it: every exit calls this."""
    return value if state.redact is None else state.redact(value)


def usage_error(text: str, canaries: tuple[tuple[str, str], ...]) -> pytest.UsageError:
    redact_text = redactor(canaries)
    return pytest.UsageError(text if redact_text is None else redact_text(text))


def keep_identities(state: Any, facts: SessionFacts) -> None:
    """Before masked facts are sent: record what tells apart two tests, or two configured routes, that mask alike."""
    if state.redact is None:
        return
    for test in facts.tests:
        baseline.keep_identity(test)
    rename_http(state, facts, back=False)


def rename_http(state: Any, facts: SessionFacts, *, back: bool) -> None:
    """Send a configured method, route or header that masking would change as its digest, and read it back."""
    if state.redact is None:
        return
    expected = (*state.options.http_required_headers, *state.options.http_expected_statuses)
    names = {
        text: baseline.owner_of(text) or ""
        for expectation in expected
        for text in expectation
        if isinstance(text, str) and shown(state, text) != text
    }
    if back:
        names = {digest: text for text, digest in names.items()}
    for test in facts.tests:
        test.http = test.http.renamed(names)
    facts.http_unassociated = facts.http_unassociated.renamed(names)
