"""Requests per route over the whole run: exact after evictions, bounded, and free of request text."""

from __future__ import annotations

import asyncio
import secrets
import sys
import threading
import time
from types import SimpleNamespace
from typing import Any

import pytest
from fastapi.testclient import TestClient
from starlette.responses import JSONResponse

from fastapi import APIRouter, FastAPI
from sharpit import install
from sharpit.engine.capture import route_totals
from sharpit.engine.capture.journal import RuntimeJournal
from sharpit.engine.capture.route_totals import MAX_ROUTES, RouteTotal, RouteTotalsSnapshot
from sharpit.engine.masking import Exposure, Masker


def _event(
    template: str | None,
    *,
    path: str = "/p",
    method: str = "GET",
    status: int = 200,
    duration: int = 1_000,
    started: int = 1_000,
) -> dict[str, str | int | bool | None]:
    """An http event as the capture middleware builds it: ``route`` falls back to the request's path."""
    return {
        "source": "http",
        "epochMillis": started,
        "durationNanos": duration,
        "requestId": path,
        "method": method,
        "path": path,
        "routeTemplate": template,
        "status": status,
        "route": f"{method} {template or path}",
    }


def _rows(journal: RuntimeJournal) -> dict[str | None, RouteTotal]:
    return {row.route: row for row in journal.route_totals().routes}


# ported: JournalAggregatesTests.aggregatesReconcileWithEveryPublishedEventIncludingThoseTheJournalEvicted
def test_the_totals_are_exact_after_the_journal_evicted_most_events() -> None:
    journal = RuntimeJournal(max_events=1_000)
    expected = {f"GET /r{n}": [0, 0, 0, 0] for n in range(3)}
    for i in range(20_000):
        status, duration = (503 if i % 7 == 0 else 200), 1_000 + i
        cell = expected[f"GET /r{i % 3}"]
        cell[0] += 1
        cell[1] += status >= 500
        cell[2] += duration
        cell[3] = max(cell[3], duration)
        journal.offer_flat(_event(f"/r{i % 3}", status=status, duration=duration))

    assert journal.status()["retainedEvents"] == 1_000
    actual = {
        row.route: [row.requests, row.server_errors, row.total_duration_ns, row.max_duration_ns]
        for row in journal.route_totals().routes
    }
    assert actual == expected
    assert journal.route_totals().overflow == 0


# ported: JournalCompletenessTests.evictionByCountOrBytesDoesNotInvalidateIncrementalEvidence
@pytest.mark.parametrize("bounds", [{"max_events": 1}, {"max_bytes": 1}], ids=["count", "bytes"])
def test_a_journal_too_small_for_its_events_still_counts_every_request(bounds: dict[str, int]) -> None:
    journal = RuntimeJournal(**bounds)
    for _ in range(3):
        journal.offer_flat(_event("/orders"))

    assert journal.status()["retainedEvents"] <= 1
    assert [(row.route, row.requests) for row in journal.route_totals().routes] == [("GET /orders", 3)]


# ported: JournalAggregatesTests.everyDimensionIsCappedWithAVisibleOtherBucket
def test_requests_of_a_route_beyond_the_cap_are_counted_as_overflow() -> None:
    journal = RuntimeJournal(max_events=10)
    for n in range(MAX_ROUTES + 1):
        journal.offer_flat(_event(f"/items/r{n}"))
    journal.offer_flat(_event(f"/items/r{MAX_ROUTES}"))
    journal.offer_flat(_event("/items/r0"))

    totals = journal.route_totals()
    assert len(totals.routes) == MAX_ROUTES
    assert totals.overflow == 2
    assert _rows(journal)["GET /items/r0"].requests == 2


def test_a_scan_of_unknown_paths_takes_one_row_and_leaves_no_path() -> None:
    journal = RuntimeJournal(max_events=10)
    for n in range(10_000):
        journal.offer_flat(_event(None, path=f"/scan-{n}/admin.php", status=404))

    totals = journal.route_totals()
    assert [(row.route, row.matched, row.requests) for row in totals.routes] == [(None, False, 10_000)]
    assert totals.overflow == 0
    assert "scan-" not in repr(journal.route_totals())


def test_a_request_without_a_route_keeps_its_row_when_the_table_is_full() -> None:
    journal = RuntimeJournal(max_events=10)
    for n in range(MAX_ROUTES):
        journal.offer_flat(_event(f"/items/r{n}"))
    journal.offer_flat(_event(None, path="/nowhere", status=404))

    totals = journal.route_totals()
    assert totals.overflow == 0
    assert [(row.matched, row.requests) for row in totals.routes[-1:]] == [(False, 1)]


def _orders(kind: str) -> tuple[TestClient, RuntimeJournal]:
    """``/orders`` for GET and PURGE, in an application whose own handler answers 400 where the router says 405."""
    app, router = FastAPI(), APIRouter()
    router.add_api_route("/orders", lambda: {}, methods=["GET", "PURGE"])
    if kind == "direct":
        app.add_api_route("/orders", lambda: {}, methods=["GET", "PURGE"])
    else:
        app.include_router(router)

    async def refused(_: Any, __: Exception) -> JSONResponse:
        return JSONResponse({}, 400)

    app.add_exception_handler(405, refused)
    handle = install(app, enabled="ON", show_banner=False, config_scan=False)
    journal = handle.context.capture.journal
    assert journal is not None
    return TestClient(app), journal


@pytest.mark.parametrize("kind", ["direct", "include"])
def test_invented_methods_on_one_route_add_at_most_the_shared_row(kind: str) -> None:
    client, journal = _orders(kind)
    client.get("/orders")
    statuses = {client.request(f"VERB{n}", "/orders").status_code for n in range(MAX_ROUTES + 5)}

    totals = journal.route_totals()
    assert statuses == {400}
    assert [(row.route, row.requests) for row in totals.routes] == [("GET /orders", 1), (None, MAX_ROUTES + 5)]
    assert totals.overflow == 0


@pytest.mark.parametrize("kind", ["direct", "include"])
@pytest.mark.parametrize("method", ["PURGE", "HEAD", "OPTIONS"])
def test_a_declared_or_standard_method_keeps_its_own_row(kind: str, method: str) -> None:
    client, journal = _orders(kind)
    client.request(method, "/orders")

    assert [(row.route, row.requests) for row in journal.route_totals().routes] == [(f"{method} /orders", 1)]


def test_a_refused_standard_method_is_counted_under_its_own_label() -> None:
    journal = RuntimeJournal()
    journal.offer_flat(_event("/orders", method="DELETE", status=405))

    assert set(_rows(journal)) == {"DELETE /orders"}


# ported: JournalAggregatesTests.clearingDropsEveryAggregate
def test_a_clear_drops_every_total() -> None:
    journal = RuntimeJournal()
    for n in range(MAX_ROUTES + 1):
        journal.offer_flat(_event(f"/items/r{n}"))
    journal.offer_flat(_event(None, status=404))
    before = journal.route_totals()
    journal.discard()
    after = journal.route_totals()

    assert (len(before.routes), before.overflow, before.since) == (MAX_ROUTES + 1, 1, None)
    assert after.routes == ()
    assert after.overflow == 0
    assert isinstance(after.since, int)


# ported: JournalCompletenessTests.clearCrossingRequestsCannotBecomeZeroSqlButFreshSameRouteRequestsRemainComparable
def test_a_request_that_began_before_the_clear_does_not_count() -> None:
    journal = RuntimeJournal()
    journal.discard()
    since = journal.route_totals().since or 0
    for started in (since - 1, since, since + 1):  # as BootUI: the millisecond of the clear is before it
        journal.offer_flat(_event("/orders", started=started))
    journal.offer_flat(_event("/orders", started=since + 1, duration=-1))  # no known duration: no proven start

    assert journal.route_totals().overflow == 0
    assert [(row.route, row.requests) for row in journal.route_totals().routes] == [("GET /orders", 1)]


def test_a_request_in_flight_during_the_clear_does_not_count() -> None:
    app = FastAPI()
    handle = install(app, enabled="ON", show_banner=False, config_scan=False)
    journal = handle.context.capture.journal
    assert journal is not None

    @app.get("/orders")
    def orders(clear: bool = False) -> None:  # pyright: ignore[reportUnusedFunction]
        if clear:
            journal.discard()

    client = TestClient(app)
    client.get("/orders?clear=true")
    since = journal.route_totals().since
    crossing = journal.route_totals().routes
    while time.time_ns() // 1_000_000 <= (since or 0):
        time.sleep(0.001)
    client.get("/orders")

    assert since is not None
    assert [(row.route, row.matched, row.requests) for row in crossing] == [("GET /orders", True, 0)]
    assert [(row.route, row.requests) for row in journal.route_totals().routes] == [("GET /orders", 1)]


# as BootUI's JournalAggregates.routeLabels: a request that crossed the clear keeps its label, its counts apart
def test_a_request_that_crossed_the_clear_adds_nothing_but_its_label() -> None:
    journal = RuntimeJournal()
    journal.discard()
    journal.offer_flat(_event("/orders", status=500, duration=9))
    journal.offer_flat(_event(None, status=404))

    assert journal.route_totals().routes == (RouteTotal("GET /orders", True, 0, 0, 0, 0, 0),)


def test_the_labels_of_requests_that_crossed_the_clear_are_capped() -> None:
    journal = RuntimeJournal()
    journal.discard()
    for n in range(MAX_ROUTES + 1):
        journal.offer_flat(_event(f"/items/r{n}"))

    totals = journal.route_totals()
    assert len(totals.routes) == MAX_ROUTES
    assert totals.overflow == 1, "a label that is missing is told"


# as BootUI's RuntimeJournal.clearAndCount: Math.max of the clock and the last boundary
def test_the_boundary_never_moves_back_with_the_clock(monkeypatch: pytest.MonkeyPatch) -> None:
    journal, now = RuntimeJournal(), [10_000]
    monkeypatch.setattr(route_totals, "time", SimpleNamespace(time_ns=lambda: now[0] * 1_000_000))
    journal.discard()
    now[0] = 4_000
    journal.discard()
    journal.offer_flat(_event("/orders", started=7_000))  # it began before the first clear

    assert journal.route_totals().since == 10_000
    assert [row.requests for row in journal.route_totals().routes] == [0]


def test_eight_threads_and_an_event_loop_lose_no_count() -> None:
    journal, each = RuntimeJournal(max_events=10), 2_000

    def offer() -> None:
        journal.offer_flat(_event("/orders", status=500, duration=3))

    def work() -> None:
        for _ in range(each):
            offer()

    async def loop_work() -> None:
        for _ in range(each):
            offer()
            await asyncio.sleep(0)

    workers = [threading.Thread(target=work) for _ in range(8)]
    workers.append(threading.Thread(target=lambda: asyncio.run(loop_work())))
    interval = sys.getswitchinterval()
    sys.setswitchinterval(1e-6)
    try:
        for worker in workers:
            worker.start()
        for worker in workers:
            worker.join(60)
    finally:
        sys.setswitchinterval(interval)

    count = 9 * each
    assert journal.route_totals().routes == (RouteTotal("GET /orders", True, count, count, 3 * count, 3, count),)


@pytest.mark.parametrize("call", ["offer", "route_totals", "discard"])
def test_every_access_to_the_totals_takes_the_lock_of_the_journal(call: str) -> None:
    journal = RuntimeJournal()
    calls = {
        "offer": lambda: journal.offer_flat(_event("/orders")),
        "route_totals": journal.route_totals,
        "discard": journal.discard,
    }
    done = threading.Event()
    worker = threading.Thread(target=lambda: (calls[call](), done.set()))
    with journal._lock:  # pyright: ignore[reportPrivateUsage]
        worker.start()
        blocked = not done.wait(0.3)
    worker.join(5)

    assert blocked
    assert done.is_set()


@pytest.mark.parametrize(
    ("path", "label"),
    [
        ("/api/items/7", "GET /api/items/{item}"),
        ("/acme/shop/v1/items/7", "GET /{tenant}/shop/v1/items/{item}"),
        ("/sub/child/7", "GET /sub/child/{name}"),
        ("/sub/catalog/items/7", "GET /sub/catalog/items/{item}"),
    ],
    ids=["include", "nested-include", "mount", "include-under-mount"],
)
def test_a_route_behind_a_prefix_keeps_its_full_template(path: str, label: str) -> None:
    items, shop = APIRouter(), APIRouter()
    items.add_api_route("/items/{item}", lambda item: {})
    shop.include_router(items, prefix="/v1")
    app, sub = FastAPI(), FastAPI()
    app.include_router(items, prefix="/api")
    app.include_router(shop, prefix="/{tenant}/shop")
    sub.add_api_route("/child/{name}", lambda name: {})
    sub.include_router(items, prefix="/catalog")
    app.mount("/sub", sub)
    handle = install(app, enabled="ON", show_banner=False, config_scan=False)
    journal = handle.context.capture.journal
    assert journal is not None

    assert TestClient(app).get(path).status_code == 200
    assert [(row.route, row.matched) for row in journal.route_totals().routes] == [(label, True)]


def test_a_secret_in_a_declared_route_is_masked_when_the_totals_are_read() -> None:
    secret = "AKIA" + secrets.token_hex(8).upper()
    journal = RuntimeJournal(masker=Masker(Exposure.MASKED, True))
    journal.offer_flat(_event(f"/k/{secret}"))
    journal.offer_flat(_event("/orders"))

    routes = [row.route for row in journal.route_totals().routes]
    assert secret not in repr(routes)
    assert routes[1:] == ["GET /orders"]


def test_a_matched_route_hidden_by_the_exposure_is_not_taken_for_an_unmatched_one() -> None:
    journal = RuntimeJournal(masker=Masker(Exposure.METADATA_ONLY, True))
    journal.offer_flat(_event("/orders"))

    assert [(row.route, row.matched) for row in journal.route_totals().routes] == [(None, True)]


def test_a_request_refused_by_a_suspended_journal_is_not_counted() -> None:
    journal = RuntimeJournal()
    journal.suspend()
    journal.offer_flat(_event("/orders"))
    journal.resume()
    journal.offer_flat(_event("/items"))

    assert [row.route for row in journal.route_totals().routes] == ["GET /items"]


def test_an_http_event_without_its_fields_is_kept_and_counted_as_unmatched() -> None:
    journal = RuntimeJournal()

    assert journal.offer({"source": "http"})
    assert [tuple(row) for row in journal.route_totals().routes] == [(None, False, 1, 0, 0, 0, 1)]


def test_an_offer_made_while_the_totals_are_read_is_refused_and_never_waits_for_a_writer(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A finalizer that logs inside the read: the read holds the journal's lock, so the offer is refused."""
    journal = RuntimeJournal()
    totals = journal._route_totals  # pyright: ignore[reportPrivateUsage]
    read = totals.snapshot

    def interrupted() -> RouteTotalsSnapshot:
        journal.offer_flat({"source": "log", "level": "WARN"})
        return read()

    monkeypatch.setattr(totals, "snapshot", interrupted)
    journal.route_totals()

    assert journal.status()["dropped"] == {"reentrant": 1}


def test_events_of_other_sources_are_not_counted() -> None:
    journal = RuntimeJournal()
    journal.offer({"source": "sql", "routeTemplate": "/orders", "method": "GET", "status": 200})
    journal.offer_flat(_event("/items"))

    assert [row.route for row in journal.route_totals().routes] == ["GET /items"]
