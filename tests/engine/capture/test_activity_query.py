"""Live Activity query parser tests (port of BootUI ``McpAgentViewsTests``)."""

from __future__ import annotations

from dataclasses import FrozenInstanceError

import pytest

from sharpit.engine.capture.activity_query import ActivityFilter


def test_live_activity_queries_select_a_type_or_severity_by_name_and_otherwise_match_text():
    # ported: McpAgentViewsTests.liveActivityQueriesSelectATypeOrSeverityByNameAndOtherwiseMatchText
    assert ActivityFilter.of("sql") == ActivityFilter("SQL", None, None)
    assert ActivityFilter.of("rest-client") == ActivityFilter("REST_CLIENT", None, None)
    assert ActivityFilter.of("Slow") == ActivityFilter(None, "SLOW", None)
    assert ActivityFilter.of(" /orders ") == ActivityFilter(None, None, "/orders")
    assert ActivityFilter.of(None) == ActivityFilter(None, None, None)


def test_live_activity_queries_retain_type_severity_text_and_durable_scope_qualifiers():
    # ported: McpAgentViewsTests.liveActivityQueriesRetainTypeSeverityTextAndDurableScopeQualifiers
    flt = ActivityFilter.of(
        "SQL slow /orders namespace:prod application:shop run:run-7 instance:host-a route:/api/orders"
    )

    assert flt == ActivityFilter("SQL", "SLOW", "/orders", "prod", "shop", "run-7", "host-a", "/api/orders")
    assert flt.instance_id == "host-a"


def test_activity_filter_first_wins_case_empty_affixes_last_qualifier_and_frozen():
    assert ActivityFilter.of("sql request") == ActivityFilter("SQL", None, "request")
    assert ActivityFilter.of("slow error") == ActivityFilter(None, "SLOW", "error")
    assert ActivityFilter.of(
        "app-event wArN NAMESPACE:Prod Application:Shop RUN:r1 Instance:i1 ROUTE:/x/{id}"
    ) == ActivityFilter("APP_EVENT", "WARN", None, "Prod", "Shop", "r1", "i1", "/x/{id}")
    assert ActivityFilter.of("namespace: :prod foo:bar route:") == ActivityFilter(
        None, None, "namespace: :prod foo:bar route:"
    )
    assert ActivityFilter.of(
        "namespace:a namespace:b application:c application:d run:r1 run:r2 instance:i1 instance:i2 route:/a route:/b"
    ) == ActivityFilter(None, None, None, "b", "d", "r2", "i2", "/b")
    assert ActivityFilter.of("   \t  ") == ActivityFilter()

    parsed = ActivityFilter.of("SQL slow orders")
    with pytest.raises(FrozenInstanceError):
        parsed.type = "REQUEST"  # type: ignore[misc]
