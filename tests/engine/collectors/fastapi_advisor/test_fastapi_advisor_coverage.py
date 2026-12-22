"""Which FastAPI rules a scan concluded, so that the scan comparison never calls an unread finding fixed."""

from __future__ import annotations

from pathlib import Path

from fastapi import FastAPI
from sharpit.engine.advisors.changes import Coverage
from sharpit.engine.advisors.scan import Evaluation
from sharpit.engine.collectors.fastapi_advisor import rules_app, rules_async, rules_models
from sharpit.engine.collectors.fastapi_advisor.handlers import Endpoint
from sharpit.engine.collectors.fastapi_advisor.report import RULES, evaluate

from .support import load_app

APP_RULES = {rules_app.DEBUG.id, rules_app.DEFAULT_TITLE.id}
SOURCE = "def read():\n    return 1\n"


def _concluded(done: Evaluation) -> set[str]:
    return {rule for rule, _scope in (done.coverage or Coverage()).concluded}


def test_a_scan_that_read_everything_concludes_every_rule(tmp_path: Path) -> None:
    names, _, index = load_app(tmp_path, SOURCE)
    done = evaluate(FastAPI(), [Endpoint("GET /a", names["read"])], index)
    assert _concluded(done) == {rule.id for rule in RULES}


def test_a_skipped_handler_leaves_only_the_handler_rules_open(tmp_path: Path) -> None:
    names, _, index = load_app(tmp_path, SOURCE)
    done = evaluate(FastAPI(), [Endpoint("GET /a", names["read"]), Endpoint("GET /b", object())], index)
    assert _concluded(done) == APP_RULES | {
        rules_async.HTTP_TIMEOUT.id,
        rules_models.PYDANTIC_V1.id,
        rules_app.ON_EVENT.id,
    }


def test_unread_source_concludes_only_the_rules_on_the_app_object(tmp_path: Path) -> None:
    names, root, _ = load_app(tmp_path, SOURCE)
    (root / "broken.py").write_text("def broken(:\n", encoding="utf-8")
    _, _, index = load_app(tmp_path, SOURCE)
    endpoints = [Endpoint("GET /a", names["read"])]
    assert _concluded(evaluate(FastAPI(), endpoints, index)) == APP_RULES
    assert _concluded(evaluate(FastAPI(), endpoints, None, ["no package"])) == APP_RULES
