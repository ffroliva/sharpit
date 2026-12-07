"""The fields a Live Activity row is decided from, and that each is read as shown (scenario S0, decision D-shown).

no BootUI test; covers JournalTextExposure.java:28-29,90-100 (BootUI decides from stored structure; sharpit decides
from what the masked event shows).
"""

from __future__ import annotations

from collections.abc import Iterable, Mapping
from typing import Any

import pytest

from sharpit.engine.capture.activity_decision import STRUCTURAL_FIELDS, ShownValues, decide
from sharpit.engine.capture.journal import RuntimeJournal
from sharpit.engine.masking import Exposure, Masker

TOKEN = "sharpit-test-token-" + "4f1c9a"  # sharpit's own token in these tests: never shown, whatever the exposure
IDS = {"requestId": "r1", "traceId": "trace-1", "executionId": "e1"}

# one full raw event per source the feed renders: every field a producer emits, structural or not
EVENTS: dict[str, dict[str, object]] = {
    "http": {
        "source": "http",
        "method": "GET",
        "path": "/owners/7",
        "routeTemplate": "/owners/{id}",
        "route": "GET /owners/{id}",
        "status": 503,
        "durationNanos": 2_000_000,
        "epochMillis": 1_700_000_000_000,
        "thread": "worker-1",
        **IDS,
    },
    "sql": {
        "source": "sql",
        "sql": "select * from owner where id = 7",
        "provenance": "EXECUTION",
        "executed": True,
        "failed": True,
        "durationNanos": 3_000_000,
        "startedAt": 1_700_000_000_001,
        "thread": "worker-1",
        **IDS,
    },
    "exception": {
        "source": "exception",
        "exceptionClass": "ValueError",
        "groupId": "g1",
        "epochMillis": 1_700_000_000_002,
        **IDS,
    },
    "log": {
        "source": "log",
        "level": "ERROR",
        "logger": "app.owners",
        "template": "owner %s missing",
        "epochMillis": 1_700_000_000_003,
        **IDS,
    },
    "mail": {
        "source": "mail",
        "sent": False,
        "recipients": 2,
        "attachments": 1,
        "completedNanos": 4_000,
        "epochMillis": 1_700_000_000_004,
        **IDS,
    },
    "ai": {
        "source": "ai",
        "operation": "chat",
        "model": "m1",
        "finishReason": "length",
        "lengthLimited": False,
        "failed": False,
        "inputTokens": 10,
        "outputTokens": 20,
        "durationNanos": 5_000_000,
        "epochMillis": 1_700_000_000_005,
        **IDS,
    },
}

# the shown value of every value-dependent field, supplied apart from the event (what the masker answered)
SHOWN_TEXT = {"level": "ERROR", "provenance": "EXECUTION", "finishReason": "length", "groupId": "g1", **IDS}


class _Supplied:
    """A ``Shown`` whose strings and ids come from a table, whatever the event holds: decide must ask for them."""

    def structural(self, field: str, value: object) -> object:
        del field
        return value

    def text(self, source: str, field: str, value: object) -> str | None:
        del source, value
        return SHOWN_TEXT.get(field)

    def ident(self, source: str, field: str, value: object) -> str | None:
        del source, value
        return IDS.get(field)


class _Spy:
    """A ``masked_events`` that shows each value through ``rewrites`` and records every call."""

    def __init__(self, rewrites: Mapping[str, str] | None = None) -> None:
        self.rewrites = dict(rewrites or {})
        self.calls: list[tuple[str, tuple[dict[str, object], ...], object]] = []

    def __call__(
        self, source: str, events: Iterable[dict[str, object]], memo: dict[Any, object] | None = None
    ) -> tuple[dict[str, object], ...]:
        held = tuple(events)
        self.calls.append((source, held, memo))
        return tuple({k: self.rewrites.get(v, v) if isinstance(v, str) else v for k, v in e.items()} for e in held)


def _shown(spy: _Spy, masker: Masker | None = None) -> ShownValues:
    return ShownValues(spy, {}, masker or Masker(Exposure.MASKED, True))


def _journal_shown(journal: RuntimeJournal) -> ShownValues:
    return ShownValues(journal._masked, {}, journal.masker)  # pyright: ignore[reportPrivateUsage]


def test_structural_fields_are_the_pinned_narrow_set() -> None:
    pinned = frozenset(
        {
            "source",
            "status",
            "durationNanos",
            "completedNanos",
            "epochMillis",
            "startedAt",
            "failed",
            "executed",
            "sent",
            "lengthLimited",
        }
    )
    assert pinned == STRUCTURAL_FIELDS
    decision = decide(EVENTS["http"], _Supplied())
    assert decision is not None
    assert decision.type == "REQUEST"


@pytest.mark.parametrize("source", sorted(EVENTS))
def test_decide_is_unchanged_when_the_event_is_restricted_to_structural_fields(source: str) -> None:
    event = EVENTS[source]
    restricted = {key: value for key, value in event.items() if key in STRUCTURAL_FIELDS}
    full = decide(event, _Supplied())
    assert full is not None
    assert full.source == source
    assert full.request_id == "r1"
    assert full.severity != ""
    assert decide(restricted, _Supplied()) == full


def test_a_value_dependent_string_follows_the_shown_value() -> None:
    spy = _Spy({"ERROR": "INFO", "EXECUTION": "PREPARATION", "length": "stop"})
    log = decide(EVENTS["log"], _shown(spy))
    sql = decide(EVENTS["sql"], _shown(spy))
    ai = decide(EVENTS["ai"], _shown(spy))
    assert log is not None
    assert sql is not None
    assert ai is not None
    assert log.level == "INFO"
    assert log.severity == "WARN"
    assert sql.provenance == "PREPARATION"
    assert sql.executed is False
    assert ai.finish_reason == "stop"
    assert ai.length_limited is False
    assert ai.severity == "OK"


@pytest.mark.parametrize(
    ("raw", "used"),
    [
        ("r1", "r1"),
        ("0123456789abcdef0123456789abcdef", "0123456789abcdef0123456789abcdef"),
        ("masked-id", None),
        ("", None),
        ("   ", None),
        (7, None),
    ],
)
def test_an_id_is_used_only_when_it_is_non_blank_and_shown_equals_raw(raw: object, used: str | None) -> None:
    clean = decide({**EVENTS["http"], "requestId": "r1"}, _shown(_Spy({"masked-id": "******"})))
    assert clean is not None
    assert clean.request_id == "r1"
    decision = decide({**EVENTS["http"], "requestId": raw}, _shown(_Spy({"masked-id": "******"})))
    assert decision is not None
    assert decision.request_id == used


@pytest.mark.parametrize(("sent", "severity"), [(False, "WARN"), (True, "OK"), ("no", "OK"), (0, "OK"), (None, "OK")])
def test_a_non_bool_sent_is_treated_as_absent_and_a_false_sent_is_a_warning(sent: object, severity: str) -> None:
    decision = decide({**EVENTS["mail"], "sent": sent}, _shown(_Spy()))  # no "failed": the warning is the sent flag
    assert decision is not None
    assert decision.type == "MAIL"
    assert decision.severity == severity


def test_shown_values_mask_one_reduced_event_per_distinct_value() -> None:
    spy = _Spy({"ERROR": "INFO"})
    shown = _shown(spy)
    assert shown.text("log", "level", "ERROR") == "INFO"
    assert shown.text("log", "level", "ERROR") == "INFO"
    assert shown.text("log", "level", "WARNING") == "WARNING"
    assert [(source, events) for source, events, _ in spy.calls] == [
        ("log", ({"level": "ERROR"},)),
        ("log", ({"level": "WARNING"},)),
    ]


def test_shown_values_share_one_memo_across_a_read() -> None:
    spy = _Spy()
    memo: dict[Any, object] = {}
    shown = ShownValues(spy, memo, Masker(Exposure.MASKED, True))
    for source in sorted(EVENTS):
        decide(EVENTS[source], shown)
    assert len(spy.calls) >= 2
    assert all(call_memo is memo for _, _, call_memo in spy.calls)


# the value of each structural field offered below; a field missing here is offered as text carrying sharpit's token
STRUCTURAL_VALUES: dict[str, object] = {
    "source": "http",
    "status": 500,
    "durationNanos": 1_500_000,
    "completedNanos": 7,
    "epochMillis": 1_700_000_000_000,
    "startedAt": 1_700_000_000_001,
    "failed": True,
    "executed": False,
    "sent": False,
    "lengthLimited": True,
}
ADVERSARIAL_VALUES: dict[str, object] = {"status": True, "durationNanos": -1, "completedNanos": False}


@pytest.mark.parametrize("exposure", [Exposure.MASKED, Exposure.FULL])
@pytest.mark.parametrize("mask_secrets", [True, False])
@pytest.mark.parametrize("variant", [{}, ADVERSARIAL_VALUES], ids=["ordinary", "adversarial"])
def test_characterization_structural_fields_are_shown_unchanged_by_the_journal_masker(
    exposure: Exposure, mask_secrets: bool, variant: dict[str, object]
) -> None:
    journal = RuntimeJournal(masker=Masker(exposure, mask_secrets, token=TOKEN))
    offered = {field: STRUCTURAL_VALUES.get(field, f"thread-{TOKEN}") for field in STRUCTURAL_FIELDS}
    offered |= variant
    ids = {"requestId": TOKEN, "traceId": "zz-not-hex", "executionId": "abc"}  # not trusted raw: see the id tests
    assert journal.offer({**offered, **ids})
    (shown,) = journal.records("http")
    assert {field: shown[field] for field in STRUCTURAL_FIELDS} == offered
    # under METADATA_ONLY only the count fields pass: the journal feed decides nothing there (Task 9's exposure gate)
    metadata = RuntimeJournal(masker=Masker(Exposure.METADATA_ONLY, mask_secrets, token=TOKEN))
    assert metadata.offer({**offered, **ids, "source": "ai", "inputTokens": 10, "outputTokens": 20})
    (withheld,) = metadata.records("ai")
    assert (withheld["inputTokens"], withheld["outputTokens"]) == (10, 20)
    assert {field: withheld[field] for field in STRUCTURAL_FIELDS} == dict.fromkeys(STRUCTURAL_FIELDS)


def test_a_withheld_id_is_never_used_for_a_filter_join_or_row_id() -> None:
    # Filters, joins, KPIs, N+1 groups and row ids are all built from these decision fields (Tasks 9-13).
    journal = RuntimeJournal(masker=Masker(Exposure.MASKED, True, token=TOKEN))
    clean = decide(EVENTS["http"], _journal_shown(journal))
    assert clean is not None
    assert (clean.request_id, clean.trace_id, clean.execution_id) == ("r1", "trace-1", "e1")
    withheld = decide({**EVENTS["http"], "requestId": TOKEN, "traceId": TOKEN}, _journal_shown(journal))
    assert withheld is not None
    assert withheld.status == 503
    assert withheld.request_id is None
    assert withheld.trace_id is None
    assert withheld.execution_id == "e1"


def test_characterization_a_token_bearing_id_is_withheld_by_the_journal_masker() -> None:
    journal = RuntimeJournal(masker=Masker(Exposure.MASKED, True, token=TOKEN))
    assert journal.offer({"source": "http", "requestId": "r1", "status": 200})
    assert journal.offer({"source": "http", "requestId": TOKEN, "status": 200})
    clean, withheld = journal.records("http")
    assert clean["requestId"] == "r1"
    assert withheld["requestId"] != TOKEN


def test_a_structural_value_the_masker_withholds_is_absent_from_the_decision() -> None:
    # Masker.mask tests str(value) against the never-shown secrets (masking.py:568-571): a secret "5" withholds 500
    journal = RuntimeJournal(masker=Masker(Exposure.MASKED, True, token="5"))
    control = decide(
        {"source": "http", "status": 200, "durationNanos": 1_000, "epochMillis": 1_700_000_000_000},
        _journal_shown(journal),
    )
    assert control is not None
    assert control.status == 200
    assert control.duration_nanos == 1_000
    withheld = decide(
        {"source": "http", "status": 500, "durationNanos": 1_500, "epochMillis": 1_700_000_000_000},
        _journal_shown(journal),
    )
    assert withheld is not None
    assert withheld.status is None
    assert withheld.duration_nanos is None
    assert withheld.severity == "OK"


# Task 1 removes these marks; applied after the definitions so each test's source is unchanged when they go
_TASK_1 = pytest.mark.xfail(strict=True, reason="Task 1")
test_structural_fields_are_the_pinned_narrow_set = _TASK_1(test_structural_fields_are_the_pinned_narrow_set)
test_decide_is_unchanged_when_the_event_is_restricted_to_structural_fields = _TASK_1(
    test_decide_is_unchanged_when_the_event_is_restricted_to_structural_fields
)
test_a_value_dependent_string_follows_the_shown_value = _TASK_1(test_a_value_dependent_string_follows_the_shown_value)
test_an_id_is_used_only_when_it_is_non_blank_and_shown_equals_raw = _TASK_1(
    test_an_id_is_used_only_when_it_is_non_blank_and_shown_equals_raw
)
test_a_non_bool_sent_is_treated_as_absent_and_a_false_sent_is_a_warning = _TASK_1(
    test_a_non_bool_sent_is_treated_as_absent_and_a_false_sent_is_a_warning
)
test_shown_values_mask_one_reduced_event_per_distinct_value = _TASK_1(
    test_shown_values_mask_one_reduced_event_per_distinct_value
)
test_shown_values_share_one_memo_across_a_read = _TASK_1(test_shown_values_share_one_memo_across_a_read)
test_a_withheld_id_is_never_used_for_a_filter_join_or_row_id = _TASK_1(
    test_a_withheld_id_is_never_used_for_a_filter_join_or_row_id
)
test_a_structural_value_the_masker_withholds_is_absent_from_the_decision = _TASK_1(
    test_a_structural_value_the_masker_withholds_is_absent_from_the_decision
)
