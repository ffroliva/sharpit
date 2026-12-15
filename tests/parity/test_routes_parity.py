"""Panel GET route parity tests against BootUI 2.3.0 live goldens (W3 lane C1)."""

from __future__ import annotations

import ast
import asyncio
import json
import re
import threading
from collections.abc import Callable, Iterator
from contextlib import ExitStack, contextmanager
from pathlib import Path
from typing import Any

import httpx
import prometheus_client  # noqa: F401  the metrics goldens assume the observed registry is loaded (isolated run)
import pytest
from examples.fastapi_sample.app import create_app
from opentelemetry.sdk.trace import ReadableSpan
from opentelemetry.sdk.util.instrumentation import InstrumentationScope
from opentelemetry.trace import SpanContext, TraceFlags

from conftest import SideEffectGuard
from fastapi import FastAPI
from golden import assert_parity, bootui_ids
from sharpit import install
from sharpit.engine.capture.traces import span_buffer
from sharpit.engine.collectors.vulns.osv import OsvClient

_API = "/sharpit/api"
_FIXTURES_DIR = Path(__file__).resolve().parents[1] / "fixtures" / "bootui" / "2.3.0"
_BOOTUI_28 = _FIXTURES_DIR.with_name("2.8.0")
_STATUS_FILE = Path(__file__).with_name("routes_status.json")
# BootUI 2.8.0 removed these panels (PR #1853); sharpit deletes the routes and their goldens in the lane that
# removes the panels, and this set goes with them.
_RETIRED_BY_BOOTUI_2_8_0 = frozenset(
    {"claude-code/dashboard.captured.json", "copilot/dashboard.captured.json", "github/captured.json"}
)
_TRACE_ID = 1

_ROUTE_ADAPTATIONS = {
    # Python counterparts of the Spring advisor and Spring Security reads.
    "/fastapi": "/spring",
    "/fastapi-security": "/spring-security",
    "/fastapi-security/endpoints": "/spring-security/endpoints",
    "/fastapi-security/explain": "/spring-security/explain",
    # The 2.3.0 golden keeps the original spelling.
    "/graalvm/scan-progress": "/graalvm/scan/progress",
}
_UNMOUNTED_DECLARATIONS = {
    "AgentSessionController.java",
    "ReactiveAgentSessionController.java",
    "BootUiIndexController.java",
    "ReactiveBootUiIndexController.java",
    "AdvisorViolationsEndpoint.java",
}
# These starter controllers implement AdvisorViolationsEndpoint at v2.5.0.
_ADVISOR_CONTROLLERS = {
    "ArchitectureController.java",
    "DatabaseAdvisorController.java",
    "HibernateController.java",
    "MemoryController.java",
    "RestApiController.java",
    "SecurityController.java",
    "SpringController.java",
}

_STATUS_DATA = json.loads(_STATUS_FILE.read_text(encoding="utf-8"))
_ROUTES = _STATUS_DATA["routes"]
_ROUTES_BY_GOLDEN = {r["golden"]: r for r in _ROUTES}
_PASSING_SCENARIOS = (
    "activity/request-journal.captured.json",
    "database-advisor/scanned.captured.json",
    "postgresql/scanned.captured.json",
)
_EMPTY_GOLDEN_DIFFERENCE = "Strict comparison passes. Empty golden lists provide no item shape."
_SCENARIOS = {
    "activity/request-journal.captured.json": "probe",
    "architecture/scanned.captured.json": "post-scan",
    "database-advisor/scanned.captured.json": "post-scan",
    "fastapi/scanned.captured.json": "post-scan",
    "postgresql/scanned.captured.json": "post-read",
    "rest-api/scanned.captured.json": "post-scan",
    "security/scanned.captured.json": "post-scan",
    "traces/detail.captured.json": "seeded-trace",
    "vulnerabilities/scanned.captured.json": "post-scan",
}

_MATCHED = [r for r in _ROUTES if r["status"] == "matched"]
_PARTIAL = [r for r in _ROUTES if r["status"] == "partial" and r["golden"] not in _PASSING_SCENARIOS]
_MISSING = [r for r in _ROUTES if r["status"] == "missing"]
_NA = [r for r in _ROUTES if r["status"] == "n-a"]

pytestmark = [
    pytest.mark.bootui("route:GET /ai/tokens"),
    pytest.mark.bootui("route:GET /loggers"),
    pytest.mark.bootui("route:GET /mappings/flat"),
    pytest.mark.bootui("route:GET /mcp-server"),
    pytest.mark.bootui("route:GET /panels"),
]


def _empty_list_paths(value: Any, path: str = "") -> set[str]:
    if isinstance(value, list):
        return {path} if not value else set().union(*(_empty_list_paths(item, f"{path}[]") for item in value))
    if isinstance(value, dict):
        return set().union(*(_empty_list_paths(item, f"{path}.{key}" if path else key) for key, item in value.items()))
    return set()


def _canonical_difference(value: str) -> str:
    prefix, difference = value.split(" parity: ", maxsplit=1)
    # The thread endpoint reflects xdist's live worker threads, so repeated row gaps vary in count.
    return prefix + " parity: " + "; ".join(sorted(set(difference.split("; "))))


def test_no_matched_golden_contains_an_empty_list() -> None:
    empty_lists = json.loads((_FIXTURES_DIR / "meta.json").read_text(encoding="utf-8")).get("emptyLists", {})
    with_empty_lists = [
        item["golden"]
        for item in _MATCHED
        if _empty_list_paths(json.loads((_FIXTURES_DIR / item["golden"]).read_text(encoding="utf-8")))
        or item["golden"] in empty_lists
    ]
    assert not with_empty_lists, f"matched rows have shapeless empty-list goldens: {with_empty_lists}"


@pytest.fixture(scope="module")
def asgi_request() -> Iterator[Callable[[FastAPI, str, str], httpx.Response]]:
    # Windows creates the event loop's self-pipe before the side-effect guard starts.
    with asyncio.Runner() as runner:
        runner.get_loop()

        async def send(app: FastAPI, method: str, path: str) -> httpx.Response:
            transport = httpx.ASGITransport(app=app, client=("127.0.0.1", 50000))
            async with httpx.AsyncClient(transport=transport, base_url="http://localhost:8000") as client:
                return await client.request(method, path)

        yield lambda app, method, path: runner.run(send(app, method, path))


@pytest.fixture
def make_app(tmp_state_dir: Path) -> Iterator[Callable[..., FastAPI]]:
    with ExitStack() as cleanup:

        def create(**options: Any) -> FastAPI:
            app = create_app(show_banner=False, state_dir=str(tmp_state_dir), **options)
            cleanup.callback(app.state.sharpit.uninstall_capture)
            return app

        yield create


def _seed_trace(app: FastAPI, attributes: dict[str, bool | str] | None = None) -> str:
    span = ReadableSpan(
        "sample",
        context=SpanContext(_TRACE_ID, 1, False, TraceFlags(1)),
        start_time=1,
        end_time=2,
        instrumentation_scope=InstrumentationScope("parity"),
        attributes=attributes,
    )
    span_buffer(app.state.sharpit.context).add(span)
    return f"{_TRACE_ID:032x}"


@pytest.fixture
def scenario_get(
    asgi_request: Callable[[FastAPI, str, str], httpx.Response],
    make_app: Callable[..., FastAPI],
    monkeypatch: pytest.MonkeyPatch,
    no_side_effects: SideEffectGuard,
) -> Callable[..., httpx.Response]:
    def get(item: dict[str, Any], *, attributes: dict[str, bool | str] | None = None) -> httpx.Response:
        route = item["route"]
        scenario = item.get("scenario")
        options: dict[str, Any] = {}
        if scenario in ("post-scan", "post-read"):
            options["panels"] = {item["panel"]: {"read_only": False}}
        if scenario == "post-scan" and item["panel"] == "vulnerabilities":
            options["vulnerabilities_epss_enabled"] = False
            monkeypatch.setattr(OsvClient, "_query_page", lambda self, pending, deadline: [{} for _ in pending])

        app = make_app(**options)
        if scenario in ("post-scan", "post-read"):
            action = f"{route}/{scenario.removeprefix('post-')}"
            action_response = asgi_request(app, "POST", action)
            assert action_response.status_code == 200, f"POST {action} returned HTTP {action_response.status_code}"
            response = asgi_request(app, "GET", route)
            report = action_response.json()
            assert response.json() == report, f"GET {route} differs from the POST report"
            # PostgreSQL can return the same empty report before and after POST when SQLAlchemy is unavailable.
            if item["panel"] in ("architecture", "database-advisor"):
                assert report["scan"]["scannedAt"] is not None, f"POST {action} did not record a scan"
            return response

        if scenario == "seeded-trace":
            route = route.format(id=_seed_trace(app, attributes))
        elif scenario == "probe":
            route = route.format(id="conformance-unknown-request")
        else:
            assert scenario is None, f"Unknown scenario {scenario!r}"
        return asgi_request(app, "GET", route)

    return get


def _fixture_parts(golden_rel: str) -> tuple[str, str]:
    folder, filename = golden_rel.split("/")
    name = "captured" if filename == "captured.json" else filename.removesuffix(".captured.json")
    ids = bootui_ids("2.3.0")
    sharpit_id = ids.get(folder, folder)
    return sharpit_id, name


def test_every_golden_file_is_classified() -> None:
    golden_files = []
    for p in sorted(_FIXTURES_DIR.rglob("*.json")):
        if p.name in {
            "ids.json",
            "meta.json",
            "panels.json",
            "routes.json",
            "tools.json",
            "rule-ids.json",
            "rule-ids-diff.json",
            "properties.json",
            "bootui-tests.json",
        } or p.name.endswith(".raw.json"):
            continue
        golden_files.append(p.relative_to(_FIXTURES_DIR).as_posix())

    assert len(golden_files) == 97
    classified_goldens = [r["golden"] for r in _ROUTES]
    assert set(golden_files).issubset(set(classified_goldens))
    assert [g for g in classified_goldens if g in set(golden_files)] == golden_files
    assert len(classified_goldens) == len(set(classified_goldens))

    counts = {
        status: sum(item["status"] == status for item in _ROUTES) for status in ("matched", "partial", "missing", "n-a")
    }
    assert _STATUS_DATA["counts"] == {**counts, "total": len(_ROUTES)}
    assert len(_ROUTES) == 97


def _route_template(path: str) -> str:
    return re.sub(r"\{[^}]+\}", "{}", path)


@pytest.fixture(scope="module")
def bootui_route_catalog() -> dict[str, Any]:
    return json.loads((_BOOTUI_28 / "routes.json").read_text(encoding="utf-8"))


def test_inventory_uses_canonical_paths(bootui_route_catalog: dict[str, Any]) -> None:
    starter = bootui_route_catalog["crossCheck"]["starterMappings"]
    paths = {_route_template(row["path"]) for row in starter if row["verb"] == "GET"}
    paths.update(_route_template(row["path"]) for row in bootui_route_catalog["reads"] if row["method"] == "GET")
    unknown = {}
    for item in _ROUTES:
        if item["golden"] in _RETIRED_BY_BOOTUI_2_8_0:
            continue
        full_route = item["route"]
        route = full_route.removeprefix(_API)
        if route == full_route or _route_template(_ROUTE_ADAPTATIONS.get(route, route)) not in paths:
            unknown[item["golden"]] = item["route"]
    assert not unknown, f"GET routes absent from the BootUI catalogue: {unknown}"


def test_github_route_status_records_repository_context_parity() -> None:
    status = json.loads(_STATUS_FILE.read_text(encoding="utf-8"))
    row = next(route for route in status["routes"] if route["route"] == f"{_API}/github")
    assert row["status"] == "partial"
    assert "repositoryContext" in row["reason"]
    assert "2.6.0" in row["reason"]


def test_vex_triage_action_routes_match_bootui_27(tmp_path: Path) -> None:
    declared = json.loads((_BOOTUI_28 / "routes.json").read_text(encoding="utf-8"))["actions"]
    expected = {(row["method"], f"{_API}{row['path']}") for row in declared if row["path"] == "/vulnerabilities/triage"}
    status = json.loads(_STATUS_FILE.read_text(encoding="utf-8"))["actionRoutes"]
    actual = {(row["method"], row["route"]) for row in status if row["status"] == "implemented"}
    assert actual == expected
    installed = {(method, route) for route, methods in _installed_routes(tmp_path).items() for method in methods}
    assert expected <= installed


def _installed_routes(state_dir: Path) -> dict[str, set[str]]:
    app = FastAPI()
    handle = install(app, enabled="ON", show_banner=False, state_dir=str(state_dir))
    try:
        mount = next(route for route in app.routes if getattr(route, "path", None) == "/sharpit")
        return {"/sharpit" + route.path: set(route.methods or ()) for route in mount.app.routes}
    finally:
        handle.uninstall_capture()


def test_bootui_28_starter_declares_140_api_get_routes(bootui_route_catalog: dict[str, Any]) -> None:
    cross_check = bootui_route_catalog["crossCheck"]
    starter = [row for row in cross_check["starterMappings"] if row["verb"] == "GET"]
    # Session bases are expanded in inheritedMappings. The index serves the UI and GET /mcp answers 405.
    mounted = {
        row["path"] for row in starter if row["controller"] not in _UNMOUNTED_DECLARATIONS and row["path"] != "/mcp"
    }
    mounted.update(row["path"] for row in cross_check["inheritedMappings"] if row["verb"] == "GET")
    advisor_paths = {row["path"] for row in starter if row["controller"] == "AdvisorViolationsEndpoint.java"}
    advisor_prefixes = {row["path"] for row in starter if row["controller"] in _ADVISOR_CONTROLLERS} & {
        row["path"] for row in bootui_route_catalog["reads"] if row["path"] == f"/{row['panel']}"
    }
    assert len(advisor_prefixes) == len(_ADVISOR_CONTROLLERS)
    mounted.update(f"{prefix}{path}" for prefix in advisor_prefixes for path in advisor_paths)
    assert len({_route_template(path) for path in mounted}) == 140


def test_inventory_pins_served_scenario_setup() -> None:
    actual = {item["golden"]: item["scenario"] for item in _ROUTES if "scenario" in item}
    assert actual == _SCENARIOS


def test_unknown_scenario_is_rejected(scenario_get: Callable[..., httpx.Response]) -> None:
    with pytest.raises(AssertionError, match="Unknown scenario 'unknown'"):
        scenario_get({"route": f"{_API}/panels", "scenario": "unknown"})


@pytest.mark.parametrize("item", _MATCHED, ids=lambda r: str(r["golden"]))
def test_matched_routes_pass_23_parity(scenario_get: Callable[..., httpx.Response], item: dict[str, Any]) -> None:
    route = item["route"]
    sharpit_id, name = _fixture_parts(item["golden"])
    response = scenario_get(item)
    assert response.status_code == 200, f"{route} returned HTTP {response.status_code}"
    payload = response.json()
    assert_parity(sharpit_id, name, payload, fixture_version="2.3.0", matched=True)


@contextmanager
def _second_thread() -> Iterator[None]:
    """Only the current thread has a CPU time, so the recorded thread gaps need another live thread."""
    stop = threading.Event()
    thread = threading.Thread(target=stop.wait, name="parity-second-thread")
    thread.start()
    try:
        yield
    finally:
        stop.set()
        thread.join()


@pytest.mark.parametrize("item", _PARTIAL, ids=lambda r: str(r["golden"]))
def test_partial_routes_record_exact_gaps(scenario_get: Callable[..., httpx.Response], item: dict[str, Any]) -> None:
    route = item["route"]
    sharpit_id, name = _fixture_parts(item["golden"])
    with _second_thread():
        response = scenario_get(item)
    assert response.status_code == 200, f"{route} returned HTTP {response.status_code}"
    payload = response.json()

    with pytest.raises(AssertionError) as exc_info:
        assert_parity(sharpit_id, name, payload, fixture_version="2.3.0", matched=True)

    expected_diff = item["difference"]
    assert expected_diff is not None
    actual_diff = str(exc_info.value)
    if item["golden"] == "threads/captured.json":
        assert _canonical_difference(actual_diff) == _canonical_difference(expected_diff)
    else:
        assert actual_diff == expected_diff


@pytest.mark.parametrize("golden", _PASSING_SCENARIOS)
def test_passing_scenarios_pin_empty_golden_lists(scenario_get: Callable[..., httpx.Response], golden: str) -> None:
    item = _ROUTES_BY_GOLDEN[golden]
    assert item["status"] == "partial"
    assert item["difference"] == _EMPTY_GOLDEN_DIFFERENCE
    response = scenario_get(item)
    assert response.status_code == 200
    assert_parity(*_fixture_parts(golden), response.json(), fixture_version="2.3.0", matched=True)
    expected = json.loads((_FIXTURES_DIR / golden).read_text(encoding="utf-8"))
    assert _empty_list_paths(expected) == set(item["emptyGoldenLists"])


def test_seeded_trace_renders_attributes(scenario_get: Callable[..., httpx.Response]) -> None:
    golden = "traces/detail.captured.json"
    response = scenario_get(_ROUTES_BY_GOLDEN[golden], attributes={"parity.flag": True, "parity.label": "sample"})
    assert response.status_code == 200
    payload = response.json()
    assert_parity(*_fixture_parts(golden), payload, fixture_version="2.3.0", matched=True)
    assert payload["spans"][0]["attributes"] == [
        {"key": "parity.flag", "type": "BOOLEAN", "value": "true"},
        {"key": "parity.label", "type": "STRING", "value": "sample"},
    ]


@pytest.mark.usefixtures("no_side_effects")
def test_seeded_request_journal_profile_26_contract(
    asgi_request: Callable[[FastAPI, str, str], httpx.Response],
    make_app: Callable[..., FastAPI],
) -> None:
    from sharpit.engine.capture.request_journal import DTO_KEYS

    app = make_app()
    assert asgi_request(app, "GET", "/owners").status_code == 200
    entries = asgi_request(app, "GET", f"{_API}/activity").json()["entries"]
    rid = next(entry["id"] for entry in entries if entry["type"] == "REQUEST")
    response = asgi_request(app, "GET", f"{_API}/activity/request/{rid}/journal")
    assert response.status_code == 200
    payload = response.json()
    assert tuple(payload) == DTO_KEYS
    assert payload["available"] is True
    assert payload["unavailableReason"] is None
    assert payload["requestId"] == rid
    assert payload["route"] == "GET /owners"
    assert isinstance(payload["startedAt"], int)
    assert isinstance(payload["durationMicros"], int)
    assert payload["status"] == 200
    assert payload["routeComparison"] is not None
    assert payload["routeComparison"]["route"] == "GET /owners"
    assert tuple(payload["touched"]) == (
        "tables",
        "dataSources",
        "transactions",
        "caches",
        "messages",
        "restCalls",
        "logTemplates",
        "models",
    )
    assert payload["authorizations"] == []
    assert payload["baselineComparison"] is None


@pytest.mark.usefixtures("no_side_effects")
def test_seeded_trace_does_not_resolve_literal_id(
    asgi_request: Callable[[FastAPI, str, str], httpx.Response],
    make_app: Callable[..., FastAPI],
) -> None:
    app = make_app()
    _seed_trace(app)
    response = asgi_request(app, "GET", f"{_API}/traces/{{id}}")
    assert response.status_code == 404
    assert response.json() == {"error": "trace {id} not found"}


def test_unknown_trace_returns_404(scenario_get: Callable[..., httpx.Response]) -> None:
    response = scenario_get({"route": f"{_API}/traces/{_TRACE_ID:032x}"})
    assert response.status_code == 404
    assert response.json() == {"error": f"trace {_TRACE_ID:032x} not found"}


def test_error_contract_records_its_bootui_23_parity_gap(scenario_get: Callable[..., httpx.Response]) -> None:
    response = scenario_get({"route": f"{_API}/rest-api/error-contract"})
    assert response.status_code == 200
    payload = response.json()
    with pytest.raises(AssertionError) as exc_info:
        assert_parity(
            "rest-api",
            "error-contract",
            payload,
            fixture_version="2.3.0",
            matched=True,
        )
    assert str(exc_info.value) == (
        "rest-api/error-contract.captured.json parity: entries: non-empty golden list requires a non-empty payload list"
    )


@pytest.mark.parametrize("item", _MISSING, ids=lambda r: str(r["golden"]))
def test_missing_routes_return_404(scenario_get: Callable[..., httpx.Response], item: dict[str, Any]) -> None:
    route = item["route"]
    response = scenario_get(item)
    assert response.status_code == 404, f"{route} unexpectedly returned HTTP {response.status_code}"
    assert item["difference"] == f"sharpit has no route at {route} (HTTP {response.status_code})"


@pytest.mark.parametrize("item", _NA, ids=lambda r: str(r["golden"]))
def test_na_routes_have_empty_list_in_fixture(item: dict[str, Any]) -> None:
    assert item["status"] == "n-a"
    assert item["difference"] is not None
    if item["difference"].startswith("JVM-only:"):
        return
    meta = json.loads((_FIXTURES_DIR / "meta.json").read_text(encoding="utf-8"))
    empty_lists = meta.get("emptyLists", {})
    golden = item["golden"]
    fixture = json.loads((_FIXTURES_DIR / golden).read_text(encoding="utf-8"))
    actual_empty_paths = _empty_list_paths(fixture)
    assert actual_empty_paths, f"{golden} contains no empty list"
    recorded_paths = empty_lists.get(golden, [])
    assert not recorded_paths or set(recorded_paths) <= actual_empty_paths, (
        f"{golden} emptyLists paths do not point to empty lists"
    )


def test_matched_cases_fail_if_golden_mutated(scenario_get: Callable[..., httpx.Response]) -> None:
    for item in _MATCHED:
        sharpit_id, name = _fixture_parts(item["golden"])
        response = scenario_get(item)
        assert response.status_code == 200
        mutated = dict(response.json())
        expected = json.loads((_FIXTURES_DIR / item["golden"]).read_text(encoding="utf-8"))
        key = next(key for key, value in expected.items() if value is not None)
        original = expected[key]
        mutated[key] = (
            []
            if isinstance(original, dict)
            else {}
            if isinstance(original, list)
            else None
            if isinstance(original, str)
            else "__mutation__"
        )
        with pytest.raises(AssertionError):
            assert_parity(sharpit_id, name, mutated, fixture_version="2.3.0", matched=True)


def test_bootui_marks_equal_the_matched_rows() -> None:
    tree = ast.parse(Path(__file__).read_text(encoding="utf-8"))
    marked = {
        node.args[0].value
        for node in ast.walk(tree)
        if isinstance(node, ast.Call)
        and isinstance(node.func, ast.Attribute)
        and node.func.attr == "bootui"
        and node.args
        and isinstance(node.args[0], ast.Constant)
        and isinstance(node.args[0].value, str)
    }
    route_keys = {f"route:GET {item['route'].removeprefix('/sharpit/api')}" for item in _MATCHED}
    assert marked == route_keys | {"route:GET /mappings/flat"}
