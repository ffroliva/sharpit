"""Declared made-up secrets (``sharpit_canaries``): the search for them in the output pytest captured of a test, and
the one boundary that takes them out of everything the plugin writes or sends (``shown``, ``usage_error``)."""

from __future__ import annotations

import re
from collections.abc import Iterable
from pathlib import Path
from typing import Any

import pytest

from sharpit.engine.advisors.registry import ADVISORS
from sharpit.engine.masking import more
from sharpit.engine.sources import sqlite
from sharpit.engine.testsession import baseline, gates, outcome, redact, sink
from sharpit.engine.testsession.facts import SessionFacts
from sharpit.engine.testsession.redact import Redactor

INI = "sharpit_canaries"
MIN_LENGTH = 12  # a shorter value would match ordinary output by accident
NOT_READ = (
    f"{gates.SECRET_OUTPUT} does not read output that a test takes itself (capsys, capfd, subtests), output written "
    "with capture disabled or by the import of a module, Python warnings, log records below pytest's log level, "
    "values passed to a log call through extra=, or log records of a logger with propagate = False"
)
NO_CHILDREN = (
    f"{gates.SECRET_OUTPUT} does not read the output of child processes and C code with --capture=sys or tee-sys"
)


def parse_canaries(lines: Iterable[str]) -> tuple[tuple[str, str], ...]:
    """``label=value`` lines. An error names the line only: a secret that holds "=" can end up in the label."""
    found: dict[str, str] = {}
    for number, line in enumerate(lines, 1):
        label, _, value = (part.strip() for part in line.partition("="))
        if not re.fullmatch(r"[\w.-]+", label) or not value:  # the report masks text such as "bearer token"
            expected = "label=value, with a label of letters, digits, '.', '_' or '-'"
            raise ValueError(f"{INI}: line {number} is not {expected}")
        if len(value) < MIN_LENGTH:
            raise ValueError(f"{INI}: the value on line {number} needs at least {MIN_LENGTH} characters")
        if re.search(r"\s[#;]", value) or re.search(r"[^ -~]", value) or re.search(r"[\"'\\]", value):
            refused = "a comment, a quote, a backslash or a non-ASCII character"
            raise ValueError(f"{INI}: line {number} has {refused} in the value; output can write these differently")
        if label in found:
            raise ValueError(f"{INI}: the label on line {number} is declared twice")
        found[label] = value
    if not found:
        return ()
    masked = Redactor(found.values())
    for number, label in enumerate(found, 1):
        if masked(label) != label:  # sharpit prints the label, and with it that part of the value
            shared = f"shares {redact.WINDOW} or more characters with a declared value"
            raise ValueError(f"{INI}: the label on line {number} {shared}; choose another label")
    return tuple(found.items())


def leaks(report: Any, canaries: tuple[tuple[str, str], ...], start: int = 0) -> list[tuple[str, str]]:
    """``(label, sink)`` of each declared value in the captured output, which includes the setup's; never the value.

    A rerun's report repeats the sections of the attempts before it: ``start`` skips them. A teardown's repeats those
    of the phases before it, so only its own are read."""
    # pytest names a section "Captured <stdout|stderr|log> <phase>"
    own = " teardown" if report.when == "teardown" else ""
    sections = [(name, text) for name, text in report.sections[start:] if name.startswith("Captured ")]
    captured = [(name.split()[1], text) for name, text in sections if name.endswith(own)]
    return sorted({(label, sink) for sink, text in captured for label, value in canaries if value in text})


def source(capture: str) -> dict[str, Any]:
    """The gate's entry in the report's sources; the terminal repeats its limitations as warnings."""
    limitations = [NOT_READ, NO_CHILDREN] if capture in {"sys", "tee-sys"} else [NOT_READ]
    return {"name": "secret-output", "attached": True, "reason": None, "limitations": limitations}


# keys of the worker payload and of an advisor's evidence that are read back; the report's own are in its schema
_KEYS = (
    "completed allowSwallowed allowUnboundedRead unboundedReadFactor unrelaxed exceptionGroups relationshipLoads "
    "relationshipOf relationshipSites swallowed unboundedReads statementSites secretOutputs location identity "
    "programmingError legacyLocation testDouble statement template pageSize hasLimit exchanges incomplete unobservable "
    "notFound overflow topUnattributed unattributedExceptions untracedDrivers engineDrivers preexisting aliases "
    "advisorRuns exceptionsSourceOk sqliteSeen httpUnassociated deselected selection uncollected interrupted snapshot "
    "sharpit_apps sharpit_partial coverageComplete limitations autodetect detectedFrom detectedBy unbounded-read "
    "swallowed-exceptions pytest-plugin"
)
_GATE_KEYS = ("runtimeGate", "callSites", "affected")  # of the runtime gate's section in the schema


def _schema() -> str:
    """The text of the report's schema without the section of the runtime gate, of which only ``_GATE_KEYS`` are read
    back: any other word of it that a declared value holds stays masked."""
    text = Path(redact.__file__).with_name("report.schema.json").read_text(encoding="utf-8")
    before, _, section = text.partition('"runtimeGate": {')
    return before + section[section.index('"$defs": {') :]


def redactor(canaries: tuple[tuple[str, str], ...]) -> Redactor | None:
    """The boundary's function for this run, or None when nothing is declared."""
    if not canaries:
        return None
    own = (
        _schema(),
        _KEYS,
        *_GATE_KEYS,
        baseline.SCHEMA,
        *(f"{gates.ADVISOR}:{gate}:" for gate in gates.GATE_IDS),
        *(f"{spec.id}:" for spec in ADVISORS),
        *outcome.DRIVER_DIALECTS,
        *(sqlite.EARLY_CONNECTIONS, sqlite.EARLY_HOLDER, sqlite.COUNT_FAILED, sqlite.FACTORY_PASSED_THROUGH),
        *(gates.DECLARED_PREFIX, gates.TEST_DOUBLE_NOTE, sink.HOOK_FAILURE_WARNING),
    )
    return Redactor((value for _, value in canaries), "\n".join(own))


def shown(state: Any, value: Any) -> Any:
    """``value``, any nested structure, as the plugin may write or send it: every exit calls this."""
    return value if state.redact is None else state.redact(value)


def usage_error(text: str, canaries: tuple[tuple[str, str], ...]) -> pytest.UsageError:
    """pytest prints it, so its text ends with the last step of an output."""
    return pytest.UsageError(more(redact_text(text) if (redact_text := redactor(canaries)) else text))


def keep_identities(state: Any, facts: SessionFacts, *, received: bool = False) -> None:
    """Keep apart, across the masked payload, two tests or two configured routes that mask alike.

    The sender records each test's owner; a configured method, route or header that masking changes travels as its
    digest, which the receiver, who has the same configuration, turns back.
    """
    if state.redact is None:
        return
    expected = (*state.options.http_required_headers, *state.options.http_expected_statuses)
    texts = {text for line in expected for text in line if isinstance(text, str)}
    names = {text: baseline.owner_of(text) or "" for text in texts if state.redact(text) != text}
    if received:
        names = {digest: text for text, digest in names.items()}
    for test in facts.tests:
        test.http = test.http.renamed(names)
        if not received:
            baseline.keep_identity(test)
    facts.http_unassociated = facts.http_unassociated.renamed(names)
