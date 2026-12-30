"""Tests for the architecture advisor report shape and golden parity (spec §5.5)."""

from __future__ import annotations

import importlib
import itertools
import sys
import types
from pathlib import Path
from typing import Any

import pytest
from tests.golden import assert_enum_values, assert_parity

from sharpit.engine.advisors.dismissals import DismissalStore
from sharpit.engine.collectors.architecture.report import ArchitectureService, scan_application
from sharpit.engine.endpoints import endpoint_targets
from sharpit.engine.masking import Exposure, Masker
from sharpit.engine.singleflight import SingleFlight
from sharpit.fastapi.introspector import FastApiIntrospector


def test_report_golden_parity(tmp_path: Path) -> None:
    # ported: ArchitectureScannerTests.initialReportIsNotScanned
    service = ArchitectureService(
        base_packages=lambda: ["com.ffroliva.tinyledger"],
        dismissals=DismissalStore(tmp_path),
        masker=Masker(Exposure.MASKED, True),
        single_flight=SingleFlight(),
        max_retained=1000,
    )
    report = service.report()
    assert_parity("architecture", "captured", report)
    assert_enum_values("architecture", "captured", report)


def test_post_scan_golden_parity(tmp_path: Path) -> None:
    # ported: ArchitectureScannerTests.scanRefreshesCachedReportAndAppliesDismissals
    path = Path("tests/fixtures/bootui/2.2.0/architecture/scanned.captured.json")
    if not path.is_file():
        pytest.skip("post-scan golden absent")
    service = ArchitectureService(
        base_packages=lambda: ["com.ffroliva.tinyledger"],
        dismissals=DismissalStore(tmp_path),
        masker=Masker(Exposure.MASKED, True),
        single_flight=SingleFlight(),
        max_retained=1000,
    )
    report = service.scan()
    assert_parity("architecture", "scanned.captured", report)
    assert_enum_values("architecture", "scanned.captured", report)


def test_post_scan_golden_parity_on_fixture_app(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    # ported: ArchitectureScannerTests.scanRefreshesCachedReportAndAppliesDismissals (review fix 8: a real scan)
    import sys  # noqa: PLC0415
    import types  # noqa: PLC0415

    from sharpit.engine.collectors.architecture.report import scan_application  # noqa: PLC0415

    pkg = tmp_path / "arch_golden_app"
    pkg.mkdir()
    (pkg / "__init__.py").write_text("", encoding="utf-8")
    (pkg / "a.py").write_text("import arch_golden_app.b\n", encoding="utf-8")
    (pkg / "b.py").write_text("import arch_golden_app.a\n", encoding="utf-8")
    module = types.ModuleType("arch_golden_app")
    module.__file__ = str(pkg / "__init__.py")
    module.__path__ = [str(pkg)]
    monkeypatch.setitem(sys.modules, "arch_golden_app", module)
    service = ArchitectureService(
        base_packages=lambda: [],
        dismissals=DismissalStore(tmp_path / "state"),
        masker=Masker(Exposure.MASKED, True),
        single_flight=SingleFlight(),
        max_retained=1000,
        run_scan=lambda _request: scan_application(None, "arch_golden_app"),
    )

    report = service.scan()
    violated = [r for r in report["results"] if r["violationCount"]]
    assert report["scan"]["status"] == "SCANNED"
    assert "ARCH-PKG-001" in [r["id"] for r in violated]
    page = service.violations("ARCH-PKG-001", report["violationDetails"]["scanId"], 0, 100, 1000)
    assert page["page"]["total"] == 1

    goldens = Path(__file__).resolve().parents[3] / "fixtures" / "bootui" / "2.2.0" / "architecture"
    if (goldens / "scanned.captured.json").is_file():
        assert_parity("architecture", "scanned.captured", report)
        assert_enum_values("architecture", "scanned.captured", report)
    if (goldens / "violations.captured.json").is_file():
        assert_parity("architecture", "violations.captured", page)
    if not ((goldens / "scanned.captured.json").is_file() and (goldens / "violations.captured.json").is_file()):
        pytest.skip("post-scan golden absent")


def test_report_speaks_sharpit_not_bootui(tmp_path: Path) -> None:
    service = ArchitectureService(
        base_packages=lambda: ["pkg"],
        dismissals=DismissalStore(tmp_path),
        masker=Masker(Exposure.MASKED, True),
        single_flight=SingleFlight(),
        max_retained=1000,
    )
    scan = service.report()["scan"]
    assert scan["analyzer"] == "sharpit architecture hygiene"
    assert "bootui" not in scan["message"].lower()
    assert "sharpit architecture scan" in scan["message"]


def _scan_package(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    name: str,
    files: dict[str, str],
) -> dict[str, Any]:
    pkg = tmp_path / name
    pkg.mkdir(parents=True, exist_ok=True)
    for rel_path, content in files.items():
        path = pkg / rel_path
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(content, encoding="utf-8")
    module = types.ModuleType(name)
    module.__path__ = [str(pkg)]
    if (pkg / "__init__.py").is_file():
        module.__file__ = str(pkg / "__init__.py")
    monkeypatch.setitem(sys.modules, name, module)
    service = ArchitectureService(
        base_packages=lambda: [name],
        dismissals=DismissalStore(tmp_path / f"{name}_state"),
        masker=Masker(Exposure.MASKED, True),
        single_flight=SingleFlight(),
        max_retained=1000,
        run_scan=lambda _request: scan_application(None, name),
    )
    return service.scan()


# ported: ArchitectureTestOutputIsolationTests.recognizedTestOutputsDoNotAddFindingsOrApplicationClasses
def test_recognized_test_modules_do_not_add_findings_or_application_classes(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    prod = "import sys\n\ndef run() -> None:\n    print('main')\n    sys.exit(0)\n"
    test_src = "import sys\n\ndef run_test() -> None:\n    print('test')\n    sys.exit(0)\n"
    report = _scan_package(
        tmp_path,
        monkeypatch,
        "isolated_recognized",
        {
            "main_exit.py": prod,
            "tests/test_x.py": test_src,
            "test/exit_test.py": test_src,
            "testing/helper.py": test_src,
            "conftest.py": test_src,
            "test_inline.py": test_src,
            "inline_test.py": test_src,
        },
    )

    assert report["classesAnalyzed"] == 1
    code_001 = next(r for r in report["results"] if r["id"] == "ARCH-CODE-001")
    code_006 = next(r for r in report["results"] if r["id"] == "ARCH-CODE-006")
    assert code_001["violationCount"] == 1
    assert "isolated_recognized.main_exit" in code_001["sampleViolations"][0]
    assert "test_x" not in code_001["sampleViolations"][0]
    assert "conftest" not in code_001["sampleViolations"][0]
    assert code_006["violationCount"] == 1
    assert "isolated_recognized.main_exit" in code_006["sampleViolations"][0]
    assert report["evidence"]["usable"] is True
    assert report["analysisErrors"] == []


# ported: ArchitectureTestOutputIsolationTests.aTestOnlyImportIsCompleteEmptyButNotUsableApplicationEvidence
def test_test_only_package_is_complete_empty_but_not_usable_application_evidence(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    report = _scan_package(
        tmp_path,
        monkeypatch,
        "isolated_empty",
        {
            "tests/test_exit.py": "import sys\n\ndef test_run() -> None:\n    sys.exit(0)\n",
            "conftest.py": "print('conftest')\n",
        },
    )

    assert report["scan"]["status"] == "SCANNED"
    assert report["classesAnalyzed"] == 0
    assert report["rulesEvaluated"] == 0
    assert report["results"] == []
    assert report["evidence"]["usable"] is False
    assert report["evidence"]["coverageComplete"] is True


# ported: ArchitectureTestOutputIsolationTests.testOnlyPackageBackEdgesDisappearButRealProductionCyclesRemain
def test_test_only_package_back_edges_disappear_but_real_production_cycles_remain(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    for production_back_edge in (False, True):
        pkg_name = f"isolated_cycle_{int(production_back_edge)}"
        files: dict[str, str] = {
            "first/__init__.py": f"import {pkg_name}.second\n",
            "second/__init__.py": f"import {pkg_name}.first\n" if production_back_edge else "VALUE = 1\n",
        }
        if not production_back_edge:
            files["second/test_edge.py"] = f"import {pkg_name}.first\n"
            files["tests/test_cycle.py"] = f"import {pkg_name}.first\n"
        report = _scan_package(tmp_path, monkeypatch, pkg_name, files)

        assert report["classesAnalyzed"] == 2
        assert any(r["id"] == "ARCH-PKG-001" for r in report["results"]) is production_back_edge
        assert report["evidence"]["usable"] is True


# ported: ArchitectureTestOutputIsolationTests.realProductionDependenciesOnInternalTestTargetsAreNotWaived
def test_real_production_dependencies_on_internal_test_targets_are_not_waived(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    report = _scan_package(
        tmp_path,
        monkeypatch,
        "isolated_internal",
        {
            "two/internal/test_fixture.py": "SECRET = 1\n",
            "one/__init__.py": "",
            "one/client.py": "import isolated_internal.two.internal.test_fixture\n",
        },
    )

    assert report["classesAnalyzed"] == 2
    mod_001 = [r for r in report["results"] if r["id"] == "ARCH-MOD-001"]
    assert len(mod_001) == 1
    assert mod_001[0]["violationCount"] > 0
    assert any("two.internal" in v for v in mod_001[0]["sampleViolations"])


_ARCH_LAUNCHER_COUNTER = itertools.count()
_LAUNCHER_LIMITATION = "Base package taken from the launcher module; set SHARPIT_APP_PACKAGE."


def test_architecture_scan_reports_launcher_base_package_limitation(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    seq = next(_ARCH_LAUNCHER_COUNTER)
    pkg_name = f"arch_launcher_pkg_{seq}"
    launcher_name = f"c_arch_{seq}"
    pkg = tmp_path / pkg_name
    pkg.mkdir(parents=True)
    (pkg / "__init__.py").write_text("", encoding="utf-8")
    (pkg / "services.py").write_text(
        "class OrderService:\n    pass\nclass OrderRepo:\n    pass\nclass BillingService:\n    pass\n",
        encoding="utf-8",
    )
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
        f"from {pkg_name}.web import build\nclass LauncherMarker:\n    pass\napp = build()\n",
        encoding="utf-8",
    )
    monkeypatch.syspath_prepend(str(tmp_path))
    importlib.invalidate_caches()
    launcher_mod = importlib.import_module(launcher_name)
    try:
        service = ArchitectureService(
            base_packages=lambda: [],
            dismissals=DismissalStore(tmp_path / "state"),
            masker=Masker(Exposure.MASKED, True),
            single_flight=SingleFlight(),
            max_retained=1000,
            run_scan=lambda _request: scan_application(
                launcher_mod.app, endpoints=endpoint_targets(FastApiIntrospector(launcher_mod.app))
            ),
        )
        report = service.scan()
    finally:
        for key in [k for k in sys.modules if k in (launcher_name, pkg_name) or k.startswith(f"{pkg_name}.")]:
            sys.modules.pop(key, None)

    assert report["basePackages"] == [launcher_name]
    assert report["evidence"]["coverageComplete"] is False
    assert _LAUNCHER_LIMITATION in report["evidence"]["limitations"]
    assert report["scan"]["status"] == "PARTIAL"


def test_architecture_scan_clears_launcher_limitation_when_app_package_is_set(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    seq = next(_ARCH_LAUNCHER_COUNTER)
    pkg_name = f"arch_launcher_pkg_{seq}"
    launcher_name = f"c_arch_{seq}"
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
        service = ArchitectureService(
            base_packages=lambda: [],
            dismissals=DismissalStore(tmp_path / "state"),
            masker=Masker(Exposure.MASKED, True),
            single_flight=SingleFlight(),
            max_retained=1000,
            run_scan=lambda _request: scan_application(launcher_mod.app, app_package=pkg_name),
        )
        report = service.scan()
    finally:
        for key in [k for k in sys.modules if k in (launcher_name, pkg_name) or k.startswith(f"{pkg_name}.")]:
            sys.modules.pop(key, None)

    assert report["basePackages"] == [pkg_name]
    assert report["evidence"]["coverageComplete"] is True
    assert report["evidence"]["limitations"] == []
    assert report["scan"]["status"] == "SCANNED"
