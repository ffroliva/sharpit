"""The Flask example app's test gate: a planted N+1 goes red under `pytest --sharpit`, the fixed route goes green.

Sources: mirrors ``tests/test_example_gate.py`` and ``tests/flask_gate/test_flask_gates.py``.
"""

from __future__ import annotations

import json
import xml.etree.ElementTree as ET  # parses the report this test just wrote
from pathlib import Path
from typing import Any

import pytest

pytestmark = pytest.mark.needs_sqlalchemy

pytest.importorskip("sqlalchemy")
pytest.importorskip("flask_sqlalchemy")

ROOT = Path(__file__).resolve().parent.parent

_GATE_TEST = """
import pytest
from flask.testing import FlaskClient

from examples.flask_sample.app import create_app, init_db


@pytest.fixture
def client() -> FlaskClient:
    app = create_app()
    init_db(app)
    return app.test_client()


def test_owners_list_n_plus_one(client: FlaskClient) -> None:
    assert client.get("/owners/n-plus-one").status_code == 200


def test_owners_list_fixed(client: FlaskClient) -> None:
    assert client.get("/owners").status_code == 200
"""


def _run(pytester: pytest.Pytester, monkeypatch: pytest.MonkeyPatch, *args: str) -> pytest.RunResult:
    pytester.makepyfile(test_flask_example_gate_run=_GATE_TEST)
    monkeypatch.setenv("PYTHONPATH", str(ROOT))  # the subprocess imports examples.flask_sample from the repo
    return pytester.runpytest_subprocess(
        "test_flask_example_gate_run.py",
        "--sharpit",
        "--sharpit-app=examples.flask_sample.app:create_app",
        "-q",
        "-p",
        "no:cacheprovider",
        *args,
    )


def _report(pytester: pytest.Pytester) -> dict[str, Any]:
    return json.loads((pytester.path / "sharpit-report.json").read_text(encoding="utf-8"))


def test_flask_example_planted_n_plus_one_goes_red_then_green(
    pytester: pytest.Pytester, monkeypatch: pytest.MonkeyPatch
) -> None:
    red = _run(pytester, monkeypatch, "-k", "n_plus_one", "--sharpit-junit=j.xml")
    red_report = _report(pytester)
    assert red.ret == 1
    assert red_report["status"] == "fail"
    gate_findings = [f for f in red_report["findings"] if f["ruleId"].startswith("sharpit.")]
    assert [f["ruleId"] for f in gate_findings] == ["sharpit.n-plus-one"]
    assert gate_findings[0]["testNodeId"].endswith("::test_owners_list_n_plus_one")
    assert "FROM pets WHERE" in gate_findings[0]["target"]
    junit_failures = ET.parse(pytester.path / "j.xml").getroot().iterfind(".//failure")
    assert "sharpit.n-plus-one" in {f.get("type") for f in junit_failures}

    green = _run(pytester, monkeypatch, "-k", "fixed")
    green_report = _report(pytester)
    assert green.ret == 0
    assert green_report["status"] == "pass"
    assert green_report["totals"]["unattributed"] == 0
    assert green_report["tests"][0]["findings"] == []
    assert green_report["tests"][0]["phases"]["call"]["queries"] == 2
