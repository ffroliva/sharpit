"""Request journal profile projection tests (BootUI ``RequestJournalProfilesTests``; Phase 2 R1)."""

from __future__ import annotations

import json
from collections.abc import Callable
from typing import Any

import pytest

from sharpit.engine.capture.journal import RuntimeJournal
from sharpit.engine.capture.request_journal import (
    DISABLED,
    DTO_KEYS,
    MAX_AUTHORIZATIONS,
    MINIMUM_ROUTE_REQUESTS,
    RequestJournalProfiles,
    not_retained,
    not_retained_reason,
    profile_from_events,
    safe_request_id,
)
from sharpit.engine.masking import Exposure, Masker
from sharpit.settings_registry import JOURNAL_SOURCES


def _journal(*, max_events: int = 1_000, max_bytes: int = 10_000_000, masker: Masker | None = None) -> RuntimeJournal:
    return RuntimeJournal(
        max_events=max_events,
        max_bytes=max_bytes,
        queue_capacity=1_000,
        sources=JOURNAL_SOURCES,
        masker=masker or Masker(Exposure.MASKED, True),
    )


def _profiles(
    journal: RuntimeJournal | None,
    panel_enabled: Callable[[str], bool] | None = None,
    masker: Masker | None = None,
) -> RequestJournalProfiles:
    return RequestJournalProfiles(
        journal,
        panel_enabled=panel_enabled,
        masker=masker,
    )


def _http(
    request_id: str,
    start_ms: int,
    nanos: int,
    *,
    status: int = 201,
    resources: dict[str, Any] | None = None,
    trace_id: str | None = None,
    method: str = "GET",
    path: str = "/api/orders/42",
    route_template: str = "/api/orders/{id}",
    route: str | None = None,
    failed_or_slow: bool | None = None,
) -> dict[str, Any]:
    event: dict[str, Any] = {
        "source": "http",
        "epochMillis": start_ms,
        "durationNanos": nanos,
        "traceId": trace_id,
        "thread": "http-1",
        "threadKind": "WORKER",
        "requestId": request_id,
        "method": method,
        "path": path,
        "routeTemplate": route_template,
        "operation": None,
        "status": status,
        "route": route or f"{method} {route_template}",
        "failedOrSlow": status >= 500 if failed_or_slow is None else failed_or_slow,
    }
    if resources is not None:
        event["resources"] = resources
    return event


def _child(
    request_id: str,
    source: str,
    epoch_ms: int,
    nanos: int,
    **payload: Any,
) -> dict[str, Any]:
    return {
        "source": source,
        "epochMillis": epoch_ms,
        "durationNanos": nanos,
        "requestId": request_id,
        "thread": "worker-1",
        "threadKind": "WORKER",
        **payload,
    }


def _sql(
    request_id: str | None,
    epoch_ms: int,
    nanos: int,
    sql: str,
    *,
    data_source: str | None = "db",
    failed: bool = False,
    completed_nanos: int = -1,
    provenance: str = "EXECUTION",
    execution_id: str | None = None,
) -> dict[str, Any]:
    event: dict[str, Any] = {
        "source": "sql",
        "epochMillis": epoch_ms,
        "startedAt": epoch_ms,
        "durationNanos": nanos,
        "requestId": request_id,
        "thread": "worker-1",
        "threadKind": "WORKER",
        "sql": sql,
        "dataSource": data_source,
        "failed": failed,
        "completedNanos": completed_nanos,
        "provenance": provenance,
        "batchSize": 1,
    }
    if execution_id is not None:
        event["executionId"] = execution_id
    return event


def _ai(
    trace_id: str,
    epoch_ms: int,
    *,
    operation: str = "chat",
    provider: str | None = "openai",
    model: str | None = "gpt-4o",
    input_tokens: int | None = 1,
    output_tokens: int | None = 1,
    finish_reason: str | None = "stop",
    failed: bool = False,
) -> dict[str, Any]:
    return {
        "source": "ai",
        "epochMillis": epoch_ms,
        "durationNanos": 1_000_000,
        "requestId": None,
        "executionId": None,
        "traceId": trace_id,
        "operation": operation,
        "provider": provider,
        "model": model,
        "inputTokens": input_tokens,
        "outputTokens": output_tokens,
        "finishReason": finish_reason,
        "failed": failed,
    }


def _gc(collector: str, gc_id: int, epoch_ms: int, millis: int, cause: str = "G1 Evacuation Pause") -> dict[str, Any]:
    return {
        "source": "gc",
        "epochMillis": epoch_ms,
        "durationNanos": millis * 1_000_000,
        "requestId": None,
        "executionId": None,
        "traceId": None,
        "collector": collector,
        "gcId": gc_id,
        "cause": cause,
    }


def _websocket(
    execution_id: str,
    start_ms: int,
    nanos: int,
    *,
    endpoint: str | None = "stomp:/ws",
    kind: str = "MESSAGE",
    inbound: bool = True,
    destination: str | None = "/app/chat/{room}",
    failed: bool = False,
) -> dict[str, Any]:
    return {
        "source": "websocket",
        "epochMillis": start_ms,
        "durationNanos": nanos,
        "requestId": None,
        "executionId": execution_id,
        "thread": "clientInboundChannel-1",
        "threadKind": "WORKER",
        "endpoint": endpoint,
        "kind": kind,
        "inbound": inbound,
        "destination": destination,
        "failed": failed,
    }


# ported: RequestJournalProfilesTests.preparationAndUnknownRowsAreQualifiedAndDoNotEstablishTouchedTablesOrDatabaseTime
def test_preparation_and_unknown_sql_are_qualified_and_do_not_establish_tables_or_db_time() -> None:
    journal = _journal()
    journal.offer(_sql("r1", 1_001, 0, "select * from unexecuted", completed_nanos=5, provenance="PREPARATION"))
    journal.offer(_sql("r1", 1_002, 0, "select * from executed"))
    journal.offer(_sql("r1", 1_003, 1_000_000, "select * from unverified", completed_nanos=7, provenance="UNKNOWN"))
    journal.offer(_http("r1", 1_000, 5_000_000))

    profile = _profiles(journal).profile("r1")

    assert tuple(profile) == DTO_KEYS
    assert len(profile["timeline"]) == 3
    assert "preparation" in (profile["timeline"][0]["detail"] or "")
    assert "execution not observed" in (profile["timeline"][0]["detail"] or "")
    assert profile["timeline"][0]["durationMicros"] is None
    assert profile["timeline"][1]["durationMicros"] == 0
    assert profile["timeline"][2]["detail"] == "SQL capture; execution unverified"
    assert profile["timeline"][2]["durationMicros"] is None
    assert profile["touched"]["tables"] == ["executed"]
    assert "Unverified SQL captures do not establish execution, database time, or touched tables." in profile["notes"]
    assert _profiles(journal, lambda p: p != "sql-trace").profile("r1")["timeline"] == []


# ported: RequestJournalProfilesTests.delayedSqlTimelineTiesUseExecutionStartRatherThanPublicationSequence
def test_delayed_sql_timeline_ties_use_execution_start_rather_than_sequence() -> None:
    journal = _journal()
    journal.offer(_sql("r1", 1_001, 5_000_000, "select * from lines", completed_nanos=20_000_000))
    journal.offer(_sql("r1", 1_001, 1_000_000, "select * from orders", completed_nanos=15_000_000))
    journal.offer(_http("r1", 1_000, 30_000_000))

    timeline = _profiles(journal).profile("r1")["timeline"]
    assert [item["label"] for item in timeline] == ["select * from orders", "select * from lines"]


# ported: RequestJournalProfilesTests.sqlMonotonicTieBreakDoesNotMoveItAheadOfNonSqlItems
def test_sql_monotonic_tie_break_does_not_move_ahead_of_non_sql() -> None:
    journal = _journal()
    journal.offer(_child("r1", "connection", 1_001, 5_000_000, dataSource="orders", waitNanos=1_000_000, statements=1))
    journal.offer(_sql("r1", 1_001, 1_000_000, "select * from orders", completed_nanos=20_000_000))
    journal.offer(_http("r1", 1_000, 30_000_000))

    timeline = _profiles(journal).profile("r1")["timeline"]
    assert [item["label"] for item in timeline] == ["Connection held from orders", "select * from orders"]


@pytest.mark.parametrize(
    ("wait", "statements", "detail"),
    [
        (None, 2, "wait not measured, 2 statements"),
        (None, 0, "wait not measured, 0 statements"),
        (None, None, "wait not measured, number of statements unknown"),
        (0, 1, "waited 0 µs, 1 statement"),
    ],
)
def test_a_held_connection_never_shows_an_unmeasured_value_as_a_number(
    wait: int | None, statements: int | None, detail: str
) -> None:
    journal = _journal()
    journal.offer(_child("r1", "connection", 1_001, 5_000_000, waitNanos=wait, statements=statements))
    journal.offer(_http("r1", 1_000, 30_000_000))
    assert _profiles(journal).profile("r1")["timeline"][0]["detail"] == detail


# ported: RequestJournalProfilesTests.aRequestsWorkIsPlacedAtItsStartOnOneTimelineWithItsResourcesPausesAndTouchedResources  # noqa: E501
def test_requests_work_on_timeline_with_resources_pauses_and_touched_resources() -> None:
    # MASKED masks ``authority`` by key; FULL matches BootUI's unmasked rest-client labels
    journal = _journal(masker=Masker(Exposure.FULL, True))
    journal.offer(_gc("G1 Young Generation", 8, 1_010, 3))
    journal.offer(_child("r1", "connection", 1_002, 20_000_000, dataSource="orders", waitNanos=500_000, statements=2))
    journal.offer(
        _sql("r1", 1_008, 4_000_000, "select * from orders o join lines l on l.o = o.id", data_source="orders")
    )
    journal.offer(
        _child("r1", "transaction", 1_001, 25_000_000, method="OrderService.place", begun=True, rolledBack=True)
    )
    journal.offer(_child("r1", "cache", 1_015, -1, cacheName="prices", operation="MISS"))
    journal.offer(_child("r1", "log", 1_020, -1, logger="com.acme.Orders", level="WARN", template="Order {} slow"))
    journal.offer(
        _child("r1", "messaging", 1_021, -1, broker="kafka", sent=True, destination="orders.placed", failed=False)
    )
    journal.offer(
        _child(
            "r1",
            "rest-client",
            1_025,
            5_000_000,
            method="GET",
            authority="pricing:8443",
            path="/p",
            status=200,
            clientType="RestClient",
            failed=False,
        )
    )
    journal.offer(_sql("r2", 1_005, 1_000_000, "select 1 from other", data_source="orders"))
    journal.offer(
        _http(
            "r1",
            1_000,
            40_000_000,
            resources={
                "availability": "AVAILABLE",
                "unmeasuredReason": None,
                "cpuNanos": 9_000_000,
                "allocatedBytes": 64_000,
                "segments": 2,
                "unmeasuredSegments": 0,
                "gcPauses": 2,
                "gcPauseRanges": [{"collector": "G1 Young Generation", "afterId": 7, "lastId": 9}],
                "gcPauseRangesTruncated": False,
            },
        )
    )

    profile = _profiles(journal).profile("r1")

    assert profile["available"] is True
    assert profile["route"] == "GET /api/orders/{id}"
    assert profile["startedAt"] == 1_000
    assert profile["durationMicros"] == 40_000
    assert profile["status"] == 201
    assert [(item["source"], item["offsetMillis"]) for item in profile["timeline"]] == [
        ("transaction", 1),
        ("connection", 2),
        ("sql", 8),
        ("cache", 15),
        ("log", 20),
        ("messaging", 21),
        ("rest-client", 25),
    ]
    conn = profile["timeline"][1]
    assert conn["label"] == "Connection held from orders"
    assert conn["detail"] == "waited 500 µs, 2 statements"
    assert conn["durationMicros"] == 20_000
    assert conn["threadKind"] == "WORKER"
    assert profile["timeline"][3]["durationMicros"] is None
    assert profile["resources"] is not None
    assert profile["resources"]["availability"] == "AVAILABLE"
    assert profile["resources"]["cpuNanos"] == 9_000_000
    assert len(profile["gcPauses"]) == 2
    assert profile["gcPauses"][0] == {
        "collector": "G1 Young Generation",
        "gcId": 8,
        "retained": True,
        "offsetMillis": 10,
        "pauseMillis": 3,
        "cause": "G1 Evacuation Pause",
    }
    assert profile["gcPauses"][1]["retained"] is False
    assert profile["touched"]["tables"] == ["orders", "lines"]
    assert profile["touched"]["dataSources"] == ["orders"]
    assert profile["touched"]["transactions"] == ["OrderService.place (rolled back)"]
    assert profile["touched"]["caches"] == ["prices (MISS)"]
    assert profile["touched"]["messages"] == ["orders.placed (kafka)"]
    assert profile["touched"]["restCalls"] == ["pricing:8443"]
    assert profile["touched"]["logTemplates"] == ["Order {} slow"]
    assert profile["notes"] == []
    assert profile["baselineComparison"] is None


# ported: RequestJournalProfilesTests.theRouteComparisonSaysWhereTheRequestStandsOnceTheRouteHasEnoughRequests
def test_route_comparison_gives_standing_once_route_has_minimum_requests() -> None:
    journal = _journal()
    for i in range(4):
        journal.offer(_http(f"w{i}", 1_000, 10_000_000 * (i + 1)))
    journal.offer(_http("slow", 1_000, 200_000_000))

    profile = _profiles(journal).profile("slow")
    comparison = profile["routeComparison"]
    assert comparison is not None
    assert comparison["route"] == "GET /api/orders/{id}"
    assert comparison["requests"] == 5
    assert comparison["durationMicros"] == 200_000
    assert 28_000 <= comparison["p50Micros"] <= 32_000
    assert comparison["standing"] in ("ABOVE_P50", "ABOVE_P95")
    w0_comp = _profiles(journal).profile("w0")["routeComparison"]
    assert w0_comp is not None
    assert w0_comp["standing"] == "AT_OR_BELOW_P50"
    assert profile["resources"] is None
    assert len(profile["notes"]) == 1
    assert "resources source" in profile["notes"][0]


def test_a_route_is_compared_over_its_sampled_requests() -> None:
    """One that sampling left out is stored only because it failed or was slow."""
    journal = _journal()
    for i in range(5):
        journal.offer(_http(f"w{i}", 1_000, 10_000_000))
    journal.offer({**_http("kept", 1_000, 900_000_000), "childrenSampled": False})
    comparison = _profiles(journal).profile("w0")["routeComparison"]
    assert comparison is not None
    assert comparison["requests"] == 5


# ported: RequestJournalProfilesTests.aRouteWithFewRequestsGetsNoStandingAndADisabledPanelsRowsAreLeftOut
def test_route_with_few_requests_has_no_standing_and_disabled_panel_hides_rows() -> None:
    journal = _journal()
    journal.offer(_sql("r1", 1_002, 1_000_000, "select * from orders"))
    journal.offer(_http("r1", 1_000, 5_000_000))

    profile = _profiles(journal, lambda p: p != "sql-trace").profile("r1")
    comparison = profile["routeComparison"]
    assert comparison is not None
    assert comparison["standing"] is None
    assert comparison["minimumRequests"] == MINIMUM_ROUTE_REQUESTS
    assert profile["timeline"] == []
    assert profile["touched"]["tables"] == []


# ported: RequestJournalProfilesTests.aiCallsJoinTheRequestRecordedWithTheirTraceIdOnItsTimelineAndTouchedModels
def test_ai_calls_join_request_by_trace_id_on_timeline_and_touched_models() -> None:
    journal = _journal()
    journal.offer(
        _ai(
            "trace-1",
            1_004,
            operation="chat",
            model="gpt-4o",
            input_tokens=1200,
            output_tokens=300,
            finish_reason="length",
        )
    )
    journal.offer(
        _ai(
            "trace-1",
            1_006,
            operation="embeddings",
            model="text-embedding-3",
            input_tokens=40,
            output_tokens=None,
            finish_reason=None,
        )
    )
    journal.offer(_ai("trace-2", 1_005, operation="chat", model="gpt-4o-mini", input_tokens=1, output_tokens=1))
    journal.offer(_http("r1", 1_000, 50_000_000, trace_id="trace-1"))
    journal.offer(_http("r2", 1_000, 50_000_000, trace_id="trace-2"))
    journal.offer(_http("r3", 1_000, 50_000_000, trace_id="trace-2"))

    profile = _profiles(journal).profile("r1")
    assert [(i["source"], i["label"], i["offsetMillis"], i["severity"]) for i in profile["timeline"]] == [
        ("ai", "chat gpt-4o (openai)", 4, "WARN"),
        ("ai", "embeddings text-embedding-3 (openai)", 6, "OK"),
    ]
    assert profile["timeline"][0]["detail"] == "1200 input tokens · 300 output tokens · finish length"
    assert sorted(profile["touched"]["models"]) == ["gpt-4o (openai)", "text-embedding-3 (openai)"]
    assert _profiles(journal).profile("r2")["timeline"] == []
    assert _profiles(journal, lambda p: p != "ai").profile("r1")["timeline"] == []


# ported: RequestJournalProfilesTests.anAiCallJoinsOnlyTheRequestSharingItsTraceThatWasRunningWhenItStarted
def test_ai_call_joins_only_running_request_with_matching_trace() -> None:
    journal = _journal()
    journal.offer(_ai("trace-1", 1_010, model="gpt-4o"))
    journal.offer(_http("r2", 2_000, 50_000_000, trace_id="trace-1"))
    journal.offer(_ai("trace-1", 2_020, model="gpt-4o-mini"))

    profile = _profiles(journal).profile("r2")
    assert [(i["label"], i["offsetMillis"]) for i in profile["timeline"]] == [("chat gpt-4o-mini (openai)", 20)]
    assert profile["touched"]["models"] == ["gpt-4o-mini (openai)"]


# ported: RequestJournalProfilesTests.anAiCallWhoseTraceLostARequestToEvictionJoinsNoRetainedRequest
def test_ai_call_whose_trace_lost_a_request_to_eviction_joins_no_retained_request() -> None:
    small = _journal(max_events=4, max_bytes=10_000_000)
    small.offer(_http("r1", 1_000, 50_000_000, trace_id="trace-1"))
    small.offer(_ai("trace-1", 1_010, model="gpt-4o", failed=True))
    small.offer(_http("r2", 1_005, 100_000_000, trace_id="trace-1"))
    small.offer(_http("r3", 2_000, 1_000_000))
    small.offer(_http("r4", 3_000, 1_000_000))

    evicted_fn = getattr(small, "evicted_request_of", None)
    assert evicted_fn is not None
    assert evicted_fn("trace-1") is True
    assert _profiles(small).profile("r2")["timeline"] == []

    small.discard()
    assert evicted_fn("trace-1") is False


# ported: RequestJournalProfilesTests.hibernateSessionsAreSummedInAnOrmBlockAndTheirFlushesPlacedOnTheTimeline
def test_orm_sessions_summed_and_flushes_on_timeline() -> None:
    journal = _journal()
    journal.offer(
        _child(
            "r1",
            "orm",
            1_002,
            30_000_000,
            statements=5,
            statementNanos=4_000_000,
            connectionAcquisitions=1,
            flushes=1,
            flushNanos=300_000,
            partialFlushes=2,
            partialFlushNanos=600_000,
            dirtyEntities=2,
            entitiesInContext=40,
            l2Hits=1,
            l2Misses=2,
            l2Puts=3,
            flushTimeline=[
                {"offsetNanos": 3_000_000, "durationNanos": 200_000, "auto": True, "entities": 12},
                {"offsetNanos": 20_000_000, "durationNanos": 300_000, "auto": False, "entities": 40},
            ],
        )
    )
    journal.offer(
        _child(
            "r1",
            "orm",
            1_030,
            1_000_000,
            statements=1,
            statementNanos=500_000,
            connectionAcquisitions=1,
            flushes=0,
            flushNanos=0,
            partialFlushes=0,
            partialFlushNanos=0,
            dirtyEntities=0,
            entitiesInContext=-1,
            l2Hits=0,
            l2Misses=0,
            l2Puts=0,
        )
    )
    journal.offer(_http("r1", 1_000, 40_000_000))

    profile = _profiles(journal).profile("r1")
    assert profile["orm"] == {
        "sessions": 2,
        "statementsIncomplete": False,
        "statements": 6,
        "statementMicros": 4_500,
        "connectionAcquisitions": 2,
        "flushes": 1,
        "autoFlushes": 2,
        "unknownFlushes": 0,
        "flushMicros": 300,
        "autoFlushMicros": 600,
        "unknownFlushMicros": 0,
        "dirtyEntities": 2,
        "entitiesInContext": 40,
        "entitiesLowerBound": False,
        "l2Hits": 1,
        "l2Misses": 2,
        "l2Puts": 3,
    }
    flushes = [i for i in profile["timeline"] if "lush" in i["label"]]
    assert [(i["label"], i["offsetMillis"], i["durationMicros"]) for i in flushes] == [
        ("Auto-flush before a query", 5, 200),
        ("Flush", 22, 300),
    ]


# ported: RequestJournalProfilesTests.aRequestWithoutHibernateSessionsHasNoOrmBlock
def test_request_without_orm_has_null_orm_block() -> None:
    journal = _journal()
    journal.offer(_http("r1", 1_000, 40_000_000))

    profile = _profiles(journal).profile("r1")
    assert profile["available"] is True
    assert profile["orm"] is None


# ported: RequestJournalProfilesTests.authorizationDecisionsJoinTheRequestTimelineAndProfileAndFollowTheSecurityLogsPanelAndCap  # noqa: E501
def test_authorizations_join_timeline_and_profile_with_cap_and_panel_gate() -> None:
    # MASKED masks ``authentication`` / ``authorities`` by key; FULL checks BootUI's unmasked strings
    journal = _journal(masker=Masker(Exposure.FULL, True))
    journal.offer(
        _child(
            "r1",
            "authorization",
            1_002,
            400_000,
            target="REQUEST",
            subject=None,
            rule="hasAnyAuthority(ROLE_USER, ROLE_ADMIN)",
            authentication="AUTHENTICATED",
            granted=True,
            authorities=2,
        )
    )
    journal.offer(
        _child(
            "r1",
            "authorization",
            1_006,
            0,
            target="METHOD",
            subject="OrderService#cancel",
            rule="ExpressionAuthorizationDecision",
            authentication="AUTHENTICATED",
            granted=False,
            authorities=1,
        )
    )
    journal.offer(_http("r1", 1_000, 20_000_000))
    for i in range(MAX_AUTHORIZATIONS + 5):
        journal.offer(
            _child(
                "r-many",
                "authorization",
                2_000 + i,
                100_000,
                target="METHOD",
                subject=f"OrderService#check{i}",
                rule=None,
                authentication="AUTHENTICATED",
                granted=i < MAX_AUTHORIZATIONS + 4,
                authorities=1,
            )
        )
    journal.offer(_http("r-many", 2_000, 90_000_000))

    profile = _profiles(journal).profile("r1")
    assert profile["authorizations"] == [
        {
            "target": "REQUEST",
            "subject": None,
            "rule": "hasAnyAuthority(ROLE_USER, ROLE_ADMIN)",
            "authentication": "AUTHENTICATED",
            "granted": True,
            "authorities": 2,
            "offsetMillis": 2,
            "durationMicros": 400,
        },
        {
            "target": "METHOD",
            "subject": "OrderService#cancel",
            "rule": "ExpressionAuthorizationDecision",
            "authentication": "AUTHENTICATED",
            "granted": False,
            "authorities": 1,
            "offsetMillis": 6,
            "durationMicros": None,
        },
    ]
    assert [
        (i["source"], i["label"], i["detail"], i["offsetMillis"], i["durationMicros"], i["severity"])
        for i in profile["timeline"]
    ] == [
        (
            "authorization",
            "Request authorization granted",
            "AUTHENTICATED (2 authorities) · hasAnyAuthority(ROLE_USER, ROLE_ADMIN)",
            2,
            400,
            "OK",
        ),
        (
            "authorization",
            "Method authorization denied: OrderService#cancel",
            "AUTHENTICATED (1 authority) · ExpressionAuthorizationDecision",
            6,
            None,
            "WARN",
        ),
    ]

    gated = _profiles(journal, lambda p: p != "security-logs").profile("r1")
    assert gated["authorizations"] == []
    assert gated["timeline"] == []

    capped = _profiles(journal).profile("r-many")
    assert len(capped["authorizations"]) == MAX_AUTHORIZATIONS
    last = capped["authorizations"][-1]
    assert last["granted"] is False
    assert last["subject"] == f"OrderService#check{MAX_AUTHORIZATIONS + 4}"
    assert len(capped["timeline"]) == MAX_AUTHORIZATIONS
    assert (
        f"Showing {MAX_AUTHORIZATIONS} of {MAX_AUTHORIZATIONS + 5} authorization decisions"
        " (denied decisions retained first)." in capped["notes"]
    )


# ported: RequestJournalProfilesTests.anUnknownRequestOrADisabledJournalSaysWhy
def test_unknown_request_and_disabled_journal_explain_why() -> None:
    journal = _journal()
    missing = _profiles(journal).profile("missing")
    assert missing["available"] is False
    assert "execution missing" in (missing["unavailableReason"] or "")
    assert not_retained(missing, "missing") is True

    blank = _profiles(journal).profile(" ")
    assert blank["available"] is False
    assert blank["unavailableReason"] == "No request id was given."

    disabled = _profiles(None).profile("r1")
    assert disabled["available"] is False
    assert disabled["unavailableReason"] == DISABLED


# ported: RequestJournalProfilesTests.scheduledAndConsumedMessageExecutionsOpenByIdWithoutExposingDisabledSources
def test_scheduled_and_consumed_message_executions_open_by_id() -> None:
    journal = _journal()
    journal.offer(
        {
            "source": "scheduled",
            "epochMillis": 1_000,
            "durationNanos": 25_000_000,
            "requestId": None,
            "executionId": "scheduled-1",
            "thread": "scheduler",
            "threadKind": "WORKER",
            "task": "com.example.Cleanup.run",
        }
    )
    journal.offer(_sql(None, 1_005, 2_000_000, "select * from orders", execution_id="scheduled-1"))
    journal.offer(
        {
            "source": "messaging",
            "epochMillis": 2_000,
            "durationNanos": 30_000_000,
            "requestId": None,
            "executionId": "message-1",
            "thread": "listener",
            "threadKind": "WORKER",
            "broker": "kafka",
            "sent": False,
            "destination": "orders",
            "failed": False,
        }
    )
    journal.offer(_sql(None, 2_004, 1_000_000, "select * from customers", execution_id="message-1"))
    journal.offer(_http("r-without-exchanges-panel", 3_000, 1_000_000))

    job = _profiles(journal).profile("scheduled-1")
    assert job["available"] is True
    assert job["route"] == "Scheduled: com.example.Cleanup.run"
    assert job["status"] is None
    assert job["routeComparison"] is None
    assert [i["source"] for i in job["timeline"]] == ["sql"]
    assert job["touched"]["tables"] == ["orders"]

    assert _profiles(journal, lambda p: p != "scheduled").profile("scheduled-1")["available"] is False

    hidden = _profiles(journal, lambda p: p != "http-exchanges").profile("r-without-exchanges-panel")
    assert hidden["available"] is False
    assert "http-exchanges" in (hidden["unavailableReason"] or "")
    assert "r-without-exchanges-panel" in (hidden["unavailableReason"] or "")
    assert hidden["timeline"] == []
    assert _profiles(journal).profile("r-without-exchanges-panel")["available"] is True

    message = _profiles(journal).profile("message-1")
    assert message["available"] is True
    assert message["route"] == "Message: orders"
    assert [i["source"] for i in message["timeline"]] == ["sql"]
    assert message["touched"]["tables"] == ["customers"]


# ported: RequestJournalProfilesTests.aRetainedWebSocketExecutionProfilesItsHandlersSqlAndExceptionWithoutHttpMeasurements  # noqa: E501
def test_websocket_execution_profiles_handlers_sql_and_exception() -> None:
    journal = _journal()
    journal.offer(
        _sql(None, 1_005, 2_000_000, "select count(*) from orders", data_source="orders", execution_id="websocket-1")
    )
    journal.offer(
        {
            "source": "exception",
            "epochMillis": 1_010,
            "durationNanos": -1,
            "requestId": None,
            "executionId": "websocket-1",
            "thread": "clientInboundChannel-1",
            "threadKind": "WORKER",
            "groupId": "chat-failure",
            "exceptionClass": "java.lang.IllegalStateException",
        }
    )
    journal.offer(_websocket("websocket-1", 1_000, 25_000_000))
    journal.offer(_websocket("websocket-1", 1_012, -1, inbound=False, destination="/topic/chat"))
    journal.offer(
        _sql(None, 1_006, 1_000_000, "select count(*) from orders", data_source="orders", execution_id="websocket-2")
    )

    profile = _profiles(journal).profile("websocket-1")
    assert profile["available"] is True
    assert profile["requestId"] == "websocket-1"
    assert profile["route"] == "WebSocket: /app/chat/{room}"
    assert profile["startedAt"] == 1_000
    assert profile["durationMicros"] == 25_000
    assert profile["status"] is None
    assert profile["resources"] is None
    assert profile["gcPauses"] == []
    assert profile["routeComparison"] is None
    assert [(i["source"], i["offsetMillis"], i["durationMicros"], i["severity"]) for i in profile["timeline"]] == [
        ("sql", 5, 2_000, "OK"),
        ("exception", 10, None, "ERROR"),
        ("websocket", 12, None, "OK"),
    ]
    assert profile["timeline"][1]["label"] == "java.lang.IllegalStateException"
    assert profile["touched"]["tables"] == ["orders"]
    assert profile["touched"]["dataSources"] == ["orders"]
    assert profile["notes"] == ["CPU, allocation, and GC pauses are not measured for this execution."]
    assert _profiles(journal, lambda p: p != "http-exchanges").profile("websocket-1")["available"] is True


# ported: RequestJournalProfilesTests.aWebSocketExecutionLabelFallsBackToRetainedEndpointMetadataThenAGenericMessage
def test_websocket_execution_label_fallbacks() -> None:
    journal = _journal()
    journal.offer(_websocket("endpoint-only", 1_000, 1_000_000, endpoint="/chat", destination=None))
    journal.offer(_websocket("metadata-absent", 2_000, 1_000_000, endpoint=None, destination=None))

    assert _profiles(journal).profile("endpoint-only")["route"] == "WebSocket: /chat"
    assert _profiles(journal).profile("metadata-absent")["route"] == "WebSocket: message"


# ported: RequestJournalProfilesTests.aHiddenWebSocketAnchorWithVisibleChildrenDoesNotExposeItsProfile
def test_hidden_websocket_anchor_does_not_expose_profile() -> None:
    journal = _journal()
    journal.offer(_websocket("websocket-1", 1_000, 25_000_000, endpoint="/chat", destination="/room"))
    journal.offer(_sql(None, 1_005, 2_000_000, "select count(*) from orders", execution_id="websocket-1"))

    hidden = _profiles(journal, lambda p: p != "websockets").profile("websocket-1")
    assert hidden["available"] is False
    assert "websockets" in (hidden["unavailableReason"] or "")
    assert "websocket-1" in (hidden["unavailableReason"] or "")
    assert hidden["route"] is None
    assert hidden["startedAt"] is None
    assert hidden["timeline"] == []
    assert not_retained(hidden, "websocket-1") is False


# ported: RequestJournalProfilesTests.disabledChildPanelsHideTheirEvidenceFromAVisibleWebSocketExecution
def test_disabled_child_panels_hide_evidence_from_visible_websocket_execution() -> None:
    journal = _journal()
    journal.offer(_websocket("websocket-1", 1_000, 25_000_000, endpoint="/chat", destination="/room"))
    journal.offer(
        _sql(None, 1_005, 2_000_000, "select count(*) from orders", data_source="orders", execution_id="websocket-1")
    )
    journal.offer(
        {
            "source": "exception",
            "epochMillis": 1_010,
            "durationNanos": -1,
            "requestId": None,
            "executionId": "websocket-1",
            "thread": "clientInboundChannel-1",
            "threadKind": "WORKER",
            "groupId": "chat-failure",
            "exceptionClass": "java.lang.IllegalStateException",
        }
    )

    without_sql = _profiles(journal, lambda p: p != "sql-trace").profile("websocket-1")
    assert without_sql["available"] is True
    assert [i["source"] for i in without_sql["timeline"]] == ["exception"]
    assert without_sql["touched"]["tables"] == []
    assert without_sql["touched"]["dataSources"] == []

    without_exceptions = _profiles(journal, lambda p: p != "exceptions").profile("websocket-1")
    assert without_exceptions["available"] is True
    assert [i["source"] for i in without_exceptions["timeline"]] == ["sql"]
    assert without_exceptions["touched"]["tables"] == ["orders"]


# ported: RequestJournalProfilesTests.webSocketChildrenWithoutARetainedAnchorDoNotFabricateAnExecutionProfile
def test_websocket_children_without_anchor_do_not_fabricate_profile() -> None:
    journal = _journal()
    journal.offer(_sql(None, 1_005, 2_000_000, "select count(*) from orders", execution_id="websocket-missing"))

    missing = _profiles(journal).profile("websocket-missing")
    assert not_retained(missing, "websocket-missing") is True
    assert missing["route"] is None
    assert missing["timeline"] == []


# ported: RequestJournalProfilesTests.outboundMessagesAndSessionLifecycleEventsDoNotOpenWebSocketExecutionProfiles
def test_non_execution_websocket_events_do_not_open_profiles() -> None:
    journal = _journal()
    non_executions = [
        {"kind": "MESSAGE", "inbound": False, "destination": "/room"},
        {"kind": "OPEN", "inbound": True, "destination": None},
        {"kind": "CLOSE", "inbound": True, "destination": None},
        {"kind": "PING", "inbound": True, "destination": None},
    ]
    for idx, ws in enumerate(non_executions):
        eid = f"websocket-nonexecution-{idx}"
        journal.offer(_websocket(eid, 1_000, 1_000_000, endpoint="/chat", **ws))
        journal.offer(_sql(None, 1_005, 2_000_000, "select count(*) from orders", execution_id=eid))

    for idx in range(len(non_executions)):
        eid = f"websocket-nonexecution-{idx}"
        profile = _profiles(journal).profile(eid)
        assert not_retained(profile, eid) is True
        assert profile["timeline"] == []


def test_retained_anchor_with_evicted_children_emits_eviction_note() -> None:
    journal = _journal(max_events=3)
    journal.offer(_sql("r1", 1_001, 1_000_000, "select * from lost_child"))
    journal.offer(_sql("other", 2_000, 1_000_000, "select * from noise_1"))
    journal.offer(_sql("other", 3_000, 1_000_000, "select * from noise_2"))
    journal.offer(_http("r1", 1_000, 10_000_000))

    profile = _profiles(journal).profile("r1")
    assert profile["available"] is True
    assert (
        "The journal has evicted events from before this request completed, so some of its work may be missing from"
        " the timeline." in profile["notes"]
    )


def test_zero_eviction_with_oldest_retained_after_start_and_no_horizon_emits_no_eviction_note() -> None:
    journal = _journal(max_events=10)
    journal.offer(_sql("other", 2_000, 1_000_000, "select * from later_event"))
    # Force startedAt < oldestRetainedAt while evictedEvents == 0 and loss_horizon is None
    earliest_stamp = journal._events[0][2]  # pyright: ignore[reportPrivateUsage]
    journal.offer(_http("r1", earliest_stamp - 5_000, 5_000_000))

    assert journal.status()["evictedEvents"] == 0
    assert journal._loss_horizon is None  # pyright: ignore[reportPrivateUsage]
    profile = _profiles(journal).profile("r1")
    assert profile["available"] is True
    assert not any("evicted" in note.lower() for note in profile["notes"])


def test_zero_eviction_with_oversized_dropped_child_advancing_loss_horizon_emits_eviction_note() -> None:
    journal = _journal(max_events=100, max_bytes=1_000)
    oversized = _sql("r1", 1_005, 1_000_000, "select * from t where a = '" + ("x" * 2_000) + "'")
    assert journal.offer(oversized) is False
    journal.offer(_http("r1", 1_000, 10_000_000))

    assert journal.status()["evictedEvents"] == 0
    profile = _profiles(journal).profile("r1")
    assert profile["available"] is True
    assert (
        "The journal has evicted events from before this request completed, so some of its work may be missing from"
        " the timeline." in profile["notes"]
    )


def test_safe_request_id_sanitizes_masks_and_truncates_across_exposures() -> None:
    masked = Masker(Exposure.MASKED, True, token="app-auth-token")
    assert safe_request_id("abc\x00\n\r\tdef", masked) == "abcdef"
    assert safe_request_id("_".join(("sk", "live", "0123456789abcdef0123456789")), masked) == "******"
    long_id = "a" * 70
    assert safe_request_id(long_id, masked) == ("a" * 64) + "…"
    assert safe_request_id("secret-req", Masker(Exposure.METADATA_ONLY, True)) is None
    full = Masker(Exposure.FULL, False, token="app-auth-token")
    assert safe_request_id("req-app-auth-token-1", full) == "req-******-1"


def test_targeted_selector_releases_locks_before_masking(monkeypatch: pytest.MonkeyPatch) -> None:
    journal = _journal()
    journal.offer(_http("r1", 1_000, 5_000_000))
    lock_states: list[tuple[bool, bool]] = []
    original = journal._masked  # pyright: ignore[reportPrivateUsage]

    def spy_masked(source: str, events: Any, memo: Any = None) -> Any:
        lock_states.append((journal._clearing.locked(), journal._owned()))  # pyright: ignore[reportPrivateUsage]
        return original(source, events, memo)

    monkeypatch.setattr(journal, "_masked", spy_masked)
    selector = getattr(journal, "request_profile_view", None)
    assert selector is not None
    selector("r1")
    assert lock_states
    assert all(state == (False, False) for state in lock_states)


@pytest.mark.parametrize("exposure", [Exposure.MASKED, Exposure.METADATA_ONLY, Exposure.FULL])
@pytest.mark.parametrize("disable_sql", [False, True])
def test_targeted_selector_matches_full_view_byte_for_byte(exposure: Exposure, disable_sql: bool) -> None:
    masker = Masker(exposure, True, token="console-token-secret")
    journal = _journal(masker=masker)
    secret = "_".join(("sk", "live", "0123456789abcdef0123456789"))
    journal.offer(_sql("r1", 1_001, 2_000_000, f"select * from users where token = '{secret}'", data_source="primary"))
    journal.offer(_child("r1", "log", 1_002, -1, logger="app.auth", level="WARN", template=f"password={secret}"))
    journal.offer(_child("r1", "exception", 1_002, -1, groupId="auth-err", exceptionClass="ValueError"))
    journal.offer(_ai("trace-shared", 1_003, model="gpt-4o"))
    journal.offer(_http("r1", 1_000, 10_000_000, trace_id="trace-shared", path=f"/reset/{secret};sid=xyz"))
    journal.offer(_http("r2", 1_002, 20_000_000, trace_id="trace-shared", route_template="/other", route="GET /other"))
    journal.offer(_http("r3", 2_000, 12_000_000))
    journal.offer(_sql("r3", 2_001, 1_000_000, f"select * from secret_tbl where pw = '{secret}'"))

    panel_enabled = (lambda p: p != "sql-trace") if disable_sql else None
    targeted = _profiles(journal, panel_enabled, masker=masker).profile("r1")
    assert targeted["available"] is (exposure != Exposure.METADATA_ONLY)
    if exposure == Exposure.METADATA_ONLY:
        assert targeted["requestId"] is None

    status, records, _, horizon = journal.view(JOURNAL_SOURCES)
    full_seqs: dict[str, list[int]] = {}
    for seq, (ev, *_) in enumerate(journal._events):  # pyright: ignore[reportPrivateUsage]
        full_seqs.setdefault(str(ev.get("source")), []).append(seq)
    evicted_fn = getattr(journal, "evicted_request_of", None)
    full_view = profile_from_events(
        status,
        records,
        horizon,
        "r1",
        masker=masker,
        panel_enabled=panel_enabled,
        evicted_request_of=evicted_fn,
        sequences=full_seqs,
    )
    assert json.dumps(targeted, sort_keys=True) == json.dumps(full_view, sort_keys=True)
    if exposure != Exposure.METADATA_ONLY:
        expected_sources = ["log", "exception"] if disable_sql else ["sql", "log", "exception"]
        assert [item["source"] for item in targeted["timeline"]] == expected_sources


def test_mail_event_renders_on_timeline_with_sharpit_fields() -> None:
    journal = _journal()
    journal.offer(
        {
            "source": "mail",
            "recipients": 2,
            "attachments": 1,
            "sent": False,
            "failed": True,
            "traceId": None,
            "requestId": "r1",
            "thread": "worker-1",
            "durationNanos": -1,
            "completedNanos": 100,
            "codePathStamp": 0,
        }
    )
    journal.offer(_http("r1", 1_000, 5_000_000))

    profile = _profiles(journal).profile("r1")
    assert len(profile["timeline"]) == 1
    item = profile["timeline"][0]
    assert item["source"] == "mail"
    assert item["label"] == "Email to 2 recipients"
    assert item["detail"] == "1 attachment · dev-trap: not sent"
    assert item["durationMicros"] is None
    assert item["severity"] == "WARN"


def test_not_retained_reason_omits_none() -> None:
    assert "execution " not in not_retained_reason(None)
    assert "execution r1" in not_retained_reason("r1")


def test_same_millisecond_events_keep_journal_order() -> None:
    journal = _journal()
    journal.offer(_child("r1", "log", 1_001, -1, logger="app.Orders", level="WARN", template="Order slow"))
    journal.offer(_child("r1", "exception", 1_001, -1, groupId="g1", exceptionClass="ValueError"))
    journal.offer(_http("r1", 1_000, 10_000_000))

    timeline = _profiles(journal).profile("r1")["timeline"]
    assert [item["source"] for item in timeline] == ["log", "exception"]


def test_shared_id_anchor_picks_newest_entry_in_journal_order() -> None:
    journal = _journal()
    journal.offer(
        {
            "source": "scheduled",
            "epochMillis": 1_000,
            "durationNanos": 5_000_000,
            "requestId": None,
            "executionId": "shared-http-last",
            "thread": "scheduler",
            "threadKind": "WORKER",
            "task": "app.Cleanup.run",
        }
    )
    journal.offer(_http("shared-http-last", 2_000, 10_000_000))
    journal.offer(_http("shared-sched-last", 3_000, 10_000_000))
    journal.offer(
        {
            "source": "scheduled",
            "epochMillis": 4_000,
            "durationNanos": 5_000_000,
            "requestId": None,
            "executionId": "shared-sched-last",
            "thread": "scheduler",
            "threadKind": "WORKER",
            "task": "app.Cleanup.run",
        }
    )

    assert _profiles(journal).profile("shared-http-last")["route"] == "GET /api/orders/{id}"
    assert _profiles(journal).profile("shared-sched-last")["route"] == "Scheduled: app.Cleanup.run"


def test_evicted_trace_cap_matches_bootui_16384() -> None:
    journal = _journal(max_events=1)
    for idx in range(16_385):
        journal.offer(_http(f"r-{idx}", 1_000 + idx, 1_000_000, trace_id=f"trace-{idx}"))

    assert journal.status()["evictedEvents"] == 16_384
    assert journal.evicted_request_of("trace-0") is True

    journal.offer(_http("r-16385", 20_000, 1_000_000, trace_id="trace-16385"))
    assert journal.status()["evictedEvents"] == 16_385
    assert journal.evicted_request_of("trace-0") is False
    assert journal.evicted_request_of("trace-1") is True


def test_evicted_traces_uses_ordered_dict_and_refreshes_on_re_eviction() -> None:
    from collections import OrderedDict

    journal = _journal(max_events=1)
    assert isinstance(journal._evicted_traces, OrderedDict)  # pyright: ignore[reportPrivateUsage]
    for idx in range(16_385):
        journal.offer(_http(f"r-{idx}", 1_000 + idx, 1_000_000, trace_id=f"trace-{idx}"))
    # Re-evicting trace-0 moves it to the back so trace-1 is evicted next.
    journal.offer(_http("r-refresh", 20_000, 1_000_000, trace_id="trace-0"))
    journal.offer(_http("r-next", 20_001, 1_000_000, trace_id="trace-new"))

    assert journal.evicted_request_of("trace-0") is True
    assert journal.evicted_request_of("trace-1") is False


def test_request_profile_view_only_reports_evicted_traces_for_selected_events() -> None:
    journal = _journal(max_events=10)
    for idx in range(50):
        journal.offer(_http(f"r-{idx}", 1_000 + idx, 1_000_000, trace_id=f"trace-{idx}"))
    journal.offer(_http("r-kept-evicted", 2_000, 1_000_000, trace_id="trace-0"))
    journal.offer(_http("r-kept-clean", 2_001, 1_000_000, trace_id="trace-clean"))

    _, _, _, missing_traces, _ = journal.request_profile_view("missing")
    _, _, _, clean_traces, _ = journal.request_profile_view("r-kept-clean")
    _, _, _, evicted_traces, _ = journal.request_profile_view("r-kept-evicted")

    assert missing_traces == frozenset()
    assert clean_traces == frozenset()
    assert evicted_traces == frozenset({"trace-0"})


def test_profile_from_events_requires_sequences() -> None:
    import inspect

    from sharpit.engine.capture.request_journal import profiles as profiles_mod

    assert inspect.signature(profile_from_events).parameters["sequences"].default is inspect.Parameter.empty
    assert (
        inspect.signature(profiles_mod._index_entries).parameters["sequences"].default  # pyright: ignore[reportPrivateUsage]
        is inspect.Parameter.empty
    )
    assert (
        inspect.signature(profiles_mod._ordered_entries).parameters["sequences"].default  # pyright: ignore[reportPrivateUsage]
        is inspect.Parameter.empty
    )


# ported: RequestJournalProfilesTests.anUnknownRequestOrADisabledJournalSaysWhy
def test_disabled_journal_checked_before_blank_request_id() -> None:
    class _DisabledJournal(RuntimeJournal):
        def _status(self) -> dict[str, Any]:
            return {**super()._status(), "enabled": False}

    journal = _DisabledJournal(max_events=10, max_bytes=10_000, sources=JOURNAL_SOURCES)
    profile = _profiles(journal).profile("   ")
    assert profile["available"] is False
    assert profile["unavailableReason"] == DISABLED


# --- the source-to-panel map the profile and the Live Activity feed share (Task 5) ----------------------------------

# BootUI's JournalSourcePanels names a panel for every source but four (app-event, lifecycle, gc, resources).
# Drift in sharpit, pinned so a new instance fails: security-sinks has no panel, messaging is owned by its broker's
# panel (jms, kafka, rabbitmq), and these sources map to BootUI panels sharpit does not publish.
_SOURCES_WITHOUT_A_PANEL = frozenset({"app-event", "lifecycle", "gc", "resources", "security-sinks", "messaging"})
_PANELS_SHARPIT_DOES_NOT_PUBLISH = {
    "fault-tolerance": "fault-tolerance",
    "rest-client": "rest-client-trace",
    "websocket": "websockets",
}


def test_characterization_the_profile_and_insights_panel_maps_agree_on_their_shared_sources() -> None:
    from sharpit.engine.capture.request_journal import profiles
    from sharpit.engine.collectors.insights.snapshot import SOURCE_PANELS

    profile_panels = profiles._SOURCE_PANELS  # pyright: ignore[reportPrivateUsage]
    shared = sorted(profile_panels.keys() & SOURCE_PANELS.keys())
    assert len(shared) >= 15
    assert {s: profile_panels[s] for s in shared if profile_panels[s] not in SOURCE_PANELS[s]} == {}


def test_characterization_every_profile_panel_id_names_a_panel_that_exists() -> None:
    # ported: JournalSourcePanelsTests.everySourceNamesPanelsThatExistAndOnlyTheDeclaredFourNameNone
    from sharpit.engine.capture.request_journal import profiles
    from sharpit.engine.panels import PANELS

    profile_panels = profiles._SOURCE_PANELS  # pyright: ignore[reportPrivateUsage]
    ids = {panel.id for panel in PANELS}
    assert {s: p for s, p in profile_panels.items() if p in ids}
    assert {s: p for s, p in profile_panels.items() if p not in ids} == _PANELS_SHARPIT_DOES_NOT_PUBLISH
    assert JOURNAL_SOURCES - profile_panels.keys() == _SOURCES_WITHOUT_A_PANEL


# --- the timeline's severity rules, named for the Live Activity rows (Task 6) ---------------------------------------

_TIMELINE_CASES: list[tuple[dict[str, object], tuple[object, object, str]]] = [
    (
        {"source": "sql", "sql": "select  *\n from t", "failed": True, "dataSource": "main"},
        ("select * from t", "main", "ERROR"),
    ),
    ({"source": "sql", "sql": "select 1", "failedOrSlow": True}, ("select 1", None, "SLOW")),
    (
        {"source": "sql", "sql": "select 2", "provenance": "PREPARATION", "executed": False},
        ("select 2", "SQL preparation; execution not observed", "OK"),
    ),
    ({"source": "sql", "sql": "select 3", "executed": False}, ("select 3", "SQL capture; execution unverified", "OK")),
    (
        {
            "source": "ai",
            "operation": "chat",
            "model": "m1",
            "provider": "p",
            "inputTokens": 10,
            "outputTokens": 20,
            "finishReason": "max_tokens",
        },
        ("chat m1 (p)", "10 input tokens · 20 output tokens · finish max_tokens", "WARN"),
    ),
    ({"source": "ai", "failed": True, "finishReason": "length"}, ("AI call", "finish length", "ERROR")),
    ({"source": "ai", "lengthLimited": True, "finishReason": "stop"}, ("AI call", "finish stop", "WARN")),
    ({"source": "ai", "finishReason": "stop"}, ("AI call", "finish stop", "OK")),
    (
        {"source": "log", "level": "error", "template": "boom %s", "logger": "app", "exceptionClass": "ValueError"},
        ("boom %s", "app · ValueError", "ERROR"),
    ),
    ({"source": "log", "level": "WARNING", "template": "careful", "logger": "app"}, ("careful", "app", "WARN")),
    ({"source": "mail", "recipients": 1, "attachments": 0}, ("Email to 1 recipient", None, "OK")),
    (
        {"source": "mail", "recipients": 2, "attachments": 1, "sent": False},
        ("Email to 2 recipients", "1 attachment · dev-trap: not sent", "WARN"),
    ),
    ({"source": "exception", "exceptionClass": "KeyError"}, ("KeyError", None, "ERROR")),
]


def test_characterization_timeline_items_for_sql_ai_log_mail_exception_are_unchanged() -> None:
    from sharpit.engine.capture.request_journal.timeline import timeline_item

    masker = Masker(Exposure.MASKED, True)
    shown = []
    for event, _ in _TIMELINE_CASES:
        item = timeline_item(event, 1_000, masker)
        assert item is not None
        shown.append((item["label"], item["detail"], item["severity"]))
    assert shown == [expected for _, expected in _TIMELINE_CASES]


@pytest.mark.parametrize(
    ("propagation", "told"),
    [
        ("REQUIRES_NEW", "committed · separate transaction"),
        ("NESTED", "committed · savepoint"),
        ("REQUIRED", "committed"),
    ],
)
def test_the_timeline_says_in_words_how_a_transaction_was_begun(propagation: str, told: str) -> None:
    from sharpit.engine.capture.request_journal.timeline import timeline_item

    event = {
        "source": "transaction",
        "begun": True,
        "rolledBack": False,
        "durationNanos": 1,
        "propagation": propagation,
    }
    item = timeline_item(event, 0, Masker(Exposure.MASKED, True))
    assert item is not None
    assert item["detail"] == told


def test_a_transaction_with_no_end_is_touched_as_outcome_unknown_not_committed() -> None:
    from sharpit.engine.capture.request_journal.dto import touched_resources

    base = {"source": "transaction", "method": "OrderService.place", "begun": True, "rolledBack": False}
    touched = touched_resources([(0, {**base, "durationNanos": -1}), (1, {**base, "method": "Ledger.post"})])
    assert touched["transactions"] == ["OrderService.place (outcome unknown)", "Ledger.post (committed)"]


def _orm_profile(*events: dict[str, Any]) -> dict[str, Any]:
    journal = _journal()
    for event in events:
        journal.offer(_child("r1", "orm", 1_002, 1_000_000, **event))
    journal.offer(_http("r1", 1_000, 40_000_000))
    return _profiles(journal).profile("r1")


def test_the_orm_block_says_that_the_context_size_is_a_lower_bound() -> None:
    block = _orm_profile({"entitiesInContext": 4, "entitiesLowerBound": True}, {"entitiesInContext": None})["orm"]
    assert block["entitiesInContext"] == 4
    assert block.get("entitiesLowerBound") is True


def test_the_orm_block_gives_null_for_what_no_session_measured() -> None:
    block = _orm_profile({"statements": 1, "entitiesInContext": None, "entitiesLowerBound": True})["orm"]
    assert block["entitiesInContext"] is None
    assert [block["l2Hits"], block["l2Misses"], block["l2Puts"]] == [None, None, None]


def test_the_orm_block_does_not_sum_the_statements_of_an_incomplete_session() -> None:
    unknown: dict[str, Any] = {"statements": None, "statementNanos": None, "flushNanos": None, "partialFlushes": None}
    block = _orm_profile({"statements": 3, "flushes": 1}, {**unknown, "statementsIncomplete": True, "flushes": 1})[
        "orm"
    ]
    assert block.get("statementsIncomplete") is True
    assert [block[key] for key in ("statements", "statementMicros", "flushMicros", "autoFlushes")] == [None] * 4
    assert block["flushes"] == 2


def test_the_orm_block_and_the_timeline_name_flushes_of_unknown_origin() -> None:
    flush = {"offsetNanos": 0, "durationNanos": None, "auto": None, "entities": 1}
    profile = _orm_profile({"unknownFlushes": 1, "unknownFlushNanos": 2_000, "flushTimeline": [flush]})
    assert profile["orm"].get("unknownFlushes") == 1
    assert profile["orm"]["unknownFlushMicros"] == 2
    (item,) = [item for item in profile["timeline"] if item["source"] == "orm" and "lush" in item["label"]]
    assert item["label"] == "Flush of unknown origin"
    assert item["durationMicros"] is None
