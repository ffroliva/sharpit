"""Runtime Insights K2b: ``exception-hotspots`` and ``framework-warnings-by-route`` over the journal.

The ``exception`` and ``log`` events are what ``capture/exceptions.py`` and ``capture/logtail.py`` write: ``groupId``,
``signature``, ``exceptionClass``, ``types``; ``logger``, ``level``, ``template``. Per-finding listing is read from the
kind's own ``evaluate`` (the service applies the kind-wide default list on top, as BootUI's ``assumeValidated`` tests
switch off).
"""

from __future__ import annotations

import json
import logging
import threading
from importlib import import_module
from typing import Any

import pytest
from fastapi.testclient import TestClient

from fastapi import FastAPI
from sharpit import install
from sharpit.engine.capture.correlation import RequestInfo
from sharpit.engine.capture.exchanges import http_event
from sharpit.engine.capture.journal import RuntimeJournal
from sharpit.engine.collectors.insights.finding import Evaluation, Finding
from sharpit.engine.collectors.insights.kinds import framework_warnings_by_route
from sharpit.engine.collectors.insights.service import InsightsService
from sharpit.engine.collectors.insights.snapshot import project
from sharpit.engine.masking import Exposure, Masker

HOTSPOTS, WARNINGS = "exception-hotspots", "framework-warnings-by-route"
MODULES = {HOTSPOTS: "exception_hotspots", WARNINGS: "framework_warnings_by_route"}
ORDERS = "GET /api/orders/{id}"
API = "/sharpit/api/runtime-insights"
ILLEGAL_STATE = "IllegalStateException"
Row = dict[str, Any]
CANARY = "Qzxw-canary-7vK"  # not hexadecimal: the id-stripping regex must not be what hides it
POOL = "sqlalchemy.pool.impl.QueuePool"
LEAK = "The garbage collector is trying to clean up non-checked-in connection"
ASGI = "Exception in ASGI application"
ERROR = "ERROR"  # SQLAlchemy 2.1 logs the pool leak at ERROR (pool/base.py)


def exc(cls: str, sig: str | None = None, *types: str) -> Row:
    sig = sig or cls
    return {"source": "exception", "exceptionClass": cls, "signature": sig, "groupId": f"g-{sig}", "types": list(types)}


def log(logger: str, level: str, template: str | None) -> Row:
    return {"source": "log", "logger": logger, "level": level, "template": template}


class Run:
    def __init__(self, exposure: Exposure = Exposure.MASKED) -> None:
        self.journal = RuntimeJournal(masker=Masker(exposure, True))
        self.requests = 0

    def request(self, status: int, *children: Row, route: str = ORDERS, trace: str | None = None) -> str:
        self.requests += 1
        request_id = f"r{self.requests}"
        method, _, template = route.partition(" ")
        info = RequestInfo(request_id, "ctx", method, template.replace("{id}", "42"), None, 0, 30_000_000)
        for child in children:
            self.journal.offer({**child, "requestId": request_id})
        self.journal.offer({**http_event(info, [], 1_000_000, status, template), "traceId": trace})
        return request_id

    def unowned(self, *events: Row) -> None:
        for event in events:
            self.journal.offer({**event, "requestId": None})

    def evaluate(self, kind: str) -> Evaluation:
        module = import_module(f"sharpit.engine.collectors.insights.kinds.{MODULES[kind]}")
        evaluate = getattr(module, "evaluate", None)
        assert evaluate is not None, f"{kind} is not implemented"
        return evaluate(project(self.journal))

    def report(self) -> Row:
        return InsightsService(self.journal).report()

    def check(self, kind: str) -> Row:
        return next(c for c in self.report()["checks"] if c["kind"] == kind)

    def rows(self, kind: str) -> list[Row]:
        return [o for o in self.report()["observations"] if o["kind"] == kind]

    def detail(self, row: Row) -> Row:
        return InsightsService(self.journal).insight(str(row["id"]))

    def dump(self, kind: str) -> str:
        details = [self.detail(r) for r in self.rows(kind)]
        return json.dumps([self.report(), details])


def by_subject(findings: list[Finding], subject: str) -> list[Finding]:
    return [f for f in findings if f.subject == subject]


def group_of(finding: Finding) -> str:
    return finding.rows[0][3]


# ported: JournalFactObservationsTests.exceptionHotspotsListFailedNewAndRedirectGroupsAndCountThoseOnlyBehind4xx
# (no previous run in sharpit: a group not seen behind a failure or a redirect is never "new")
def test_exception_hotspots_seeded_case_and_counterexample() -> None:
    run = Run()
    run.request(500, exc("IllegalStateException", "s500"))
    run.request(400, exc("IllegalArgumentException", "s400"))
    run.request(404, exc("IllegalArgumentException", "s400"))
    run.request(200, exc("IllegalStateException", "s200"))
    run.request(400, exc("IllegalStateException", "s200"))
    run.request(302, exc("IllegalStateException", "s302"))
    run.request(400, exc("UnsupportedOperationException", "fresh"))
    run.request(200)  # a clean request: eligible, not affected
    evaluation = run.evaluate(HOTSPOTS)
    assert evaluation.eligible == 8
    groups = {group_of(f): f for f in by_subject(evaluation.findings, ORDERS)}
    assert groups["g-s500"].listed is True  # behind a 5xx
    assert groups["g-s302"].listed is True  # behind a redirect, which no other check reports
    assert groups["g-s400"].unlisted == (
        "It was recorded only behind 4xx responses, which are usually intended, and is counted in the row Behind 4xx "
        "responses."
    )
    assert groups["g-fresh"].unlisted == groups["g-s400"].unlisted  # no previous run to call it new
    assert groups["g-s200"].unlisted == (
        "It was recorded only behind 2xx and 4xx responses: Errors behind 2xx responses reports the 2xx ones."
    )
    counted = by_subject(evaluation.findings, "Behind 4xx responses")[0]
    assert counted.listed is False
    assert counted.unlisted == "The Exceptions panel lists the same exceptions and links here."
    assert counted.sentence == (
        "2 exception groups on 1 route were recorded only behind 4xx responses: 3 occurrences in 3 requests."
    )
    assert (counted.eligible, counted.affected) == (0, 0)  # ranks after the groups it does not collapse
    assert counted.columns == ["Route", "Exception", "Requests", "Occurrences", "Statuses"]
    assert counted.rows == [
        [ORDERS, "IllegalArgumentException", "2", "2", "400, 404"],
        [ORDERS, "UnsupportedOperationException", "1", "1", "400"],
    ]
    assert evaluation.findings[-1] is counted
    s500 = groups["g-s500"]
    assert s500.sentence == f"`{ORDERS}` recorded `IllegalStateException` in 1 of 8 requests (1 occurrence)."
    assert (s500.eligible, s500.affected) == (8, 1)
    assert s500.columns == ["Request", "Status", "Occurrences", "Exception group"]
    assert s500.rows == [["r1", "500", "1", "g-s500"]]
    assert s500.exemplar_request_ids == ["r1"]
    assert s500.what_to_check == ["Open the exception group to read its message and stack trace."]


# ported: JournalFactObservationsTests.aRouteWhoseEveryRequestAnswers4xxWithOneExceptionIsItsOwnRowNotCountedBehind4xx
def test_exception_hotspots_a_route_that_always_answers_4xx_is_its_own_row() -> None:
    run = Run()
    put = "PUT /api/admin/users/{login}"
    for _ in range(4):
        run.request(400, exc("EmailAlreadyUsedException", "email"), route=put)
    for _ in range(3):
        run.request(200)
    run.request(400, exc("IllegalArgumentException", "bad"))
    run.request(404, exc("IllegalArgumentException", "bad"))
    findings = run.evaluate(HOTSPOTS).findings
    (always,) = by_subject(findings, put)
    assert always.listed is True
    assert "in 4 of 4 requests" in always.sentence
    assert always.what_to_check[0].startswith(
        "Every request to this route, or nearly, answered 4xx with this exception"
    )
    (orders,) = by_subject(findings, ORDERS)
    assert orders.unlisted is not None
    assert not any(c.startswith("Every request to this route") for c in orders.what_to_check)
    (counted,) = by_subject(findings, "Behind 4xx responses")
    assert counted.sentence.startswith("1 exception group on 1 route was recorded only behind 4xx responses")


# ported: JournalFactObservationsTests.oneRejectedRequestIsCountedBehind4xxEvenWhenItIsTheRoutesOnlyOne
def test_exception_hotspots_one_rejected_request_is_counted_behind_4xx() -> None:
    run = Run()
    put = "PUT /api/admin/users/{login}"
    run.request(400, exc("Taken", "email"), route=put)
    findings = run.evaluate(HOTSPOTS).findings
    assert by_subject(findings, put)[0].unlisted is not None
    counted = by_subject(findings, "Behind 4xx responses")[0]
    assert counted.listed is False
    assert counted.unlisted == "The Exceptions panel lists the same exceptions and links here."


# ported: JournalFactObservationsTests.wellKnownFrameworkExceptionsCarryTheirSpecificCheckBeforeTheGenericOne
def test_exception_hotspots_a_known_exception_carries_its_check_before_the_generic_one() -> None:
    run = Run()
    run.request(500, exc("sqlalchemy.exc.PendingRollbackError", "rb", "sqlalchemy.exc.PendingRollbackError"))
    (finding,) = run.evaluate(HOTSPOTS).findings
    assert len(finding.what_to_check) == 2
    assert "marked failed" in finding.what_to_check[0]
    assert finding.what_to_check[1] == "Open the exception group to read its message and stack trace."


# ported: JournalFactObservationsTests.exceptionChecksPreferCausesAndIncludeSubtypeAdviceAcrossOccurrencesOfOneGroup
def test_exception_hotspots_checks_prefer_causes_and_list_at_most_two() -> None:
    run = Run()
    wrapper = "app.errors.WrappedError"
    detached, integrity = "sqlalchemy.orm.exc.DetachedInstanceError", "sqlalchemy.exc.IntegrityError"
    stale = "sqlalchemy.orm.exc.StaleDataError"
    run.request(500, exc(wrapper, "wrapped", detached, wrapper))  # the deepest cause first
    run.request(500, exc(wrapper, "wrapped", "app.DuplicateKey", integrity, wrapper))
    run.request(500, exc(wrapper, "wrapped", stale, wrapper))
    run.request(500, exc("RuntimeError", "pool", "app.DriverConnectionError", "sqlalchemy.exc.TimeoutError"))
    wrapped, pool = run.evaluate(HOTSPOTS).findings
    assert len(wrapped.what_to_check) == 3
    assert "selectinload" in wrapped.what_to_check[0]
    assert "constraint" in wrapped.what_to_check[1]
    assert wrapped.what_to_check[-1].startswith("Open the exception group")
    assert any("first two" in text for text in wrapped.limitations)
    assert "pool timed out" in pool.what_to_check[0]


def test_exception_hotspots_say_that_sharpit_compares_with_no_previous_run() -> None:
    run = Run()
    run.request(500, exc(ILLEGAL_STATE))
    (finding,) = run.evaluate(HOTSPOTS).findings
    assert "previous run" in " ".join(finding.limitations)


def test_exception_hotspots_group_by_signature_else_group_id_and_skip_an_event_with_neither() -> None:
    run = Run()
    run.request(500, exc("A", "same"), {**exc("B", "same")}, {"source": "exception", "exceptionClass": "NoKey"})
    run.request(500, {**exc("C"), "signature": None, "groupId": "gid"})
    findings = run.evaluate(HOTSPOTS).findings
    assert sorted(f.sentence.split("`")[3] for f in findings) == ["A", "C"]
    assert findings[0].sentence.endswith("(2 occurrences).")


def test_exception_hotspots_a_run_without_exceptions_is_evaluated_and_clean() -> None:
    run = Run()
    run.request(200)
    assert run.rows(HOTSPOTS) == []
    check = run.check(HOTSPOTS)
    assert (check["status"], check["eligibleRequests"]) == ("EVALUATED", 1)


def test_exception_hotspots_without_requests_is_insufficient_not_clean() -> None:
    run = Run()
    run.journal.offer({**exc(ILLEGAL_STATE), "requestId": "gone"})
    assert run.check(HOTSPOTS)["status"] == "INSUFFICIENT"


# the existing K2 test covers the unrecorded source; this one covers the recorded one with ids withheld
def test_exception_hotspots_metadata_only_withholds_and_says_so() -> None:
    run = Run(Exposure.METADATA_ONLY)  # the journal itself nulls ``requestId`` at this exposure
    run.request(500, exc(ILLEGAL_STATE))
    check = run.check(HOTSPOTS)
    assert check["status"] == "NOT_APPLICABLE"
    assert "SHARPIT_EXPOSE_VALUES" in str(check["reason"])
    assert run.rows(HOTSPOTS) == []


def test_exception_hotspots_text_uses_journal_fields_only() -> None:
    run = Run()
    secret = "Bearer " + CANARY
    run.request(500, {**exc(ILLEGAL_STATE), "message": secret, "stack": secret, "args": [secret]})
    rows = run.rows(HOTSPOTS)
    assert len(rows) == 1
    row = rows[0]
    assert CANARY not in run.dump(HOTSPOTS)
    assert row["sentence"] == f"`{ORDERS}` recorded `{ILLEGAL_STATE}` in 1 of 1 request (1 occurrence)."
    assert run.detail(row)["rows"] == [{"cells": ["r1", "500", "1", f"g-{ILLEGAL_STATE}"]}]


# ported: JournalFactObservationsTests.frameworkWarningsAreGroupedPerRouteWithAKnownCodesCheckAndApplicationLoggersAreLeftOut  # noqa: E501
def test_framework_warnings_by_route_seeded_case_and_counterexample() -> None:
    run = Run()
    run.request(200, log(POOL, ERROR, LEAK), log(POOL, ERROR, LEAK))
    run.request(200)
    run.request(200, log("com.example.Orders", "WARN", "Slow order %s"))  # an application logger
    evaluation = run.evaluate(WARNINGS)
    assert evaluation.eligible == 3
    (finding,) = evaluation.findings
    assert finding.sentence == f'`{ORDERS}` logged `ERROR` from `{POOL}` in 1 of 3 requests (2 events): "{LEAK}".'
    assert "returned to the pool" in finding.what_to_check[0]
    assert len(finding.what_to_check) == 2
    assert finding.listed is True  # a known message is listed by default
    assert (finding.eligible, finding.affected) == (3, 1)
    assert finding.columns == ["Request", "Status", "Events", "Logger"]
    assert finding.rows == [["r1", "200", "2", POOL]]


# ported: JournalFactObservationsTests.frameworkWarningsListErrorsAndKnownWarningsAndCountErrorsWithoutARequest
# (no "Resolved [" row; the just-after-a-failed-request event has its own tests below)
def test_framework_warnings_by_route_list_errors_and_known_warnings_and_count_errors_without_a_request() -> None:
    run = Run()
    run.request(200, log("starlette.routing", "WARN", "Odd %s"))
    run.request(500, log("fastapi.routing", "ERROR", "Broke %s"))
    run.unowned(*[log(POOL, "ERROR", "Exception during reset or similar")] * 3)
    run.unowned(
        log("uvicorn.error", "ERROR", ASGI),
        log("uvicorn.error", "WARN", "Slow request"),  # a WARN without an id is not counted
        log("com.example.Orders", "ERROR", "Application failure %s"),  # not a framework logger
    )
    findings = run.evaluate(WARNINGS).findings
    (unowned,) = by_subject(findings, "No request")
    assert unowned.listed is True
    assert unowned.sentence == (
        "Framework loggers wrote 4 `ERROR` events that carried no request or execution id, from 2 messages; the most "
        f"frequent from `{POOL}`, 3 times."
    )
    assert (unowned.eligible, unowned.affected, unowned.exemplar_request_ids) == (0, 4, [])
    assert unowned.columns == ["Logger", "Message", "Events"]
    assert [row[2] for row in unowned.rows] == ["3", "1"]
    assert unowned.rows[0] == [POOL, "Exception during reset or similar", "3"]
    assert any("sharpit keeps no previous-run summary" in text for text in unowned.limitations)
    broke = next(f for f in by_subject(findings, ORDERS) if "Broke" in f.sentence)
    assert broke.listed is True
    odd = next(f for f in by_subject(findings, ORDERS) if "Odd" in f.sentence)
    assert odd.unlisted == "It is a WARN message sharpit has no specific check for."
    assert findings[-1] is unowned


# ported: JournalFactObservationsTests.frameworkMessagesThatDifferOnlyByIdsOrPathNumbersAreOneGroup
def test_framework_warnings_by_route_messages_that_differ_only_by_ids_or_path_numbers_are_one_group() -> None:
    base = "2878fa40-6f44-40d9-8381-ae15903c0b3d"
    run = Run()
    for i in range(1, 4):
        run.request(
            500, log("starlette.errors", "ERROR", f"HTTP Request to /api/orders/{40 + i} failed, error id: {base}-{i}")
        )
    run.request(500, log("starlette.errors", "ERROR", "Request body too large"))
    findings = by_subject(run.evaluate(WARNINGS).findings, ORDERS)
    assert len(findings) == 2
    grouped = next(f for f in findings if "HTTP Request" in f.sentence)
    assert grouped.sentence.startswith(
        f"`{ORDERS}` logged `ERROR` from `starlette.errors` in 3 of 4 requests (3 events): "
    )
    assert "/api/orders/<n> failed, error id: <id>" in grouped.sentence
    assert base not in grouped.sentence
    assert grouped.affected == 3


# ported: JournalFactObservationsTests.aMessageKeyDropsIdsAndNumericPathSegmentsOnly (read through the sentence)
@pytest.mark.parametrize(
    ("template", "shown"),
    [
        (
            "HTTP Request to /api/records/12?page=2 failed, error id: 2878fa40-6f44-40d9-8381-ae15903c0b3d-7",
            "HTTP Request to /api/records/<n>?page=2 failed, error id: <id>",
        ),
        ("trace 4bf92f3577b34da6a3ce929d0e0e4736 broke", "trace <id> broke"),
        (
            "SAWarning: maxResults specified with collection fetch; applying in memory",
            "SAWarning: maxResults specified with collection fetch; applying in memory",
        ),  # codes, words and short hexadecimal-looking text are kept
        ("Pool QueuePool-1 has 10 of 10 connections in use", "Pool QueuePool-1 has 10 of 10 connections in use"),
    ],
)
def test_framework_warnings_by_route_message_key_drops_ids_and_numeric_path_segments_only(
    template: str, shown: str
) -> None:
    run = Run()
    run.request(500, log("starlette.errors", "ERROR", template))
    (finding,) = run.evaluate(WARNINGS).findings
    assert finding.sentence.endswith(f': "{shown}".')


@pytest.mark.parametrize(
    ("logger", "counted"),
    [
        ("uvicorn", True), ("uvicorn.error", True), ("gunicorn.error", True), ("hypercorn.error", True),
        ("urllib3.connectionpool", True), ("aiohttp.client", True),
        ("starlette", True), ("fastapi.routing", True), ("sqlalchemy.engine.Engine", True), ("alembic.runtime", True),
        ("asyncio", True), ("anyio", True), ("httpx", True), ("httpcore.connection", True),
        ("uvicornx.extra", False), ("app.uvicorn", False), ("fastapi_users", False), ("sqlalchemy2", False),
        ("com.zaxxer.hikari.HikariPool", False), ("org.springframework.web.Some", False), ("app.orders", False),
        ("", False),
    ],
)  # fmt: skip
def test_framework_warnings_by_route_python_framework_loggers_only(logger: str, counted: bool) -> None:
    run = Run()
    run.request(200, log(logger, "ERROR", ASGI))  # a message every uvicorn logger counts
    assert bool(run.evaluate(WARNINGS).findings) is counted


def test_framework_warnings_by_route_a_clean_run_is_evaluated_and_clean() -> None:
    run = Run()
    run.request(200, log("app.orders", "WARN", "Slow"))
    assert run.rows(WARNINGS) == []
    assert run.check(WARNINGS)["status"] == "EVALUATED"


def test_framework_warnings_by_route_without_requests_is_insufficient_not_clean() -> None:
    run = Run()
    run.unowned(log(POOL, "WARN", LEAK))
    assert run.check(WARNINGS)["status"] == "INSUFFICIENT"


def test_framework_warnings_by_route_metadata_only_withholds_and_says_so() -> None:
    run = Run(Exposure.METADATA_ONLY)
    run.request(200, log(POOL, ERROR, LEAK))
    check = run.check(WARNINGS)
    assert check["status"] == "NOT_APPLICABLE"
    assert "SHARPIT_EXPOSE_VALUES" in str(check["reason"])
    assert run.rows(WARNINGS) == []


def test_framework_warnings_by_route_text_uses_journal_fields_only() -> None:
    run = Run()
    secret = "Bearer " + CANARY
    run.request(200, {**log(POOL, ERROR, LEAK), "message": secret, "args": [secret], "exceptionClass": "X"})
    rows = run.rows(WARNINGS)
    assert len(rows) == 1
    row = rows[0]
    assert CANARY not in run.dump(WARNINGS)
    assert row["sentence"] == f'`{ORDERS}` logged `ERROR` from `{POOL}` in 1 of 1 request (1 event): "{LEAK}".'
    assert run.detail(row)["rows"] == [{"cells": ["r1", "200", "1", POOL]}]


def _client(exposure: str) -> TestClient:
    app = FastAPI()
    log_ = logging.getLogger("sqlalchemy.pool")

    @app.get("/boom")
    def boom() -> None:
        raise ValueError(f"password={CANARY}")

    @app.get("/warn")
    def warn() -> dict[str, bool]:
        log_.warning("pool low for %s", f"password={CANARY}")
        log_.error("pool broke for %s", f"password={CANARY}")
        logging.getLogger("uvicorn.error").error("app failure for %s", f"password={CANARY}")  # an app, not the server
        return {"ok": True}

    install(app, enabled="ON", show_banner=False, config_scan=False, expose_values=exposure)
    return TestClient(app, base_url="http://localhost", client=("127.0.0.1", 50000), raise_server_exceptions=False)


def _kind(client: TestClient, kind: str) -> tuple[Row, list[Row], str]:
    body = client.get(API).json()
    check = next(c for c in body["checks"] if c["kind"] == kind)
    rows = [o for o in body["observations"] if o["kind"] == kind]
    details = [client.get(f"{API}/insights/{r['id']}").json() for r in rows]
    return check, rows, json.dumps([body, details])


@pytest.mark.parametrize("exposure", ["MASKED", "FULL"])
def test_exception_hotspots_real_install_finds_the_route_that_raises(exposure: str) -> None:
    client = _client(exposure)
    assert client.get("/boom").status_code == 500
    check, rows, dumped = _kind(client, HOTSPOTS)
    assert check["status"] == "EVALUATED"
    (row,) = rows
    assert row["subject"] == "GET /boom"
    assert row["sentence"] == "`GET /boom` recorded `ValueError` in 1 of 1 request (1 occurrence)."
    assert CANARY not in dumped


@pytest.mark.parametrize("exposure", ["MASKED", "FULL"])
def test_framework_warnings_by_route_real_install_finds_the_route_that_logs(exposure: str) -> None:
    client = _client(exposure)
    assert client.get("/warn").status_code == 200
    check, rows, dumped = _kind(client, WARNINGS)
    assert check["status"] == "EVALUATED"
    assert sorted(r["sentence"] for r in rows) == [
        '`GET /warn` logged `ERROR` from `sqlalchemy.pool` in 1 of 1 request (1 event): "pool broke for %s".',
        '`GET /warn` logged `WARN` from `sqlalchemy.pool` in 1 of 1 request (1 event): "pool low for %s".',
    ]
    assert CANARY not in dumped


def test_both_kinds_real_install_metadata_only_says_ids_are_withheld() -> None:
    client = _client("METADATA_ONLY")
    client.get("/boom")
    client.get("/warn")
    for kind in (HOTSPOTS, WARNINGS):
        check, rows, dumped = _kind(client, kind)
        assert check["status"] == "NOT_APPLICABLE"
        assert "SHARPIT_EXPOSE_VALUES" in str(check["reason"])
        assert rows == []
        assert CANARY not in dumped


def test_framework_warnings_by_route_the_uvicorn_loggers_count_only_uvicorns_own_messages() -> None:
    run = Run()  # apps log through ``uvicorn.error`` too (the common idiom): their lines are not the server's
    run.request(500, log("uvicorn.error", ERROR, "pool broke for %s"), log("uvicorn", ERROR, "app says no"))
    run.unowned(log("uvicorn.error", ERROR, "app failed %s"), log("uvicorn.error", ERROR, ASGI))
    findings = run.evaluate(WARNINGS).findings
    assert [f.subject for f in findings] == ["No request"]
    assert findings[0].affected == 1


def test_framework_warnings_by_route_every_known_message_can_be_reached() -> None:
    from sharpit.engine.collectors.insights.kinds import framework_warnings_by_route as kind

    # a WARN carries no request id in practice and no path counts it; only ERROR messages can show
    assert not [f for f in kind.KNOWN if f in ("Invalid HTTP request received", "Executing %s took")]


def test_framework_warnings_by_route_the_no_request_row_says_what_it_counts() -> None:
    run = Run()
    run.unowned(log("uvicorn.error", ERROR, ASGI))
    (row,) = run.evaluate(WARNINGS).findings
    text = " ".join([*row.limitations, *row.what_to_check])
    assert "startup" not in text  # the log handler attaches after the host's startup
    assert "work outside any request" in text
    assert "left out" not in text  # nothing was


def _server_line(
    at: int,
    cls: str | None = "ValueError",
    *,
    thread: str | None = None,
    logger: str = "uvicorn.error",
    template: str = ASGI,
) -> Row:
    """What the server logs at ``at`` ms, by default on the thread that served the requests (each ran from 1 to 31)."""
    thread = thread or threading.current_thread().name
    return {**log(logger, ERROR, template), "epochMillis": at, "thread": thread, "exceptionClass": cls}


# ported: JournalFactObservationsTests.frameworkWarningsListErrorsAndKnownWarningsAndCountErrorsWithoutARequest
def test_framework_warnings_by_route_an_unhandled_500_fills_one_default_row() -> None:
    run = Run()
    run.request(500, exc("ValueError"))
    run.request(500, exc("ValueError"))
    run.request(200)  # another request of the same event-loop thread hides nothing
    run.unowned(_server_line(32), _server_line(1_031))
    default = [(row["kind"], row["subject"]) for row in run.report()["observations"] if row["listed"]]
    assert default == [(HOTSPOTS, ORDERS)]


def test_framework_warnings_by_route_the_no_request_row_counts_the_failures_it_left_out() -> None:
    run = Run()
    run.request(500, exc("ValueError"))
    run.unowned(log(POOL, ERROR, "Exception during reset or similar"), _server_line(32))
    (row,) = run.evaluate(WARNINGS).findings
    assert row.affected == 1
    assert row.limitations[-1] == (
        "1 more event written on the thread of a request that failed, within 1000 ms after it ended, as the server "
        "logs a failure once the request's id is reset, is left out: Exception hotspots reports the request."
    )


@pytest.mark.parametrize(
    ("children", "line"),
    [
        ([exc("ValueError")], _server_line(1_032)),  # too late to be that request's
        ([exc("ValueError")], _server_line(0)),  # before it started
        ([exc("ValueError")], _server_line(32, thread="other-loop")),
        ([], _server_line(32)),  # no exception recorded: no other row would report the failure
        # an event-loop thread also runs tasks no request owns, so only the server's own line is a request's
        ([exc("ValueError")], _server_line(32, logger="asyncio", template="Task exception was never retrieved")),
    ],
    ids=["too-late", "before", "other-thread", "no-exception-recorded", "background-task"],
)
def test_framework_warnings_by_route_an_error_no_failed_request_owns_is_still_counted(
    children: list[Row], line: Row
) -> None:
    run = Run()
    run.request(500, *children)
    run.unowned(line)
    (row,) = run.evaluate(WARNINGS).findings
    assert (row.subject, row.affected, row.listed) == ("No request", 1, True)


@pytest.mark.parametrize(
    ("status", "cls"),
    [(404, "ValueError"), (200, "ValueError"), (500, "KeyError"), (500, None)],
    ids=["handled-as-404", "handled-as-200", "another-exception", "line-without-exception"],
)
def test_framework_warnings_by_route_a_crash_that_is_not_the_requests_own_failure_is_kept(
    status: int, cls: str | None
) -> None:
    run = Run()
    run.request(status, exc("ValueError"))
    run.unowned(_server_line(32, cls))  # a WebSocket, or a later connection, crashed on the same thread
    assert [(f.subject, f.affected) for f in run.evaluate(WARNINGS).findings] == [("No request", 1)]


def test_framework_warnings_by_route_one_failed_request_explains_one_server_line() -> None:
    run = Run()
    run.request(500, exc("ValueError"))
    run.unowned(_server_line(32), _server_line(40))  # the second is a crash of its own with the same exception
    assert [(f.subject, f.affected) for f in run.evaluate(WARNINGS).findings] == [("No request", 1)]


def test_framework_warnings_by_route_a_line_written_while_the_request_still_runs_is_kept() -> None:
    run = Run()
    run.request(500, exc("ValueError"))  # it ends at 31
    run.unowned(_server_line(5))
    assert [(f.subject, f.affected) for f in run.evaluate(WARNINGS).findings] == [("No request", 1)]


@pytest.mark.parametrize("exceptions_on", [True, False])
def test_framework_warnings_by_route_points_to_exception_hotspots_only_when_it_can_have_a_row(
    exceptions_on: bool,
) -> None:
    run = Run()
    run.request(500, exc("ValueError"))
    run.unowned(_server_line(5_000))
    snapshot = project(run.journal, panel_enabled=lambda panel: exceptions_on or panel != "exceptions")
    (row,) = framework_warnings_by_route.evaluate(snapshot).findings
    assert row.what_to_check[0].startswith("An exception escaped the application and the server logged it: ")
    assert ("see Exception hotspots" in row.what_to_check[0]) is exceptions_on
    assert ("no exception events" in row.what_to_check[0]) is not exceptions_on


def test_framework_warnings_by_route_real_install_an_unhandled_500_fills_one_default_row() -> None:
    app = FastAPI()

    @app.get("/boom")
    async def boom() -> None:
        raise ValueError("boom")

    install(app, enabled="ON", show_banner=False, config_scan=False)

    async def server(scope: Any, receive: Any, send: Any) -> None:
        try:
            await app(scope, receive, send)
        except ValueError as failure:  # what uvicorn's run_asgi does
            logging.getLogger("uvicorn.error").error(f"{ASGI}\n", exc_info=failure)

    client = TestClient(server, base_url="http://localhost", client=("127.0.0.1", 50000))
    with client:  # one event loop, so one thread, for every request
        assert client.get("/boom").status_code == 500
        body = client.get(API).json()
    assert body["coverage"]
    assert [(o["kind"], o["subject"]) for o in body["observations"] if o["listed"]] == [(HOTSPOTS, "GET /boom")]


def test_framework_warnings_by_route_an_event_with_only_a_trace_id_is_counted_once() -> None:
    run = Run()
    trace = "4bf92f3577b34da6a3ce929d0e0e4736"
    run.request(500, trace=trace)
    run.unowned({**log("fastapi.routing", ERROR, "Broke %s"), "traceId": trace})  # BootUI joins logs by request id only
    findings = run.evaluate(WARNINGS).findings
    assert [f.subject for f in findings] == ["No request"]
    assert findings[0].affected == 1


def test_framework_warnings_by_route_leaks_that_differ_only_by_address_are_one_group() -> None:
    run = Run()  # the real message is long: the sentence quotes 80 characters, so the group key is read short here
    for address in ("0x7f3a1c2b4d10", "0x7f3a1c2b9e88"):
        run.request(200, log(POOL, ERROR, f"non-checked-in connection <object at {address}>"))
    run.unowned(*[log(POOL, ERROR, f"non-checked-in connection <object at 0x7f3a1c2b{n}>") for n in ("0001", "0002")])
    findings = run.evaluate(WARNINGS).findings
    assert len(by_subject(findings, ORDERS)) == 1
    grouped = by_subject(findings, ORDERS)[0]
    assert grouped.affected == 2
    assert grouped.sentence.endswith('<object at <addr>>".')
    (unowned,) = by_subject(findings, "No request")
    assert [row[2] for row in unowned.rows] == ["2"]


def test_framework_warnings_by_route_a_secret_in_a_template_is_masked_before_it_is_shown() -> None:
    run = Run()  # masking off would show the canary: the id-stripping regex must not be what hides it
    run.request(200, log(POOL, ERROR, f"reset failed, password={CANARY}"))
    run.unowned(log(POOL, ERROR, f"reset failed, token={CANARY}"))
    dumped = run.dump(WARNINGS)
    assert "reset failed" in dumped
    assert CANARY not in dumped


# review r2 HIGH: with the source's panel off the store does not exist, so the kind must not claim it evaluated it
def _boom_client(**panels: bool) -> TestClient:
    app = FastAPI()
    log_ = logging.getLogger("sqlalchemy.pool")

    @app.get("/boom")
    def boom() -> None:
        log_.error("pool broke")
        raise ValueError("boom")

    install(
        app, enabled="ON", show_banner=False, config_scan=False,
        panels={p: {"enabled": on} for p, on in panels.items()},
    )  # fmt: skip
    return TestClient(app, base_url="http://localhost", client=("127.0.0.1", 50000), raise_server_exceptions=False)


@pytest.mark.parametrize(
    ("kind", "panel"), [(HOTSPOTS, "exceptions"), (WARNINGS, "log-tail")], ids=["exceptions-off", "log-tail-off"]
)
def test_a_kind_whose_source_panel_is_off_is_not_applicable_never_evaluated_over_nothing(kind: str, panel: str) -> None:
    client = _boom_client(**{panel: False})
    assert client.get("/boom").status_code == 500
    assert client.get("/boom").status_code == 500
    check, rows, _ = _kind(client, kind)
    assert check["status"] == "NOT_APPLICABLE"
    assert check["reason"] == f"The {panel} panel, whose evidence this reads, is disabled."
    assert not rows


@pytest.mark.parametrize("kind", [HOTSPOTS, WARNINGS])
def test_a_kind_with_the_http_exchanges_panel_off_answers_boot_uis_hidden_requests_text(kind: str) -> None:
    client = _boom_client(**{"http-exchanges": False})
    assert client.get("/boom").status_code == 500
    check, rows, _ = _kind(client, kind)
    assert check["status"] == "NOT_APPLICABLE"
    assert check["reason"] == "The http-exchanges panel is disabled, so its unit-of-work evidence cannot be evaluated."
    assert not rows
