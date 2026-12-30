import collections
import copy
import time

import pytest

from sharpit.engine.capture.journal import RuntimeJournal
from sharpit.engine.collectors.sideeffects.store import (
    MAX_ROWS_PER_SENSOR,
    SideEffectsStore,
)
from sharpit.engine.collectors.sideeffects.wording import OTHER, SEEN_ONCE
from sharpit.engine.sensors.sinks.checks import WEAK_DIGEST


class FakeSensorRows:
    def __init__(self) -> None:
        self.queues: dict[str, list[dict[str, object]]] = collections.defaultdict(list)
        self.drops: dict[str, int] = collections.defaultdict(int)
        self.clear_times: dict[str, int] = collections.defaultdict(int)

    def append(self, row: dict[str, object]) -> None:
        sensor = str(row.get("sensor") or row.get("source") or "processes")
        self.queues[sensor].append(row)

    def drain(self, sensor: str) -> list[dict[str, object]]:
        items = list(self.queues[sensor])
        self.queues[sensor].clear()
        return items

    def dropped(self, sensor: str) -> int:
        return self.drops[sensor]

    def cleared_at(self, sensor: str) -> int:
        return self.clear_times[sensor]

    def clear(self, sensor: str, now: int) -> None:
        self.queues[sensor].clear()
        self.clear_times[sensor] = now


def sink_row(
    request: int | str,
    target: str,
    *,
    kind: str = "command",
    raw_hash: int = 1,
    redacted_hash: int = 2,
    parameter: str = "param",
    numeric: bool = False,
    position_unknown: bool = False,
    at: int = 1_000_000,
    route: str = "GET /search",
) -> dict[str, object]:
    return {
        "source": "security-sinks",
        "kind": kind,
        "target": target,
        "parameter": parameter,
        "numeric": numeric,
        "positionUnknown": position_unknown,
        "callSite": "demo:run",
        "at": at,
        "requestId": f"{request:016x}" if isinstance(request, int) else str(request),
        "rawHash": raw_hash,
        "redactedHash": redacted_hash,
        "route": route,
    }


def process_row(
    target: str,
    *,
    at: int = 1_000_000,
    request: int | str | None = None,
    route: str | None = None,
) -> dict[str, object]:
    row: dict[str, object] = {
        "source": "processes",
        "kind": "start",
        "target": target,
        "at": at,
        "callSite": "demo:run",
    }
    if request is not None:
        row["requestId"] = f"{request:016x}" if isinstance(request, int) else str(request)
    if route is not None:
        row["route"] = route
    return row


def file_row(
    target: str,
    *,
    kind: str = "read",
    at: int = 1_000_000,
    request: int | str | None = None,
    route: str | None = None,
    location: str | None = None,
) -> dict[str, object]:
    row: dict[str, object] = {
        "source": "files",
        "kind": kind,
        "target": target,
        "at": at,
        "callSite": "demo:run",
    }
    if request is not None:
        row["requestId"] = f"{request:016x}" if isinstance(request, int) else str(request)
    if route is not None:
        row["route"] = route
    if location is not None:
        row["location"] = location
    return row


# ported: SecuritySinksStoreTests.repeatedTextsNeverFillTheConfirmationsAndADifferentValueConfirms
def test_repeated_texts_never_fill_the_confirmations_and_a_different_value_confirms() -> None:
    rings = FakeSensorRows()
    store = SideEffectsStore(rings)
    for req in range(1, 6):
        rings.append(
            sink_row(
                req,
                "convert, argument 1",
                kind="command",
                parameter="sort",
                raw_hash=11,
                redacted_hash=7,
                numeric=True,
            )
        )
    store.drain()
    assert store.rows_of("security-sinks") == []
    assert store.unconfirmed() == 1

    rings.append(
        sink_row(
            6,
            "convert, argument 1",
            kind="command",
            parameter="sort",
            raw_hash=12,
            redacted_hash=7,
            numeric=True,
        )
    )
    store.drain()
    rows = store.rows_of("security-sinks")
    assert len(rows) == 1
    row = rows[0]
    assert row.detail is not None
    assert "argument 1 of `convert`" in row.detail
    assert SEEN_ONCE not in row.detail
    assert row.count == 6
    assert store.unconfirmed() == 0


# adapted from: SecuritySinksStoreTests.pastTheCapsAnUnconfirmedMatchIsNotShownAndTheOtherRowClaimsNoLiteral
def test_past_the_caps_an_unconfirmed_match_is_not_shown_and_the_other_row_counts_it() -> None:
    rings = FakeSensorRows()
    store = SideEffectsStore(rings, max_rows_per_sensor=1)
    rings.append(
        sink_row(
            1,
            "convert, argument 1",
            parameter="name",
            raw_hash=1,
            redacted_hash=2,
            numeric=False,
        )
    )
    rings.append(
        sink_row(
            1,
            "resize, argument 1",
            parameter="sort",
            raw_hash=3,
            redacted_hash=4,
            numeric=True,
        )
    )
    rings.append(
        sink_row(
            1,
            "optimize, argument 1",
            parameter="name",
            raw_hash=5,
            redacted_hash=6,
            numeric=False,
        )
    )
    store.drain()
    rows = store.rows_of("security-sinks")
    assert len(rows) == 2
    other = rows[1]
    assert other.scope == "other"
    assert other.count == 1
    assert other.detail == OTHER
    assert store.unconfirmed() == 1


# ported: SecuritySinksStoreTests.aMatchWhoseRedactedTextWasNotKeptIsNeverConfirmed
def test_a_match_whose_redacted_text_was_not_kept_is_never_confirmed() -> None:
    rings = FakeSensorRows()
    store = SideEffectsStore(rings)
    rings.append(
        sink_row(
            1,
            "(text not kept)",
            parameter="param",
            raw_hash=1,
            redacted_hash=0,
            position_unknown=True,
        )
    )
    rings.append(
        sink_row(
            2,
            "(text not kept)",
            parameter="param",
            raw_hash=2,
            redacted_hash=0,
            position_unknown=True,
        )
    )
    store.drain()
    assert store.rows_of("security-sinks") == []
    assert store.unconfirmed() == 1


# adapted from: SecuritySinksStoreTests.aValueInsideTrueFalseOrANumberWaitsAndOneCrossingALiteralStandsAlone
def test_a_number_and_an_unknown_position_wait_and_a_plain_value_stands_alone() -> None:
    rings = FakeSensorRows()
    store = SideEffectsStore(rings)
    rings.append(
        sink_row(
            1,
            "calc, argument 1",
            parameter="val",
            numeric=True,
            raw_hash=1,
            redacted_hash=2,
        )
    )
    store.drain()
    assert store.rows_of("security-sinks") == []

    rings.append(
        sink_row(
            3,
            "calc, argument 2",
            parameter="lat",
            position_unknown=True,
            raw_hash=5,
            redacted_hash=6,
        )
    )
    store.drain()
    assert store.rows_of("security-sinks") == []

    rings.append(
        sink_row(
            2,
            "run, argument 1",
            parameter="name",
            numeric=False,
            position_unknown=False,
            raw_hash=3,
            redacted_hash=4,
        )
    )
    store.drain()
    rows = store.rows_of("security-sinks")
    assert len(rows) == 1
    row = rows[0]
    assert row.target == "run, argument 1"
    assert row.detail is not None
    assert row.detail.endswith(SEEN_ONCE)


# ported: SideEffectsStoreTests.aSensorPastItsCapCountsTheRestInItsOtherRowWhichSortsLast
def test_a_sensor_past_its_cap_counts_the_rest_in_its_other_row_which_sorts_last() -> None:
    rings = FakeSensorRows()
    store = SideEffectsStore(rings)
    for i in range(MAX_ROWS_PER_SENSOR + 10):
        rings.append(file_row(f"./reports/report-{i}.csv"))
    store.drain()

    rows = store.rows_of("files")
    assert len(rows) == MAX_ROWS_PER_SENSOR + 1
    assert rows[-1].scope == "other"
    assert rows[-1].count == 10
    assert store.folded() == 10
    assert store.counts("files") == (MAX_ROWS_PER_SENSOR + 1, MAX_ROWS_PER_SENSOR + 10)


# adapted from: SideEffectsStoreTests.clearRecordingDropsRowsAndWaitingObservations
def test_clear_recording_drops_rows() -> None:
    rings = FakeSensorRows()
    store = SideEffectsStore(rings)
    rings.append(process_row("git"))
    rings.append(file_row("./data.csv"))
    store.drain()
    assert len(store.rows_of("processes")) == 1
    assert len(store.rows_of("files")) == 1

    store.clear(now=1_000_000)
    assert store.rows_of("processes") == []
    assert store.rows_of("files") == []
    assert store.counts("processes") == (0, 0)
    assert store.counts("files") == (0, 0)
    assert store.folded() == 0
    assert store.unconfirmed() == 0
    assert store.clears() == 1


# adapted from: SideEffectsStore.java:592-596 (confirmed() requires two different request ids)
def test_the_same_request_twice_never_confirms() -> None:
    rings = FakeSensorRows()
    store = SideEffectsStore(rings)
    rings.append(
        sink_row(
            1,
            "convert, argument 1",
            parameter="sort",
            raw_hash=11,
            redacted_hash=7,
            numeric=True,
        )
    )
    rings.append(
        sink_row(
            1,
            "convert, argument 1",
            parameter="sort",
            raw_hash=12,
            redacted_hash=7,
            numeric=True,
        )
    )
    store.drain()
    assert store.rows_of("security-sinks") == []
    assert store.unconfirmed() == 1


# adapted from: SideEffectsStore.java:575-576 (a raw text already remembered confirms nothing more)
def test_the_same_raw_text_from_two_requests_never_confirms() -> None:
    rings = FakeSensorRows()
    store = SideEffectsStore(rings)
    rings.append(
        sink_row(
            1,
            "convert, argument 1",
            parameter="sort",
            raw_hash=11,
            redacted_hash=7,
            numeric=True,
        )
    )
    rings.append(
        sink_row(
            2,
            "convert, argument 1",
            parameter="sort",
            raw_hash=11,
            redacted_hash=7,
            numeric=True,
        )
    )
    store.drain()
    assert store.rows_of("security-sinks") == []
    assert store.unconfirmed() == 1


# adapted from: SideEffectsService.java:2248
def test_a_row_queued_before_a_clear_is_never_shown_after_it() -> None:
    rings = FakeSensorRows()
    store = SideEffectsStore(rings)
    store.clear(now=2000)
    rings.append(process_row("git", at=1999))
    store.drain()
    assert store.rows_of("processes") == []
    assert store.cleared() == 1


# adapted from: SideEffectsService.java:2248
def test_a_row_after_a_clear_is_shown() -> None:
    rings = FakeSensorRows()
    store = SideEffectsStore(rings)
    store.clear(now=2000)
    rings.append(process_row("git", at=2001))
    store.drain()
    rows = store.rows_of("processes")
    assert len(rows) == 1
    assert store.cleared() == 0


def test_the_store_never_changes_a_ring_row() -> None:
    rings = FakeSensorRows()
    store = SideEffectsStore(rings)
    row = process_row("git", at=1000)
    rings.append(row)
    expected = copy.deepcopy(row)
    store.drain()
    assert row == expected
    assert len(store.rows_of("processes")) == 1


def test_rows_survive_journal_eviction() -> None:
    journal = RuntimeJournal(max_events=1)
    rings = FakeSensorRows()
    store = SideEffectsStore(rings)
    rings.append(process_row("git", at=1000))
    store.drain()
    assert len(store.rows_of("processes")) == 1
    journal.discard()
    assert len(store.rows_of("processes")) == 1


def test_a_process_or_file_row_is_shown_from_one_occurrence() -> None:
    rings = FakeSensorRows()
    store = SideEffectsStore(rings)
    rings.append(process_row("python", at=1000))
    rings.append(file_row("./output.log", at=1000))
    store.drain()
    assert len(store.rows_of("processes")) == 1
    assert len(store.rows_of("files")) == 1
    assert store.counts("processes") == (1, 1)
    assert store.counts("files") == (1, 1)


ROUTE_HIDDEN = "(route hidden)"


def _routed_store(hidden: list[bool]) -> tuple[FakeSensorRows, SideEffectsStore]:
    rings = FakeSensorRows()
    store = SideEffectsStore(
        rings,
        route_reader=lambda ids: dict.fromkeys(ids, "GET /files/{id}"),
        routes_hidden=lambda: hidden[0],
    )
    return rings, store


def _numeric_pair(rings: FakeSensorRows) -> None:
    for req, raw_hash in ((1, 11), (2, 12)):
        rings.append(
            sink_row(req, "open, argument 1", kind="file-path", raw_hash=raw_hash, redacted_hash=7, numeric=True)
        )


# adapted from: SideEffectsStoreTests.rowsHideTheirRouteOnReadWhileHttpExchangesIsHidden
def test_a_numeric_sink_match_confirms_across_two_requests_while_exchanges_is_off() -> None:
    hidden = [True]
    rings, store = _routed_store(hidden)
    _numeric_pair(rings)
    store.drain()
    rows = store.rows_of("security-sinks")
    assert [(row.scope, row.attribution) for row in rows] == [("route", ROUTE_HIDDEN)]
    assert rows[0].exemplar_request_ids == []
    assert store.unconfirmed() == 0


def test_rows_show_their_route_again_after_exchanges_is_re_enabled() -> None:
    hidden = [True]
    rings, store = _routed_store(hidden)
    _numeric_pair(rings)
    store.drain()
    hidden[0] = False
    rows = store.rows_of("security-sinks")
    assert [row.attribution for row in rows] == ["GET /files/{id}"]
    assert rows[0].exemplar_request_ids == [f"{1:016x}", f"{2:016x}"]


def test_rows_recorded_while_exchanges_was_on_are_hidden_after_it_is_disabled() -> None:
    hidden = [False]
    rings, store = _routed_store(hidden)
    rings.append(sink_row(1, "convert, argument 1", route="GET /files/{id}"))
    store.drain()
    assert [row.attribution for row in store.rows_of("security-sinks")] == ["GET /files/{id}"]
    hidden[0] = True
    rows = store.rows_of("security-sinks")
    assert [row.attribution for row in rows] == [ROUTE_HIDDEN]
    assert rows[0].exemplar_request_ids == []


def test_unowned_rows_never_wait_or_drop() -> None:
    from sharpit.engine.sensors.rows import RING_CAPACITY

    rings, store = _routed_store([False])
    for _ in range(RING_CAPACITY):
        rings.append(file_row("./burst.txt"))
    unowned_sink = sink_row(1, "convert, argument 1")
    del unowned_sink["requestId"]
    rings.append(unowned_sink)
    rings.append(process_row("python"))
    store.drain()
    assert store.counts("security-sinks") == (1, 1)
    assert store.counts("processes") == (1, 1)
    assert [store.dropped(sensor) for sensor in ("files", "processes", "security-sinks")] == [0, 0, 0]


# ported: SecuritySinksStoreTests.aValueInsideTrueFalseOrANumberWaitsAndOneCrossingALiteralStandsAlone
def test_a_value_outside_a_literal_or_in_a_bare_literal_waits_and_crossing_stands_alone() -> None:
    rings = FakeSensorRows()
    store = SideEffectsStore(rings)
    rings.append(
        {
            **sink_row(
                1,
                "select * from orders order by {sort}",
                kind="SQL text",
                parameter="sort",
                raw_hash=1,
                redacted_hash=10,
            ),
            "location": "outside a literal",
            "bareLiteral": False,
            "crossesLiteral": False,
        }
    )
    rings.append(
        {
            **sink_row(
                1, "select * from t where active = {on}", kind="SQL text", parameter="on", raw_hash=2, redacted_hash=20
            ),
            "location": "inside a literal",
            "bareLiteral": True,
            "crossesLiteral": False,
        }
    )
    rings.append(
        {
            **sink_row(
                1,
                "select * from places where lat = {lat}",
                kind="SQL text",
                parameter="lat",
                raw_hash=3,
                redacted_hash=30,
                numeric=True,
            ),
            "location": "outside a literal",
            "bareLiteral": True,
            "crossesLiteral": True,
        }
    )
    store.drain()
    assert store.rows_of("security-sinks") == []
    assert store.unconfirmed() == 3

    rings.append(
        {
            **sink_row(
                2,
                "select * from users where name = {name}",
                kind="SQL text",
                parameter="name",
                raw_hash=4,
                redacted_hash=40,
            ),
            "location": "outside a literal",
            "bareLiteral": False,
            "crossesLiteral": True,
        }
    )
    store.drain()
    rows = store.rows_of("security-sinks")
    assert len(rows) == 1
    assert rows[0].parameter == "name"
    assert rows[0].detail is not None
    assert rows[0].detail.endswith(SEEN_ONCE)

    rings.append(
        {
            **sink_row(
                2,
                "select * from orders order by {sort}",
                kind="SQL text",
                parameter="sort",
                raw_hash=5,
                redacted_hash=10,
            ),
            "location": "outside a literal",
            "bareLiteral": False,
            "crossesLiteral": False,
        }
    )
    store.drain()
    rows = store.rows_of("security-sinks")
    assert len(rows) == 2
    confirmed = next(r for r in rows if r.parameter == "sort")
    assert confirmed.detail is not None
    assert "appeared outside a literal" in confirmed.detail
    assert SEEN_ONCE not in confirmed.detail


def test_a_security_sinks_row_with_none_target_keeps_text_not_kept() -> None:
    rings = FakeSensorRows()
    store = SideEffectsStore(rings)
    row = sink_row(1, "(text not kept)", kind="SQL text", parameter="name", raw_hash=1, redacted_hash=0)
    row["target"] = None
    row["location"] = "inside a literal"
    rings.append(row)
    store.drain()
    rows = store.rows_of("security-sinks")
    assert len(rows) == 1
    assert rows[0].target == "(text not kept)"


def _waiting(request: int, target: str, *, at: int = 1_000_000, raw_hash: int = 1) -> dict[str, object]:
    """A match shown only once a second request confirms it."""
    return sink_row(request, target, numeric=True, at=at, raw_hash=raw_hash)


def _targets(store: SideEffectsStore) -> set[str]:
    return {key.target for key in store._store_rows}


def test_at_the_cap_the_least_recently_seen_unconfirmed_match_makes_room() -> None:
    # adapted from: SideEffectsStore.evictUnconfirmed (:1243-1260)
    rings = FakeSensorRows()
    store = SideEffectsStore(rings, max_rows_per_sensor=3)
    for target, at in (("a", 30), ("b", 10), ("c", 20), ("b", 40)):
        rings.append(_waiting(1, target, at=at))
    rings.append(_waiting(1, "d", at=50))
    store.drain()
    assert _targets(store) == {"a", "b", "d"}
    assert store.unconfirmed() == 4


def test_a_match_seen_after_the_cap_is_confirmed_by_a_second_request() -> None:
    rings = FakeSensorRows()
    store = SideEffectsStore(rings, max_rows_per_sensor=2)
    for index in range(20):
        rings.append(_waiting(index, f"noise-{index}", at=index + 1))
    rings.append(_waiting(100, "convert, argument 1", at=100, raw_hash=11))
    rings.append(_waiting(101, "convert, argument 1", at=101, raw_hash=12))
    store.drain()
    assert [row.target for row in store.rows_of("security-sinks")] == ["convert, argument 1"]


def test_at_the_cap_a_shown_match_never_makes_room() -> None:
    # adapted from: SideEffectsStore.evictUnconfirmed (:1247), ``!row.shown()``
    rings = FakeSensorRows()
    store = SideEffectsStore(rings, max_rows_per_sensor=2)
    rings.append(_waiting(1, "confirmed", at=1, raw_hash=11))
    rings.append(_waiting(2, "confirmed", at=2, raw_hash=12))
    rings.append(sink_row(1, "alone", at=1))
    for index in range(5):
        rings.append(_waiting(3, f"late-{index}", at=10 + index))
    store.drain()
    assert _targets(store) == {"confirmed", "alone"}
    assert store.unconfirmed() == 5


def test_the_run_cap_makes_room_among_the_matches_only() -> None:
    rings = FakeSensorRows()
    store = SideEffectsStore(rings, max_rows=2)
    rings.append(process_row("git", at=1))
    rings.append(_waiting(1, "first", at=2))
    rings.append(_waiting(1, "second", at=3))
    store.drain()
    assert _targets(store) == {"git", "second"}


def test_a_match_that_made_room_leaves_none_while_other_rows_hold_the_run_cap() -> None:
    # adapted from: SideEffectsStore.aggregate (:1196-1200)
    rings = FakeSensorRows()
    store = SideEffectsStore(rings, max_rows=1)
    rings.append(_waiting(1, "first", at=1))
    store.drain()
    rings.append(process_row("git", at=2))
    store.drain()
    rings.append(_waiting(1, "second", at=3))
    store.drain()
    assert _targets(store) == {"Other"}
    assert store.unconfirmed() == 2


def test_a_match_that_made_room_no_longer_counts_against_its_sensor() -> None:
    # adapted from: SideEffectsStore.evictUnconfirmed (:1256)
    rings = FakeSensorRows()
    store = SideEffectsStore(rings, max_rows=2, max_rows_per_sensor=2)
    rings.append(process_row("git", at=1))
    for index in range(3):
        rings.append(_waiting(1, f"early-{index}", at=2 + index))
    store.drain()
    rings.clear("processes", 10)
    rings.append(_waiting(1, "late", at=20))
    store.drain()
    assert _targets(store) == {"early-2", "late"}


@pytest.mark.parametrize("whole", [True, False], ids=["recording", "sensor"])
def test_a_clear_resets_the_matches_past_the_cap_and_the_order_they_make_room_in(whole: bool) -> None:
    # adapted from: SideEffectsStore.clear (:896)
    rings = FakeSensorRows()
    store = SideEffectsStore(rings, max_rows_per_sensor=1)
    rings.append(_waiting(1, "a", at=1))
    rings.append(_waiting(1, "b", at=2))
    store.drain()
    assert store.unconfirmed() == 2
    if whole:
        store.clear(now=10)
    else:
        rings.clear("security-sinks", 10)
        store.drain()
    assert store.unconfirmed() == 0
    rings.append(_waiting(1, "c", at=20))
    rings.append(_waiting(1, "d", at=21))
    store.drain()
    assert _targets(store) == {"d"}


def test_a_match_waiting_for_its_route_counts_as_not_shown_and_a_check_does_not() -> None:
    # ported: SecuritySinksServiceTests.aSinkMatchWaitingForItsRequestRouteCannotLookClean
    rings = FakeSensorRows()
    routes: dict[str, str] = {}
    store = SideEffectsStore(rings, route_reader=lambda ids: {key: routes[key] for key in ids if key in routes})
    now = time.time_ns() // 1_000_000
    rings.append(sink_row(1, "convert, argument 1", at=now))
    rings.append(sink_row(2, "MD5", kind=WEAK_DIGEST, at=now))
    rings.append(process_row("git", request=1, at=now))
    store.drain()
    assert store.unconfirmed() == 1
    routes[f"{1:016x}"] = "GET /search"
    assert store.pending is not None
    store.pending._last_read = 0
    store.drain()
    assert store.unconfirmed() == 0


def test_a_row_the_full_store_has_no_other_row_for_is_counted_as_dropped() -> None:
    # adapted from: SideEffectsStore.aggregate (:1218-1220)
    rings = FakeSensorRows()
    store = SideEffectsStore(rings, max_rows=1)
    for index in range(6):
        rings.append(sink_row(1, "x", kind=f"kind-{index}"))
    store.drain()
    assert store.dropped("security-sinks") == 2


def test_an_unconfirmed_match_evicts_past_an_other_row_overflow_and_is_kept() -> None:
    rings = FakeSensorRows()
    store = SideEffectsStore(rings, max_rows=4, max_rows_per_sensor=4)
    rings.append(_waiting(1, "s1", at=1))
    rings.append(_waiting(1, "s2", at=2))
    store.drain()
    rings.append(process_row("p1", at=3))
    rings.append(process_row("p2", at=4))
    rings.append(process_row("p3", at=5))  # folds into Other -> len(_store_rows) == 5
    store.drain()
    assert len(store._store_rows) == 5
    rings.append(_waiting(1, "s3", at=6, raw_hash=11))
    store.drain()
    assert "s3" in _targets(store)
    assert len(store._store_rows) == 4
    assert store.unconfirmed() == 3
    rings.append(_waiting(2, "s3", at=7, raw_hash=12))
    store.drain()
    assert [row.target for row in store.rows_of("security-sinks")] == ["s3"]
