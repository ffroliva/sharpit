"""REST API advisor on the finding contract (0.3.0 spec §5.3, §5.5, §5.6).

The ``CASES`` table doubles as the per-rule target list: for every rule, one route set that triggers it and the
target each occurrence gets. Route rules target ``"<METHOD> <path> <module:qualname>"`` (several methods sorted and
joined with ``" | "``, the handler last), ``RAPI-MAP-002`` the duplicated ``"<METHOD> <path>"``, and the two app-wide
rules ``"application"``.
No ported rule is about a handler with no route, so none targets ``module:qualname`` today.
"""

from collections.abc import Sequence
from pathlib import Path
from typing import Any

import pytest

from sharpit.engine.advisors.changes import Coverage
from sharpit.engine.advisors.dismissals import DismissalStore
from sharpit.engine.advisors.findings import severity_counts_of
from sharpit.engine.appsource import build_index
from sharpit.engine.collectors.restapi import rules_errors
from sharpit.engine.collectors.restapi.rules import RULES, evaluate, violations
from sharpit.engine.collectors.restapi.service import RestApiService, assess
from sharpit.engine.masking import Exposure, Masker
from sharpit.engine.singleflight import SingleFlight
from sharpit.engine.spi import (
    ApiModel,
    ApiQueryParameterBound,
    ApiRouteInfo,
    ErrorHandlerInfo,
    opaque_mount_limitation,
)

APP_HANDLER = ("app.errors:on_error",)
LIMITATION = "Mounted application at /legacy has no inspectable routes."


class Pet:
    pass


class _Meta(type):
    def __getattr__(cls, name: str) -> object:
        raise RuntimeError("lazy proxy")


class _Lazy(metaclass=_Meta):
    pass


class PetTable:
    __table__ = object()


def route(
    path: str = "/v1/pets", methods: Sequence[str] = ("GET",), name: str = "read_pets", **kw: Any
) -> ApiRouteInfo:
    fields: dict[str, Any] = {
        "status_code": None,
        "response_model": None,
        "return_annotation": Pet,
        "summary": "Documented",
        "tags": ("pets",),
        **kw,
    }
    return ApiRouteInfo(tuple(methods), path, f"app.pets:{name}", **fields)


# rule id -> (routes, exception handlers, expected target of each violation, in rule order)
CASES: dict[str, tuple[list[ApiRouteInfo], tuple[str, ...], list[str]]] = {
    "RAPI-MAP-001": (
        [route(methods=("POST", "GET"))],
        APP_HANDLER,
        ["GET /v1/pets | POST /v1/pets app.pets:read_pets"],
    ),
    "RAPI-MAP-002": ([route(), route(name="again")], APP_HANDLER, ["GET /v1/pets"]),
    "RAPI-MAP-003": ([route(name="delete_pet")], APP_HANDLER, ["GET /v1/pets app.pets:delete_pet"]),
    "RAPI-MAP-005": ([route("/v1/pets/")], APP_HANDLER, ["GET /v1/pets/ app.pets:read_pets"]),
    "RAPI-MAP-007": ([route(methods=("DELETE",), has_body=True)], APP_HANDLER, ["DELETE /v1/pets app.pets:read_pets"]),
    "RAPI-MAP-010": ([route("/v1/files/{rest:path}")], APP_HANDLER, ["GET /v1/files/{rest:path} app.pets:read_pets"]),
    "RAPI-MAP-011": (
        [route("/v1/a/{a}/b/{b}/c/{c}/d/{d}")],
        APP_HANDLER,
        ["GET /v1/a/{a}/b/{b}/c/{c}/d/{d} app.pets:read_pets"],
    ),
    "RAPI-MAP-014": ([route(methods=("QUERY",), has_body=False)], APP_HANDLER, ["QUERY /v1/pets app.pets:read_pets"]),
    "RAPI-NAME-001": ([route("/v1/getPets")], APP_HANDLER, ["GET /v1/getPets app.pets:read_pets"]),
    "RAPI-NAME-003": ([route("/v1/petTypes")], APP_HANDLER, ["GET /v1/petTypes app.pets:read_pets"]),
    "RAPI-RESP-001": (
        [route(methods=("POST",), name="create_pet")],
        APP_HANDLER,
        ["POST /v1/pets app.pets:create_pet"],
    ),
    "RAPI-RESP-002": (
        [route(methods=("DELETE",), return_annotation=type(None))],
        APP_HANDLER,
        ["DELETE /v1/pets app.pets:read_pets"],
    ),
    "RAPI-RESP-006": (
        [route(status_code=204, return_annotation=Pet)],
        APP_HANDLER,
        ["GET /v1/pets app.pets:read_pets"],
    ),
    "RAPI-RESP-011": ([route(return_annotation=Pet | None)], APP_HANDLER, ["GET /v1/pets app.pets:read_pets"]),
    "RAPI-DTO-001": ([route(response_model=PetTable)], APP_HANDLER, ["GET /v1/pets app.pets:read_pets"]),
    "RAPI-DTO-002": ([route(return_annotation=None)], APP_HANDLER, ["GET /v1/pets app.pets:read_pets"]),
    "RAPI-PAGE-001": ([route(return_annotation=list[Pet])], APP_HANDLER, ["GET /v1/pets app.pets:read_pets"]),
    "RAPI-PAGE-005": (
        [
            route(
                return_annotation=list[Pet],
                query_params=("size",),
                query_param_bounds=(ApiQueryParameterBound("size", True, False),),
            )
        ],
        APP_HANDLER,
        ["GET /v1/pets app.pets:read_pets"],
    ),
    "RAPI-VER-001": ([route("/v1/pets"), route("/pets")], APP_HANDLER, ["application"]),
    "RAPI-ERR-001": ([route()], (), ["application"]),
}

# the 0.2.0 violation strings for CASES, frozen from the code before this change
FROZEN_TEXT: dict[str, list[str]] = {
    "RAPI-DTO-001": ["app.pets:read_pets [GET /v1/pets] — returns persistence class PetTable"],
    "RAPI-DTO-002": ["app.pets:read_pets [GET /v1/pets] — no response model or return annotation"],
    "RAPI-ERR-001": [
        "No application-wide exception handler was registered in app.exception_handlers for 1 route handler(s)."
    ],
    "RAPI-MAP-001": ["app.pets:read_pets [POST GET /v1/pets] — GET combined with POST"],
    "RAPI-MAP-002": ["GET /v1/pets with matching dispatch conditions handled by app.pets:read_pets, app.pets:again"],
    "RAPI-MAP-003": ["app.pets:delete_pet [GET /v1/pets] — mutation-like name on GET"],
    "RAPI-MAP-005": ["app.pets:read_pets [GET /v1/pets/] — trailing slash"],
    "RAPI-MAP-007": ["app.pets:read_pets [DELETE /v1/pets] — request body on DELETE"],
    "RAPI-MAP-010": ["app.pets:read_pets [GET /v1/files/{rest:path}] — catch-all path parameter"],
    "RAPI-MAP-011": ["app.pets:read_pets [GET /v1/a/{a}/b/{b}/c/{c}/d/{d}] — 4 levels of collection/{id} nesting"],
    "RAPI-MAP-014": [
        "app.pets:read_pets [QUERY /v1/pets] — QUERY handler declares no request body; use GET when no request payload "
        "is needed"
    ],
    "RAPI-NAME-001": ["app.pets:read_pets [GET /v1/getPets] — verb-like path segment 'getPets'"],
    "RAPI-NAME-003": ["app.pets:read_pets [GET /v1/petTypes] — segment 'petTypes' is not lowercase kebab-case"],
    "RAPI-PAGE-001": [
        "app.pets:read_pets [GET /v1/pets] — collection response without limit/offset/page/cursor parameters"
    ],
    "RAPI-PAGE-005": [
        "app.pets:read_pets [GET /v1/pets] — unbounded page-size query parameter(s) [size] declare no Query(le=...) "
        "or equivalent upper bound"
    ],
    "RAPI-RESP-001": ["app.pets:create_pet [POST /v1/pets] — creation-like POST with the default 200 status"],
    "RAPI-RESP-002": ["app.pets:read_pets [DELETE /v1/pets] — DELETE with the default 200 status and no response body"],
    "RAPI-RESP-006": ["app.pets:read_pets [GET /v1/pets] — 204 declared with a content-capable return type"],
    "RAPI-RESP-011": ["app.pets:read_pets [GET /v1/pets] — Optional return served as 200 with a null body"],
    "RAPI-VER-001": [
        "Versioning is applied inconsistently: 1 of 2 API handler(s) have no version signal while others do."
        " Unversioned example(s): app.pets:read_pets [GET /pets]"
    ],
}

# frozen fingerprints (sha256 of rule, target, "" computed independently of the code)
FROZEN_FINGERPRINTS: dict[str, str] = {
    "RAPI-DTO-001": "rest-api:RAPI-DTO-001:29c3648c64bc2f4f",
    "RAPI-DTO-002": "rest-api:RAPI-DTO-002:4ca8549f767f5266",
    "RAPI-ERR-001": "rest-api:RAPI-ERR-001:87254157ae547365",
    "RAPI-MAP-001": "rest-api:RAPI-MAP-001:368b9fbd424fe196",
    "RAPI-MAP-002": "rest-api:RAPI-MAP-002:98f3455ef40e7396",
    "RAPI-MAP-003": "rest-api:RAPI-MAP-003:8ab7e35ec7d83aa7",
    "RAPI-MAP-005": "rest-api:RAPI-MAP-005:0571f0fc14419dc1",
    "RAPI-MAP-007": "rest-api:RAPI-MAP-007:d84547e332ffcb7e",
    "RAPI-MAP-010": "rest-api:RAPI-MAP-010:9efaa8fc6c0f72be",
    "RAPI-MAP-011": "rest-api:RAPI-MAP-011:ebe7ae3204846926",
    "RAPI-MAP-014": "rest-api:RAPI-MAP-014:91b390de25755f87",
    "RAPI-NAME-001": "rest-api:RAPI-NAME-001:96687824dfd45c71",
    "RAPI-NAME-003": "rest-api:RAPI-NAME-003:0e0bc354b50c31da",
    "RAPI-PAGE-001": "rest-api:RAPI-PAGE-001:e04d3c8b317cbb82",
    "RAPI-PAGE-005": "rest-api:RAPI-PAGE-005:1749a4a4ce2e9256",
    "RAPI-RESP-001": "rest-api:RAPI-RESP-001:40e1bd988af5aa98",
    "RAPI-RESP-002": "rest-api:RAPI-RESP-002:311078b48490c174",
    "RAPI-RESP-006": "rest-api:RAPI-RESP-006:727e9bcc02d4b9e2",
    "RAPI-RESP-011": "rest-api:RAPI-RESP-011:87454e0bf8d27120",
    "RAPI-VER-001": "rest-api:RAPI-VER-001:222e408e5ca73df7",
}


def _masker() -> Masker:
    return Masker(Exposure.MASKED, True)


def _case_findings(rule_id: str) -> list[str]:
    routes, handlers, _ = CASES[rule_id]
    found, _errored = evaluate(routes, handlers)
    return [v.target for v in found[rule_id]]


ERROR_CONTRACT_RULES = {
    "RAPI-ERR-004",
    "RAPI-ERR-005",
    "RAPI-ERR-007",
    "RAPI-ERR-008",
    "RAPI-ERR-010",
}


def test_cases_cover_every_rule():
    # Route-level and app-wide rules; error-contract rules are covered in test_rules_errors.py
    assert set(CASES) == {r.id for r in RULES if r.id not in ERROR_CONTRACT_RULES}


@pytest.mark.parametrize("rule_id", sorted(CASES))
def test_targets_per_rule(rule_id: str):
    assert _case_findings(rule_id) == CASES[rule_id][2]


@pytest.mark.parametrize("rule_id", sorted(CASES))
def test_violation_text_unchanged(rule_id: str):
    routes, handlers, _ = CASES[rule_id]
    found, _errored = evaluate(routes, handlers)
    assert [v.message for v in found[rule_id]] == FROZEN_TEXT[rule_id]
    assert violations(routes, handlers)[rule_id] == FROZEN_TEXT[rule_id]


def test_counts_never_appear_in_a_target():
    routes, handlers, _ = CASES["RAPI-VER-001"]
    found, _errored = evaluate([*routes, route("/owners")], handlers)
    assert {v.target for v in found["RAPI-VER-001"]} == {"application"}


def _model(
    routes: Sequence[ApiRouteInfo], handlers: Sequence[str] = APP_HANDLER, limitations: Sequence[str] = ()
) -> ApiModel:
    return ApiModel(tuple(routes), tuple(handlers), tuple(limitations))


def _fingerprints(rule_id: str) -> list[str]:
    routes, handlers, _ = CASES[rule_id]
    return [f.fingerprint for f in assess(_model(routes, handlers), _masker()).findings if f.rule_id == rule_id]


@pytest.mark.parametrize("rule_id", sorted(CASES))
def test_fingerprints_golden(rule_id: str):
    assert _fingerprints(rule_id) == [FROZEN_FINGERPRINTS[rule_id]] * len(CASES[rule_id][2])


def test_no_routes_is_confirmed_empty():
    # ported: RestApiScannerTests.scanWithNoControllersProducesEmptyScannedReport (usable false, coverage complete)
    run = assess(_model([]), _masker())
    assert run.evidence == {"usable": False, "coverageComplete": True, "limitations": []}
    assert run.status == "PASSED"
    assert run.findings == ()


def test_scan_with_no_usable_route_and_a_limitation_is_unknown():
    run = assess(_model([], limitations=[LIMITATION]), _masker(), fail_on="CRITICAL")
    assert run.status == "UNKNOWN"
    assert run.reason == LIMITATION


def test_partial_scan_is_partial():
    # issue 65: an app with readable routes and one opaque mount passes with a note
    run = assess(_model([route()], limitations=[LIMITATION]), _masker(), fail_on="CRITICAL")
    assert run.status == "PARTIAL"
    assert run.reason == LIMITATION


def test_rule_error_stays_unknown():
    # BootUI reports a rule that throws as a PARTIAL scan; sharpit's gate cannot tell a clean run from the rule that
    # would have found the problem, so the advisor stays UNKNOWN
    broken = route(response_model=_Lazy)
    run = assess(_model([broken]), _masker())
    assert run.status == "UNKNOWN"
    assert run.reason == "rule evaluation: required REST API evidence was unavailable."


def test_partial_scan_with_gate_finding_still_fails():
    run = assess(_model([route(), route(name="again")], limitations=[LIMITATION]), _masker())
    assert run.status == "FAILED"  # RAPI-MAP-002 is HIGH


def test_assess_masks_the_message():
    secret = route("/v1/pets/token=ghp_abcdefghijklmnopqrstuvwxyz0123456789")
    run = assess(_model([secret]), _masker())
    assert "ghp_abcdefghijklmnopqrstuvwxyz0123456789" not in str(run.to_dto())


def test_dismissed_set_marks_rule_and_fingerprint():
    routes = [route("/v1/getPets", name="read_pets"), route("/v1/getOwners", name="read_owners")]  # two NAME-001
    both = [f.fingerprint for f in assess(_model(routes), _masker()).findings if f.rule_id == "RAPI-NAME-001"]
    assert len(set(both)) == 2
    by_fingerprint = assess(_model(routes), _masker(), dismissed=both[:1])
    by_rule = assess(_model(routes), _masker(), dismissed=["RAPI-NAME-001"])
    assert [f.fingerprint for f in by_fingerprint.findings if f.dismissed] == both[:1]
    assert {f.rule_id for f in by_rule.findings if f.dismissed} == {"RAPI-NAME-001"}
    assert sum(f.dismissed for f in by_rule.findings if f.rule_id == "RAPI-NAME-001") == 2


# --- the service (single-flight, cached) -----------------------------------------------------------------------

PETS = (
    route("/v1/get", name="read_pets"),  # NAME-001 (INFO)
    route("/v1/create", name="read_owners"),  # NAME-001 (INFO)
    route("/v1/petTypes", name="read_types"),  # NAME-003 (INFO)
    route("/v1/owners/{id}", name="delete_owner"),  # MAP-003 (LOW)
)


def _service(tmp_path: Path, routes: Sequence[ApiRouteInfo] = PETS, limitations: Sequence[str] = ()) -> RestApiService:
    model = _model(routes, limitations=limitations)
    return RestApiService(lambda: model, DismissalStore(tmp_path), _masker(), SingleFlight(), max_retained=10000)


def test_assess_status_is_passed():
    assert assess(_model(PETS), _masker()).status == "PASSED"


def test_scan_counts_match_assess(tmp_path: Path):
    run = assess(_model(PETS), _masker())
    assert _service(tmp_path).scan()["violationsFound"] == len({f.rule_id for f in run.findings})


def test_panel_dto_shape_includes_exposure_inventory(tmp_path: Path):
    report = _service(tmp_path).scan()
    assert list(report) == [
        "localOnly",
        "disclaimer",
        "basePackages",
        "controllersAnalyzed",
        "handlersAnalyzed",
        "rulesEvaluated",
        "violationsFound",
        "severityCounts",
        "scan",
        "results",
        "evidence",
        "violationDetails",
        "exposure",
    ]
    assert list(report["results"][0]) == [
        "id",
        "name",
        "category",
        "severity",
        "description",
        "status",
        "violationCount",
        "sampleViolations",
        "recommendation",
        "learnMoreUrl",
        "dismissed",
        "sampleLocations",
    ]


def _page(service: RestApiService, rule_id: str, offset: int | None = None, limit: int | None = None) -> dict[str, Any]:
    """A page of the cached scan's retained violations; the scan runs on first use."""
    scan_id = service.scan()["violationDetails"]["scanId"]
    page = service.violations(rule_id, scan_id, offset, limit, 1000)
    assert "fingerprints" in page
    return page


def _result(report: dict[str, Any], rule_id: str) -> dict[str, Any]:
    return next(r for r in report["results"] if r["id"] == rule_id)


def test_retained_page_has_fingerprints(tmp_path: Path):
    service = _service(tmp_path)
    page = _page(service, "RAPI-NAME-001")
    expected = [f.fingerprint for f in assess(_model(PETS), _masker()).findings if f.rule_id == "RAPI-NAME-001"]
    assert page["fingerprints"] == expected
    assert len(page["fingerprints"]) == len(page["violations"])


def test_retained_page_fingerprints_follow_the_page_window(tmp_path: Path):
    service = _service(tmp_path)
    everything = _page(service, "RAPI-NAME-001")
    second = _page(service, "RAPI-NAME-001", 1, 1)
    assert second["fingerprints"] == everything["fingerprints"][1:2]


def test_fingerprint_dismissal_reduces_panel_count(tmp_path: Path):
    service = _service(tmp_path)
    page = _page(service, "RAPI-NAME-001")
    assert _result(service.report(), "RAPI-NAME-001")["violationCount"] == 2
    service.dismissals.add(page["fingerprints"][0])
    after = service.report()
    result = _result(after, "RAPI-NAME-001")
    assert result["violationCount"] == 1
    assert result["sampleViolations"] == [page["violations"][1]]
    assert result["dismissed"] is False
    assert {c["severity"]: c["count"] for c in after["severityCounts"]}["INFO"] == 2


def test_every_occurrence_dismissed_leaves_the_rule_restorable(tmp_path: Path):
    service = _service(tmp_path)
    for fingerprint in _page(service, "RAPI-NAME-001")["fingerprints"]:
        service.dismissals.add(fingerprint)
    result = _result(service.report(), "RAPI-NAME-001")
    assert result["dismissed"] is False
    assert result["violationCount"] == 0


def test_panel_and_report_severity_counts_equal(tmp_path: Path):
    """5.6: the panel's ``severityCounts`` and the report's agree for the same app and dismissals."""
    service = _service(tmp_path)
    service.dismissals.add(_page(service, "RAPI-NAME-001")["fingerprints"][0])
    service.dismissals.add("RAPI-NAME-003")
    run = assess(_model(PETS), _masker(), dismissed=service.dismissals.list())
    assert service.report()["severityCounts"] == severity_counts_of(run.findings)


def test_duplicate_route_violations_have_distinct_fingerprints():
    """Review finding 4: two handlers on one method and path are two findings, dismissable one at a time."""
    routes = [route("/v1/getPets"), route("/v1/getPets", name="read_pets_again")]
    found = [f.fingerprint for f in assess(_model(routes), _masker()).findings if f.rule_id == "RAPI-NAME-001"]
    assert len(found) == 2
    assert len(set(found)) == 2


@pytest.mark.parametrize(
    "limitation",
    [
        "Included router at /v1 could not be expanded.",
        "An exception handler at /v1 could not be inspected.",
        "Route /v1/pets could not be inspected (TypeError).",
        "Mounted routes at /v1 could not be inspected.",
    ],
)
def test_introspection_failure_stays_unknown(limitation: str):
    # safety model 5: sharpit failing to read the app is not the app's shape, so the gate cannot pass on it
    run = assess(_model([route()], limitations=[limitation]), _masker())
    assert (run.status, run.reason) == ("UNKNOWN", limitation)


def test_introspection_failure_beside_an_opaque_mount_names_the_failure():
    failure = "Included router at /v1 could not be expanded."
    run = assess(_model([route()], limitations=[LIMITATION, failure]), _masker())
    assert (run.status, run.reason) == ("UNKNOWN", failure)


def test_rule_error_reason_names_the_rule_error_not_the_first_limitation():
    run = assess(_model([route(response_model=_Lazy)], limitations=[LIMITATION]), _masker())
    assert (run.status, run.reason) == ("UNKNOWN", "rule evaluation: required REST API evidence was unavailable.")


# --- the comparison of two scans ---------------------------------------------------------------------------------


def _rescan(tmp_path: Path, before: ApiModel, after: ApiModel) -> dict[str, Any]:
    current = [before]
    service = RestApiService(
        lambda: current[0], DismissalStore(tmp_path), _masker(), SingleFlight(), max_retained=10000
    )
    service.scan()
    current[0] = after
    return service.scan()["violationDetails"]["changes"]


def test_an_opaque_mount_does_not_stop_the_comparison_of_the_routes_that_were_read(tmp_path: Path):
    opaque = opaque_mount_limitation("/static")
    changes = _rescan(tmp_path, _model(PETS, limitations=(opaque,)), _model(PETS[:3], limitations=(opaque,)))
    assert "RAPI-MAP-003" in [r["ruleId"] for r in changes["resolved"]]
    assert opaque in changes["notes"]


def test_an_unread_router_resolves_nothing(tmp_path: Path):
    changes = _rescan(tmp_path, _model(PETS), _model(PETS[:3], limitations=("Route /x could not be inspected.",)))
    assert changes["resolvedCount"] == 0
    assert changes["unverifiedCount"] > 0


def test_an_error_handler_whose_source_was_not_read_is_unknown(tmp_path: Path):
    info = ErrorHandlerInfo("Exception", None, "gone.module.on_error", "APP", None)
    before = ApiModel(PETS, APP_HANDLER, (), (info,))
    service = RestApiService(lambda: before, DismissalStore(tmp_path), _masker(), SingleFlight(), max_retained=10000)
    done = service._run(None)  # pyright: ignore[reportPrivateUsage]
    concluded = {rule for rule, _scope in (done.coverage or Coverage()).concluded}
    assert "RAPI-MAP-003" in concluded
    assert concluded.isdisjoint(rules_errors.CHECKS)


def _handler_rescan(tmp_path: Path, *bodies: str, others: str = "") -> dict[str, Any]:
    """The changes after an ``Exception`` handler whose source is rewritten between scans in one process."""
    package = tmp_path / "shop"
    package.mkdir()
    handlers = [ErrorHandlerInfo("Exception", None, "shop.on_error", "APP", None)]
    if others:
        handlers.append(ErrorHandlerInfo("ValueError", None, "shop.on_value", "APP", None))
    model = ApiModel(PETS, APP_HANDLER, (), tuple(handlers))
    service = RestApiService(
        lambda: model,
        DismissalStore(tmp_path / "state"),
        _masker(),
        SingleFlight(),
        max_retained=10000,
        index=lambda: build_index(package),
    )
    report: dict[str, Any] = {}
    for body in bodies:
        source = f"def on_error(request, exc):\n    return {body}\n{others}"
        (package / "__init__.py").write_text(source, encoding="utf-8")
        report = service.scan()
    return report["violationDetails"]["changes"]


def _change_of(changes: dict[str, Any], rule: str) -> tuple[int, int]:
    row = next((r for r in changes["rules"] if r["ruleId"] == rule), {"resolvedCount": 0, "unverifiedCount": 0})
    return row["resolvedCount"], row["unverifiedCount"]


@pytest.mark.parametrize(
    ("rule", "before", "after"),
    [
        (
            "RAPI-ERR-005",
            'JSONResponse({"error": "x"}, status_code=400)',
            'JSONResponse({"error": "x"}, status_code=ERROR_STATUS)',
        ),
        ("RAPI-ERR-005", 'JSONResponse({"error": "x"}, status_code=400)', 'JSONResponse({"error": "x"})'),
        ("RAPI-ERR-004", 'JSONResponse({"error": "x"})', "JSONResponse(PAYLOAD)"),
        ("RAPI-ERR-004", 'JSONResponse({"error": "x"})', 'JSONResponse({"error": "x"}, status_code=ERROR_STATUS)'),
        (
            "RAPI-ERR-007",
            'JSONResponse({"error": "x"}, status_code=429)',
            'JSONResponse({"error": "x"}, status_code=429, headers=HEADERS)',
        ),
        ("RAPI-ERR-008", 'PlainTextResponse("x", status_code=500)', "JSONResponse(PAYLOAD, status_code=500)"),
    ],
    ids=["status-built-at-runtime", "status-not-declared", "body", "status", "retry-after", "text-body"],
)
def test_an_error_handler_that_became_unreadable_resolves_nothing(tmp_path: Path, rule: str, before: str, after: str):
    assert _change_of(_handler_rescan(tmp_path, before, after), rule) == (0, 1)


@pytest.mark.parametrize(
    ("rule", "before", "after"),
    [
        ("RAPI-ERR-004", 'JSONResponse({"error": "x"})', 'JSONResponse({"error": "x"}, status_code=500)'),
        (
            "RAPI-ERR-005",
            'JSONResponse({"error": "x"}, status_code=400)',
            'JSONResponse({"error": "x"}, status_code=500)',
        ),
    ],
)
def test_a_fixed_error_handler_is_resolved_beside_a_handler_without_a_status(
    tmp_path: Path, rule: str, before: str, after: str
):
    other = 'def on_value(request, exc):\n    return JSONResponse({"error": "y"})\n'
    assert _change_of(_handler_rescan(tmp_path, before, after, others=other), rule) == (1, 0)
