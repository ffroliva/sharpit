from __future__ import annotations

import enum
import importlib
import importlib.util
import json
import re
import threading
import time
from collections import Counter, deque
from dataclasses import fields
from typing import Any

import pytest
from tests.overhead import check_budget, paired_reading

from sharpit.engine.capture import CaptureState
from sharpit.engine.masking import Exposure, Masker
from sharpit.settings import load_settings


def _journal_module():
    spec = importlib.util.find_spec("sharpit.engine.capture.journal")
    assert spec is not None, "runtime journal module is missing"
    return importlib.import_module("sharpit.engine.capture.journal")


def test_journal_off_allocates_nothing() -> None:
    from fastapi.testclient import TestClient

    from fastapi import FastAPI
    from sharpit import install

    assert getattr(CaptureState(), "journal", None) is None
    assert _journal_module().NULL_SINK.offer({"source": "test"}) is False
    app = FastAPI()
    handle = install(app, enabled="ON", show_banner=False, runtime_journal_enabled=False)
    try:
        before = {thread.ident for thread in threading.enumerate()}
        with TestClient(app) as client:
            client.get("/sharpit/api/activity/journal")
            names = {hook.name for hook in handle.context.capture.hooks.hooks()}
            assert handle.context.capture.journal is None
            assert "runtime-journal" not in names
        assert {thread.ident for thread in threading.enumerate()} - before == set()  # no new thread; one may end
    finally:
        handle.uninstall_capture()


def test_journal_bounds_and_counts_drops() -> None:
    journal = _journal_module().RuntimeJournal(max_events=100, max_bytes=4096, queue_capacity=25)
    event = {"source": "test", "message": "x" * 100}

    def publish() -> None:
        for _ in range(5000):
            journal.offer(event)

    workers = [threading.Thread(target=publish) for _ in range(2)]
    for worker in workers:
        worker.start()
    for worker in workers:
        worker.join()
    status = journal.status()
    assert status["retainedEvents"] <= 100
    assert status["retainedBytes"] <= 4096
    assert status["evictedEvents"] + status["retainedEvents"] == 10_000, "every event is retained or counted evicted"
    assert status["droppedEvents"] == 0, "queue-capacity refuses nothing: there is no queue"
    assert sum(status["dropped"].values()) == status["droppedEvents"]


def test_request_routes_filters_outside_the_journal_lock() -> None:
    journal = _journal_module().RuntimeJournal(max_events=10, max_bytes=4096, sources=("http",))
    journal.offer({"source": "http", "requestId": "r1", "route": "GET /items"})
    lock_states: list[bool] = []

    class LockCheckingEvent(dict[str, object]):
        def get(self, key: str, default: Any = None) -> Any:
            lock_states.append(journal._lock._is_owned())
            return super().get(key, default)

    event, *stored = journal._events[0]
    journal._events[0] = (LockCheckingEvent(event), *stored)

    routes = journal.request_routes({"r1"})

    assert routes == {"r1": "GET /items"}
    assert lock_states
    assert not any(lock_states)


def test_an_offer_made_while_the_host_copy_runs_is_refused_and_counted() -> None:
    """The copy runs outside the lock, so only the thread's own flag stops an offer made from inside it."""
    journal = _journal_module().RuntimeJournal(max_events=10, max_bytes=4096, queue_capacity=10)
    event = {"source": "test", "message": "outer"}

    class Nested(dict):
        def items(self):
            journal.offer(event)
            return super().items()

    assert journal.offer(Nested(source="test", message="outer")) is True
    assert journal.status()["dropped"].get("reentrant", 0) == 1
    assert journal.status()["retainedEvents"] == 1


def test_a_host_repr_that_offers_does_not_recurse() -> None:
    """A host ``__repr__`` that offers an event holding another such object: bounded at one retained, none failed."""
    journal = _journal_module().RuntimeJournal(max_events=1000, max_bytes=100_000, sources=("test",))

    class Host:
        def __repr__(self) -> str:
            journal.offer({"source": "test", "value": Host()})
            return "host"

    assert journal.offer({"source": "test", "value": Host()}) is True
    status = journal.status()
    assert status["retainedEvents"] == 1
    assert status["dropped"] == {"reentrant": 1}


class _FiresMidWalk(deque):  # type: ignore[type-arg]
    """The ring: ``fire`` runs after its first item is yielded, in the middle of a read's iteration."""

    fire: Any = None

    def __iter__(self) -> Any:
        for n, item in enumerate(super().__iter__()):
            yield item
            if n == 0:
                self.fire()


class _CounterFiresMidWalk(Counter):  # type: ignore[type-arg]
    """The dropped counter: ``dict(counter)`` walks ``keys()``, and ``fire`` runs after its first key."""

    fire: Any = None

    def __iter__(self) -> Any:  # a Counter that iterates its own way is copied through ``keys()``
        return super().__iter__()

    def keys(self) -> Any:
        for n, key in enumerate(super().keys()):
            yield key
            if n == 0:
                self.fire()


@pytest.mark.parametrize(
    ("where", "read"), [("ring", "records"), ("ring", "view"), ("counters", "status"), ("counters", "view")]
)
def test_an_offer_made_while_this_thread_reads_under_the_lock_is_refused_and_counted(where: str, read: str) -> None:
    """A finalizer (garbage collection) can run in the middle of a read's iteration or counter copy, on this thread."""
    journal = _journal_module().RuntimeJournal(max_events=10, max_bytes=10_000, sources=("sql", "log"))
    journal.offer_flat({"source": "sql", "sql": "select 1"})
    journal.offer_flat({"source": "sql", "sql": "select 2"})
    nested: list[bool] = []
    # the ring case appends if it is let in; the counters case counts a refusal while the counter is being walked
    offered = {"source": "log", "level": "WARN"} if where == "ring" else {"source": "other"}

    def fire() -> None:
        if not nested:  # a finalizer: the offer is made from inside the read
            nested.append(journal.offer_flat(dict(offered)))

    before: dict[str, int] = {}
    if where == "ring":
        ring = _FiresMidWalk(journal._events)  # pyright: ignore[reportPrivateUsage]
        ring.fire = fire
        journal._events = ring  # pyright: ignore[reportPrivateUsage]
    else:
        journal.offer_flat({"source": "unconfigured"})  # one key to walk, so a refusal adds a SECOND while it runs
        before = {"unconfigured": 1}
        counter = _CounterFiresMidWalk(journal._dropped)  # pyright: ignore[reportPrivateUsage]
        counter.fire = fire
        journal._dropped = counter  # pyright: ignore[reportPrivateUsage]
    reads = {"records": lambda: journal.records("sql"), "view": lambda: journal.view(["sql"]), "status": journal.status}
    raised: list[str] = []
    try:
        reads[read]()
    except (ValueError, RuntimeError) as exc:  # the defect: an exception where a read is answered
        raised.append(f"{type(exc).__name__}: {exc}")
    assert raised == []
    assert nested == [False]
    assert journal.status()["dropped"] == {**before, "reentrant": 1}
    assert journal.status()["retainedEvents"] == 2


def test_a_finalizer_counting_another_key_during_a_counter_walk_does_not_resize_it() -> None:
    """``count_dropped("log")`` (the log tail's suspended-journal path) from a finalizer mid-walk adds no key."""
    journal = _journal_module().RuntimeJournal(max_events=10, max_bytes=10_000, sources=("sql",))
    journal.offer_flat({"source": "unconfigured"})
    counter = _CounterFiresMidWalk(journal._dropped)  # pyright: ignore[reportPrivateUsage]
    fired: list[None] = []
    counter.fire = lambda: fired or (fired.append(None), journal.count_dropped("log"))  # once: the next walk is ours
    journal._dropped = counter  # pyright: ignore[reportPrivateUsage]
    raised: list[str] = []
    try:
        journal.status()
    except RuntimeError as exc:  # the defect: an exception where a read is answered
        raised.append(str(exc))
    assert raised == []
    assert journal.status()["dropped"] == {"unconfigured": 1, "reentrant": 1}


def test_a_nested_offer_during_an_append_is_refused_before_it_copies_anything() -> None:
    journal = _journal_module().RuntimeJournal(max_events=10, max_bytes=10_000, sources=("sql", "log"))
    copied: list[str] = []
    nested: list[bool] = []

    class Spy(dict):  # type: ignore[type-arg]
        def items(self) -> Any:
            copied.append("items")
            return super().items()

    class Finalized:
        def __del__(self) -> None:
            nested.append(journal.offer(Spy(source="log", level="WARN")))

    class Slot(deque):  # type: ignore[type-arg]
        def append(self, item: Any) -> None:
            Finalized()
            super().append(item)

    journal._events = Slot()  # pyright: ignore[reportPrivateUsage]
    assert journal.offer({"source": "sql", "sql": "select 1"}) is True
    assert nested == [False]
    assert copied == []  # refused at entry: no host-side copy under the held lock


def test_the_host_copy_of_an_event_runs_outside_the_lock() -> None:
    """``__str__``/``__repr__`` of a host object run in ``_snapshot``: another thread must not wait on them."""
    journal = _journal_module().RuntimeJournal(max_events=10, max_bytes=10_000, sources=("log",))
    held: list[bool] = []

    class Host:
        def __repr__(self) -> str:
            held.append(journal._owned())  # pyright: ignore[reportPrivateUsage]
            return "host"

    assert journal.offer({"source": "log", "value": Host()}) is True
    assert held
    assert held == [False] * len(held)


def test_journal_masks_raw_events_when_records_are_read() -> None:
    module = _journal_module()
    journal = module.RuntimeJournal(
        max_events=10,
        max_bytes=4096,
        queue_capacity=10,
        masker=Masker(Exposure.MASKED, True),
    )
    raw = {"source": "test", "message": "password=canary-secret", "headers": {"Authorization": "Bearer canary-token"}}
    assert journal.offer(raw) is True
    assert raw["message"] == "password=canary-secret"
    serialized = json.dumps(journal.records("test"))
    assert "canary-secret" not in serialized
    assert "canary-token" not in serialized


def test_runtime_journal_settings_have_bootui_defaults_and_parse_values() -> None:
    setting_names = {item.name for item in fields(load_settings({}, {}))}
    assert "runtime_journal_enabled" in setting_names
    settings = load_settings(
        {},
        {
            "SHARPIT_RUNTIME_JOURNAL_ENABLED": "false",
            "SHARPIT_RUNTIME_JOURNAL_MAX_EVENTS": "123",
            "SHARPIT_RUNTIME_JOURNAL_MAX_BYTES": "2MB",
            "SHARPIT_RUNTIME_JOURNAL_QUEUE_CAPACITY": "44",
            "SHARPIT_RUNTIME_JOURNAL_SOURCES": "sql,http",
        },
    )
    assert settings.runtime_journal_enabled is False
    assert settings.runtime_journal_max_events == 123
    assert settings.runtime_journal_max_bytes == 2 * 1024 * 1024
    assert settings.runtime_journal_queue_capacity == 44
    assert settings.runtime_journal_sources == ("sql", "http")


def test_journal_status_dto_reads_live_values() -> None:
    journal = _journal_module().RuntimeJournal(max_events=10, max_bytes=4096, queue_capacity=8)
    journal.offer({"source": "test", "message": "hello"})
    dto = importlib.import_module("sharpit.engine.capture.activity").journal_status_dto(journal)
    assert dto["enabled"] is True
    assert dto["retainedEvents"] == 1
    assert dto["maxEvents"] == 10
    assert dto["maxBytes"] == 4096
    assert dto["queueCapacity"] == 8
    assert dto["recorded"] == {"test": 1}


def test_suspended_journal_counts_suspended_drops() -> None:
    journal = _journal_module().RuntimeJournal(max_events=10, max_bytes=4096, queue_capacity=10)
    journal.suspend()
    assert journal.offer({"source": "test"}) is False
    assert journal.status()["dropped"] == {"test": 1}, "dropped is keyed by source, as BootUI's is"
    journal.resume()
    assert journal.offer({"source": "test"}) is True


ACCEPTED_OFFER_BUDGET_NS = 20_000
EVICTED_OFFER_BUDGET_NS = 25_000


def test_journal_accepted_offer_overhead_budget() -> None:
    """Measured alone (-n 0, Windows 11, CPython 3.13): 3.6-4.1 µs per accepted offer over three runs.

    The budget leaves room for slower CI runners.

    "off" is the disabled journal (``NULL_SINK``) called the same way, so the overhead is the append itself.
    """
    _accepted_offer_budget(read=False)


def test_journal_accepted_offer_overhead_budget_with_a_feed_reader() -> None:
    """S22: the same budget while the Live Activity feed reads the round's journal every 50 ms."""
    _accepted_offer_budget(read=True)


def _accepted_offer_budget(*, read: bool) -> None:
    module = _journal_module()
    event = {"source": "http", "message": "GET /pets 200", "durationMs": 3}
    per_round = 500

    def round_of(sink: Any) -> float:
        start = time.perf_counter_ns()
        for _ in range(per_round):
            sink.offer(event)
        return (time.perf_counter_ns() - start) / per_round

    journals: list[Any] = []

    def offer_round() -> float:
        journal = module.RuntimeJournal(max_events=1000, max_bytes=1_000_000, queue_capacity=1000, sources=("http",))
        journals.append(journal)
        return round_of(journal)

    newest = (lambda: journals[-1] if journals else None) if read else None  # the active round's journal
    result = paired_reading(newest, lambda: round_of(module.NULL_SINK), offer_round, 60)
    assert all(journal.status()["recorded"] == {"http": per_round} for journal in journals), "timed the reject path"
    check_budget(
        "runtime journal offer" + (", feed read" if read else ""), result, ACCEPTED_OFFER_BUDGET_NS, "µs", 1000
    )


def test_journal_evicted_offer_overhead_budget() -> None:
    """Evicting offer on a full ring with the evicted-trace structure pre-filled to cap 16384.

    Budget (25 us) is chosen from the 20 us accepted-offer budget above with room for ring eviction and
    evicted-trace cap maintenance.
    """
    _evicted_offer_budget(read=False)


def test_journal_evicted_offer_overhead_budget_with_a_feed_reader() -> None:
    """S22: the same budget while the Live Activity feed reads the full ring every 50 ms."""
    _evicted_offer_budget(read=True)


def _evicted_offer_budget(*, read: bool) -> None:
    module = _journal_module()
    per_round = 500
    rounds = 60
    journal = module.RuntimeJournal(max_events=1000, max_bytes=10_000_000, queue_capacity=1000, sources=("http",))
    for idx in range(1000 + 16_384):
        journal.offer({"source": "http", "message": "GET /pets 200", "durationMs": 3, "traceId": f"pre-{idx}"})

    batches = [
        [
            {"source": "http", "message": "GET /pets 200", "durationMs": 3, "traceId": f"t-{r}-{i}"}
            for i in range(per_round)
        ]
        for r in range(rounds)
    ]
    off_idx = iter(range(rounds))
    on_idx = iter(range(rounds))

    def round_of(sink: Any, batch: list[dict[str, object]]) -> float:
        start = time.perf_counter_ns()
        for ev in batch:
            sink.offer(ev)
        return (time.perf_counter_ns() - start) / per_round

    result = paired_reading(
        (lambda: journal) if read else None,
        lambda: round_of(module.NULL_SINK, batches[next(off_idx)]),
        lambda: round_of(journal, batches[next(on_idx)]),
        rounds,
    )
    assert journal.status()["evictedEvents"] == 16_384 + rounds * per_round
    assert len(journal._evicted_traces) == 16_384
    check_budget(
        "runtime journal offer with eviction" + (", feed read" if read else ""),
        result,
        EVICTED_OFFER_BUDGET_NS,
        "µs",
        1000,
    )


def test_journal_does_not_import_request_journal() -> None:
    from pathlib import Path

    from tests.engine.test_import_boundary import imports

    src = Path(__file__).resolve().parents[3] / "src" / "sharpit" / "engine" / "capture"
    bad = [
        name
        for name in imports(src / "journal.py")
        if name == "sharpit.engine.capture.request_journal"
        or name.startswith("sharpit.engine.capture.request_journal.")
    ]
    assert bad == []
    dto = importlib.import_module("sharpit.engine.capture.request_journal.dto")
    assert dto.http_route.__module__ == dto.opens_execution.__module__
    assert dto.http_route.__module__ != "sharpit.engine.capture.request_journal.dto"


def test_an_unconfigured_source_is_dropped_and_counted() -> None:
    journal = _journal_module().RuntimeJournal(max_events=10, max_bytes=4096, queue_capacity=10, sources=("sql",))
    assert journal.offer({"source": "processes", "pid": 1}) is False
    status = journal.status()
    assert status["dropped"] == {"processes": 1}
    assert status["recorded"] == {}


def test_a_new_journal_source_is_refused_by_settings_until_it_is_catalogued() -> None:
    # "network" is the next sensor source (W6 S5): "processes" and "files" were catalogued by S3
    settings = load_settings({}, {"SHARPIT_RUNTIME_JOURNAL_SOURCES": "sql,network"})
    assert "Ignoring invalid SHARPIT_RUNTIME_JOURNAL_SOURCES value 'sql,network'" in settings.warnings
    assert "network" not in settings.runtime_journal_sources
    assert "sql" in settings.runtime_journal_sources


def test_offer_never_raises_into_the_host() -> None:
    journal = _journal_module().RuntimeJournal(max_events=10, max_bytes=4096, queue_capacity=10)

    class Broken(dict):
        def items(self):
            raise RuntimeError("a source built a bad event")

    assert journal.offer(Broken(source="test", payload={"x": 1})) is False
    assert journal.status()["dropped"] == {"failed": 1}


def test_the_journal_is_a_ring_that_keeps_the_newest_events() -> None:
    journal = _journal_module().RuntimeJournal(max_events=50, max_bytes=1_000_000, queue_capacity=10)
    accepted = [journal.offer({"source": "http", "i": i}) for i in range(57)]
    status = journal.status()
    assert all(accepted), "a full journal evicts; it never refuses"
    assert [event["i"] for event in journal.records("http")] == list(range(7, 57))
    assert status["evictedEvents"] == 7
    assert status["bindingBound"] == "COUNT"
    assert status["droppedEvents"] == 0


def test_the_byte_bound_is_named_when_the_count_is_exactly_full() -> None:
    journal = _journal_module().RuntimeJournal(max_events=2, max_bytes=100)
    journal.offer_flat({"source": "sql"}, 10, 1)
    journal.offer_flat({"source": "sql"}, 95, 1)
    assert journal.status()["bindingBound"] == "BYTES"


def test_the_byte_bound_evicts_the_oldest_events() -> None:
    event = {"source": "http", "message": "x" * 100}  # 6 + 4 + 7 + 100 = 117 estimated bytes
    journal = _journal_module().RuntimeJournal(max_events=1000, max_bytes=117 * 3, queue_capacity=1)
    accepted = [journal.offer(event) for _ in range(5)]
    status = journal.status()
    assert all(accepted)
    assert status["retainedEvents"] == 3
    assert status["retainedBytes"] <= 117 * 3
    assert status["evictedEvents"] == 2
    assert status["bindingBound"] == "BYTES"


def _masked_record(**fields: object) -> dict[str, object]:
    journal = _journal_module().RuntimeJournal(masker=Masker(Exposure.MASKED, True))
    assert journal.offer({"source": "sql", **fields}) is True
    return journal.records("sql")[0]


class _Opaque:
    def __init__(self, secret: str) -> None:
        self.secret = secret

    def __repr__(self) -> str:
        return f"Opaque(password={self.secret})"

    __str__ = __repr__


def test_records_mask_bytes_sets_objects_and_nested_values() -> None:
    canary = "c4n4ry0123456789abcdef"
    record = _masked_record(
        raw=f"password={canary}".encode(),
        tags={f"token={canary}"},
        frozen=frozenset({f"secret={canary}"}),
        obj=_Opaque(canary),
        nested={"deep": [{"inner": (f"password={canary}".encode(), _Opaque(canary))}]},
    )
    shown = json.dumps(record, default=repr)  # what any serialiser of a leftover object would show
    assert canary not in shown


def test_records_show_sql_without_literals() -> None:
    # ported: JournalTextExposureTests.sqlWhoseBackslashesReadDifferentlyByDialectShowsNothingAfterItsFirstQuote
    def sql(text: str) -> object:
        return _masked_record(sql=text)["sql"]

    assert sql("select * from t where a = 'x' and b = 'y'") == "select * from t where a = ? and b = ?"
    assert "sk_live_EXAMPLE" not in str(sql(r"SELECT 'C:\', 'sk_live_EXAMPLE'"))
    assert "sk_live_EXAMPLE" not in str(sql(r"select * from t where a = 'it\'s sk_live_EXAMPLE' and b = 1"))
    assert "trailing" not in str(sql(r"select * from t where a = E'password=x\' trailing sk_live_EXAMPLE' and b = 1"))
    assert sql('select * from t where a = "x\\"sk_live_EXAMPLE"') == "select * from t where a = ?"
    assert "hunter2pass" not in str(sql('insert into users(pw) values("x\\"hunter2pass")'))
    assert sql("INSERT INTO api_keys(value) # '\nVALUES ('sk_live_EXAMPLE')") == "INSERT INTO api_keys(value) ?"


def test_records_never_show_sql_that_reads_like_a_value() -> None:
    # ported: JournalTextExposureTests.sqlThatCannotBeToldApartFromAValueIsNeverShownMasked
    def sql(text: str) -> str:
        return str(_masked_record(sql=text)["sql"])

    for text, secret in [
        ("select * from t where body = $$top secret$$", "top secret"),
        ("select * from t where body = $tag$top secret (truncated", "top secret"),
        ("select * from t where body = $$top secret", "top secret"),
        ('select * from t where name = "alice"', "alice"),
        ("select * from api_keys where credential = $$prefix sk_live_EXAMPLE$$", "sk_live_EXAMPLE"),
        ("select * from api_keys where credential = $k$prefix sk_live_EXAMPLE$k$", "sk_live_EXAMPLE"),
        ("select * from t where password = :password and api_key = sk_live_EXAMPLE", "sk_live_EXAMPLE"),
        ("SELECT 1 # password=?sk_live_EXAMPLE", "sk_live_EXAMPLE"),
        ("UPDATE t SET `password`=sk_live_EXAMPLE", "sk_live_EXAMPLE"),
        ("SELECT [password]=sk_live_EXAMPLE FROM t", "sk_live_EXAMPLE"),
        ("SELECT /* outer /* inner */ ' */ 'sk_live_EXAMPLE'", "sk_live_EXAMPLE"),
        ("SELECT $é$sk_live_EXAMPLE", "sk_live_EXAMPLE"),
        ("SELECT q'[it's sk_live_EXAMPLE]' FROM dual", "sk_live_EXAMPLE"),
    ]:
        assert secret not in sql(text), text
    assert sql("select * from t where id = $1") == "select * from t where id = $1"
    assert sql("SELECT 123_456, 1.5e-3 FROM t") == "SELECT ?, ? FROM t"
    assert sql("SELECT .123456 FROM t") == "SELECT ? FROM t"
    assert sql("SELECT 0x736b5f6c6976655f4558414d504c45, 0b1011 FROM t") == "SELECT ?, ? FROM t"


def test_records_mask_path_matrix_parameters() -> None:
    # adapted: JournalTextExposureTests.metadataOnlyMasksEveryMatrixParameterValueWhateverItsName;
    # BootUI does this under METADATA_ONLY only, sharpit under MASKED too (stricter: masked whole, as the
    # traces panel does: session ids live in matrix parameters)
    assert _masked_record(path="/callback;code=opaqueCredential/x;flag")["path"] == "/callback;code=******/x;******"


def test_records_are_verbatim_with_masking_off() -> None:
    journal = _journal_module().RuntimeJournal(masker=Masker(Exposure.FULL, False))
    journal.offer({"source": "sql", "sql": "select 'x'", "path": "/a;code=1"})
    assert journal.records("sql") == ({"source": "sql", "sql": "select 'x'", "path": "/a;code=1"},)


def test_a_later_host_mutation_changes_neither_the_stored_event_nor_its_bytes() -> None:
    journal = _journal_module().RuntimeJournal(max_events=10, max_bytes=4096)
    payload = {"k": "v", "rows": ["a"]}
    assert journal.offer({"source": "http", "payload": payload}) is True
    charged = journal.status()["retainedBytes"]
    payload["k"] = "x" * 10_000
    payload["rows"].append("y" * 10_000)  # pyright: ignore[reportAttributeAccessIssue]
    assert journal.records("http")[0]["payload"] == {"k": "v", "rows": ["a"]}
    assert journal.status()["retainedBytes"] == charged


def test_recorded_lists_only_sources_with_events() -> None:
    # ported: RuntimeJournalServiceTests.reportsTheJournalsBoundsCountsAndDropsByPropertyName
    # (recorded: only sources with a count)
    journal = _journal_module().RuntimeJournal(max_events=10, max_bytes=4096, sources=("sql", "http", "log"))
    journal.offer({"source": "http"})
    assert journal.status()["recorded"] == {"http": 1}


class _Kind(enum.Enum):
    SQL = "sql"


@pytest.mark.parametrize("source", [b"sql", _Kind.SQL, object()], ids=["bytes", "enum", "object"])
def test_a_source_that_is_not_a_string_is_counted_failed_and_not_stored(source: object) -> None:
    # the release behaviour: the host's own ``source`` is read, not its text copy (``_plain`` turns bytes, an Enum or an
    # object into a string), so it never lands under a key of the host's making
    journal = _journal_module().RuntimeJournal(max_events=10)
    assert journal.offer({"source": source, "sql": "select 1"}) is False
    status = journal.status()
    assert status["dropped"] == {"failed": 1}
    assert status["recorded"] == {}
    assert status["retainedEvents"] == 0


def test_dropped_is_keyed_by_source_and_unattributed_drops_by_reason() -> None:
    # ported: RuntimeJournalServiceTests.reportsTheJournalsBoundsCountsAndDropsByPropertyName (dropped, per source);
    # reentrant and failed offers have no source to read
    journal = _journal_module().RuntimeJournal(max_events=10, max_bytes=64)
    assert journal.offer({"source": "sql", "sql": "x" * 100}) is False  # larger than the whole byte bound
    assert journal.offer({"source": 7}) is False
    status = journal.status()
    assert status["dropped"] == {"sql": 1, "failed": 1}
    assert status["droppedEvents"] == 2


def test_a_read_masks_each_sql_event_exactly_as_masking_it_alone_at_every_exposure() -> None:
    """W5a P-sql r3: a read reuses one masked text across events; the output is the per-value masking, unchanged."""
    module = _journal_module()
    shapes = ["select a from t where b = 'secret-literal' and c = ?", 'select "password" from u where id = ?', "x # y"]
    events = [
        {"source": "sql", "sql": shapes[i % 3], "thread": "worker-1", "traceId": None, "batchSize": i, "failed": False}
        for i in range(9)
    ]
    for exposure in Exposure:
        journal = module.RuntimeJournal(max_events=100, max_bytes=1_000_000, masker=Masker(exposure, True))
        for event in events:
            journal.offer(event)
        expected = tuple({key: module._mask(value, key, journal.masker) for key, value in e.items()} for e in events)
        assert journal.records("sql") == expected


def test_offer_flat_with_a_size_below_one_still_charges_the_event_and_respects_the_byte_bound() -> None:
    """W5a P-sql r3: a caller's size of 0 or less never bypasses ``max_bytes`` nor drives the byte count negative."""
    journal = _journal_module().RuntimeJournal(max_events=10, max_bytes=100)
    assert journal.offer_flat({"source": "sql", "sql": "x" * 200}, size=-5) is False
    assert journal.offer_flat({"source": "sql", "sql": "select 1"}, size=0) is True
    assert journal.status()["retainedBytes"] > 0


def test_a_suspended_journal_accepts_no_source() -> None:
    # a paused SQL Trace panel asks accepts() before building an event: a suspended journal must not cost it one
    journal = _journal_module().RuntimeJournal(max_events=10, max_bytes=4096, queue_capacity=10)
    assert journal.accepts("sql") is True
    journal.suspend()
    assert journal.accepts("sql") is False


def test_count_dropped_takes_the_lock_the_other_writers_hold() -> None:
    from sharpit.engine.capture.journal import RuntimeJournal

    journal = RuntimeJournal(max_events=10, max_bytes=10_000, queue_capacity=10)
    done = threading.Event()
    worker = threading.Thread(target=lambda: (journal.count_dropped("log"), done.set()))
    with journal._lock:
        worker.start()
        blocked = not done.wait(0.3)
    worker.join(5)
    assert blocked
    assert done.is_set()


# ported: RuntimeJournalTests.registeringTheSameAggregateAgainNeitherCountsTwiceNorRepairsMissingCoverage
def test_registering_the_same_aggregate_again_neither_counts_twice_nor_repairs_missing_coverage() -> None:
    """In BootUI 2.4.0 RuntimeJournal.addListener is idempotent for aggregates.

    In sharpit, RuntimeJournal has no drain thread or listener dispatcher;
    HookRegistry keys hooks by name and RuntimeJournal exposes no listener registration API,
    making duplicate registration impossible by design.
    """
    from sharpit.engine.capture import HookRegistry
    from sharpit.engine.capture.journal import RuntimeJournal

    journal = RuntimeJournal(max_events=100, max_bytes=1_000_000)
    assert not hasattr(journal, "add_listener")
    assert not hasattr(journal, "register_listener")

    registry = HookRegistry()
    registry.register(journal)
    registry.register(journal)
    assert registry.hooks() == (journal,)


def test_runtime_journal_status_emits_2_6_0_keys_in_bootui_order() -> None:
    # ported: RuntimeJournalServiceTests.aMissingOrDisabledJournalReportsItselfDisabledAndCannotBeCleared
    from pathlib import Path

    golden_path = (
        Path(__file__).resolve().parents[2] / "fixtures" / "bootui" / "2.3.0" / "activity" / "journal.captured.json"
    )
    golden_keys = list(json.loads(golden_path.read_text(encoding="utf-8")))
    added_values: dict[str, int | bool] = {
        "offloadedEvents": 0,
        "durableOffloadedThrough": 0,
        "durableCaptureActive": False,
        "durableCaptureAccepted": 0,
        "durableCapturePending": 0,
        "durableCapturePendingBytes": 0,
        "durableCaptureDropped": 0,
        "durableCaptureQuarantined": 0,
        "durableCaptureWatermark": 0,
        # BootUI 2.8.0 RuntimeJournalStatusDto: the values without adaptive sampling.
        "adaptiveSamplingActive": False,
        "samplingThresholdPerSecond": 0,
        "sampledRequests": 0,
        "unsampledRequests": 0,
    }
    expected_keys = [*golden_keys, *added_values]

    activity_mod = importlib.import_module("sharpit.engine.capture.activity")
    journal = _journal_module().RuntimeJournal(max_events=10, max_bytes=4096, queue_capacity=8)
    for dto in (journal.status(), activity_mod.journal_status_dto(journal), activity_mod.journal_status_dto(None)):
        assert list(dto) == expected_keys
        for key, expected in added_values.items():
            assert dto.get(key) == expected
            assert type(dto.get(key)) is type(expected)


def test_runtime_journal_run_id_is_32_lowercase_hex() -> None:
    # ported: AbstractBootUiApiConformanceTest.runtimeJournalReportsOneShapeAndClearingItNeedsConfirmation
    journal_cls = _journal_module().RuntimeJournal
    first = journal_cls()
    second = journal_cls()
    assert re.fullmatch(r"[0-9a-f]{32}", first.run_id)
    assert re.fullmatch(r"[0-9a-f]{32}", second.run_id)
    assert first.status()["runId"] == first.run_id
    assert first.run_id != second.run_id


def test_a_journal_takes_the_run_id_it_is_given() -> None:
    given = "0123456789abcdef" * 2
    assert _journal_module().RuntimeJournal(run_id=given).run_id == given


def test_status_run_id_is_the_given_run_id() -> None:
    given = "fedcba9876543210" * 2
    assert _journal_module().RuntimeJournal(run_id=given).status()["runId"] == given


def test_request_routes_copies_only_http_events_under_the_lock() -> None:
    journal = _journal_module().RuntimeJournal()
    journal.offer({"source": "http", "requestId": "r1", "route": "GET /items"})
    journal.offer({"source": "other", "requestId": "r2", "route": "GET /ignored"})
    assert journal.request_routes({"r1", "r2"}) == {"r1": "GET /items"}


def test_request_routes_does_not_hold_the_lock_while_mapping() -> None:
    journal = _journal_module().RuntimeJournal()
    journal.offer({"source": "http", "requestId": "r1", "route": "GET /items"})
    observed: list[bool] = []
    original = journal._request_routes

    def inspect_lock(events: object, ids: object) -> object:
        observed.append(journal._owned())
        return original(events, ids)  # type: ignore[arg-type]

    journal._request_routes = inspect_lock  # type: ignore[method-assign]
    journal.request_routes({"r1"})
    assert observed == [False]


def test_offer_flat_preserves_suspend_resume_source_filter_eviction_and_oversize() -> None:
    journal = _journal_module().RuntimeJournal(max_events=2, max_bytes=100, sources=["files"])
    assert journal.offer_flat({"source": "other", "target": "x"}, size=20, started=0) is False
    assert journal.offer_flat({"source": "files", "target": "a"}, size=20, started=10) is True
    journal.suspend()
    assert journal.offer_flat({"source": "files", "target": "b"}, size=20, started=20) is False
    journal.resume()
    assert journal.offer_flat({"source": "files", "target": "c"}, size=20, started=30) is True
    assert journal.offer_flat({"source": "files", "target": "d"}, size=20, started=40) is True
    assert journal.offer_flat({"source": "files", "target": "huge", "requestId": "r1"}, size=200, started=50) is False
    status = journal.status()
    assert status["retainedEvents"] == 2
    assert status["evictedEvents"] == 1
    assert status["dropped"]["files"] == 2
    assert status["dropped"]["other"] == 1
    assert [row["target"] for row in journal.records("files")] == ["c", "d"]


def test_offer_flat_counts_invalid_started_as_failed() -> None:
    journal = _journal_module().RuntimeJournal(sources=("files",))
    try:
        result = journal.offer_flat({"source": "files", "target": "x"}, 10, None)
    except Exception as exc:
        result = exc
    assert result is False
    assert journal.status()["dropped"]["failed"] == 1


class _Text(str):
    def __str__(self) -> str:
        return "other"


class _Level(enum.IntEnum):
    LOW = 1


def test_a_copy_is_plain_deep_and_charged_by_its_fields() -> None:
    copy = _journal_module()._snapshot
    text = _Text("abc")
    inner = {"n": 1, "f": 1.5, "b": True, "none": None, "s": "four"}
    # value -> its copy, its charged size
    assert copy(inner) == (inner, 8 + 4 * 8 + 4)
    assert copy({"rows": [inner, (2, "x")], "": {}}) == ({"rows": [inner, [2, "x"]], "": {}}, 4 + 44 + 9)
    assert copy({1: "a", "1": "bc"}) == ({"1": "bc"}, 5)
    assert copy({text: text}) == ({"other": text}, 8)
    assert copy({"bytes": b"\xff1", "set": {2, 1}}) == ({"bytes": "\ufffd1", "set": [1, 2]}, 5 + 2 + 3 + 16)
    assert copy({"level": _Level.LOW, "n": 2 + 1j}) == ({"level": 1, "n": "(2+1j)"}, 5 + 8 + 1 + 6)
    assert type(copy({"level": _Level.LOW})[0]["level"]) is _Level
    assert copy({1, 2}) == ([1, 2], 16)
    held = {"rows": [inner]}
    copied, _ = copy(held)
    assert copied["rows"] is not held["rows"]
    assert copied["rows"][0] is not inner


@pytest.mark.parametrize("leaf", [1, "x", None, {}, []], ids=repr)
@pytest.mark.parametrize("nest", [lambda value: {"k": value}, lambda value: [value]], ids=["dict", "list"])
def test_a_copy_takes_thirty_two_levels_and_no_more(nest: Any, leaf: object) -> None:
    copy = _journal_module()._snapshot
    value = leaf
    for _ in range(32):
        value = nest(value)
    assert copy(value)[0] == value
    too_deep = nest(value)
    with pytest.raises(ValueError, match="nested too deep"):
        copy(too_deep)
