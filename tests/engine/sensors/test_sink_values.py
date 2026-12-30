"""The request value holder of the security-sinks sensor: lifetime, reading, bounded matching and redaction."""

from __future__ import annotations

import contextlib
import gc
import re
import sys
import threading
import uuid
from collections.abc import Callable, Iterator, Mapping
from dataclasses import replace
from typing import Any, NoReturn

import pytest

from sharpit.engine.capture.correlation import RequestInfo
from sharpit.engine.sensors.sinks import values as values_module
from sharpit.engine.sensors.sinks.values import (
    DEADLINE_SECONDS,
    ENTRIES,
    F_BUSY,
    F_OVERFLOW,
    F_PARTIAL,
    F_REPEATED,
    F_SEEN,
    F_STOPPED,
    MAX_CHECKS,
    MAX_LENGTH,
    MAX_QUERY,
    MAX_SCAN,
    MAX_VALUES,
    MEASURES,
    RequestValues,
    fallback_name,
    keyed_hash,
    number,
    unchecked,
)


def info(query: str = "", path: dict[str, Any] | None = None, request_id: str = "a" * 16) -> RequestInfo:
    scope = {"query_string": query.encode(), **({"path_params": path} if path is not None else {})}
    return RequestInfo(request_id, "ctx", "GET", "/", None, 0, None, scope=scope)


def raw(query: bytes) -> RequestInfo:
    return RequestInfo("a" * 16, "ctx", "GET", "/", None, 0, None, scope={"query_string": query})


def test_a_query_value_matches_until_the_request_ends() -> None:
    # ported: RequestValuesTests.aValueMatchesOnTheRequestsOwnWorkUntilTheRequestEnds
    held, request = RequestValues(), info("file=report-q3")
    assert held.match(request, "/srv/in/report-q3.pdf", "file").names == ("file",)
    request.finished_ns = 1
    held.end(request.id)
    assert held.match(request, "/srv/other/report-q3.pdf", "file").names == ()
    assert held.held() == 0


def test_a_percent_encoded_value_matches_in_its_decoded_form() -> None:
    assert RequestValues().match(info("f=docs%2Fq3+x"), "/srv/docs/q3 x", "file").redacted == "/srv/{f}"


def test_path_values_set_by_routing_after_the_first_check_are_read() -> None:
    # ported: RequestValuesTests.lateValuesAreReadAtTheFirstCheckOnceAHandlerMappingSetThem
    held, request = RequestValues(), info("a=zzzz")
    assert held.match(request, "in/quarterly", "file").names == ()
    assert request.scope is not None
    request.scope["path_params"] = {"name": "quarterly"}
    assert held.match(request, "in/quarterly", "file").names == ("name",)


@pytest.mark.parametrize(
    ("value", "names"),
    [("abc", ("w",)), ("abcd", ("v", "w")), ("a" * 256, ("v", "w")), ("a" * 257, ("w",))],
)
def test_only_values_of_four_to_256_characters_are_held(value: str, names: tuple[str, ...]) -> None:
    # ported: RequestValuesTests.valuesOutsideTheLengthsAndPastTheCountAreSkippedAndCounted
    match = RequestValues().match(info(path={"v": value, "w": "okay"}), value + "/okay", "file")
    assert match.names == names


def test_values_past_the_count_and_duplicates_are_skipped() -> None:
    # ported: RequestValuesTests.valuesOutsideTheLengthsAndPastTheCountAreSkippedAndCounted
    pairs = ["p0=value-00", "dup=value-00", *(f"p{i}=value-{i:02d}" for i in range(1, 40))]
    text = " ".join(f"value-{i:02d}" for i in range(40))
    match = RequestValues().match(info("&".join(pairs)), text, "file")
    assert match.names == tuple(f"p{i}" for i in range(MAX_VALUES))


def test_a_float_path_value_matches_as_a_substring_of_a_longer_formatting() -> None:
    # scenario: plan-1 row 29; ported: RequestValues.compare matches a held value as a substring (indexOf)
    match = RequestValues().match(info(path={"n": 10.5}), "/srv/10.50.csv", "file")
    assert match.names == ("n",)
    assert match.redacted == "/srv/{n}0.csv"


def test_overlapping_and_repeated_spans_are_all_redacted() -> None:
    # ported: RequestValuesTests.redactionMergesOverlappingSpansAndReplacesEveryOccurrence
    match = RequestValues().match(info(path={"a": "abcd", "b": "cdef"}), "abcdef/abcd", "file")
    assert match.redacted == "{a}/{a}"


def test_a_partly_scanned_text_keeps_no_redacted_text_and_is_never_reported_repeated() -> None:
    # ported: RequestValuesTests.aPartlyScannedTextIsCheckedAgainEachTimeNeverReportedAsRepeated
    held, request = RequestValues(), info("v=needle")
    text = "x" * MAX_SCAN + "needle"
    assert [held.match(request, text, "file").flags for _ in range(2)] == [F_PARTIAL, F_PARTIAL]


def test_a_long_text_is_scanned_partly_and_then_keeps_no_redacted_text() -> None:
    # ported: RequestValuesTests.aLongTextIsScannedPartlyAndThenKeepsNoRedactedText
    text = "'alice' " + "z" * MAX_SCAN + " 'alice-after-the-limit'"
    match = RequestValues().match(info("name=alice"), text, "file")
    assert match.names == ("name",)
    assert match.flags == F_PARTIAL
    assert len(match.spans) == 1
    assert match.redacted is None


def test_nine_spans_overflow_and_keep_no_redacted_text() -> None:
    # ported: RequestValuesTests.moreThanEightSpansOverflowAndKeepNoRedactedText
    match = RequestValues().match(info("v=needle"), "needle " * 9, "file")
    assert match.flags & F_OVERFLOW
    assert match.redacted is None


def test_a_busy_entry_reports_busy_and_never_waits() -> None:
    held, request = RequestValues(), info("v=needle")
    held.match(request, "warm", "file")
    with held._entries[request.id].lock:
        match = held.match(request, "needle", "file")
    assert match.flags == F_BUSY
    assert unchecked(match)


def test_a_match_that_races_the_end_of_its_request_leaves_nothing() -> None:
    held, request = RequestValues(), info("v=needle")
    request.finished_ns = 1
    assert held.match(request, "needle", "file").names == ()
    assert held.held() == 0


def _finished_request_pull(text: str) -> tuple[RequestValues, tuple[str, ...]]:
    held, request = RequestValues(), info("q=alpha")
    assert held.match(request, "/srv/alpha", "file").names == ("q",)
    assert request.scope is not None
    request.scope["path_params"] = {"id": "y" * 300}
    request.finished_ns = 1
    return held, held.match(request, text, "file").names


def test_a_finished_request_does_not_pull_its_path_values() -> None:
    # adapted from: RequestValues.java:927-951 (generation and liveness checked before the path pull)
    held, names = _finished_request_pull("/srv/alpha")
    assert names == ()
    assert held.status()["valuesTooLong"] == 0


def test_a_finished_request_does_not_pull_its_path_values_on_a_partial_scan() -> None:
    # adapted from: RequestValues.java:927-951 (generation and liveness checked before the path pull)
    held, names = _finished_request_pull("/srv/alpha" + "x" * MAX_SCAN)
    assert names == ()
    assert held.status()["valuesTooLong"] == 0


def test_no_repr_shows_a_value_or_a_span_text() -> None:
    held, request = RequestValues(), info("v=needle")
    match = held.match(request, "needle", "file")
    assert "needle" not in repr(match) + repr(held) + repr(held._entries)


def test_a_missed_end_is_swept_after_the_deadline_and_clear_wipes_the_table() -> None:
    # ported: RequestValuesTests.aMissedEndIsSweptAfterTheDeadlineAndANewClaimWipesTheTable
    now = [0.0]
    held = RequestValues(clock=lambda: now[0])
    held.match(info("name=alice", request_id="a" * 16), "x/alice", "file")
    now[0] = DEADLINE_SECONDS + 1
    held.match(info("name=bobby", request_id="b" * 16), "x/bobby", "file")
    assert held.held() == 1
    held.clear()
    assert held.held() == 0


def test_a_request_past_the_deadline_never_holds_values_again() -> None:
    now = [0.0]
    held, old = RequestValues(clock=lambda: now[0]), info("name=alice", request_id="a" * 16)
    held.match(old, "x/alice", "file")
    now[0] = DEADLINE_SECONDS + 1
    held.match(info("name=bobby", request_id="b" * 16), "x/bobby", "file")
    assert held.match(old, "x/alice", "file").names == ()
    assert held.held() == 1


def test_names_that_are_not_safe_to_show_are_replaced_by_their_position() -> None:
    # ported: RequestValuesTests.namesThatAreNotSafeToShowAreReplacedByTheirPosition
    long = "x" * 65
    query = f"user%5Bname%5D=alpha&%3Cscript%3E=bravo&%ZZ=charlie&{long}=delta"
    match = RequestValues().match(info(query), "alpha bravo charlie delta", "command")
    assert match.names == ("user[name]", fallback_name("<script>"), "param#0000", fallback_name(long))
    assert fallback_name("hello") == "param#18d2"  # Java: "hello".hashCode() == 99162322
    assert "script" not in fallback_name("<script>")


def test_the_table_holds_at_most_its_entries_and_counts_the_rest() -> None:
    # ported: RequestValuesTests.theTableHoldsAtMostItsEntriesAndCountsTheRest
    held = RequestValues()
    last = None
    for i in range(ENTRIES + 1):
        last = held.match(info(f"name=value{i}", request_id=f"{i + 1:016x}"), f"x/value{i}", "file")
    assert held.held() == ENTRIES
    assert last is not None
    assert last.flags == 0


def test_checks_stop_at_their_budget_and_repeated_texts_are_not_checked_again() -> None:
    # ported: RequestValuesTests.checksStopAtTheirBudgetAndRepeatedTextsAreNotCheckedAgain
    held, request = RequestValues(), info("name=alice")
    assert held.match(request, "select 1", "file").names == ()
    repeated = held.match(request, "select 1", "file")
    assert repeated.flags == F_REPEATED
    assert repeated.redacted is None
    for _ in range(2 * MAX_CHECKS):
        held.match(request, "select 1", "file")
    assert held.match(request, "q 'alice'", "file").names == ("name",)
    again = held.match(request, "q 'alice'", "file")
    assert again.redacted == "q '{name}'"
    for i in range(MAX_CHECKS):
        held.match(request, f"text {i}", "file")
    stopped = held.match(request, "again 'alice'", "file")
    assert stopped.names == ()
    assert stopped.flags == F_STOPPED


def test_the_comparison_budget_stops_matching_for_the_request() -> None:
    # ported: RequestValuesTests.theComparisonBudgetStopsMatchingForTheRequest
    held, request = RequestValues(), info(path={f"p{i}": f"w{i:03d}" for i in range(MAX_VALUES)})
    big = "z" * MAX_SCAN
    for i in range(3):
        held.match(request, f"{i}{big}", "file")
    stopped = held.match(request, "w000", "file")
    assert stopped.flags == F_STOPPED
    assert stopped.names == ()


@pytest.mark.parametrize(("count", "checks"), [(8, 8), (MAX_VALUES, 2)])
def test_the_budget_charges_scanned_times_held_characters(count: int, checks: int) -> None:
    # ported: RequestValuesTests.theComparisonBudgetStopsMatchingForTheRequest
    held, request = RequestValues(), info(path={f"p{i}": f"w{i:03d}" for i in range(count)})
    big = "z" * MAX_SCAN
    done = 0
    while done < 20 and not held.match(request, f"{done}{big}", "file").flags & F_STOPPED:
        done += 1
    assert done == checks


def test_a_repeated_miss_costs_no_comparison_budget() -> None:
    held, request = RequestValues(), info(path={f"p{i}": f"w{i:03d}" for i in range(MAX_VALUES)})
    big = "z" * MAX_SCAN
    for _ in range(10):
        held.match(request, big, "file")
    assert held.match(request, "w000" + "z" * (MAX_SCAN - 4), "file").names == ("p0",)


def test_signed_and_decimal_numbers_are_numbers_and_nothing_else_is() -> None:
    # ported: RequestValuesTests.signedAndDecimalNumbersAreNumbersAndNothingElseIs
    for text in ("4242", "-33.8688", "+7", "151.2093", ".5"):
        assert number(text, 0, len(text)), text
    for text in ("-", ".", "1.2.3", "-x.1", "12a", "--1", ""):
        assert not number(text, 0, len(text)), text


def test_a_matched_number_is_named_numeric() -> None:
    match = RequestValues().match(info(path={"id": 4242, "name": "abcd"}), "/items/4242/abcd", "file")
    assert match.numeric == frozenset({"id"})


def test_a_text_checked_before_a_value_was_added_is_checked_again_afterwards() -> None:
    # ported: RequestValuesTests.aTextCheckedBeforeAValueWasAddedIsCheckedAgainAfterwards
    held, request = RequestValues(), info("q=first-value")
    text = "select * from t where p = 'path-value'"
    assert held.match(request, text, "file").names == ()
    assert request.scope is not None
    request.scope["path_params"] = {"p": "path-value"}
    match = held.match(request, text, "file")
    assert match.names == ("p",)
    assert match.flags == 0


class _ApplicationMap(dict[str, Any]):
    def __iter__(self) -> NoReturn:
        raise AssertionError("an application map was read")

    def __getitem__(self, key: str) -> NoReturn:
        raise AssertionError("an application map was read")

    def items(self) -> NoReturn:  # type: ignore[override]
        raise AssertionError("an application map was read")


def test_an_application_map_is_never_read_as_a_late_source() -> None:
    # ported: RequestValuesTests.anApplicationMapIsNeverReadAsALateSource
    match = RequestValues().match(info("q=query", path=_ApplicationMap(v="value")), "query", "file")
    assert match.names == ("q",)


class _Mapping(Mapping[str, Any]):
    def __getitem__(self, key: str) -> NoReturn:
        raise AssertionError("a mapping was read")

    def __iter__(self) -> Iterator[str]:
        raise AssertionError("a mapping was iterated")

    def __len__(self) -> int:
        raise AssertionError("a mapping was measured")


def test_path_params_that_are_not_a_plain_dict_are_never_iterated() -> None:
    request = info("q=query")
    assert request.scope is not None
    request.scope["path_params"] = _Mapping()
    assert RequestValues().match(request, "/srv/query", "file").names == ("q",)


class _Loud:
    def __str__(self) -> str:
        raise AssertionError("converted")


def test_a_path_value_of_another_type_is_never_converted() -> None:
    path = {"bad": _Loud(), "flag": True, "id": 4242, "u": uuid.UUID(int=7)}
    match = RequestValues().match(info(path=path), f"/x/4242/{uuid.UUID(int=7)}/True", "file")
    assert match.names == ("id", "u")


def test_path_values_keep_their_place_when_the_query_fills_max_values() -> None:
    query = "&".join(f"q{i}=query-{i:02d}" for i in range(40))
    match = RequestValues().match(info(query, path={"id": "path-value"}), "/items/path-value", "file")
    assert match.names == ("id",)


def test_the_query_stops_at_8192_characters_and_64_pairs_and_skips_a_pair_that_does_not_decode() -> None:
    head = "keep=okay&f="
    cut = head + "1" * (MAX_QUERY - len(head)) + "&late=needle"
    assert RequestValues().match(info(cut), "okay needle", "file").names == ("keep",)
    pairs = "&".join(["s=1"] * 63) + "&edge=keepme&over=dropme"
    assert RequestValues().match(info(pairs), "keepme dropme", "file").names == ("edge",)
    assert RequestValues().match(info("bad=%G1zzzz&good=fine"), "%G1zzzz fine", "file").names == ("good",)


def test_a_malformed_percent_escape_is_skipped() -> None:
    match = RequestValues().match(info("v=%ZZneedle&w=okvalue"), "%ZZneedle okvalue", "file")
    assert match.names == ("w",)


def test_a_value_whose_name_fails_to_decode_is_kept_by_position() -> None:
    match = RequestValues().match(info("%ZZ=../../etc/passwd"), "/srv/files/../../etc/passwd", "file")
    assert match.redacted == "/srv/files/{param#0000}"


def test_invalid_utf8_decodes_with_replacement_as_starlette_does() -> None:
    match = RequestValues().match(info("f=report%E9q3"), "/srv/report�q3.pdf", "file")
    assert match.names == ("f",)


def test_raw_query_bytes_are_read_as_starlette_reads_them() -> None:
    match = RequestValues().match(raw(b"q=caf\xc3\xa9"), "/srv/cafÃ©.txt", "file")
    assert match.names == ("q",)


def test_a_non_bytes_query_string_is_skipped_but_path_values_are_read() -> None:
    # scenario: plan-1 row 20
    request = info(path={"name": "quarterly"})
    assert request.scope is not None
    request.scope["query_string"] = "q=needle"
    match = RequestValues().match(request, "/reports/quarterly.csv/needle", "file")
    assert match.names == ("name",)
    assert match.flags == 0


def test_a_request_without_query_or_path_values_inserts_no_entry() -> None:
    # scenario: plan-1 row 21
    held = RequestValues()
    assert held.match(info(), "/reports/annual.csv", "file").names == ()
    assert held.held() == 0


@pytest.mark.parametrize("stage", ["_read_values", "_scan", "_redact"])
@pytest.mark.parametrize("action", ["end", "clear"])
def test_a_check_after_end_or_clear_publishes_and_inserts_nothing(
    monkeypatch: pytest.MonkeyPatch, stage: str, action: str
) -> None:
    held, request = RequestValues(), info("v=needle")
    real = getattr(values_module, stage)

    def interleaved(*args: Any) -> Any:
        result = real(*args)
        if action == "end":
            request.finished_ns = 1
            held.end(request.id)
        else:
            held.clear()
        return result

    monkeypatch.setattr(values_module, stage, interleaved)
    match = held.match(request, "/srv/needle", "file")
    assert match.names == ()
    assert held.held() == 0


def test_end_and_clear_never_wait_for_an_entry_lock() -> None:
    held = RequestValues()
    first, second = info("v=needle", request_id="a" * 16), info("v=needle", request_id="b" * 16)
    held.match(first, "warm", "file")
    held.match(second, "warm", "file")
    locked, release = threading.Event(), threading.Event()

    def hold() -> None:
        with held._entries[first.id].lock, held._entries[second.id].lock:
            locked.set()
            release.wait(10)

    holder = threading.Thread(target=hold)
    holder.start()
    try:
        assert locked.wait(10)
        ending = threading.Thread(target=lambda: (held.end(first.id), held.clear()))
        ending.start()
        ending.join(5)
        assert not ending.is_alive()
        assert held.held() == 0
    finally:
        release.set()
        holder.join()


def test_a_match_that_raises_inside_releases_the_entry_lock(monkeypatch: pytest.MonkeyPatch) -> None:
    held, request = RequestValues(), info("v=needle")

    def failing(*args: Any) -> NoReturn:
        raise RuntimeError("comparison failed")

    monkeypatch.setattr(values_module, "_scan", failing)
    with contextlib.suppress(RuntimeError):
        held.match(request, "/srv/needle", "file")
    monkeypatch.undo()
    assert held.match(request, "/srv/needle", "file").names == ("v",)


def test_a_text_is_marked_seen_only_by_mark_seen() -> None:
    held, request = RequestValues(), info("v=needle")
    first = held.match(request, "/srv/needle", "file")
    assert first.names == ("v",)
    assert not held.match(request, "/srv/needle", "file").flags & F_SEEN
    held.mark_seen(request.id, first)
    seen = held.match(request, "/srv/needle", "file")
    assert seen.flags == F_SEEN
    assert seen.redacted == "/srv/{v}"


def test_the_keyed_hash_reads_only_the_scanned_prefix_and_is_positive() -> None:
    prefix = "a" * MAX_SCAN
    assert keyed_hash(prefix + "x") == keyed_hash(prefix + "y")
    assert keyed_hash("a") != keyed_hash("b")
    assert 0 < keyed_hash("") < 2**63


def test_counters_feed_the_holder_line() -> None:
    held = RequestValues()
    request = info("".join(f"p{i}=value-{i:02d}&" for i in range(33)) + f"long={'x' * 257}")
    held.match(request, "z" * 300, "file")
    held.match(request, "z" * 300 + "y", "command")
    status = held.status()
    assert status.get("requests", 0) == 1
    assert status.get("checks", 0) == 2
    assert status.get("valuesTooLong", 0) == 1
    assert status.get("valuesOverCount", 0) == 1


def test_a_full_table_counts_table_full() -> None:
    held = RequestValues()
    for i in range(ENTRIES + 1):
        held.match(info(f"name=value{i}", request_id=f"{i + 1:016x}"), f"x/value{i}", "file")
    assert held.status().get("tableFull", 0) == 1


def test_stopped_partial_and_busy_are_counted() -> None:
    held, request = RequestValues(), info("v=needle")
    partial = held.match(request, "needle" + "x" * MAX_SCAN, "file")
    assert partial.flags & F_PARTIAL
    entry = held._entries[request.id]
    with entry.lock:
        busy = held.match(request, "needle", "file")
    assert busy.flags == F_BUSY
    for i in range(MAX_CHECKS + 1):
        held.match(request, f"text {i}", "file")
    assert held.status().get("partial", 0) == 1
    assert held.status().get("busy", 0) == 1
    assert held.status().get("stopped", 0) == 1


def test_holder_counters_never_hold_a_value_or_name() -> None:
    held = RequestValues()
    held.match(info("secretname=needle1234"), "path/needle1234", "file")
    status = held.status()
    assert status.get("requests", 0) == 1
    assert "secretname" not in repr(status)
    assert "needle1234" not in repr(status)


def test_an_unused_holder_reports_its_measures_and_an_empty_ledger() -> None:
    held = RequestValues()
    assert tuple(held.status()) == MEASURES
    assert held.gaps == {}


@pytest.mark.parametrize(
    ("query", "counter", "count"),
    [
        ("a=1&b=ab&c=&d=needle", "valuesTooShort", 2),  # an empty value is none
        ("token=abc&d=needle", "valuesTooShort", 1),
        ("token=abc&d=needle", "credentialsNotCompared", 0),
        (f"token={'x' * 257}&d=needle", "credentialsNotCompared", 1),
        ("&".join(f"p{i}=value-{i:02d}" for i in range(32)) + "&token=secret-word", "credentialsNotCompared", 1),
    ],
)
def test_a_value_that_is_not_compared_is_counted(query: str, counter: str, count: int) -> None:
    # as RequestValues.add of BootUI (RequestValues.java:567-569), which also counts an empty value
    held = RequestValues()
    held.match(info(query), "text", "file")
    assert held.status()[counter] == count


@pytest.mark.parametrize(("query", "count"), [("v=needle", 1), ("v=ab", 0), ("token=needle", 0), ("", 0)])
def test_only_a_statement_compared_with_a_value_counts_as_one(query: str, count: int) -> None:
    held, request = RequestValues(), info(query)
    held.match(request, "SELECT 1", "sql")
    held.match(request, "SELECT 1", "sql")  # a text of the request that was compared already
    held.match(request, "app/views.py", "file")
    assert held.status()["sqlChecks"] == count


@pytest.mark.parametrize("before", [True, False])
@pytest.mark.parametrize(("query", "count"), [("v=needle", 1), ("", 0)])
def test_a_text_that_comes_after_the_response_is_counted(before: bool, query: str, count: int) -> None:
    held, request = RequestValues(), info(query)
    if before:
        held.match(request, "SELECT 1", "sql")
    request.finished_ns = 1
    assert held.match(request, "SELECT needle", "sql").names == ()
    assert held.status()["late"] == count


def test_a_fixed_event_sequence_pins_the_holder_counters() -> None:
    held, request = RequestValues(), info("a=needle&b=second")
    assert held.match(request, "miss-one", "file").flags == 0
    assert held.match(request, "miss-one", "file").flags == F_REPEATED
    hit = held.match(request, "/srv/needle.txt", "file")
    assert hit.names == ("a",)
    held.mark_seen(request.id, hit)
    seen = held.match(request, "/srv/needle.txt", "file")
    assert seen.flags == F_SEEN
    assert held.match(request, "z" * (MAX_SCAN + 10), "file").flags == F_PARTIAL
    assert held.match(request, "z" * (MAX_SCAN + 10), "file").flags == F_PARTIAL
    partial_hit = held.match(request, "needle" + "z" * MAX_SCAN, "file")
    assert partial_hit.names == ("a",)
    assert partial_hit.flags == F_PARTIAL
    for i in range(31):
        assert held.match(request, f"ring-miss-{i:02d}", "file").flags == 0
    assert held.match(request, "miss-one", "file").flags == F_REPEATED
    assert held.match(request, "ring-miss-31", "file").flags == 0
    assert held.match(request, "ring-miss-00", "file").flags == F_REPEATED
    assert held.match(request, "miss-one", "file").flags == 0
    assert held.match(request, "ring-miss-00", "file").flags == 0
    while held.status()["stopped"] == 0:
        idx = held.status()["checks"]
        held.match(request, f"exhaust-{idx:04d}", "file")
    assert held.match(request, "after-stop", "file").flags == F_STOPPED
    measures = {"requests": 1, "values": 2, "checks": MAX_CHECKS + 1}
    assert +held.status() == {**measures, "partial": 3, "stopped": 1}


def test_ending_a_request_sweeps_the_entries_past_the_deadline() -> None:
    # adapted from: RequestValues.java:419 (end), sweep before the wipe
    now = [0.0]
    held = RequestValues(clock=lambda: now[0])
    held.match(info("name=alice", request_id="a" * 16), "x/alice", "file")
    now[0] = DEADLINE_SECONDS + 1
    held.end("b" * 16)
    assert held.held() == 0


def test_request_values_are_not_retained_after_end() -> None:
    held, request = RequestValues(), info("token=SECRETVALUE123&file=reportx")
    assert held.match(request, "/srv/in/reportx.pdf", "file").names == ("file",)
    request.finished_ns = 1
    held.end(request.id)
    gc.collect()
    cached = [str(key) for name in ("_cache", "_cache2") for key in getattr(re, name, {})]
    assert not [key for key in cached if "SECRETVALUE123" in key]


def test_concurrent_match_and_end_during_sweep_raise_nothing_and_leave_no_ended_entry(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(values_module, "DEADLINE_SECONDS", 0.0005)
    held = RequestValues()
    barrier = threading.Barrier(8)
    errors: list[Exception] = []

    def worker(tid: int) -> None:
        barrier.wait()
        for step in range(500):
            rid = f"{tid:02x}-{step:04x}"
            try:
                held.match(info("name=alice", request_id=rid), "x/alice", "file")
                held.end(rid)
            except Exception as exc:
                errors.append(exc)

    old_interval = sys.getswitchinterval()
    sys.setswitchinterval(1e-6)
    try:
        threads = [threading.Thread(target=worker, args=(i,)) for i in range(8)]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join()
    finally:
        sys.setswitchinterval(old_interval)
    assert errors == []
    assert held.held() == 0


def test_non_leading_matched_values_index_into_match_names() -> None:
    held, request = RequestValues(), info("a=unused0&b=alice&c=unused2&d=bravo")
    match = held.match(request, "select * from t where x = 'alice' and y = 'bravo'", "sql")
    assert match.names == ("b", "d")
    assert [index for index, _, _ in match.spans] == [0, 1]


def test_miss_cache_and_seen_ring_separate_all_four_sink_kinds() -> None:
    held, request = RequestValues(), info("v=needle")
    miss_text = "select 1"
    for kind in ("file", "command", "sql", "url"):
        assert held.match(request, miss_text, kind).flags == 0  # type: ignore[arg-type]
        assert held.match(request, miss_text, kind).flags == F_REPEATED  # type: ignore[arg-type]

    hit_text = "needle"
    first = held.match(request, hit_text, "command")
    assert first.names == ("v",)
    held.mark_seen(request.id, first)
    assert held.match(request, hit_text, "command").flags & F_SEEN
    assert not (held.match(request, hit_text, "sql").flags & F_SEEN)
    assert not (held.match(request, hit_text, "url").flags & F_SEEN)


def test_a_parameter_hash_covers_the_text_without_the_other_parameters() -> None:
    match = RequestValues().match(info("a=alpha&b=bravo"), "x alpha y bravo z", "file")
    assert match.hashes == (keyed_hash("x alpha y  z"), keyed_hash("x  y bravo z"))


def test_no_parameter_hash_is_kept_when_the_spans_may_not_cover_the_text() -> None:
    match = RequestValues().match(info("a=alpha&b=bravo"), "alpha bravo " + "alpha " * 20, "file")
    assert match.flags & F_OVERFLOW
    assert match.hashes == ()


CREDENTIAL_NAMES = (
    "password",
    "passwd",
    "secret",
    "token",
    "apikey",
    "api-key",
    "api_key",
    "authorization",
    "proxy-authorization",
    "cookie",
)


@pytest.mark.parametrize("name", [*CREDENTIAL_NAMES, "Token", "API_KEY", "to%6Ben"])
def test_a_value_named_like_a_credential_is_held_for_redaction_only(name: str) -> None:
    # adapted from: RequestValues.bridgeSensitiveName and AgentRequestValues.isExactCredentialName, which hold no value
    match = RequestValues().match(info(f"{name}=plainword"), "/srv/plainword/a.txt", "file")
    assert match.redact_only == frozenset(match.names)
    assert match.redacted == f"/srv/{{{match.names[0]}}}/a.txt"


@pytest.mark.parametrize("name", ["session_id", "auth", "access_token", "tokens", "keyword", "author", "%ZZ", "a b"])
def test_only_the_exact_credential_names_are_held_for_redaction_only(name: str) -> None:
    # ported: AgentRequestValuesTests.structuredBodiesCustomHeadersAndCrossPlatformFilePathsPreserveRedactionAndFilterSecrets  # noqa: E501
    match = RequestValues().match(info(f"{name}=plainword"), "/srv/plainword/a.txt", "file")
    assert len(match.names) == 1
    assert match.redact_only == frozenset()


@pytest.mark.parametrize("query", ["token=plainword&q=plainword", "q=plainword&token=plainword"])
def test_a_value_given_under_a_credential_name_and_another_one_belongs_to_the_other(query: str) -> None:
    held = RequestValues()
    match = held.match(info(query), "/srv/plainword", "file")
    assert match.names == ("q",)
    assert match.redact_only == frozenset()
    assert held.status()["values"] == 1


def test_a_credential_value_has_no_hash_and_leaves_the_one_of_another_parameter() -> None:
    def hashes(token: str, q: str) -> tuple[int, ...]:
        return RequestValues().match(info(f"token={token}&q={q}"), f"/srv/{token}/{q}", "file").hashes

    first, other_token, other_q = (
        hashes("plainword", "alpha"),
        hashes("otherword", "alpha"),
        hashes("plainword", "bravo"),
    )
    assert first[0] == 0
    assert first[1] == other_token[1] != 0
    assert first[1] != other_q[1]


@pytest.mark.parametrize(
    ("value", "text"),
    [("../../etc/passwd", "a\\..\\..\\etc\\passwd"), ("..\\x\\y", "a/../x/y")],
    ids=["slashes given", "backslashes given"],
)
def test_a_separator_of_a_file_path_matches_either_way_and_keeps_the_length(value: str, text: str) -> None:
    # ported: AgentRequestValuesTests.structuredBodiesCustomHeadersAndCrossPlatformFilePathsPreserveRedactionAndFilterSecrets  # noqa: E501
    match = RequestValues().match(info(path={"f": value}), text, "file")
    assert match.spans == ((0, 2, len(text)),)
    assert match.redacted == text[:2] + "{f}"


def test_file_separators_match_with_a_common_prefix() -> None:
    # the prefix the values share is written with the separator the path does not have
    match = RequestValues().match(info(path={"a": "in\\q3\\x", "b": "in\\q3\\y"}), "/srv/in/q3/y", "file")
    assert match.names == ("b",)


def test_file_separators_match_in_a_partly_scanned_path() -> None:
    match = RequestValues().match(info(path={"f": "..\\etc"}), "../etc" + "x" * MAX_SCAN, "file")
    assert match.names == ("f",)


def test_a_path_value_set_after_the_first_file_check_matches_with_either_separator() -> None:
    held, request = RequestValues(), info("a=zzzz")
    held.match(request, "in/quarterly", "file")
    assert request.scope is not None
    request.scope["path_params"] = {"name": "in\\quarterly"}
    assert held.match(request, "in/quarterly", "file").names == ("name",)


@pytest.mark.parametrize("more", ["", "x" * MAX_SCAN], ids=["whole", "partly scanned"])
@pytest.mark.parametrize("kind", ["sql", "command", "url", "expression", "template"])
def test_a_separator_outside_a_file_path_matches_only_as_given(kind: Any, more: str) -> None:
    held, text = RequestValues(), "x ../etc" + more
    assert held.match(info(path={"f": "..\\etc"}), text, kind).names == ()
    assert held.match(info(path={"f": "../etc"}, request_id="b" * 16), text, kind).names == ("f",)


def test_a_parameter_name_may_hold_a_colon() -> None:
    # adapted from: RequestValues.validName (:603-625)
    match = RequestValues().match(info("filter:name=alpha"), "x/alpha", "file")
    assert match.names == ("filter:name",)


def test_the_status_counts_the_values_kept_for_matching() -> None:
    held, request = RequestValues(), info("a=alpha&b=bravo&short=abc&again=alpha&token=plainword")
    held.match(request, "x/none", "file")
    assert held.status()["values"] == 2
    assert request.scope is not None
    request.scope["path_params"] = {"id": "charlie"}
    held.match(request, "x/other", "file")
    assert held.status()["values"] == 3
    held.end(request.id)
    assert held.status()["values"] == 3


def test_a_request_with_credential_values_only_counts_no_check() -> None:
    held, request = RequestValues(), info("token=plainword")
    held.match(request, "x/none", "file")
    held.match(request, "y" * (MAX_SCAN + 1), "file")
    assert held.status()["checks"] == 0


def test_a_long_credential_value_is_no_gap_in_matching() -> None:
    # adapted from: RequestValues.add (:562-566), which leaves the name out before it reads the length
    held = RequestValues()
    held.match(info("token=" + "x" * 300), "x/none", "file")
    assert held.status()["valuesTooLong"] == 0


def test_a_credential_value_past_the_last_one_kept_is_no_gap_in_matching() -> None:
    # adapted from: RequestValues.add (:562-566)
    query = "&".join(f"p{i}=value{i:02d}" for i in range(MAX_VALUES))
    credential, other = RequestValues(), RequestValues()
    credential.match(info(f"{query}&token=plainword"), "x/none", "file")
    other.match(info(f"{query}&q=plainword"), "x/none", "file")
    assert credential.status()["valuesOverCount"] == 0
    assert other.status()["valuesOverCount"] == 1


_FULL = "&".join(f"p{i}=value{i:02d}" for i in range(MAX_VALUES))


@pytest.mark.parametrize(
    ("query", "count"),
    [
        ("token=" + "x" * (MAX_LENGTH + 1), 1),
        ("token=abc&password=" + "x" * 300, 2),
        (f"{_FULL}&token=plainword", 1),
        (f"{_FULL}&token=value00", 0),
        ("token=" + "x" * MAX_LENGTH, 0),
        ("token=&password=plainword", 0),
        ("q=abc&name=" + "x" * 300, 0),
        (f"{_FULL}&q=plainword", 0),
    ],
    ids=[
        "long",
        "short and long",
        "past the last",
        "held already",
        "held",
        "empty",
        "not credentials",
        "no credential",
    ],
)
def test_a_credential_value_that_cannot_be_held_has_a_count_of_its_own(query: str, count: int) -> None:
    # adapted from: RequestValues.add (:562-566): BootUI holds and redacts no such value, so it has nothing to count
    held = RequestValues()
    held.match(info(query), "x/none", "file")
    assert held.status().get("credentialsNotHeld") == count


@pytest.mark.parametrize(
    "query",
    [
        "a=alpha&b=%ZZbad",
        "a=alpha&" + "x=" + "y" * MAX_QUERY,
        "&".join(f"p{i}=v{i % 3}" for i in range(65)),
        "&".join(f"p{i}=v+{i % 3}" for i in range(65)),
    ],
    ids=["undecodable", "long", "pairs", "decoded-pairs"],
)
def test_a_query_read_in_part_is_counted(query: str) -> None:
    # adapted from: AgentRequestValues.Values.add and addQuery (:310-313, :638-640), the adapter's own skips
    held = RequestValues()
    held.match(info(query, path={"id": "charlie"}), "x/none", "file")
    assert held.status()["pairsSkipped"] == 1


def test_a_request_whose_only_value_cannot_be_read_is_counted_once() -> None:
    held, request = RequestValues(), info("b=%ZZbad", path={})
    held.match(request, "x/none", "file")
    held.match(request, "x/other", "file")
    assert held.status()["pairsSkipped"] == 1


def test_a_query_read_whole_is_no_gap() -> None:
    held = RequestValues()
    held.match(info("a=alpha&b=b+c&flag&short=1"), "x/none", "file")
    assert held.status()["pairsSkipped"] == 0


def test_a_path_value_of_another_type_is_counted() -> None:
    held = RequestValues()
    held.match(info(path={"id": "charlie", "when": object()}), "x/none", "file")
    assert held.status()["pairsSkipped"] == 1


def test_an_expired_request_and_an_overflowed_text_are_counted() -> None:
    now = [0.0]
    held = RequestValues(clock=lambda: now[0])
    held.match(info("v=needle"), "needle " * 9, "command")
    assert held.status()["overflow"] == 1
    now[0] = DEADLINE_SECONDS + 1
    held.end("b" * 16)
    assert held.status()["expired"] == 1


_ASKED: list[str] = []  # the special methods of the application's classes that ran


def _recorded(name: str, base: type) -> Any:
    def method(self: Any, *args: Any) -> Any:
        _ASKED.append(name)
        return getattr(base, name)(self, *args)

    return method


_KIND = type("_Kind", (type,), {name: _recorded(name, type) for name in ("__eq__", "__hash__")})
_NAMES = ("__len__", "__iter__", "__getitem__", "__contains__", "__eq__", "__hash__", "__str__", "__repr__", "__bool__")


def _host(value: Any, *more: str) -> Any:
    """``value`` as a class of the application holds it, one that tells which of its methods ran."""
    base = type(value)
    methods = {name: _recorded(name, base) for name in (*_NAMES, *more) if hasattr(base, name)}
    return _KIND("_Host", (base,), methods)(value)


def _with(**scope: Any) -> RequestInfo:
    return RequestInfo("a" * 16, "ctx", "GET", "/", None, 0, None, scope=scope)


_UNREAD: dict[str, Callable[[], RequestInfo]] = {
    "path parameters": lambda: _with(path_params=_host({"id": "charlie"}, "get", "items"), query_string=b""),
    "path name": lambda: _with(path_params={_host("id"): "charlie"}, query_string=b""),
    "path value": lambda: _with(path_params={"id": _host("charlie")}, query_string=b""),
    "query of the application": lambda: _with(path_params={}, query_string=_host(b"id=charlie", "decode")),
    "query as text": lambda: _with(path_params={}, query_string="id=charlie"),
    "query as a bytearray": lambda: _with(path_params={}, query_string=bytearray(b"id=charlie")),
    "scope": lambda: replace(_with(), scope=_host({"query_string": b"id=charlie"}, "get", "items")),
}
unread = pytest.mark.parametrize("source", [*_UNREAD])


@unread
def test_a_source_that_is_not_read_for_its_type_is_counted_once_and_never_asked(source: str) -> None:
    held, request = RequestValues(), _UNREAD[source]()
    _ASKED.clear()
    for text in ("in/charlie.txt", "in/charlie.csv", "in/other.txt"):
        assert held.match(request, text, "file").names == ()
        assert not held.holds(request)
    assert held.gaps == {"pairsSkipped": 1}
    assert _ASKED == []


@unread
def test_a_text_after_the_response_is_counted_for_a_source_that_is_not_read_and_never_asked(source: str) -> None:
    held, request = RequestValues(), _UNREAD[source]()
    request.finished_ns = 1
    _ASKED.clear()
    assert held.match(request, "in/charlie.txt", "file").names == ()
    assert held.gaps == {"late": 1}
    assert _ASKED == []


@pytest.mark.parametrize("before", [None, {}, {"id": "bravo"}], ids=["none", "empty", "plain"])
@pytest.mark.parametrize("between", [None, {"id": "delta"}], ids=["at once", "after a plain one"])
def test_path_parameters_replaced_by_mappings_of_the_application_are_counted_once(before: Any, between: Any) -> None:
    held, request = RequestValues(), _with(path_params=before, query_string=b"q=needle")
    assert request.scope is not None
    held.match(request, "in/0.txt", "file")
    assert held.gaps == {}
    for number_, path in enumerate((_host({"id": "charlie"}), between, _host({"id": "charlie"}))):
        request.scope["path_params"] = path
        held.match(request, f"in/{number_}.csv", "file")
    assert held.gaps == {"pairsSkipped": 1}


def test_a_query_and_path_parameters_that_are_not_read_are_two_sources() -> None:
    held, request = RequestValues(), _with(path_params=_host({"id": "charlie"}), query_string="q=needle")
    held.match(request, "in/charlie.txt", "file")
    assert held.gaps == {"pairsSkipped": 2}


@pytest.mark.parametrize("finished", [None, 1], ids=["running", "finished"])
@pytest.mark.parametrize(
    "scope",
    [None, {}, {"path_params": None, "query_string": None}, {"path_params": {}, "query_string": b""}],
    ids=["no scope", "missing", "none", "empty"],
)
def test_a_request_that_brings_no_value_is_no_gap(scope: dict[str, Any] | None, finished: int | None) -> None:
    held, request = RequestValues(), replace(_with(), scope=scope, finished_ns=finished)
    held.match(request, "in/charlie.txt", "file")
    assert held.gaps == {}
    assert held.held() == 0
