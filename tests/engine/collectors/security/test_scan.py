"""One security scan on the shared advisor core: statuses, messages, evidence, analysis errors and its inputs."""

from __future__ import annotations

import importlib
import itertools
import logging
import sys
from collections.abc import Callable
from dataclasses import replace
from pathlib import Path
from types import ModuleType
from typing import Any

import pytest
from fastapi.middleware.cors import CORSMiddleware
from starlette.applications import Starlette

from fastapi import FastAPI
from sharpit.engine import appsource
from sharpit.engine.advisors.retention import AdvisorViolationError
from sharpit.engine.collectors.security import Inputs, Violation, outcome, report
from sharpit.engine.collectors.security.report import SecurityService, build_inputs, view_of
from sharpit.engine.endpoints import endpoint_targets
from sharpit.fastapi.introspector import FastApiIntrospector
from sharpit.settings import load_settings

ServiceFor = Callable[[Callable[[], Inputs]], SecurityService]
InputsOf = Callable[..., Inputs]
SOURCE_RULES = 10  # password hashing (3), JWT (2), TLS (2), literal secrets, literal default secrets, weak digests
UNCONDITIONAL_RULES = sum(rule.applies is None for rule in report.RULES)  # SEC-AI-001 needs an AI route
FRAMEWORK_LOGGERS = ("fastapi", "starlette", "uvicorn", "sqlalchemy.engine")
PARTIAL_TAIL = " Unsupported or incomplete evidence remains unknown; skipped checks are not security passes."


def _violating_app() -> FastAPI:
    app = FastAPI()
    app.add_middleware(CORSMiddleware, allow_origins=["*"], allow_credentials=True)
    app.post("/items")(lambda: "created")
    return app


def test_scan_disabled_when_the_app_is_not_fastapi(service_for: ServiceFor, inputs_of: InputsOf):
    # ported: SecurityScannerTests.scanReturnsStableDisabledReportWhenNoFilterChainProxyIsAvailable
    scanned = service_for(lambda: inputs_of(Starlette())).scan()
    scan = scanned["scan"]
    assert (scan["status"], scan["message"], scan["rulesEvaluated"]) == (
        "DISABLED",
        "No FastAPI application was found to inspect.",
        0,
    )


def test_scan_message_counts_middleware_stacks(service_for: ServiceFor, inputs_of: InputsOf, tmp_path: Path):
    (tmp_path / "app.py").write_text("", encoding="utf-8")
    scanned = service_for(lambda: inputs_of(_violating_app(), tmp_path / "app.py")).scan()
    scan = scanned["scan"]
    assert (scan["status"], scan["message"]) == ("SCANNED", "Security Advisor completed against 1 middleware stack.")


def test_scan_reports_violating_rules(service_for: ServiceFor, inputs_of: InputsOf, tmp_path: Path):
    # ported: SecurityScannerTests.everyActiveRuleRoutesThroughTheFailClosedBase (every rule is evaluated)
    (tmp_path / "app.py").write_text("", encoding="utf-8")
    scanned = service_for(lambda: inputs_of(_violating_app(), tmp_path / "app.py")).scan()
    ids = [r["id"] for r in scanned["results"]]
    assert ids == ["SEC-AUTHZ-002", "SEC-CORS-002", "SEC-FAPI-001"]
    assert scanned["rulesEvaluated"] == UNCONDITIONAL_RULES


def test_missing_inventory_makes_scan_partial(service_for: ServiceFor, inputs_of: InputsOf, tmp_path: Path):
    # ported: SecurityScannerTests.missingRequiredOperationInventoryMakesScanStatusAndEvidencePartial
    (tmp_path / "app.py").write_text("", encoding="utf-8")
    app = _violating_app()

    async def legacy(scope: Any, receive: Any, send: Any) -> None:
        raise AssertionError("a mounted application was called")

    app.mount("/legacy", legacy)
    scanned = service_for(lambda: inputs_of(app, tmp_path / "app.py")).scan()
    assert (scanned["scan"]["status"], scanned["evidence"]["coverageComplete"]) == ("PARTIAL", False)
    assert scanned["scan"]["message"].endswith(PARTIAL_TAIL)


def test_rule_errors_are_analysis_errors(service_for: ServiceFor, inputs_of: InputsOf, monkeypatch: pytest.MonkeyPatch):
    # ported: SecurityScannerTests.ruleEvaluationWrapsRuntimeExceptionAsErrorResult,
    # SecurityScannerTests.analysisErrorsKeepsOnlyErrorResultsSortedById
    def boom(_inputs: Inputs) -> list[Violation]:
        raise RuntimeError("rule failed")

    broken = {"SEC-CORS-002", "SEC-AUTH-007"}
    rules = tuple(replace(r, check=boom) if r.definition.id in broken else r for r in report.RULES)
    monkeypatch.setattr(report, "RULES", rules)
    scanned = service_for(lambda: inputs_of(_violating_app())).scan()
    errors = [(r["id"], r["status"]) for r in scanned["analysisErrors"]]
    assert errors == [("SEC-AUTH-007", "ERROR"), ("SEC-CORS-002", "ERROR")]
    assert "SEC-CORS-002" not in [r["id"] for r in scanned["results"]]
    assert scanned["scan"]["status"] == "PARTIAL"


def test_unreadable_source_is_a_limitation(service_for: ServiceFor, inputs_of: InputsOf):
    # ported: SecurityScannerTests.noApplicableTargetsAndUnavailableDiscoveryNeverCompleteChecks
    reason = "the application is defined in __main__ (a script run directly): not scanned; set app_package"
    scanned = service_for(lambda: replace(inputs_of(_violating_app()), limitations=(reason,))).scan()
    assert sum(rule.needs_source for rule in report.RULES) == SOURCE_RULES
    assert scanned["rulesEvaluated"] == UNCONDITIONAL_RULES - sum(rule.needs_source for rule in report.RULES)
    assert scanned["evidence"]["limitations"] == [f"application source: {reason}"]
    assert scanned["scan"]["status"] == "PARTIAL"


def test_an_unreadable_applicability_is_evaluated_and_fails_as_an_analysis_error(
    service_for: ServiceFor, inputs_of: InputsOf, monkeypatch: pytest.MonkeyPatch
):
    # derived: SecurityScannerTests.ruleEvaluationWrapsRuntimeExceptionAsErrorResult (a rule that cannot decide fails)
    def no_answer(_inputs: Inputs) -> bool:
        raise RuntimeError("applicability failed")

    def boom(_inputs: Inputs) -> list[Violation]:
        raise RuntimeError("rule failed")

    rules = tuple(
        replace(r, applies=no_answer, check=boom) if r.definition.id == "SEC-AI-001" else r for r in report.RULES
    )
    monkeypatch.setattr(report, "RULES", rules)
    scanned = service_for(lambda: inputs_of(_violating_app())).scan()
    assert [(r["id"], r["status"]) for r in scanned["analysisErrors"]] == [("SEC-AI-001", "ERROR")]
    assert scanned["scan"]["status"] == "PARTIAL"


def _shop(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    package = tmp_path / "shop"
    package.mkdir()
    (package / "__init__.py").write_text("", encoding="utf-8")
    (package / "settings.py").write_text('import os\nKEY = os.getenv("SECRET_KEY", "dev-secret-123")\n', "utf-8")
    module = ModuleType("shop")
    module.__file__ = str(package / "__init__.py")
    monkeypatch.setitem(sys.modules, "shop", module)
    return package


def test_scan_uses_the_one_package_root_resolver(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    _shop(tmp_path, monkeypatch)
    calls: list[tuple[object, str | None]] = []
    real = appsource.resolve_package_root

    def spy(app: object, modules: Any, **kwargs: Any) -> Path | None:
        calls.append((app, kwargs.get("app_package")))
        return real(app, modules, **kwargs)

    monkeypatch.setattr(appsource, "resolve_package_root", spy)
    app = _violating_app()
    introspector = FastApiIntrospector(app)
    settings = load_settings({"app_package": "shop"}, {})
    inputs = build_inputs(introspector.security_model(), introspector.security_facts(), app, settings, {})
    assert calls == [(app, "shop")]
    assert inputs.source is not None
    assert sorted(inputs.source.modules) == ["shop", "shop.settings"]


def test_view_reads_profiles_and_levels_without_creating_loggers():
    settings = load_settings({}, {})
    loggers = logging.Logger.manager.loggerDict
    # The test creates "uvicorn" itself, so it is taken before the absent list: only view_of must create none.
    uvicorn = logging.getLogger("uvicorn")
    absent = [name for name in FRAMEWORK_LOGGERS if name not in loggers]
    level = uvicorn.level
    uvicorn.setLevel(logging.DEBUG)
    try:
        production = view_of(settings, {"APP_ENV": "prod"})
        development = view_of(settings, {"APP_ENV": "dev"})
    finally:
        uvicorn.setLevel(level)
    assert (production.production, development.production) == (True, False)
    assert "uvicorn" in production.debug_loggers
    assert [name for name in absent if name in loggers] == []


def test_view_of_ignores_inherited_debug_level_without_creating_loggers(monkeypatch: pytest.MonkeyPatch):
    # adapted from: SecurityRulesTests.securityDebugLoggingFiresForDebugLevelInProduction
    settings = load_settings({}, {})
    loggers = logging.Logger.manager.loggerDict
    parent = logging.getLogger("sqlalchemy")
    child_absent = "sqlalchemy.engine" not in loggers
    child = logging.getLogger("sqlalchemy.engine")
    parent_level = parent.level
    child_level = child.level
    absent = [name for name in FRAMEWORK_LOGGERS if name not in loggers]
    parent.setLevel(logging.DEBUG)
    child.setLevel(logging.NOTSET)
    try:

        def forbid_get_logger(*_args: Any, **_kwargs: Any) -> Any:
            raise AssertionError("view_of must not call logging.getLogger")

        def forbid_set_level(*_args: Any, **_kwargs: Any) -> Any:
            raise AssertionError("view_of must not call setLevel")

        monkeypatch.setattr(logging, "getLogger", forbid_get_logger)
        monkeypatch.setattr(logging.Logger, "setLevel", forbid_set_level)
        production = view_of(settings, {"APP_ENV": "prod"})
        assert "sqlalchemy.engine" not in production.debug_loggers
        assert [name for name in absent if name in loggers] == []
    finally:
        monkeypatch.undo()
        child.setLevel(child_level)
        parent.setLevel(parent_level)
        if child_absent:
            loggers.pop("sqlalchemy.engine", None)


def test_view_of_ignores_inherited_debug_when_child_logger_not_registered(monkeypatch: pytest.MonkeyPatch):
    settings = load_settings({}, {})
    loggers = logging.Logger.manager.loggerDict
    parent = logging.getLogger("sqlalchemy")
    saved_child = loggers.pop("sqlalchemy.engine", None)
    parent_level = parent.level
    parent.setLevel(logging.DEBUG)
    try:
        monkeypatch.setattr(
            logging, "getLogger", lambda *_a, **_kw: (_ for _ in ()).throw(AssertionError("must not call getLogger"))
        )
        production = view_of(settings, {"APP_ENV": "prod"})
        assert "sqlalchemy.engine" not in production.debug_loggers
        assert "sqlalchemy.engine" not in loggers
    finally:
        monkeypatch.undo()
        parent.setLevel(parent_level)
        if saved_child is not None:
            loggers["sqlalchemy.engine"] = saved_child


def test_positional_cors_options_bind_defaults_and_report_readable_findings(
    service_for: ServiceFor, inputs_of: InputsOf, tmp_path: Path
):
    # adapted from: SecurityRulesTests.corsWildcardOriginRuleIsSkippedWhenOnlyACustomCorsSourceIsPresent
    from sharpit.engine.collectors.security.report import scan_evaluation

    (tmp_path / "app.py").write_text("", encoding="utf-8")
    app = FastAPI()
    app.add_middleware(CORSMiddleware, ["*"])
    app.get("/items")(lambda: "items")
    inputs = inputs_of(app, tmp_path / "app.py")
    evaluation = scan_evaluation(inputs)
    assert "SEC-CORS-001" in evaluation.evaluated
    assert "SEC-CORS-001" not in evaluation.skipped
    assert any(item.rule_id == "SEC-CORS-001" for item in evaluation.findings)
    assert "CORSMiddleware options passed positionally were not read." not in evaluation.evidence["limitations"]
    assert evaluation.status == "SCANNED"
    assert evaluation.evidence["coverageComplete"] is True

    scanned = service_for(lambda: inputs).scan()
    assert scanned["scan"]["status"] == "SCANNED"
    assert scanned["rulesEvaluated"] == UNCONDITIONAL_RULES


def test_skipped_rule_in_later_scan_does_not_close_earlier_retained_finding(
    service_for: ServiceFor, inputs_of: InputsOf, tmp_path: Path
):
    (tmp_path / "app.py").write_text("", encoding="utf-8")

    def make_app(*args: Any, **kwargs: Any) -> FastAPI:
        app = FastAPI()
        app.add_middleware(CORSMiddleware, *args, **kwargs)
        app.get("/items")(lambda: "items")
        return app

    current = [make_app(allow_origins=["*"])]
    service = service_for(lambda: inputs_of(current[0], tmp_path / "app.py"))

    scan1 = service.scan()
    scan1_id = scan1["violationDetails"]["scanId"]
    assert "SEC-CORS-001" in [r["id"] for r in scan1["results"]]
    page1 = service.violations("SEC-CORS-001", scan1_id, None, None)
    assert page1["violationCount"] == 1

    # The positional wildcard and its constructor defaults are readable, so the finding remains current.
    current[0] = make_app(["*"])
    scan2 = service.scan()
    scan2_id = scan2["violationDetails"]["scanId"]
    assert "SEC-CORS-001" in [r["id"] for r in scan2["results"]]
    try:
        page2 = service.violations("SEC-CORS-001", scan2_id, None, None)
    except AdvisorViolationError:
        page2 = None
    assert page2 is not None
    assert page2["violationCount"] == 1
    assert page2["violations"] == page1["violations"]
    assert scan2["violationDetails"]["total"] >= 1

    # Third scan: explicit safe origins evaluate clean and close the retained finding.
    current[0] = make_app(allow_origins=["https://app.example"])
    scan3 = service.scan()
    scan3_id = scan3["violationDetails"]["scanId"]
    with pytest.raises(AdvisorViolationError) as closed:
        service.violations("SEC-CORS-001", scan3_id, None, None)
    assert closed.value.status == 404


def _cors_app(origin: str) -> FastAPI:
    app = FastAPI()
    app.add_middleware(CORSMiddleware, allow_origins=[origin])
    app.get("/items")(lambda: "items")
    return app


def test_unread_source_blocks_only_the_rules_that_read_it(
    service_for: ServiceFor, inputs_of: InputsOf, tmp_path: Path
) -> None:
    source = tmp_path / "pkg"
    source.mkdir()
    (source / "a.py").write_text("import requests\nrequests.get('https://x', verify=False)\n", encoding="utf-8")
    current = [_cors_app("*")]
    service = service_for(lambda: inputs_of(current[0], source))
    service.scan()
    (source / "a.py").write_text("def broken(:\n", encoding="utf-8")
    current[0] = _cors_app("https://app.example")

    changes = service.scan()["violationDetails"]["changes"]
    assert [r["ruleId"] for r in changes["resolved"]] == ["SEC-CORS-001"]
    assert changes["unverifiedCount"] == 1
    assert changes["complete"] is False


def test_an_unread_model_resolves_nothing(service_for: ServiceFor, inputs_of: InputsOf, tmp_path: Path) -> None:
    (tmp_path / "app.py").write_text("", encoding="utf-8")
    current = [inputs_of(_cors_app("*"), tmp_path / "app.py")]
    service = service_for(lambda: current[0])
    service.scan()
    fixed = inputs_of(_cors_app("https://app.example"), tmp_path / "app.py")
    current[0] = replace(fixed, model=replace(fixed.model, limitations=("Mount /x could not be read.",)))
    changes = service.scan()["violationDetails"]["changes"]
    assert (changes["resolvedCount"], changes["unverifiedCount"]) == (0, 1)


def test_the_standing_websocket_limitation_does_not_stop_a_comparison(
    service_for: ServiceFor, inputs_of: InputsOf, tmp_path: Path
) -> None:
    (tmp_path / "app.py").write_text("", encoding="utf-8")
    current = ["*"]

    def read() -> Inputs:
        found = inputs_of(_cors_app(current[0]), tmp_path / "app.py")
        return replace(found, facts=replace(found.facts, websocket_routes_present=True))

    service = service_for(read)
    service.scan()
    current[0] = "https://app.example"
    changes = service.scan()["violationDetails"]["changes"]
    assert [r["ruleId"] for r in changes["resolved"]] == ["SEC-CORS-001"]


def test_a_rule_that_reports_beside_an_unknown_resolves_nothing(
    service_for: ServiceFor, inputs_of: InputsOf, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    (tmp_path / "app.py").write_text("", encoding="utf-8")
    found = [[Violation("GET /a", "a"), Violation("GET /b", "b")]]
    unknown = [False]
    rule = replace(report.RULES[0], check=lambda _i: outcome(found[0], unknown[0], "unread"), needs_source=False)
    monkeypatch.setattr(report, "RULES", (replace(rule, applies=None),))
    service = service_for(lambda: inputs_of(_cors_app("*"), tmp_path / "app.py"))
    service.scan()
    found[0], unknown[0] = [Violation("GET /a", "a")], True
    changes = service.scan()["violationDetails"]["changes"]
    assert (changes["resolvedCount"], changes["unverifiedCount"], changes["unchangedCount"]) == (0, 1, 1)


async def _opaque(_scope: Any, _receive: Any, _send: Any) -> None:
    """A mounted ASGI application whose routes cannot be read."""


def test_an_opaque_mount_does_not_stop_the_comparison_of_the_middleware_rules(
    service_for: ServiceFor, inputs_of: InputsOf, tmp_path: Path
) -> None:
    (tmp_path / "app.py").write_text("", encoding="utf-8")
    current = ["*"]

    def read() -> Inputs:
        app = _cors_app(current[0])
        app.mount("/legacy", _opaque)
        return inputs_of(app, tmp_path / "app.py")

    service = service_for(read)
    service.scan()
    current[0] = "https://app.example"
    changes = service.scan()["violationDetails"]["changes"]
    assert [r["ruleId"] for r in changes["resolved"]] == ["SEC-CORS-001"]
    assert changes["complete"] is False


def test_a_mount_that_became_opaque_resolves_no_finding_of_its_middleware(
    service_for: ServiceFor, inputs_of: InputsOf, tmp_path: Path
) -> None:
    (tmp_path / "app.py").write_text("", encoding="utf-8")
    mounted: list[Any] = [_cors_app("*"), _opaque]

    def read() -> Inputs:
        app = _cors_app("https://app.example")
        app.mount("/legacy", mounted.pop(0))
        return inputs_of(app, tmp_path / "app.py")

    service = service_for(read)
    assert "SEC-CORS-001" in [r["id"] for r in service.scan()["results"]]
    changes = service.scan()["violationDetails"]["changes"]
    assert "SEC-CORS-001" not in [r["ruleId"] for r in changes["resolved"]]
    assert changes["unverifiedCount"] >= 1


def test_a_scan_that_read_no_model_keeps_the_earlier_baseline(
    service_for: ServiceFor, inputs_of: InputsOf, tmp_path: Path
) -> None:
    (tmp_path / "app.py").write_text("", encoding="utf-8")
    (tmp_path / "pyproject.toml").write_text("[project]\nname = 'shop'\n", encoding="utf-8")
    before, after = (
        replace(inputs_of(_cors_app(origin), tmp_path / "app.py"), project_root=tmp_path)
        for origin in ("*", "https://app.example")
    )
    unread = replace(after, model=replace(after.model, limitations=("Mount /x could not be read.",)))
    scans = [before, unread, after]
    service = service_for(lambda: scans.pop(0))
    changes = [service.scan() for _ in range(3)][-1]["violationDetails"]["changes"]
    assert "SEC-CORS-001" in [r["ruleId"] for r in changes["resolved"]]


_SEC_LAUNCHER_COUNTER = itertools.count()
_LAUNCHER_LIMITATION = "Base package taken from the launcher module; set SHARPIT_APP_PACKAGE."


def test_security_scan_reports_launcher_base_package_limitation(
    service_for: ServiceFor, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    seq = next(_SEC_LAUNCHER_COUNTER)
    pkg_name = f"sec_launcher_pkg_{seq}"
    launcher_name = f"c_sec_{seq}"
    pkg = tmp_path / pkg_name
    pkg.mkdir(parents=True)
    (pkg / "__init__.py").write_text("", encoding="utf-8")
    (pkg / "web.py").write_text(
        "from fastapi import FastAPI\n"
        "def build() -> FastAPI:\n"
        "    app = FastAPI()\n"
        "    @app.get('/hello')\n"
        "    def hello() -> dict[str, bool]:\n"
        "        return {'ok': True}\n"
        "    return app\n",
        encoding="utf-8",
    )
    (tmp_path / f"{launcher_name}.py").write_text(
        f"from {pkg_name}.web import build\napp = build()\n",
        encoding="utf-8",
    )
    monkeypatch.syspath_prepend(str(tmp_path))
    importlib.invalidate_caches()
    launcher_mod = importlib.import_module(launcher_name)
    try:
        introspector = FastApiIntrospector(launcher_mod.app)
        inputs = build_inputs(
            introspector.security_model(),
            introspector.security_facts(),
            launcher_mod.app,
            load_settings({}, {}),
            endpoints=endpoint_targets(introspector),
        )
        scanned = service_for(lambda: inputs).scan()
    finally:
        for key in [k for k in sys.modules if k in (launcher_name, pkg_name) or k.startswith(f"{pkg_name}.")]:
            sys.modules.pop(key, None)

    assert scanned["evidence"]["coverageComplete"] is False
    assert any(_LAUNCHER_LIMITATION in item for item in scanned["evidence"]["limitations"])
    assert scanned["scan"]["status"] == "PARTIAL"


def test_security_scan_clears_launcher_limitation_when_app_package_is_set(
    service_for: ServiceFor, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    seq = next(_SEC_LAUNCHER_COUNTER)
    pkg_name = f"sec_launcher_pkg_{seq}"
    launcher_name = f"c_sec_{seq}"
    pkg = tmp_path / pkg_name
    pkg.mkdir(parents=True)
    (pkg / "__init__.py").write_text("", encoding="utf-8")
    (pkg / "web.py").write_text(
        "from fastapi import FastAPI\n"
        "def build() -> FastAPI:\n"
        "    app = FastAPI()\n"
        "    @app.get('/hello')\n"
        "    def hello() -> dict[str, bool]:\n"
        "        return {'ok': True}\n"
        "    return app\n",
        encoding="utf-8",
    )
    (tmp_path / f"{launcher_name}.py").write_text(
        f"from {pkg_name}.web import build\napp = build()\n",
        encoding="utf-8",
    )
    monkeypatch.syspath_prepend(str(tmp_path))
    importlib.invalidate_caches()
    launcher_mod = importlib.import_module(launcher_name)
    try:
        introspector = FastApiIntrospector(launcher_mod.app)
        inputs = build_inputs(
            introspector.security_model(),
            introspector.security_facts(),
            launcher_mod.app,
            load_settings({"app_package": pkg_name}, {}),
        )
        scanned = service_for(lambda: inputs).scan()
    finally:
        for key in [k for k in sys.modules if k in (launcher_name, pkg_name) or k.startswith(f"{pkg_name}.")]:
            sys.modules.pop(key, None)

    assert scanned["evidence"]["coverageComplete"] is True
    assert scanned["evidence"]["limitations"] == []
    assert scanned["scan"]["status"] == "SCANNED"
