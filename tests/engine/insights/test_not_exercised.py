"""Declared route coverage (BootUI v2.5.0 NotExercisedRoutesTests)."""

import pytest

from sharpit.engine.capture.journal import RuntimeJournal
from sharpit.engine.capture.request_sampler import RequestSampler, SamplingSettings
from sharpit.engine.capture.route_totals import MAX_ROUTES
from sharpit.engine.collectors.insights.agent_view import Steps, agent_list
from sharpit.engine.collectors.insights.not_exercised import of
from sharpit.engine.collectors.insights.service import InsightsService
from sharpit.engine.spi import RouteInfo


def route(path="/uncalled", methods=("GET",), handler="app:endpoint"):
    return RouteInfo(methods, path, handler, None, None, None, None)


def service(journal=None, routes=None, **kwargs):
    return InsightsService(
        journal if journal is not None else RuntimeJournal(),
        [],
        declared_routes=lambda: routes if routes is not None else [route()],
        **kwargs,
    )


# ported: NotExercisedRoutesTests.listsDeclaredApplicationRoutesNoRequestReachedAndLeavesFrameworkRoutesOut
def test_lists_declared_application_routes_no_request_reached_and_leaves_framework_routes_out():
    journal = RuntimeJournal()
    journal.offer({"source": "http", "route": "PUT /ping", "requestId": "r1", "routeTemplate": "/ping"})
    journal.offer(
        {"source": "http", "route": "POST /graphql (query Products)", "requestId": "r2", "routeTemplate": "/graphql"}
    )
    rows = [
        route("/ping", ()),
        route("/legacy", ()),
        route("/graphql", ("POST",)),
        route("/orders/{id:int}", ("DELETE", "GET")),
        route("/docs", handler="fastapi.applications:docs"),
    ]

    assert service(journal, rows).report()["notExercised"] == [
        "ANY /legacy",
        "DELETE /orders/{id:int}",
        "GET /orders/{id:int}",
    ]


def test_a_catch_all_websocket_and_opaque_rows_are_never_listed():
    rows = [
        route("/ws", ("WS",)),
        route("/all/{full_path:path}"),
        route("/web/*"),
        route("/api", (), "custom route"),
        route("/static/{path}", (), "app:opaque"),
        route("(any)", ()),
        route("/files/{path}"),
    ]
    assert of(rows, ()) == ["GET /files/{path}"]


def test_a_converter_route_that_was_called_is_not_listed():
    assert of([route("/items/{id:int}")], ["GET /items/{id:int}"]) == []


def test_duplicate_hosts_are_one_label():
    assert of([route(), route()], ()) == ["GET /uncalled"]


# ported: NotExercisedRoutesTests.noRouteIsListedAsNotExercisedWhileHttpExchangesIsHiddenOrHttpIsNotRecorded
def test_no_route_is_listed_while_http_is_not_recorded():
    report = service(RuntimeJournal(sources=["sql"])).report()
    assert report["notExercised"] == []
    assert report["limitations"] == [
        "The runtime journal does not record the http source (SHARPIT_RUNTIME_JOURNAL_SOURCES), "
        "so the routes no request reached are not listed."
    ]


# ported: NotExercisedRoutesTests.noRouteIsListedAsNotExercisedWhileHttpExchangesIsHiddenOrHttpIsNotRecorded
def test_no_route_is_listed_while_http_is_hidden():
    report = service(panel_enabled=lambda panel: panel != "http-exchanges").report()
    assert report["notExercised"] == []
    assert report["limitations"] == [
        "The http-exchanges panel is disabled, so the routes no request reached are not listed."
    ]
    assert agent_list(report, None, None, Steps({}))["notExercised"] == []


# ported: NotExercisedRoutesTests.droppedHttpOrAClearCannotProveDeclaredRoutesWereNotExercised
def test_dropped_http_or_a_clear_cannot_prove_declared_routes_were_not_exercised():
    for action in ("drop", "clear", "empty-clear"):
        journal = RuntimeJournal(max_bytes=200)
        if action == "drop":
            journal.offer({"source": "http", "route": "x" * 1000})
            reason = (
                "The http source dropped completion events, so declared routes absent "
                "from its counts cannot be classified as not exercised."
            )
        else:
            if action == "clear":
                journal.offer({"source": "http", "route": "GET /uncalled"})
            journal.discard()
            reason = (
                "The recording was cleared during this run, so declared routes absent "
                "from the remaining counts cannot be classified as not exercised."
            )
        report = service(journal).report()
        assert report["notExercised"] == []
        assert reason in report["limitations"]
        assert "clears" not in journal.status()


def _called(path, method="GET", **fields):
    return {
        "source": "http", "route": f"{method} {path}", "method": method, "path": path, "routeTemplate": path,
        "status": 200, "requestId": "r1", **fields,
    }  # fmt: skip


# ported: NotExercisedRoutesTests.theReportCountsEvictedRequestsThroughTheRunsAggregates
def test_a_route_called_before_its_event_was_evicted_is_not_listed():
    journal = RuntimeJournal(max_events=50)
    journal.offer(_called("/once"))
    for _ in range(5_000):
        journal.offer(_called("/busy"))
    assert "GET /once" not in {r["route"] for r in journal.records("http")}
    report = service(journal, [route("/once"), route("/busy"), route()]).report()
    assert report["notExercised"] == ["GET /uncalled"]


def test_evicted_events_of_another_source_keep_the_list():
    journal = RuntimeJournal(max_events=1)
    for _ in range(3):
        journal.offer({"source": "sql"})
    assert journal.status()["evictedEvents"] == 2
    assert service(journal).report()["notExercised"] == ["GET /uncalled"]


def test_requests_beyond_the_counted_routes_keep_the_list_while_every_request_is_stored():
    journal = RuntimeJournal()
    for i in range(MAX_ROUTES + 1):
        journal.offer(_called(f"/r/{i}"))
    report = service(journal, [*(route(f"/r/{i}") for i in range(MAX_ROUTES + 1)), route()]).report()
    assert report["notExercised"] == ["GET /uncalled"]


def test_refused_methods_beyond_the_counted_routes_keep_the_list_while_every_request_is_stored():
    journal = RuntimeJournal()
    paths = [f"/r/{i}" for i in range(70)]
    for path in paths:
        for method in ("POST", "PUT", "PATCH", "DELETE", "OPTIONS", "HEAD", "TRACE", "CONNECT"):
            journal.offer(_called(path, method, status=405))
    report = service(journal, [*map(route, paths), route()]).report()
    assert len(report["notExercised"]) == 71


@pytest.mark.parametrize(("beyond", "went"), [(1, "1 request"), (2, "2 requests")])
def test_requests_beyond_the_counted_routes_refuse_the_list_once_a_request_has_no_event(beyond, went):
    def reported(max_events):
        journal = RuntimeJournal(max_events=max_events)
        for i in range(MAX_ROUTES):
            journal.offer(_called(f"/r/{i}"))
        for _ in range(beyond):
            journal.offer(_called("/beyond"))
        return service(journal, [route("/beyond"), route()]).report()

    report = reported(max_events=MAX_ROUTES + beyond - 1)
    assert report["notExercised"] == []
    assert (
        f"{went} went to routes beyond the {MAX_ROUTES} this run counts one by one (a method and a route together are "
        "one), and 1 request with a matched route has no recorded event left, so declared routes cannot be classified "
        "as not exercised. Restart the application with a larger journal (SHARPIT_RUNTIME_JOURNAL_MAX_EVENTS, "
        "SHARPIT_RUNTIME_JOURNAL_MAX_BYTES) and run again: clearing the recording does not bring the list back."
    ) in report["limitations"]
    assert reported(max_events=MAX_ROUTES + beyond)["notExercised"] == ["GET /uncalled"]


def test_requests_beyond_the_counted_routes_that_were_only_counted_refuse_the_list():
    journal = RuntimeJournal(sampler=_CountedOnly())
    for i in range(MAX_ROUTES + 1):
        journal.count_unsampled("GET", f"/r/{i}", 200, 1_000, 1)
    assert service(journal).report()["notExercised"] == []


def test_as_many_routes_as_the_run_counts_keep_the_list():
    journal = RuntimeJournal()
    for i in range(MAX_ROUTES):
        journal.offer(_called(f"/r/{i}"))
    assert service(journal).report()["notExercised"] == ["GET /uncalled"]


@pytest.mark.parametrize(
    ("unseen", "text"),
    [
        (
            1,
            "1 request without a matched route has no recorded event left to compare with the declared routes, so a "
            "route listed as not exercised may have been reached by it.",
        ),
        (
            2,
            "2 requests without a matched route have no recorded event left to compare with the declared routes, so a "
            "route listed as not exercised may have been reached by one of them.",
        ),
    ],
)
def test_evicted_requests_without_a_matched_route_keep_the_list_and_state_their_number(unseen, text):
    journal = RuntimeJournal(max_events=1)
    for _ in range(unseen + 1):
        journal.offer(_template_less("GET", "/elsewhere"))
    report = service(journal).report()
    assert report["notExercised"] == ["GET /uncalled"]
    assert text in report["limitations"]


def test_requests_that_no_route_answered_leave_the_list_without_a_doubt():
    journal = RuntimeJournal(max_events=1)
    for _ in range(3):
        journal.offer({**_template_less("GET", "/elsewhere", 404), "noRoute": True})
    report = service(journal).report()
    assert report["notExercised"] == ["GET /uncalled"]
    assert not [text for text in report["limitations"] if "without a matched route" in text]


def test_a_stored_404_that_may_come_from_a_declared_route_refuses_the_list():
    journal = RuntimeJournal()
    journal.offer(_template_less("GET", "/uncalled", 404))
    report = service(journal).report()
    assert report["notExercised"] == []
    assert MISSING_TEMPLATE in report["limitations"]


class _CountedOnly(RequestSampler):
    """Records no request in full."""

    def __init__(self):
        super().__init__(SamplingSettings())

    def sample(self, method, path):
        return False


def test_a_route_whose_requests_were_only_counted_is_not_listed():
    journal = RuntimeJournal(sampler=_CountedOnly())
    journal.count_unsampled("GET", "/counted", 200, 1_000, 1)
    report = service(journal, [route("/counted"), route()]).report()
    assert report["notExercised"] == ["GET /uncalled"]


def test_a_secret_looking_route_that_was_only_counted_keeps_the_masking_limitation():
    secret_route = "/hooks/" + "AKIA" + "IOSFODNN7EXAMPLE"
    journal = RuntimeJournal(sampler=_CountedOnly())
    journal.count_unsampled("GET", secret_route, 200, 1_000, 1)
    report = service(journal, [route(secret_route)]).report()
    assert (
        "Some captured route labels were masked and could not be matched to declarations, so "
        "routes listed as not exercised may have been reached."
    ) in report["limitations"]


def _after_the_events_are_read(journal, monkeypatch, action):
    """Run ``action`` once, right after a report has read the journal's events."""
    read = journal.view
    pending = [action]

    def view(*args, **kwargs):
        answer = read(*args, **kwargs)
        if pending:
            pending.pop()()
        return answer

    monkeypatch.setattr(journal, "view", view)


def test_a_clear_after_the_events_were_read_does_not_change_the_list(monkeypatch):
    journal = RuntimeJournal()
    journal.offer(_called("/once"))
    _after_the_events_are_read(journal, monkeypatch, journal.discard)
    report = service(journal, [route("/once"), route()]).report()
    assert report["notExercised"] == ["GET /uncalled"]


def test_a_request_that_ends_while_the_report_is_built_does_not_count_as_lost(monkeypatch):
    journal = RuntimeJournal()
    _after_the_events_are_read(journal, monkeypatch, lambda: journal.offer(_template_less("GET", "/elsewhere")))
    report = service(journal).report()
    assert not [text for text in report["limitations"] if "recorded event" in text]
    assert report["notExercised"] == ["GET /uncalled"]


def test_a_low_footprint_suspend_during_the_run_lists_no_route():
    journal = RuntimeJournal()
    journal.suspend()
    for resumed in (False, True):
        if resumed:
            journal.resume()
        report = service(journal).report()
        assert report["notExercised"] == []
        assert (
            "HTTP recording was suspended during this run, so declared routes cannot be classified as not exercised."
            in report["limitations"]
        )


# ported: NotExercisedRoutesTests.aRouteInventoryThatCannotBeReadIsSaidRatherThanListingNoRoute
def test_a_route_inventory_that_cannot_be_read_is_said_rather_than_listing_no_route():
    def boom():
        raise RuntimeError("private failure detail")

    for supplier in (lambda: None, boom):
        report = InsightsService(RuntimeJournal(), [], declared_routes=supplier).report()
        assert report["notExercised"] == []
        assert report["limitations"] == [
            (
                "The application's declared routes could not be read, so the routes no "
                "request reached are not listed: that does not mean every route was exercised."
            )
        ]
    assert service(routes=[]).report()["limitations"] == []
    assert InsightsService(RuntimeJournal(), []).report()["limitations"] == []


def test_inventory_is_read_only_for_the_report():
    calls = []

    def declared():
        calls.append(1)
        return [route()]

    subject = InsightsService(RuntimeJournal(), [], declared_routes=declared)
    subject.insight("unknown")
    assert calls == []
    subject.report()
    assert calls == [1]


def test_the_list_caps_at_100_and_counts_the_rest():
    report = service(routes=[route(f"/route/{i:03}") for i in range(101)]).report()
    assert len(report["notExercised"]) == 100
    assert report["notExercisedOmitted"] == 1
    assert report["notExercised"][0] == "GET /route/000"
    assert agent_list(report, None, None, Steps({}))["notExercisedOmitted"] == 93
    assert len(agent_list(report, None, None, Steps({}))["notExercised"]) == 8


def test_reading_the_report_with_declared_routes_has_no_side_effects(no_side_effects):
    journal = RuntimeJournal()
    before = journal.status()
    report = service(journal).report()
    assert report["notExercised"] == ["GET /uncalled"]
    assert journal.status() == before
    assert no_side_effects.violations == []


def test_metadata_only_exposure_lists_no_route_and_says_why():
    from sharpit.engine.masking import Exposure, Masker

    for recorded in (False, True):
        journal = RuntimeJournal(masker=Masker(Exposure.METADATA_ONLY, True))
        if recorded:
            journal.offer({"source": "http", "route": "GET /uncalled", "requestId": "r1", "routeTemplate": "/uncalled"})
        report = service(journal).report()
        assert report["notExercised"] == []
        assert (
            "Request ids are withheld at METADATA_ONLY exposure, so declared routes "
            "cannot be classified as not exercised (SHARPIT_EXPOSE_VALUES)."
        ) in report["limitations"]


def test_a_called_secret_looking_route_is_listed_with_a_masking_limitation():
    secret_route = "/hooks/AKIAIOSFODNN7EXAMPLE"
    journal = RuntimeJournal()
    journal.offer({"source": "http", "route": f"GET {secret_route}", "requestId": "r1", "routeTemplate": secret_route})
    assert journal.records("http")[0]["route"] == "******"
    report = service(journal, [route(secret_route)]).report()
    assert report["notExercised"] == ["GET ******"]
    assert (
        "Some captured route labels were masked and could not be matched to declarations, so "
        "routes listed as not exercised may have been reached." in report["limitations"]
    )


def test_an_unmatched_404_does_not_exercise_a_declared_route():
    journal = RuntimeJournal()
    journal.offer({**_template_less("GET", "/uncalled", 404), "noRoute": True})
    assert service(journal).report()["notExercised"] == ["GET /uncalled"]


MISSING_TEMPLATE = (
    "Some completed HTTP requests have no captured route template, so declared routes "
    "cannot be classified as not exercised."
)


def _template_less(method, path, status=200):
    return {
        "source": "http", "route": f"{method} {path}", "requestId": "r1", "method": method, "path": path,
        "status": status, "routeTemplate": None,
    }  # fmt: skip


def test_a_template_less_request_outside_every_declared_route_keeps_the_list():
    journal = RuntimeJournal()
    journal.offer(_template_less("GET", "/elsewhere"))
    journal.offer(_template_less("OPTIONS", "/uncalled"))
    report = service(journal).report()
    assert report["notExercised"] == ["GET /uncalled"]
    assert MISSING_TEMPLATE not in report["limitations"]


def test_a_template_less_request_under_an_included_router_prefix_still_refuses():
    journal = RuntimeJournal()
    journal.offer(_template_less("GET", "/api/items/7"))
    report = service(journal, [route("/api/items/{id:int}"), route()]).report()
    assert report["notExercised"] == []
    assert MISSING_TEMPLATE in report["limitations"]


def test_a_template_less_request_with_a_masked_path_still_refuses():
    journal = RuntimeJournal()
    journal.offer(_template_less("GET", "/k/AKIAIOSFODNN7EXAMPLE"))
    assert "******" in str(journal.records("http")[0]["path"])
    report = service(journal).report()
    assert report["notExercised"] == []
    assert MISSING_TEMPLATE in report["limitations"]


def test_a_failed_or_reentrant_journal_drop_refuses_classification():
    for key in ("failed", "reentrant"):
        journal = RuntimeJournal()
        journal.count_dropped(key)
        report = service(journal).report()
        assert report["notExercised"] == []
        assert (
            f"The journal dropped events of an unknown source ({key}), so declared routes "
            "cannot be classified as not exercised."
        ) in report["limitations"]


def test_masked_labels_are_deduplicated_and_sorted_before_the_cap():
    routes = [route("/b"), route("/k/AKIAIOSFODNN7EXAMPLE"), route("/k/AKIAI44QH8DHBEXAMPLE"), route("/a")]
    report = service(routes=routes).report()
    assert report["notExercised"] == ["GET ******", "GET /a", "GET /b"]
    assert report["notExercisedOmitted"] == 0
