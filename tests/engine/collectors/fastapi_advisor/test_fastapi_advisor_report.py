"""The fastapi advisor report against the BootUI 2.2.0 ``spring`` goldens (WAVE-B §1, §7; spec §5 post-scan parity)."""

from __future__ import annotations

import importlib
import itertools
import sys
from pathlib import Path

import pytest
from starlette.applications import Starlette

from golden import ROOT, assert_enum_values, assert_parity
from sharpit.engine.advisors.dismissals import DismissalStore
from sharpit.engine.advisors.findings import Finding
from sharpit.engine.advisors.report import evidence
from sharpit.engine.advisors.scan import Evaluation
from sharpit.engine.collectors.fastapi_advisor.report import RULES, FastapiAdvisor, scan_app
from sharpit.engine.masking import Exposure, Masker
from sharpit.engine.singleflight import SingleFlight
from sharpit.fastapi.introspector import FastApiIntrospector
from sharpit.settings import SharpitSettings

MASKER = Masker(Exposure.MASKED, True)


def _advisor(tmp_path: Path, done: Evaluation | None = None) -> FastapiAdvisor:
    evaluation = done or Evaluation("SCANNED", "done", (), (), evidence(True, True, []), {})
    return FastapiAdvisor(
        lambda _request: evaluation, DismissalStore(tmp_path), MASKER, SingleFlight(), max_retained=10000
    )


def test_report_golden_parity(tmp_path: Path) -> None:
    # ported: SpringScannerTests.initialReportIsNotScanned
    report = _advisor(tmp_path).report()
    assert report["scan"]["status"] == "NOT_SCANNED"
    assert_parity("fastapi", "captured", report)
    assert_enum_values("fastapi", "captured", report)


def _scanned(tmp_path: Path) -> FastapiAdvisor:
    rule = RULES[0]
    finding = Finding(rule.id, "fastapi", rule.severity, "app.main:handler", "GET /a (app.main:handler): line 3")
    done = Evaluation(
        "SCANNED",
        "FastAPI Advisor completed against 1 route handler(s).",
        tuple(r.id for r in RULES),
        (finding,),
        evidence(True, True, []),
        {"inspected": ["Routes: 1; source parsed, never executed."], "components": 1},
    )
    return _advisor(tmp_path, done)


def test_post_scan_golden_parity(tmp_path: Path) -> None:
    folder = ROOT / "fastapi"
    if not (folder / "scanned.captured.json").is_file() or not (folder / "violations.captured.json").is_file():
        pytest.skip("post-scan golden absent")
    advisor = _scanned(tmp_path)
    scanned = advisor.scan()
    assert_parity("fastapi", "scanned.captured", scanned)
    assert_enum_values("fastapi", "scanned.captured", scanned)
    page = advisor.violations(RULES[0].id, scanned["violationDetails"]["scanId"], 0, 10)
    assert_parity("fastapi", "violations.captured", page)


def test_scan_app_does_not_evaluate_rules_for_starlette_app() -> None:
    done = scan_app(FastApiIntrospector(Starlette()), SharpitSettings())
    assert done.status == "DISABLED"
    assert done.evaluated == ()
    assert done.evidence["coverageComplete"] is False
    assert any("not a FastAPI" in note for note in done.evidence["limitations"])


_FASTAPI_LAUNCHER_COUNTER = itertools.count()
_LAUNCHER_LIMITATION = "Base package taken from the launcher module; set SHARPIT_APP_PACKAGE."


def test_fastapi_scan_reports_launcher_base_package_limitation(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    seq = next(_FASTAPI_LAUNCHER_COUNTER)
    pkg_name = f"fastapi_launcher_pkg_{seq}"
    launcher_name = f"c_fapi_{seq}"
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
        done = scan_app(FastApiIntrospector(launcher_mod.app), SharpitSettings())
    finally:
        for key in [k for k in sys.modules if k in (launcher_name, pkg_name) or k.startswith(f"{pkg_name}.")]:
            sys.modules.pop(key, None)

    assert done.evidence["coverageComplete"] is False
    assert _LAUNCHER_LIMITATION in done.evidence["limitations"]


def test_fastapi_scan_clears_launcher_limitation_when_app_package_is_set(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    seq = next(_FASTAPI_LAUNCHER_COUNTER)
    pkg_name = f"fastapi_launcher_pkg_{seq}"
    launcher_name = f"c_fapi_{seq}"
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
        done = scan_app(FastApiIntrospector(launcher_mod.app), SharpitSettings(app_package=pkg_name))
    finally:
        for key in [k for k in sys.modules if k in (launcher_name, pkg_name) or k.startswith(f"{pkg_name}.")]:
            sys.modules.pop(key, None)

    assert done.evidence["coverageComplete"] is True
    assert done.evidence["limitations"] == []
