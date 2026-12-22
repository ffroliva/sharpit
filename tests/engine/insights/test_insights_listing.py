"""Runtime Insights default listing: each kind's outcome and reason from BootUI's ``ExternalValidation`` (v2.8.0)."""

from __future__ import annotations

import json
from pathlib import Path
from types import SimpleNamespace
from typing import Any

from fastapi.testclient import TestClient

from fastapi import FastAPI
from sharpit import install
from sharpit.cli.manifest import Manifest
from sharpit.engine.capture.correlation import RequestInfo
from sharpit.engine.capture.exchanges import http_event
from sharpit.engine.capture.journal import RuntimeJournal
from sharpit.engine.capture.transaction_journal import event_packet as build_tx_event
from sharpit.engine.collectors.ai.recognizer import ai_journal_event
from sharpit.engine.collectors.insights import listing
from sharpit.engine.collectors.insights.finding import Finding
from sharpit.engine.collectors.insights.listing import Outcome
from sharpit.engine.collectors.insights.registry import KINDS
from sharpit.engine.collectors.insights.service import InsightsService
from sharpit.engine.tools04.runtime_insights import TOOLS as INSIGHTS_TOOLS

DEFAULT_LIST_FIXTURE = Path(__file__).parents[2] / "fixtures" / "insights" / "default_list.json"
ROUTE_TIME_REASON = "A request's Why this route is slow, in Live Activity, shows its route's breakdown."
AI_PANEL_REASON = "The AI panel lists the same calls with their tokens and links here."
EXCEPTIONS_PANEL_REASON = "The Exceptions panel lists the same exceptions and links here."
MEMORY_REASON = "Garbage collection and heap rows are reached from the Memory panel rather than listed by default."
ON_REQUEST_REASON = (
    "Its rows appear when all rows are shown, or when a search or a query names this check or its route."
)
OWN_PANEL_REASON = "Its rows are shown in their own panel rather than listed by default."
ONLY_4XX_REASON = (
    "It was recorded only behind 4xx responses, which are usually intended, and is counted in the row Behind 4xx "
    "responses."
)
REVIEW_CANDIDATE_SENTENCE = (
    "The empty query shares the panel's review-candidate default, which leaves routine time breakdowns, 4xx "
    "exception summaries, non-growing AI totals, and garbage collection and heap rows out; a limitation names each "
    "kind it left out with its count, and all, a kind, or a route lists them."
)

# Exact entries of ExternalValidation.build() at BootUI v2.8.0, in order: (kind, outcome, unlisted_reason).
GOLDEN_2_8_0: tuple[tuple[str, Outcome, str | None], ...] = (
    ("route-time-breakdown", Outcome.FAILED, ROUTE_TIME_REASON),
    ("route-latency-outliers", Outcome.NOT_VALIDATED, None),
    ("repeated-selects", Outcome.NOT_VALIDATED, None),
    ("lazy-sql-after-handler", Outcome.PASSED, None),
    ("exception-hotspots", Outcome.PASSED, None),
    ("errors-behind-2xx", Outcome.PASSED, None),
    ("connections-per-request", Outcome.NOT_VALIDATED, None),
    ("safe-method-dml", Outcome.NOT_VALIDATED, None),
    ("transaction-across-remote-call", Outcome.NOT_VALIDATED, None),
    ("split-transaction-writes", Outcome.NOT_VALIDATED, None),
    ("unbatched-write-loop", Outcome.NOT_VALIDATED, None),
    ("after-commit-writes", Outcome.NOT_VALIDATED, None),
    ("transactional-listener-skipped", Outcome.NOT_VALIDATED, None),
    ("proxy-bypass", Outcome.NOT_VALIDATED, None),
    ("framework-warnings-by-route", Outcome.PASSED, None),
    ("event-loop-blocking", Outcome.NOT_VALIDATED, None),
    ("ai-usage-by-route", Outcome.PASSED, None),
    ("anonymous-data-reach", Outcome.NOT_VALIDATED, None),
    ("anonymous-success-on-restricted-route", Outcome.NOT_VALIDATED, None),
    ("orm-auto-flush", Outcome.NOT_VALIDATED, None),
    ("large-persistence-context", Outcome.NOT_VALIDATED, None),
    ("slow-flush", Outcome.NOT_VALIDATED, None),
    ("connection-reacquisition", Outcome.NOT_VALIDATED, None),
    ("pool-demand", Outcome.NOT_VALIDATED, None),
    ("readonly-candidate-transaction", Outcome.PASSED, None),
    ("paged-without-order", Outcome.NOT_VALIDATED, None),
    ("large-result-set", Outcome.NOT_VALIDATED, None),
    ("gc-inflated-latency", Outcome.NOT_LISTED, MEMORY_REASON),
    ("heap-growth-after-gc", Outcome.NOT_LISTED, MEMORY_REASON),
    ("work-after-response", Outcome.NOT_VALIDATED, None),
    ("changed-code-not-executed", Outcome.PASSED, None),
    ("exceptions-caught-in-code", Outcome.NOT_JUDGED, OWN_PANEL_REASON),
    ("hidden-outbound-calls", Outcome.NOT_JUDGED, OWN_PANEL_REASON),
    ("thread-local-left-set", Outcome.NOT_JUDGED, OWN_PANEL_REASON),
    ("resource-not-closed", Outcome.NOT_JUDGED, OWN_PANEL_REASON),
    ("threads-per-request", Outcome.NOT_JUDGED, OWN_PANEL_REASON),
    ("request-input-in-sink", Outcome.NOT_JUDGED, OWN_PANEL_REASON),
)
M5 = (
    "exceptions-caught-in-code",
    "hidden-outbound-calls",
    "thread-local-left-set",
    "resource-not-closed",
    "threads-per-request",
    "request-input-in-sink",
)
UNREGISTERED_2_8_0 = frozenset({"pool-demand", "large-result-set"})
REPORTED = {kind: outcome.name for kind, outcome, _ in GOLDEN_2_8_0 if kind not in M5}


def _finding(unlisted: str | None = None) -> Finding:
    return Finding("k", "k", True, "s", 3, 3, [], ["r1"], ["Request"], [["1"]], [], None, unlisted)


def _sql(
    statement: str, *, completed: int = 150, duration: int = 20_000_000, data_source: str | None = None
) -> dict[str, Any]:
    return {
        "source": "sql",
        "sql": statement,
        "traceId": None,
        "thread": "MainThread",
        "durationNanos": duration,
        "startedAt": max(0, completed - duration),
        "dataSource": data_source,
        "failed": False,
        "phase": None,
        "completedNanos": completed,
        "codePathStamp": 0,
        "provenance": "EXECUTION",
        "batchSize": 1,
        "callSite": "app/orders.py:12",
    }


def _tx(method: str, *, start: int, end: int) -> dict[str, Any]:
    event, _, _ = build_tx_event(
        epoch_millis=1_000,
        duration_nanos=end - start,
        trace_id=None,
        request_id=None,
        thread="MainThread",
        end_thread=None,
        failed_or_slow=False,
        method=method,
        rolled_back=False,
        nested=False,
        savepoint=False,
        start_nanos=start,
        fail_cls=None,
        begun=True,
        boundary_known=True,
    )
    return dict(event)


def _chat(trace: int, input_tokens: int, output_tokens: int, finish: str = "stop") -> dict[str, Any]:
    span = SimpleNamespace(
        context=SimpleNamespace(trace_id=trace, span_id=7),
        kind=SimpleNamespace(name="INTERNAL"),
        name="chat",
        start_time=0,
        end_time=40_000_000,
        status=SimpleNamespace(status_code=SimpleNamespace(name="UNSET")),
        attributes={
            "gen_ai.operation.name": "chat",
            "gen_ai.provider.name": "openai",
            "gen_ai.request.model": "gpt-4o",
            "gen_ai.response.finish_reasons": [finish],
            "gen_ai.usage.input_tokens": input_tokens,
            "gen_ai.usage.output_tokens": output_tokens,
        },
    )
    return ai_journal_event(span)


def _offer_request(
    journal: RuntimeJournal,
    index: int,
    method: str,
    route: str,
    *,
    status: int = 200,
    duration_ms: int = 20,
    trace: int | None = None,
    children: list[dict[str, Any]] | None = None,
) -> None:
    request_id = f"r{index}"
    start = index * 1_000_000_000
    info = RequestInfo(request_id, "ctx", method, route, route, start, start + duration_ms * 1_000_000)
    for child in children or []:
        journal.offer({**child, "requestId": request_id})
    event = http_event(info, [], 1_700_000_000_000 + index * 1_000, status, route)
    if trace is not None:
        event = {**event, "traceId": format(trace, "032x")}
    journal.offer(event)


# ported: DefaultListingTests.everyKindOf20HasTheOutcomeItsPerKindGateRecorded
def test_all_outcomes_and_reasons_match_bootui_2_8_0_golden() -> None:
    assert list(listing.KINDS) == [kind for kind, _, _ in GOLDEN_2_8_0]
    for kind, outcome, reason in GOLDEN_2_8_0:
        entry = listing.KINDS[kind]
        assert entry.outcome is outcome, kind
        assert entry.unlisted_reason == reason, kind


# ported: DefaultListingTests.everyKindOf20HasTheOutcomeItsPerKindGateRecorded
def test_every_kind_has_the_outcome_its_per_kind_gate_recorded() -> None:
    assert {spec.kind for spec in KINDS} == set(REPORTED) - UNREGISTERED_2_8_0
    assert set(REPORTED) <= set(listing.KINDS)
    for kind, outcome in REPORTED.items():
        entry = listing.of(kind)
        assert entry.outcome.name == outcome, kind
        assert (entry.unlisted_reason is None) == entry.outcome.listed, kind
        assert entry.outcome.listed or entry.unlisted_reason, kind


# ported: DefaultListingTests.m5sObservationsAndUnknownKindsAreNotJudgedAndNotListedUntilTheyPassTheGate
def test_m5_observations_and_unknown_kinds_are_not_judged_and_not_listed() -> None:
    for kind in M5:
        assert listing.of(kind).outcome is Outcome.NOT_JUDGED, kind
    assert listing.of("a-kind-added-later").outcome is Outcome.NOT_JUDGED
    assert listing.apply("a-kind-added-later", _finding()).listed is False


# ported: DefaultListingTests.onlyKindsThatPassedOrStayedSilentAreListedAndTheOthersSayWhy
def test_only_kinds_that_passed_or_stayed_silent_are_listed_and_the_others_say_why() -> None:
    for kind, outcome in REPORTED.items():
        applied = listing.apply(kind, _finding())
        assert applied.listed is (outcome in {"PASSED", "NOT_VALIDATED"}), kind
        if not applied.listed:
            assert applied.unlisted == listing.of(kind).unlisted_reason, kind
    assert listing.apply("gc-inflated-latency", _finding()).unlisted == MEMORY_REASON


# ported: DefaultListingTests.aKindThatFailedItsGateReplacesTheRowsOwnReasonAndListedKindsPreserveRowProminence
def test_a_failed_kind_replaces_the_rows_reason_and_listed_kinds_preserve_row_prominence() -> None:
    own = _finding("not prominent")
    assert "Why this route is slow" in str(listing.apply("route-time-breakdown", own).unlisted)
    assert listing.apply("exception-hotspots", _finding()).listed is True
    assert listing.apply("exception-hotspots", _finding(ONLY_4XX_REASON)).unlisted == ONLY_4XX_REASON
    assert "AI panel" in str(listing.apply("ai-usage-by-route", _finding(AI_PANEL_REASON)).unlisted)
    assert listing.apply("safe-method-dml", own).unlisted == "not prominent"


def _busy_journal() -> RuntimeJournal:
    journal = RuntimeJournal(sources=("http", "sql", "exception", "transaction", "ai"))
    index = 0

    # 1. route-latency-outliers: warm 2xx baseline + slow outlier with SQL delta
    for duration_ms in (350, 15, 15, 15, 15, 15, 240):
        index += 1
        children = [_sql("select * from slow_items where id = ?", duration=180_000_000)] if duration_ms == 240 else []
        _offer_request(journal, index, "GET", "/api/outlier", duration_ms=duration_ms, children=children)

    # 2. repeated-selects: 3 requests with 5 repeated SELECTs each
    for _ in range(3):
        index += 1
        children = [_sql("select id from orders"), *(_sql("select id from items where id = ?") for _ in range(5))]
        _offer_request(journal, index, "GET", "/api/repeats", children=children)

    # a cheap repeat in one request: listed is true, and the under-50 ms rule leaves it out of the default list
    index += 1
    children = [
        _sql("select id from carts", duration=1_000_000),
        *(_sql("select id from lines where id = ?", duration=1_000_000) for _ in range(5)),
    ]
    _offer_request(journal, index, "GET", "/api/cheap-repeats", children=children)

    # 3. exception-hotspots: 500 listed, 4xx-only unlisted with per-row reason, Behind 4xx summary unlisted
    index += 1
    _offer_request(
        journal,
        index,
        "GET",
        "/api/errors",
        status=500,
        children=[
            {
                "source": "exception",
                "exceptionClass": "RuntimeError",
                "signature": "s500",
                "groupId": "g-s500",
                "types": [],
            }
        ],
    )
    for status in (400, 404):
        index += 1
        _offer_request(
            journal,
            index,
            "GET",
            "/api/errors",
            status=status,
            children=[
                {
                    "source": "exception",
                    "exceptionClass": "ValueError",
                    "signature": "s400",
                    "groupId": "g-s400",
                    "types": [],
                }
            ],
        )

    # 4. ai-usage-by-route: growth/length-limit listed, routine non-growing unlisted
    index += 1
    journal.offer(_chat(101, 1000, 100))
    journal.offer(_chat(101, 2500, 150))
    journal.offer(_chat(101, 4000, 4096, "length"))
    _offer_request(journal, index, "GET", "/api/ai-loop", trace=101)
    for trace in (201, 202):
        index += 1
        journal.offer(_chat(trace, 800, 30, "tool_calls"))
        journal.offer(_chat(trace, 830, 40))
        _offer_request(journal, index, "GET", "/api/ai-routine", trace=trace)

    # 5. split-transaction-writes: 3 detached read-then-write requests listed; 2 below-threshold unlisted
    for _ in range(3):
        index += 1
        _offer_request(
            journal,
            index,
            "POST",
            "/api/detached-listed",
            children=[
                _tx("Repo.find", start=100, end=140),
                _sql("select id, balance from customer where id = ?", completed=120, data_source="db"),
                _tx("Repo.save", start=160, end=220),
                _sql("update customer set balance = ? where id = ?", completed=200, data_source="db"),
            ],
        )
    for _ in range(2):
        index += 1
        _offer_request(
            journal,
            index,
            "POST",
            "/api/detached-low",
            children=[
                _tx("Repo.find", start=100, end=140),
                _sql("select id, balance from customer where id = ?", completed=120, data_source="db"),
                _tx("Repo.save", start=160, end=220),
                _sql("update customer set balance = ? where id = ?", completed=200, data_source="db"),
            ],
        )

    return journal


def test_service_default_list_surfaces_actionable_rows_and_hides_low_value_rows() -> None:
    report = InsightsService(_busy_journal()).report()
    by_kind_subject = {(row["kind"], row["subject"]): row for row in report["observations"]}

    # Actionable rows are listed by default in InsightsService.report()
    assert by_kind_subject[("route-latency-outliers", "GET /api/outlier")]["listed"] is True
    assert by_kind_subject[("route-latency-outliers", "GET /api/outlier")]["unlistedReason"] is None
    assert by_kind_subject[("repeated-selects", "GET /api/repeats")]["listed"] is True
    assert by_kind_subject[("repeated-selects", "GET /api/repeats")]["unlistedReason"] is None
    assert by_kind_subject[("ai-usage-by-route", "GET /api/ai-loop")]["listed"] is True
    assert by_kind_subject[("ai-usage-by-route", "GET /api/ai-loop")]["unlistedReason"] is None
    assert by_kind_subject[("split-transaction-writes", "POST /api/detached-listed")]["listed"] is True
    assert by_kind_subject[("split-transaction-writes", "POST /api/detached-listed")]["unlistedReason"] is None

    hotspots = [row for row in report["observations"] if row["kind"] == "exception-hotspots"]
    hotspots_by_sentence = {str(row["sentence"]): row for row in hotspots}
    listed_500 = next(row for sentence, row in hotspots_by_sentence.items() if "RuntimeError" in sentence)
    unlisted_400 = next(row for sentence, row in hotspots_by_sentence.items() if "ValueError" in sentence)
    behind_4xx = by_kind_subject[("exception-hotspots", "Behind 4xx responses")]
    assert listed_500["listed"] is True
    assert listed_500["unlistedReason"] is None
    assert unlisted_400["listed"] is False
    assert unlisted_400["unlistedReason"] == ONLY_4XX_REASON
    assert behind_4xx["listed"] is False
    assert behind_4xx["unlistedReason"] == EXCEPTIONS_PANEL_REASON

    # Low-value rows of listed kinds keep their per-row unlisted reasons
    assert by_kind_subject[("ai-usage-by-route", "GET /api/ai-routine")]["listed"] is False
    assert by_kind_subject[("ai-usage-by-route", "GET /api/ai-routine")]["unlistedReason"] == AI_PANEL_REASON
    assert by_kind_subject[("split-transaction-writes", "POST /api/detached-low")]["listed"] is False
    assert by_kind_subject[("split-transaction-writes", "POST /api/detached-low")]["unlistedReason"] == (
        ON_REQUEST_REASON
    )


def test_the_panel_mcp_and_cli_show_one_identical_default_list() -> None:
    """The panel's half is ``ui/tests/component/runtimeInsights.test.ts``: it renders this fixture's observations and
    expects the same ``defaultIds``. After an intended change, rewrite the fixture from the values compared here."""
    app = FastAPI()
    ctx = install(app, enabled="ON", show_banner=False, config_scan=False, mcp_enabled="ON", cli_enabled=True).context
    ctx.lazy("runtime-insights", lambda: InsightsService(_busy_journal()))
    client = TestClient(app, base_url="http://localhost", client=("127.0.0.1", 50000))
    call = {"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": {"name": "get_runtime_insights"}}
    mcp = client.post("/sharpit/api/mcp", json=call).json()["result"]["structuredContent"]
    cli = client.post("/sharpit/api/cli/tools/get_runtime_insights", json={}).json()
    expected = json.loads(DEFAULT_LIST_FIXTURE.read_text(encoding="utf-8"))

    assert client.get("/sharpit/api/runtime-insights").json()["observations"] == expected["observations"]
    assert [row["id"] for row in mcp["observations"]] == expected["defaultIds"]
    assert [row["id"] for row in cli["observations"]] == expected["defaultIds"]
    assert mcp["omitted"] == 0  # the default limit cut nothing


def test_runtime_insights_tool_and_manifest_describe_the_shared_review_candidate_default() -> None:
    tool = next(t for t in INSIGHTS_TOOLS if t.name == "get_runtime_insights")
    assert REVIEW_CANDIDATE_SENTENCE in tool.description
    assert "leaves several kinds out, for example time breakdowns, exception hotspots, repeated SELECTs" not in (
        tool.description
    )
    manifest_tool = next(t for t in Manifest.bundled().tools if t.name == "get_runtime_insights")
    assert REVIEW_CANDIDATE_SENTENCE in manifest_tool.description
