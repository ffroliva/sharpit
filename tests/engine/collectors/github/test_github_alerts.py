"""GitHub alert pagination and totals tests (port of BootUI ``GitHubApiClientTests``)."""

from __future__ import annotations

import http.client
import json
import urllib.parse
import urllib.request
from typing import Any

import pytest
from tests.engine.collectors.github.fakes import SCOPES, Reply, client, ok, repository

from sharpit.engine.collectors.github import client as client_module
from sharpit.engine.collectors.github.detector import Repository

_MISSING = object()
_CANARY = "ghp_canary0123456789abcdefghijklmnopqrstu"
_REPO = "/repos/jdubois/boot-ui"
_ENDPOINTS = ("dependabot/alerts", "code-scanning/alerts", "secret-scanning/alerts")


def _successful_routes(prefix: str = "") -> dict[str, Any]:
    return {
        f"{prefix}/rate_limit": ok({"resources": {"core": {"limit": 5000, "remaining": 4950}}}),
        f"{prefix}{_REPO}": ok({"id": 1300192, "default_branch": "main", "owner": {"type": "Organization"}}),
        f"{prefix}{_REPO}/pulls": ok([{"number": 42}]),
        f"{prefix}{_REPO}/issues": ok([{"number": 7}]),
        f"{prefix}{_REPO}/actions/runs": ok({"workflow_runs": [{"id": 9}]}),
        f"{prefix}{_REPO}/actions/workflows": ok({"workflows": []}),
        f"{prefix}{_REPO}/dependabot/alerts": ok([]),
        f"{prefix}{_REPO}/code-scanning/alerts": ok([{}]),
        f"{prefix}{_REPO}/secret-scanning/alerts": ok([]),
        f"{prefix}{_REPO}/actions/cache/usage": ok({"active_caches_size_in_bytes": 2048}),
        f"{prefix}{_REPO}/actions/artifacts": ok({"total_count": 5}),
        f"{prefix}/orgs/jdubois/settings/billing/actions": ok({"included_minutes": 2000, "total_minutes_used": 125}),
        f"{prefix}/orgs/jdubois/copilot/metrics/reports/organization-28-day/latest": ok({"download_links": []}),
    }


def _alert_array(first: int, count: int) -> list[dict[str, Any]]:
    return [{"number": i, "secret": "alert-payload-private"} for i in range(first, first + count)]


def _refresh(github: Any, repo: Repository | None = None) -> dict[str, Any]:
    try:
        return github.refresh(repo or repository())
    except Exception as error:  # noqa: BLE001
        return {"status": f"raised {type(error).__name__}", "message": None, "connected": None}


def _signal(report: dict[str, Any], label: str) -> dict[str, Any]:
    for row in report.get("securitySignals", []):
        if row.get("label") == label:
            return row
    return {}


@pytest.mark.parametrize(
    "body",
    [
        "",
        " \n\t",
        "null",
        "{}",
        '{"message":"local-token"}',
        '"local-token"',
        "42",
        "true",
        '{"token":"local-token",',
        "<html>local-token</html>",
        "[] trailing",
        "[] {}",
    ],
)
def test_invalid_alert_responses_remain_unavailable_without_discarding_other_sections(
    body: str, no_side_effects
) -> None:
    # ported: GitHubApiClientTests.invalidAlertResponsesRemainUnavailableWithoutDiscardingOtherSections
    routes = _successful_routes() | {f"{_REPO}/dependabot/alerts": (200, body, SCOPES)}
    github, _ = client(routes)
    report = _refresh(github)
    assert report.get("status", _MISSING) == "PARTIAL"
    assert report.get("connected", _MISSING) is True
    assert report.get("repository", {}).get("defaultBranch", _MISSING) == "main"
    assert [pr.get("number", _MISSING) for pr in report.get("pullRequests", [])] == [42]
    assert [issue.get("number", _MISSING) for issue in report.get("issues", [])] == [7]
    quota_keys = {q.get("key") for q in report.get("quotas", [])}
    assert {"core", "actions-cache", "actions-artifacts"} <= quota_keys
    dependabot = _signal(report, "Dependabot alerts")
    assert dependabot.get("status", _MISSING) == "UNAVAILABLE"
    assert dependabot.get("count", _MISSING) is None
    assert dependabot.get("alerts", _MISSING) == []
    reason = dependabot.get("unavailableReason") or ""
    assert "Dependabot alerts" in reason
    assert report.get("warnings", _MISSING) == [reason]
    code_scan = _signal(report, "Code scanning alerts")
    assert code_scan.get("status", _MISSING) == "AVAILABLE"
    assert code_scan.get("count", _MISSING) == 1
    secret_scan = _signal(report, "Secret scanning alerts")
    assert secret_scan.get("status", _MISSING) == "AVAILABLE"
    assert secret_scan.get("count", _MISSING) == 0
    serialized = json.dumps(report)
    for leaked in ("local-token", "<html>", '"token"'):
        assert leaked not in serialized


@pytest.mark.parametrize("status", [401, 403, 404, 429, 502])
def test_failed_alert_responses_keep_http_status_regardless_of_body(status: int, no_side_effects) -> None:
    # ported: GitHubApiClientTests.failedAlertResponsesKeepHttpStatusRegardlessOfBody
    routes = _successful_routes() | {
        f"{_REPO}/dependabot/alerts": (status, "<html>local-token</html>", SCOPES),
        f"{_REPO}/code-scanning/alerts": (status, '{"message":"local-token"}', SCOPES),
        f"{_REPO}/secret-scanning/alerts": (status, "", SCOPES),
    }
    github, _ = client(routes)
    report = _refresh(github)
    assert report.get("status", _MISSING) == "PARTIAL"
    assert report.get("connected", _MISSING) is True
    assert [pr.get("number", _MISSING) for pr in report.get("pullRequests", [])] == [42]
    assert [run.get("id", _MISSING) for run in report.get("workflowRuns", [])] == [9]
    signals = report.get("securitySignals", [])
    assert len(signals) == 3
    for signal in signals:
        assert signal.get("status", _MISSING) == "UNAVAILABLE"
        assert signal.get("count", _MISSING) is None
        assert signal.get("alerts", _MISSING) == []
        assert signal.get("unavailableReason", _MISSING) == f"GitHub returned HTTP {status} for {signal['label']}."
    assert report.get("warnings", _MISSING) == [
        f"GitHub returned HTTP {status} for Dependabot alerts.",
        f"GitHub returned HTTP {status} for Code scanning alerts.",
        f"GitHub returned HTTP {status} for Secret scanning alerts.",
    ]
    serialized = json.dumps(report)
    assert "local-token" not in serialized
    assert "<html>" not in serialized


@pytest.mark.parametrize(
    "mode",
    [
        "next-and-last",
        "next-only",
        "cursor",
        "last-only",
        "canonical-public-numbered",
        "canonical-public-cursor",
        "canonical-enterprise-numbered",
        "canonical-enterprise-cursor",
    ],
)
def test_alert_traversal_counts_every_page_at_the_enterprise_repository_endpoint(mode: str, no_side_effects) -> None:
    # ported: GitHubApiClientTests.alertTraversalCountsEveryPageAtTheEnterpriseRepositoryEndpoint
    canonical = mode.startswith("canonical-")
    public_api = mode.startswith("canonical-public")
    cursor = mode.endswith("cursor")
    prefix = "" if public_api else "/api/v3"
    host = "github.com" if public_api else "ghe.example"
    base = f"https://{host}{prefix}/"
    base_url = "https://api.github.com/" if public_api else base
    non_full_first = not cursor and mode != "next-only"
    first_size = 60 if non_full_first else 100
    expected_total = first_size + 51
    routes = _successful_routes(prefix)
    canonical_requests = 0

    def canonical_handler(_req: urllib.request.Request) -> Reply:
        nonlocal canonical_requests
        canonical_requests += 1
        return 404, "{}", {}

    for endpoint in _ENDPOINTS:
        alert_path = f"{prefix}{_REPO}/{endpoint}"
        pages = 0

        def make_handler(ep: str, ap: str) -> Any:
            page_no = 0

            def handle(_req: urllib.request.Request) -> Reply:
                nonlocal page_no, pages
                current = page_no
                page_no += 1
                pages += 1
                if current == 0:
                    selector = "after=private-cursor" if cursor else "page=2"
                    target_host = urllib.parse.urlsplit(base_url).netloc
                    target_path = f"{prefix}/repositories/1300192/{ep}" if canonical else ap
                    target = f"https://{target_host}{target_path}?state=open&per_page=100&{selector}"
                    rel = "last" if mode == "last-only" else "next"
                    link = f'<{target}>; rel="{rel}"'
                    if mode == "next-and-last" or canonical:
                        link = f'{link}, <{target}>; rel="last"'
                    return ok(_alert_array(1, first_size), {"Link": link})
                return ok(_alert_array(first_size + 1, 51))

            return handle

        routes[alert_path] = make_handler(endpoint, alert_path)
        routes[f"{prefix}/repositories/1300192/{endpoint}"] = canonical_handler

    github, transport = client(
        routes,
        github_allowed_api_hosts=("api.github.com", "ghe.example"),
        github_max_api_calls=17,
        github_max_security_alerts=3,
    )
    report = _refresh(github, repository(host, base_url))
    assert canonical_requests == 0
    assert report.get("status", _MISSING) == "CONNECTED"
    assert report.get("warnings", _MISSING) == []
    assert report.get("copilotUsage", {}).get("status", _MISSING) == "AVAILABLE"
    signals = report.get("securitySignals", [])
    assert len(signals) == 3
    for signal in signals:
        assert signal.get("status", _MISSING) == "AVAILABLE"
        assert signal.get("count", _MISSING) == expected_total
    assert [a.get("number", _MISSING) for a in signals[0].get("alerts", [])] == [1, 2, 3]
    assert [s.get("alerts", _MISSING) for s in signals[1:]] == [[], []]
    expected_selector = "after=private-cursor" if cursor else "page=2"
    for endpoint in _ENDPOINTS:
        alert_path = f"{prefix}{_REPO}/{endpoint}"
        matching = [
            f"{urllib.parse.urlsplit(r.full_url).path}?{urllib.parse.urlsplit(r.full_url).query}"
            for r in transport.requests
            if urllib.parse.urlsplit(r.full_url).path == alert_path
        ]
        assert matching == [
            f"{alert_path}?state=open&per_page=100",
            f"{alert_path}?state=open&per_page=100&{expected_selector}",
        ]
    serialized = json.dumps(report)
    for secret in ("local-token", "private-cursor", "alert-payload-private"):
        assert secret not in serialized


def test_last_page_hints_do_not_skip_intermediate_pages_or_assume_full_pages(no_side_effects) -> None:
    # ported: GitHubApiClientTests.lastPageHintsDoNotSkipIntermediatePagesOrAssumeFullPages
    page_no = 0

    def handle(_req: urllib.request.Request) -> Reply:
        nonlocal page_no
        current = page_no
        page_no += 1
        if current == 0:
            return ok(_alert_array(1, 40), {"Link": '<?page=3>; rel="last"'})
        if current == 1:
            return ok(_alert_array(41, 60))
        return ok(_alert_array(101, 51))

    routes = _successful_routes() | {f"{_REPO}/dependabot/alerts": handle}
    github, transport = client(routes, github_max_api_calls=17, github_max_security_alerts=3)
    report = _refresh(github)
    assert report.get("status", _MISSING) == "CONNECTED"
    assert _signal(report, "Dependabot alerts").get("count", _MISSING) == 151
    dependabot_queries = [
        f"{urllib.parse.urlsplit(r.full_url).path}?{urllib.parse.urlsplit(r.full_url).query}"
        for r in transport.requests
        if urllib.parse.urlsplit(r.full_url).path == f"{_REPO}/dependabot/alerts"
    ]
    assert dependabot_queries == [
        f"{_REPO}/dependabot/alerts?state=open&per_page=100",
        f"{_REPO}/dependabot/alerts?state=open&per_page=100&page=2",
        f"{_REPO}/dependabot/alerts?state=open&per_page=100&page=3",
    ]


def test_dependabot_details_are_collected_across_pages_but_stay_within_the_configured_cap(no_side_effects) -> None:
    # ported: GitHubApiClientTests.dependabotDetailsAreCollectedAcrossPagesButStayWithinTheConfiguredCap
    page_no = 0

    def handle(_req: urllib.request.Request) -> Reply:
        nonlocal page_no
        current = page_no
        page_no += 1
        if current == 0:
            return ok(_alert_array(1, 3), {"Link": '<?page=2>; rel="next"'})
        return ok(_alert_array(4, 4))

    routes = _successful_routes() | {f"{_REPO}/dependabot/alerts": handle}
    github, _ = client(routes, github_max_api_calls=17, github_max_security_alerts=5)
    report = _refresh(github)
    assert report.get("status", _MISSING) == "CONNECTED"
    dependabot = _signal(report, "Dependabot alerts")
    assert dependabot.get("count", _MISSING) == 7
    assert [a.get("number", _MISSING) for a in dependabot.get("alerts", [])] == [1, 2, 3, 4, 5]


_LATER_PAGE_FAILURES: dict[str, Reply] = {
    "status": (502, "<html>local-token private-response</html>", SCOPES),
    "invalid": (200, '[{"secret":"private-response"},', SCOPES),
    "object": (200, '{"secret":"private-response"}', SCOPES),
    "oversized": (200, "[" + " " * client_module.MAX_BODY_BYTES + "]", SCOPES),
    "repeat": ok(_alert_array(1, 100)),
    "cycle": ok(_alert_array(101, 51), {"Link": '<?after=private-cursor>; rel="next"'}),
    "duplicate": ok(
        _alert_array(101, 51),
        {"Link": ['<?after=private-cursor>; rel="next"', '<?after=private-cursor>; rel="next"']},
    ),
}


def _later_page_reply(failure: str) -> Reply:
    if failure == "truncated":
        raise http.client.IncompleteRead(b"[")
    return _LATER_PAGE_FAILURES[failure]


@pytest.mark.parametrize(
    "failure",
    ["status", "invalid", "object", "truncated", "oversized", "repeat", "cycle", "duplicate"],
)
def test_failed_later_alert_page_retains_only_lower_bound_evidence(failure: str, no_side_effects) -> None:
    # ported: GitHubApiClientTests.failedLaterAlertPageRetainsOnlyLowerBoundEvidence
    pages = 0

    def handle(_req: urllib.request.Request) -> Reply:
        nonlocal pages
        pages += 1
        if pages == 1:
            return ok(_alert_array(1, 100), {"Link": '<?after=private-cursor>; rel="next"'})
        return _later_page_reply(failure)

    routes = _successful_routes() | {f"{_REPO}/dependabot/alerts": handle}
    github, _ = client(routes, token=_CANARY, github_max_api_calls=17, github_max_security_alerts=3)
    report = _refresh(github)
    assert report.get("status", _MISSING) == "PARTIAL"
    assert report.get("connected", _MISSING) is True
    assert pages == 2
    assert [pr.get("number", _MISSING) for pr in report.get("pullRequests", [])] == [42]
    assert {"core", "actions-cache", "actions-artifacts"} <= {q.get("key") for q in report.get("quotas", [])}
    assert report.get("copilotUsage", {}).get("status", _MISSING) == "AVAILABLE"
    dependabot = _signal(report, "Dependabot alerts")
    assert dependabot.get("status", _MISSING) == "UNAVAILABLE"
    assert dependabot.get("count", _MISSING) is None
    assert [a.get("number", _MISSING) for a in dependabot.get("alerts", [])] == [1, 2, 3]
    observed = 151 if failure in ("cycle", "duplicate") else 100
    reason = dependabot.get("unavailableReason") or ""
    assert f"At least {observed}" in reason
    assert "total is unknown" in reason
    if failure == "status":
        assert "HTTP 502" in reason
    assert report.get("warnings", _MISSING) == [reason]
    for other in report.get("securitySignals", [])[1:]:
        assert other.get("status", _MISSING) == "AVAILABLE"
    serialized = json.dumps(report)
    for leaked in (_CANARY, "local-token", "private-response", "private-cursor", "alert-payload-private"):
        assert leaked not in serialized

    if failure == "repeat":
        pages = 0
        github_big_cap, _ = client(routes, token=_CANARY, github_max_api_calls=17, github_max_security_alerts=150)
        repeat_report = _refresh(github_big_cap)
        assert len(_signal(repeat_report, "Dependabot alerts").get("alerts", [])) == 100


@pytest.mark.parametrize(
    "variant",
    [
        "malformed",
        "foreign-host",
        "foreign-repo",
        "wrong-endpoint",
        "state",
        "overflow",
        "canonical-other-id",
        "canonical-non-numeric",
        "canonical-wrong-suffix",
        "canonical-foreign-host",
        "canonical-wrong-prefix",
        "foreign-first",
        "foreign-prev",
        "state-first",
        "implicit-next",
    ],
)
def test_unsafe_alert_links_never_receive_credentials(variant: str, no_side_effects) -> None:
    # ported: GitHubApiClientTests.unsafeAlertLinksNeverReceiveCredentials
    targets = {
        "malformed": "http://[invalid?after=private-cursor",
        "foreign-host": "https://evil.example/credential-trap?after=private-cursor",
        "foreign-first": "https://evil.example/credential-trap?state=open&per_page=100",
        "foreign-prev": "https://evil.example/credential-trap?state=open&per_page=100",
        "foreign-repo": "/repos/another/project/dependabot/alerts?page=2",
        "wrong-endpoint": "/repos/jdubois/boot-ui/code-scanning/alerts?page=2",
        "state": "?page=2&state=closed&per_page=100",
        "overflow": "?page=999999999999999999999999",
        "canonical-other-id": "/repositories/1300193/dependabot/alerts?page=2",
        "canonical-non-numeric": "/repositories/not-numeric/dependabot/alerts?page=2",
        "canonical-wrong-suffix": "/repositories/1300192/code-scanning/alerts?page=2",
        "canonical-foreign-host": "https://evil.example/repositories/1300192/dependabot/alerts?page=2",
        "canonical-wrong-prefix": "/api/v3/repositories/1300192/dependabot/alerts?page=2",
        "state-first": "?state=closed&per_page=100",
        "implicit-next": "?state=open&per_page=100",
    }
    relation = "first" if variant.endswith("first") else ("prev" if variant == "foreign-prev" else "next")
    link = f'<{targets[variant]}>; rel="{relation}"'
    routes = _successful_routes() | {f"{_REPO}/dependabot/alerts": ok(_alert_array(1, 100), {"Link": link})}
    github, transport = client(routes, token=_CANARY, github_max_api_calls=17, github_max_security_alerts=3)
    report = _refresh(github)
    assert report.get("status", _MISSING) == "PARTIAL"
    assert report.get("connected", _MISSING) is True
    dependabot = _signal(report, "Dependabot alerts")
    assert dependabot.get("status", _MISSING) == "UNAVAILABLE"
    assert dependabot.get("count", _MISSING) is None
    assert [a.get("number", _MISSING) for a in dependabot.get("alerts", [])] == [1, 2, 3]
    reason = dependabot.get("unavailableReason") or ""
    assert "pagination" in reason
    assert "At least 100" in reason
    assert report.get("warnings", _MISSING) == [reason]
    assert transport.paths().count(f"{_REPO}/dependabot/alerts") == 1
    assert {urllib.parse.urlsplit(r.full_url).hostname for r in transport.requests} == {"api.github.com"}
    serialized = json.dumps(report)
    assert "private-cursor" not in serialized
    assert _CANARY not in serialized


@pytest.mark.parametrize("repo_id", [None, "missing", 0, -1, "1300192", 1300192.5, True])
def test_unresolved_repository_ids_reject_canonical_links_but_named_links_still_work(
    repo_id: Any, no_side_effects
) -> None:
    # ported: GitHubApiClientTests.unresolvedRepositoryIdsRejectCanonicalLinksButNamedLinksStillWork
    repo_payload: dict[str, Any] = {"default_branch": "main", "owner": {"type": "Organization"}}
    if repo_id != "missing":
        repo_payload["id"] = repo_id
    canonical_requests = 0

    def canonical_handler(_req: urllib.request.Request) -> Reply:
        nonlocal canonical_requests
        canonical_requests += 1
        return 404, "{}", {}

    code_page = 0

    def code_scanning(_req: urllib.request.Request) -> Reply:
        nonlocal code_page
        code_page += 1
        if code_page == 1:
            return ok(_alert_array(1, 1), {"Link": '<?page=2>; rel="next"'})
        return ok(_alert_array(2, 1))

    routes = _successful_routes() | {
        _REPO: ok(repo_payload),
        f"{_REPO}/dependabot/alerts": ok(
            _alert_array(1, 100), {"Link": '</repositories/1300192/dependabot/alerts?page=2>; rel="next"'}
        ),
        f"{_REPO}/code-scanning/alerts": code_scanning,
        "/repositories/1300192/dependabot/alerts": canonical_handler,
    }
    github, transport = client(routes, github_max_api_calls=17, github_max_security_alerts=3)
    report = _refresh(github)
    assert canonical_requests == 0
    assert report.get("status", _MISSING) == "PARTIAL"
    dependabot = _signal(report, "Dependabot alerts")
    assert dependabot.get("status", _MISSING) == "UNAVAILABLE"
    assert dependabot.get("count", _MISSING) is None
    reason = dependabot.get("unavailableReason") or ""
    assert "pagination" in reason
    assert "At least 100" in reason
    assert transport.paths().count(f"{_REPO}/dependabot/alerts") == 1
    code_scan = _signal(report, "Code scanning alerts")
    assert code_scan.get("status", _MISSING) == "AVAILABLE"
    assert code_scan.get("count", _MISSING) == 2
    assert code_scan.get("alerts", _MISSING) == []
    assert report.get("copilotUsage", {}).get("status", _MISSING) == "AVAILABLE"


def test_implicit_initial_first_and_previous_links_remain_valid(no_side_effects) -> None:
    # ported: GitHubApiClientTests.implicitInitialFirstAndPreviousLinksRemainValid
    initial = '<?state=open&per_page=100>; rel="first", <?state=open&per_page=100>; rel="prev"'
    for mode in ("numbered", "cursor", "terminal"):
        pages = 0

        def make_handle(selected: str) -> Any:
            def handle(_req: urllib.request.Request) -> Reply:
                nonlocal pages
                pages += 1
                if pages == 1 and selected != "terminal":
                    nxt = "after=private-cursor" if selected == "cursor" else "page=2"
                    return ok(_alert_array(pages, 1), {"Link": [initial, f'<?{nxt}>; rel="next"']})
                return ok(_alert_array(pages, 1), {"Link": initial})

            return handle

        routes = _successful_routes() | {f"{_REPO}/dependabot/alerts": make_handle(mode)}
        github, _ = client(routes, github_max_api_calls=17, github_max_security_alerts=3)
        report = _refresh(github)
        expected = 1 if mode == "terminal" else 2
        assert report.get("status", _MISSING) == "CONNECTED"
        assert pages == expected
        dependabot = _signal(report, "Dependabot alerts")
        assert dependabot.get("count", _MISSING) == expected
        assert dependabot.get("status", _MISSING) == "AVAILABLE"


@pytest.mark.parametrize(
    "variant",
    [
        "numbered-to-cursor",
        "cursor-to-number",
        "cursor-last-numbered-next",
        "next-beyond-last",
        "next-after-terminal",
        "decreasing-last",
        "last-behind-current",
        "cursor-last-changed",
    ],
)
def test_incoherent_pagination_stops_before_any_contradictory_request(variant: str, no_side_effects) -> None:
    # ported: GitHubApiClientTests.incoherentPaginationStopsBeforeAnyContradictoryRequest
    first_links = {
        "cursor-to-number": '<?after=private-a>; rel="next"',
        "cursor-last-numbered-next": '<?page=2>; rel="next", <?after=private-z>; rel="last"',
        "next-beyond-last": '<?page=2>; rel="next", <?page=1>; rel="last"',
        "next-after-terminal": '<?page=2>; rel="next", <?page=2>; rel="last"',
        "decreasing-last": '<?page=2>; rel="next", <?page=3>; rel="last"',
        "cursor-last-changed": '<?after=private-a>; rel="next", <?after=private-z>; rel="last"',
    }.get(variant, '<?page=2>; rel="next"')
    second_links = {
        "numbered-to-cursor": '<?after=private-b>; rel="next"',
        "cursor-to-number": '<?page=2>; rel="next"',
        "decreasing-last": '<?page=3>; rel="next", <?page=2>; rel="last"',
        "last-behind-current": '<?page=1>; rel="last"',
        "cursor-last-changed": '<?after=private-b>; rel="next", <?after=private-y>; rel="last"',
    }.get(variant, '<?page=3>; rel="next"')
    pages = 0

    def handle(_req: urllib.request.Request) -> Reply:
        nonlocal pages
        pages += 1
        if pages == 1:
            return ok(_alert_array(1, 100), {"Link": first_links})
        if pages == 2:
            return ok(_alert_array(101, 100), {"Link": second_links})
        return ok(_alert_array(201, 51))

    routes = _successful_routes() | {f"{_REPO}/dependabot/alerts": handle}
    github, _ = client(routes, github_max_api_calls=17, github_max_security_alerts=3)
    report = _refresh(github)
    expected_pages = 1 if variant in ("cursor-last-numbered-next", "next-beyond-last") else 2
    assert pages == expected_pages
    assert report.get("status", _MISSING) == "PARTIAL"
    dependabot = _signal(report, "Dependabot alerts")
    assert dependabot.get("status", _MISSING) == "UNAVAILABLE"
    assert dependabot.get("count", _MISSING) is None
    assert len(dependabot.get("alerts", [])) == 3
    reason = dependabot.get("unavailableReason") or ""
    assert "pagination" in reason
    assert f"At least {expected_pages * 100}" in reason
    assert "private-" not in reason
    assert report.get("copilotUsage", {}).get("status", _MISSING) == "AVAILABLE"


@pytest.mark.parametrize("selected_endpoint", _ENDPOINTS)
@pytest.mark.parametrize("owner_type", ["Organization", "User"])
def test_optional_continuation_preserves_remaining_baseline_calls_within_the_default_budget(
    selected_endpoint: str, owner_type: str, no_side_effects
) -> None:
    # ported: GitHubApiClientTests.optionalContinuationPreservesRemainingBaselineCallsWithinTheDefaultBudget
    selected_signal = _ENDPOINTS.index(selected_endpoint)
    routes = _successful_routes()
    if owner_type == "User":
        routes[_REPO] = ok({"id": 1300192, "owner": {"type": "User"}})
        routes["/users/jdubois/settings/billing/actions"] = ok({"included_minutes": 2000, "total_minutes_used": 125})
    alert_path = f"{_REPO}/{selected_endpoint}"
    pages = 0

    def handle(_req: urllib.request.Request) -> Reply:
        nonlocal pages
        pages += 1
        body = _alert_array((pages - 1) * 100 + 1, 100)
        if pages < 7:
            return ok(body, {"Link": f'<?page={pages + 1}>; rel="next", <?page=7>; rel="last"'})
        return ok(body)

    routes[alert_path] = handle
    github, transport = client(routes)
    report = _refresh(github)
    expected_pages = 5 if owner_type == "Organization" else 6
    assert len(transport.requests) == 17
    assert pages == expected_pages
    assert report.get("status", _MISSING) == "PARTIAL"
    signals = report.get("securitySignals", [])
    selected = signals[selected_signal]
    assert selected.get("status", _MISSING) == "UNAVAILABLE"
    assert selected.get("count", _MISSING) is None
    if selected_signal == 0:
        assert len(selected.get("alerts", [])) == 50
    else:
        assert selected.get("alerts", _MISSING) == []
    reason = selected.get("unavailableReason") or ""
    assert "traversal budget" in reason
    assert "baseline" in reason
    assert f"At least {expected_pages * 100}" in reason
    assert "configured GitHub API call budget was reached" not in reason
    assert report.get("warnings", _MISSING) == [reason]
    for i, endpoint in enumerate(_ENDPOINTS):
        if i == selected_signal:
            continue
        assert signals[i].get("status", _MISSING) == "AVAILABLE"
        assert signals[i].get("count", _MISSING) == (1 if i == 1 else 0)
        assert signals[i].get("alerts", _MISSING) == []
        assert transport.paths().count(f"{_REPO}/{endpoint}") == 1
    queries = [
        f"{urllib.parse.urlsplit(r.full_url).path}?{urllib.parse.urlsplit(r.full_url).query}".rstrip("?")
        for r in transport.requests
    ]
    billing_owner = "/orgs/" if owner_type == "Organization" else "/users/"
    for expected_path in (
        f"{_REPO}/dependabot/alerts?state=open&per_page=100",
        f"{_REPO}/code-scanning/alerts?state=open&per_page=100",
        f"{_REPO}/secret-scanning/alerts?state=open&per_page=100",
        f"{_REPO}/actions/cache/usage",
        f"{_REPO}/actions/artifacts?per_page=1",
        f"{billing_owner}jdubois/settings/billing/actions",
    ):
        assert expected_path in queries
    assert {"actions-cache", "actions-artifacts", "actions-minutes"} <= {q.get("key") for q in report.get("quotas", [])}
    if owner_type == "Organization":
        assert report.get("copilotUsage", {}).get("status", _MISSING) == "AVAILABLE"
        assert "/orgs/jdubois/copilot/metrics/reports/organization-28-day/latest" in transport.paths()
    else:
        assert report.get("copilotUsage", {}).get("status", _MISSING) == "UNAVAILABLE"
        assert not any("/copilot/" in p for p in transport.paths())
    serialized = json.dumps(report)
    assert "local-token" not in serialized
    assert "alert-payload-private" not in serialized


@pytest.mark.parametrize("failure", ["oversized", "truncated"])
def test_first_alert_page_io_failure_remains_section_unavailable_without_inventing_observed_evidence(
    failure: str, no_side_effects
) -> None:
    # ported: GitHubApiClientTests.firstAlertPageIoFailureRemainsSectionUnavailableWithoutInventingObservedEvidence
    def handle(_req: urllib.request.Request) -> Reply:
        if failure == "oversized":
            return 200, "[" + " " * client_module.MAX_BODY_BYTES + "]", SCOPES
        raise http.client.IncompleteRead(b"[")

    routes = _successful_routes() | {f"{_REPO}/dependabot/alerts": handle}
    github, _ = client(routes, github_max_api_calls=17, github_max_security_alerts=3)
    report = _refresh(github)
    assert report.get("status", _MISSING) == "PARTIAL"
    assert report.get("connected", _MISSING) is True
    dependabot = _signal(report, "Dependabot alerts")
    assert dependabot.get("status", _MISSING) == "UNAVAILABLE"
    assert dependabot.get("count", _MISSING) is None
    assert dependabot.get("alerts", _MISSING) == []
    reason = dependabot.get("unavailableReason") or ""
    assert "Dependabot alerts" in reason
    assert "response-size limit" in reason
    assert "At least" not in reason
    assert report.get("warnings", _MISSING) == [reason]
    assert report.get("repository", {}).get("defaultBranch", _MISSING) == "main"
    assert [pr.get("number", _MISSING) for pr in report.get("pullRequests", [])] == [42]
    assert [run.get("id", _MISSING) for run in report.get("workflowRuns", [])] == [9]
    assert {"core", "actions-cache", "actions-artifacts", "actions-minutes"} <= {
        q.get("key") for q in report.get("quotas", [])
    }
    assert report.get("copilotUsage", {}).get("status", _MISSING) == "AVAILABLE"
    for other in report.get("securitySignals", [])[1:]:
        assert other.get("status", _MISSING) == "AVAILABLE"
    serialized = json.dumps(report)
    assert "local-token" not in serialized
    assert "alert-payload-private" not in serialized


def test_exhausted_refresh_budget_does_not_turn_the_first_page_into_a_total(no_side_effects) -> None:
    # ported: GitHubApiClientTests.exhaustedRefreshBudgetDoesNotTurnTheFirstPageIntoATotal
    routes = _successful_routes() | {
        f"{_REPO}/dependabot/alerts": ok(_alert_array(1, 100), {"Link": '<?page=2>; rel="next"'})
    }
    github, transport = client(routes, github_max_api_calls=7, github_max_security_alerts=3)
    report = _refresh(github)
    assert len(transport.requests) == 7
    assert transport.paths().count(f"{_REPO}/dependabot/alerts") == 1
    assert report.get("status", _MISSING) == "PARTIAL"
    dependabot = _signal(report, "Dependabot alerts")
    assert dependabot.get("status", _MISSING) == "UNAVAILABLE"
    assert dependabot.get("count", _MISSING) is None
    assert len(dependabot.get("alerts", [])) == 3
    reason = dependabot.get("unavailableReason") or ""
    assert "budget" in reason
    assert "At least 100" in reason
    assert "total is unknown" in reason


def test_alert_page_redirect_is_not_followed(no_side_effects) -> None:
    pages = 0

    def handle(_req: urllib.request.Request) -> Reply:
        nonlocal pages
        pages += 1
        if pages == 1:
            return ok(_alert_array(1, 100), {"Link": '<?page=2>; rel="next"'})
        return 302, "", {"Location": "https://evil.example/steal"}

    routes = _successful_routes() | {f"{_REPO}/dependabot/alerts": handle, "/steal": ok([])}
    github, transport = client(routes, token=_CANARY, github_max_api_calls=17, github_max_security_alerts=3)
    report = _refresh(github)
    assert {urllib.parse.urlsplit(r.full_url).hostname for r in transport.requests} == {"api.github.com"}
    assert report.get("status", _MISSING) == "PARTIAL"
    dependabot = _signal(report, "Dependabot alerts")
    assert dependabot.get("status", _MISSING) == "UNAVAILABLE"
    assert dependabot.get("count", _MISSING) is None
    reason = dependabot.get("unavailableReason") or ""
    assert "HTTP 302" in reason
    assert "At least 100" in reason
    assert _CANARY not in json.dumps(report)


def test_alert_traversal_stops_at_refresh_deadline(no_side_effects) -> None:
    class DeadlineClock:
        def __init__(self) -> None:
            self.calls = 0

        def __call__(self) -> float:
            self.calls += 1
            # Start at 0 (deadline 30). Expire once the first Dependabot page has been fetched (call 9).
            return 0.0 if self.calls < 10 else 31.0

    pages = 0

    def handle(_req: urllib.request.Request) -> Reply:
        nonlocal pages
        pages += 1
        return ok(_alert_array(1, 100), {"Link": '<?page=2>; rel="next"'})

    routes = _successful_routes() | {f"{_REPO}/dependabot/alerts": handle}
    github, transport = client(routes, github_max_api_calls=17, github_max_security_alerts=3)
    github.clock = DeadlineClock()
    report = _refresh(github)
    assert pages == 1
    assert transport.paths().count(f"{_REPO}/dependabot/alerts") == 1
    assert report.get("status", _MISSING) == "PARTIAL"
    dependabot = _signal(report, "Dependabot alerts")
    assert dependabot.get("status", _MISSING) == "UNAVAILABLE"
    assert dependabot.get("count", _MISSING) is None
    reason = dependabot.get("unavailableReason") or ""
    assert "time limit" in reason
    assert "At least 100" in reason


def test_alert_page_digest_handles_non_finite_json_number(no_side_effects) -> None:
    pages = 0

    def handle(_req: urllib.request.Request) -> Reply:
        nonlocal pages
        pages += 1
        if pages == 1:
            return ok('[{"number": 1, "score": 1e400}]', {"Link": '<?page=2>; rel="next"'})
        return ok('[{"number": 2, "score": 1e400}]')

    routes = _successful_routes() | {f"{_REPO}/dependabot/alerts": handle}
    github, _ = client(routes, github_max_api_calls=17, github_max_security_alerts=3)
    report = _refresh(github)
    assert report.get("status", _MISSING) == "CONNECTED"
    dependabot = _signal(report, "Dependabot alerts")
    assert dependabot.get("status", _MISSING) == "AVAILABLE"
    assert dependabot.get("count", _MISSING) == 2


def test_alert_page_digest_accepts_lone_surrogates(no_side_effects) -> None:
    routes = _successful_routes() | {f"{_REPO}/code-scanning/alerts": ok('[{"number":1,"d":"x\\ud800y"}]')}
    github, _ = client(routes)

    report = _refresh(github)

    assert report.get("status", _MISSING) == "CONNECTED"
    code_scan = _signal(report, "Code scanning alerts")
    assert code_scan.get("status", _MISSING) == "AVAILABLE"
    assert code_scan.get("count", _MISSING) == 1


def test_alert_page_digest_replaces_lone_surrogate_before_repeat_check(no_side_effects) -> None:
    page = 0

    def handle(_req: urllib.request.Request) -> Reply:
        nonlocal page
        page += 1
        if page == 1:
            return ok('[{"number":1,"d":"x\\ud800y"}]', {"Link": '<?page=2>; rel="next"'})
        return ok('[{"number":1,"d":"x?y"}]')

    routes = _successful_routes() | {f"{_REPO}/code-scanning/alerts": handle}
    github, _ = client(routes)

    report = _refresh(github)

    assert report.get("status", _MISSING) == "PARTIAL"
    code_scan = _signal(report, "Code scanning alerts")
    assert code_scan.get("status", _MISSING) == "UNAVAILABLE"
    assert "repeated" in (code_scan.get("unavailableReason") or "")
    assert _signal(report, "Dependabot alerts").get("status", _MISSING) == "AVAILABLE"
    assert _signal(report, "Secret scanning alerts").get("status", _MISSING) == "AVAILABLE"


@pytest.mark.parametrize("error", [ValueError, RecursionError])
def test_alert_page_digest_failure_keeps_only_its_section_unavailable(
    error: type[Exception], monkeypatch, no_side_effects
):
    original_dumps = json.dumps

    def fail_digest(value: Any, *args: Any, **kwargs: Any) -> str:
        if value == [{"number": 1, "d": "digest-error"}]:
            raise error("digest failed")
        return original_dumps(value, *args, **kwargs)

    monkeypatch.setattr(client_module.json, "dumps", fail_digest)
    routes = _successful_routes() | {f"{_REPO}/code-scanning/alerts": ok('[{"number":1,"d":"digest-error"}]')}
    github, _ = client(routes)

    report = _refresh(github)

    assert report.get("status", _MISSING) == "PARTIAL"
    code_scan = _signal(report, "Code scanning alerts")
    assert code_scan.get("status", _MISSING) == "UNAVAILABLE"
    assert (
        code_scan.get("unavailableReason", _MISSING)
        == "GitHub returned an invalid alert response for Code scanning alerts."
    )
    assert _signal(report, "Dependabot alerts").get("status", _MISSING) == "AVAILABLE"
    assert _signal(report, "Secret scanning alerts").get("status", _MISSING) == "AVAILABLE"


@pytest.mark.parametrize("failure", ["timeout", "oversized"])
def test_later_alert_page_transport_or_size_failure_keeps_section_only_unavailable(
    failure: str, no_side_effects
) -> None:
    def handle(req: urllib.request.Request) -> Reply:
        if "page=2" not in urllib.parse.urlsplit(req.full_url).query:
            return ok(_alert_array(1, 100), {"Link": '<?page=2>; rel="next"'})
        if failure == "timeout":
            raise TimeoutError("timed out")
        return 200, "[" + " " * (client_module.MAX_BODY_BYTES - 1) + "]", SCOPES

    routes = _successful_routes() | {f"{_REPO}/dependabot/alerts": handle}
    github, transport = client(routes, token=_CANARY, github_max_api_calls=17, github_max_security_alerts=3)
    report = _refresh(github)
    assert report.get("status", _MISSING) == "PARTIAL"
    assert report.get("connected", _MISSING) is True
    dependabot = _signal(report, "Dependabot alerts")
    assert dependabot.get("status", _MISSING) == "UNAVAILABLE"
    assert dependabot.get("count", _MISSING) is None
    assert [a.get("number", _MISSING) for a in dependabot.get("alerts", [])] == [1, 2, 3]
    reason = dependabot.get("unavailableReason") or ""
    assert reason.startswith("GitHub request failed, timed out, or exceeded the response-size limit for")
    assert "Dependabot alerts" in reason
    assert "At least 100 alerts were observed" in reason
    assert report.get("warnings", _MISSING) == [reason]
    code_scan = _signal(report, "Code scanning alerts")
    assert code_scan.get("status", _MISSING) == "AVAILABLE"
    assert code_scan.get("count", _MISSING) == 1
    secret_scan = _signal(report, "Secret scanning alerts")
    assert secret_scan.get("status", _MISSING) == "AVAILABLE"
    assert secret_scan.get("count", _MISSING) == 0
    assert f"{_REPO}/code-scanning/alerts" in transport.paths()
    assert f"{_REPO}/secret-scanning/alerts" in transport.paths()
    assert _CANARY not in json.dumps(report)
