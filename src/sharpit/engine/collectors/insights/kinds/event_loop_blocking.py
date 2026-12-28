"""``event-loop-blocking``: BootUI ``E/insights/EventLoopBlocking.java`` (v2.8.0).

A statement of a synchronous driver, or a call of a synchronous HTTP client, on the event loop that serves the
application, per route and call site. One is enough; it is said to recur once three requests show it.
One whose thread is not known is counted in the reason, never read as one that did not hold the loop.

Deviations (see ``docs/reference/matrix-updates/0.13.0-event-loop-blocking.tsv``):
- the ``sql`` and ``rest-client`` events say whether they held the loop (``onEventLoop``); BootUI classifies the
  issuing thread;
- the sentence gives the time the statements or calls took, and a time that was not measured is unknown, not zero;
- an HTTP call has no call site, so the method, host and shape of the path name it (BootUI's own fallback);
- sharpit writes no ``PREPARATION`` event, so that branch is absent.
"""

from __future__ import annotations

import functools
from collections.abc import Iterator
from dataclasses import dataclass, field

from sharpit.engine.capture import outbound
from sharpit.engine.capture.journal_events import ON_EVENT_LOOP
from sharpit.engine.collectors.insights.finding import Evaluation, Finding
from sharpit.engine.collectors.insights.remote_calls import rest_label
from sharpit.engine.collectors.insights.requests import Request, ids_withheld, project_requests, text_or_none
from sharpit.engine.collectors.insights.snapshot import Snapshot
from sharpit.engine.collectors.insights.sql_readability import (
    CACHED_TEXTS,
    event_call_site,
    event_duration,
    read_statement,
)
from sharpit.engine.collectors.insights.text import counted, millis, stable_hash, statement_ref, statement_text, unit

KIND = "event-loop-blocking"
TITLE = "Blocking on event loops"
MINIMUM_TIER = "REQUEST_ID"
READS: frozenset[str] = frozenset()
OPTIONAL_READS: frozenset[str] = frozenset({"sql", outbound.SOURCE})
IMPLEMENTED = True

SYNCHRONOUS_CLIENTS = frozenset({"httpx.Client", "requests", "urllib3", "urllib.request"})  # a call blocks its thread
NO_SOURCE = "No supported blocking-call source is recorded and visible."
RECURRING_REQUESTS = 3
COLUMNS = ["Request", "Thread", "Statement", "Time (ms)"]
HTTP_COLUMNS = ["Request", "Thread", "HTTP call", "Time (ms)"]
WHAT_TO_CHECK = [
    "Run it in a worker thread: declare the endpoint or dependency with `def` instead of `async def`, or, in a "
    "middleware or a function that also awaits, call it through `run_in_threadpool`. More statements then run at once: "
    "check the size of the connection pool. A raw `sqlite3` connection works only in the thread that opened it, unless "
    "`check_same_thread` is false.",
    "Or use `create_async_engine` with an async driver; raw `sqlite3` has none. A lazy load then fails: load the "
    "relationship with the query.",
    "While such a statement runs, the event loop serves no other request: check its latency under load; how many "
    "requests waited is not measured.",
    "The rule FASTAPI-ASYNC-002 of the FastAPI Advisor reads the source for other blocking calls in `async def` "
    "endpoints (`time.sleep`, `requests`, files); this check has seen these statements run.",
]
HTTP_WHAT_TO_CHECK = [
    "Run it in a worker thread: declare the endpoint or dependency with `def` instead of `async def`, or, in a "
    "middleware or a function that also awaits, call it through `run_in_threadpool`.",
    "Or await an asynchronous client: `httpx.AsyncClient` has the methods of `httpx.Client`; for `requests`, `urllib3` "
    "and `urllib.request`, use it or `aiohttp`. Open one client for the application, not one for each request.",
    "While such a call runs, the event loop serves no other request: check its latency under load; how many requests "
    "waited is not measured.",
    "The rule FASTAPI-ASYNC-002 of the FastAPI Advisor reads the source for other blocking calls in `async def` "
    "endpoints (`time.sleep`, `requests`, files); this check has seen these calls run.",
]
LIMITATIONS = [
    "Only statements recorded through SQLAlchemy or `sqlite3` are seen: file access, `time.sleep` or another driver "
    "used directly holds the event loop as well and is not reported here.",
    "The time is that of executing the statement: connecting, fetching its rows later and committing are not in it. A "
    "statement that is still running is not seen until it ends.",
    "Only the work of an HTTP request counts: not a WebSocket handler, start-up, shutdown, a script or a notebook. A "
    "request of a test client counts, because its endpoint holds the loop of a server in the same way.",
    "A statement of a background task, or of another task that the request started, counts for that request.",
]
HTTP_LIMITATIONS = [
    "Only a call of `httpx.Client`, `requests`, `urllib3` or `urllib.request` counts: a call of an asynchronous client "
    "waits without holding the event loop. Another client, file access or `time.sleep` holds it as well and is not "
    "reported here.",
    outbound.LIMITATION,
    "Only the work of an HTTP request counts: not a WebSocket handler, start-up, shutdown, a script or a notebook. A "
    "call of a background task, or of another task that the request started, counts for that request.",
]

_text = functools.lru_cache(maxsize=CACHED_TEXTS)(statement_text)  # one statement can have run 50,000 times


@dataclass
class _Site:
    """One call site (or statement, without one), or one HTTP call by its address, on one route."""

    label: str
    client: str | None = None  # None: SQL
    eligible: int = 0
    requests: list[str] = field(default_factory=list[str])
    rows: list[list[str]] = field(default_factory=list[list[str]])
    nanos: list[int] = field(default_factory=list[int])  # the measured times

    def add(self, request: Request, event: dict[str, object], work: str) -> None:
        nanos = event_duration(event)
        if nanos >= 0:
            self.nanos.append(nanos)
        self.rows.append(
            [
                request.request_id,
                text_or_none(event.get("thread")) or "",
                work,
                millis(nanos) if nanos >= 0 else "unknown",
            ]
        )

    @property
    def time(self) -> str:
        if not self.nanos:
            return ""
        complete = len(self.nanos) == len(self.rows)
        total, longest = millis(sum(self.nanos)), millis(max(self.nanos))
        if complete:
            return f", {total} ms in all and up to {longest} ms for one"
        return f", at least {total} ms in all and at least {longest} ms for one"


def not_applicable(snapshot: Snapshot) -> str | None:
    if not any(snapshot.available(source) for source in OPTIONAL_READS):
        return NO_SOURCE
    return ids_withheld(snapshot, "a blocking call on the event loop cannot be placed in a request")


def _statement_site(sites: dict[str, _Site], event: dict[str, object], sql: str) -> str:
    call_site = event_call_site(event)
    key = call_site or read_statement(sql).fingerprint
    if key not in sites:
        sites[key] = _Site(f"`{call_site}`" if call_site else statement_ref(sql))
    return key


def _http_site(sites: dict[str, _Site], client: str, call: str) -> str:
    key = f"http:{client}:{call}"
    if key not in sites:
        sites[key] = _Site(f"`{call}`", client)
    return key


def _blocking_work(request: Request, sites: dict[str, _Site]) -> Iterator[tuple[dict[str, object], str, str]]:
    """The executed statements and the calls of a synchronous HTTP client: each event, the key of its site, its text."""
    for event in request.children["sql"]:
        sql = event.get("sql")
        if event.get("provenance") == "EXECUTION" and isinstance(sql, str):
            yield event, _statement_site(sites, event, sql), _text(sql)
    for event in request.children[outbound.SOURCE]:
        client = event.get("clientType")
        if isinstance(client, str) and client in SYNCHRONOUS_CLIENTS:
            call = rest_label(event)
            yield event, _http_site(sites, client, call), call


def _judge(request: Request, sites: dict[str, _Site]) -> tuple[bool, int]:
    """Whether ``request`` captured blocking work whose thread is known, and how much it captured without."""
    held: dict[str, bool] = {}
    unclassified = 0
    for event, key, work in _blocking_work(request, sites):
        on_loop = event.get(ON_EVENT_LOOP)
        if not isinstance(on_loop, bool):
            unclassified += 1
            continue
        if on_loop:
            sites[key].add(request, event, work)
        held[key] = held.get(key, False) or on_loop
    for key, on_loop in held.items():
        sites[key].eligible += 1
        if on_loop:
            sites[key].requests.append(request.request_id)
    return bool(held), unclassified


def _finding(route: str, key: str, site: _Site) -> Finding:
    sql = site.client is None
    what = "SQL statement" if sql else f"{site.client} call"
    driver = " of a synchronous driver" if sql else ""
    captured = "SQL site" if sql else "client site"
    return Finding(
        key=f"{route}:{stable_hash(key)}",
        subject=route,
        sufficient=True,
        sentence=f"`{route}` started {counted(len(site.rows), what)}{driver} on an event-loop thread{site.time}, in "
        f"{len(site.requests)} of {counted(site.eligible, unit(route))} that captured this {captured}, "
        f"at {site.label}{'; it recurs.' if len(site.requests) >= RECURRING_REQUESTS else '.'}",
        eligible=site.eligible,
        affected=len(site.requests),
        what_to_check=WHAT_TO_CHECK if sql else HTTP_WHAT_TO_CHECK,
        exemplar_request_ids=site.requests[:3],
        columns=COLUMNS if sql else HTTP_COLUMNS,
        rows=site.rows,
        limitations=LIMITATIONS if sql else HTTP_LIMITATIONS,
    )


def evaluate(snapshot: Snapshot) -> Evaluation:
    routes: dict[str, dict[str, _Site]] = {}
    eligible = unclassified = 0
    for request in project_requests(snapshot, "sql", outbound.SOURCE):
        judged, unknown = _judge(request, routes.setdefault(request.route, {}))
        eligible += judged
        unclassified += unknown
    return Evaluation(
        eligible,
        [_finding(route, key, site) for route, sites in routes.items() for key, site in sites.items() if site.rows],
        f"{counted(unclassified, 'blocking-capable call')} had no classified issuing thread and could not be assessed."
        if unclassified
        else None,
    )
