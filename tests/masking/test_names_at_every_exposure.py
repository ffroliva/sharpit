"""Names are metadata: METADATA_ONLY shows them, and hides in them what MASKED hides.

A data source name holds the database of the engine's URL, which for sqlite is a file name; the other names here come
from the host as well. Each surface is read at the three exposures: FULL is the control that the value is there.
"""

from __future__ import annotations

import json
import threading
from collections.abc import Callable, Iterator
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

sa = pytest.importorskip("sqlalchemy")

from fastapi.testclient import TestClient  # noqa: E402

from fastapi import FastAPI  # noqa: E402
from sharpit import install  # noqa: E402
from sharpit.engine import sqla  # noqa: E402
from sharpit.engine.advisors.scan import mask as advisor_mask  # noqa: E402
from sharpit.engine.collectors.alembic import read_alembic_files  # noqa: E402
from sharpit.engine.collectors.insights.service import insights_service  # noqa: E402
from sharpit.engine.collectors.metrics import _name as metric_name  # noqa: E402
from sharpit.engine.collectors.threads import threads_report  # noqa: E402
from sharpit.engine.masking import MASK, Exposure, Masker  # noqa: E402

pytestmark = pytest.mark.needs_sqlalchemy

PASSWORD = "hunter2" + "Zq9"
KEY = "sk_" + "live_" + "a1B2" * 6
EXPOSURES = ("FULL", "MASKED", "METADATA_ONLY")
API = "/sharpit/api"


def _get(path: str) -> Callable[[Any, TestClient], str]:
    return lambda _handle, client: client.get(API + path).text


def _post(path: str) -> Callable[[Any, TestClient], str]:
    return lambda _handle, client: client.post(API + path, headers={"origin": "http://localhost"}).text


SURFACES: dict[str, Callable[[Any, TestClient], str]] = {
    "connection-pools": _get("/database-connection-pools/pools"),
    "health": _get("/health"),
    "sql-trace": _get("/sql-trace"),
    "alembic": _post("/alembic/refresh"),
    "database-advisor": _post("/database-advisor/scan"),
    "mysql-read": _post("/mysql/read"),
    "postgresql": _post("/postgresql/read"),
    "pool-sizing": lambda handle, _client: json.dumps(insights_service(handle.context).pool_sizing()),
}


@pytest.fixture(autouse=True)
def clean_listeners() -> Iterator[None]:
    yield
    sqla.detach_all()


def _read(surface: str, exposure: str, folder: Path) -> str:
    (folder / "alembic.ini").write_text("[alembic]\nscript_location = migrations\n", encoding="utf-8")
    (folder / "migrations" / "versions").mkdir(parents=True)
    names = (f"password={PASSWORD}", f"{KEY}.db", "orders.db", "app")
    engines = [sa.create_engine(f"sqlite:///{(folder / name).as_posix()}") for name in names]
    for engine in engines:
        with engine.connect() as conn:
            conn.exec_driver_sql("select 1")
        engine.dispose()
    api = FastAPI()
    handle = install(
        api, enabled="ON", show_banner=False, config_scan=False, engines=engines, expose_values=exposure,
        alembic_config=str(folder / "alembic.ini"),
    )  # fmt: skip
    client = TestClient(api, base_url="http://localhost", client=("127.0.0.1", 50000))
    return SURFACES[surface](handle, client)


@pytest.mark.parametrize("exposure", EXPOSURES)
@pytest.mark.parametrize("surface", SURFACES)
def test_a_secret_in_a_data_source_name_is_hidden_and_an_ordinary_name_stays(
    surface: str, exposure: str, tmp_path: Path
):
    text = _read(surface, exposure, tmp_path)
    assert "/orders.db" in text
    assert '/app"' in text or "/app:" in text or "/app " in text
    assert (PASSWORD in text) is (exposure == "FULL")
    assert (KEY in text) is (exposure == "FULL")


@pytest.mark.parametrize("exposure", EXPOSURES)
def test_two_data_sources_whose_names_are_masked_alike_stay_apart(exposure: str):
    registry = sqla.EngineRegistry(Masker(Exposure(exposure), True))
    engines = [sa.create_engine(f"sqlite:///password={PASSWORD}{n}") for n in range(2)]
    for engine in engines:
        registry.add(engine)
    assert len(set(registry.names())) == 2
    assert [registry.name_of_pool(engine.pool) for engine in engines] == registry.names()


@pytest.mark.parametrize("exposure", EXPOSURES)
def test_a_secret_in_a_thread_name_is_hidden(exposure: str, tmp_path: Path):
    handle = install(FastAPI(), enabled="ON", show_banner=False, config_scan=False, expose_values=exposure)
    done = threading.Event()
    threads = [
        threading.Thread(target=done.wait, args=(20,), name=name, daemon=True)
        for name in (f"loader password={PASSWORD}", "orders-loader")
    ]
    for thread in threads:
        thread.start()
    try:
        text = json.dumps(threads_report(handle.context, None, None, None, None))
    finally:
        done.set()
    assert "orders-loader" in text
    assert (PASSWORD in text) is (exposure == "FULL")


@pytest.mark.parametrize("exposure", EXPOSURES)
def test_a_secret_in_a_metric_name_is_hidden(exposure: str):
    ctx = SimpleNamespace(masker=Masker(Exposure(exposure), True))
    assert metric_name(ctx, "http_requests_total") == "http_requests_total"
    assert (PASSWORD in metric_name(ctx, f"jobs password={PASSWORD}")) is (exposure == "FULL")
    assert (KEY in metric_name(ctx, KEY)) is (exposure == "FULL")


@pytest.mark.parametrize("exposure", EXPOSURES)
def test_a_secret_in_the_path_of_an_unreadable_alembic_file_is_hidden_in_the_reason(exposure: str, tmp_path: Path):
    folder = tmp_path / f"password={PASSWORD}"
    folder.mkdir()
    ini = folder / "alembic.ini"
    ini.write_text("no section header\n", encoding="utf-8")
    reason = read_alembic_files(ini, Masker(Exposure(exposure), True)).reason or ""
    assert reason.startswith("Cannot read ")
    assert (PASSWORD in reason) is (exposure == "FULL")


ALEMBIC_FILES = {
    "nothing there": ({}, "No Alembic configuration: "),
    "another pyproject.toml": ({"pyproject.toml": "[tool.other]\n"}, "No Alembic configuration: "),
    "ini without a section": ({"alembic.ini": "[other]\n"}, " has no [alembic] section"),
    "ini without a location": ({"alembic.ini": "[alembic]\n"}, " sets no script_location"),
    "pyproject.toml without a location": ({"pyproject.toml": "[tool.alembic]\n"}, " sets no script_location"),
    "pyproject.toml in use": ({"pyproject.toml": "[tool.alembic]\nscript_location = '.'\n"}, "needs the config file "),
}


@pytest.mark.parametrize("exposure", EXPOSURES)
@pytest.mark.parametrize("case", ALEMBIC_FILES)
def test_a_secret_in_the_path_of_the_alembic_config_is_hidden(case: str, exposure: str, tmp_path: Path):
    files, reason = ALEMBIC_FILES[case]
    folder = tmp_path / f"password={PASSWORD}"
    folder.mkdir()
    for name, text in files.items():
        (folder / name).write_text(text, encoding="utf-8")
    app = FastAPI()
    install(
        app,
        enabled="ON",
        show_banner=False,
        config_scan=False,
        expose_values=exposure,
        alembic_config=str(folder / "alembic.ini"),
    )
    client = TestClient(app, base_url="http://localhost", client=("127.0.0.1", 50000))
    shown = client.get(API + "/alembic/migrations").text + client.get(API + "/panels").text
    assert "configPath" in shown
    assert reason in shown
    assert (PASSWORD in shown) is (exposure == "FULL")


@pytest.mark.parametrize("exposure", EXPOSURES)
def test_an_ordinary_alembic_path_stays_readable(exposure: str, tmp_path: Path):
    ini = tmp_path / "token-service" / "alembic.ini"
    files = read_alembic_files(ini, Masker(Exposure(exposure), True))
    pyproject = ini.with_name("pyproject.toml")
    assert files.config_path == str(ini)
    assert files.reason == f"No Alembic configuration: {ini} not found and no [tool.alembic] in {pyproject}"


@pytest.mark.parametrize("exposure", EXPOSURES)
def test_a_secret_in_the_text_of_an_advisor_is_hidden(exposure: str):
    masker = Masker(Exposure(exposure), True)
    assert advisor_mask(masker, "GET /orders/{id} returns 200") == "GET /orders/{id} returns 200"
    assert (PASSWORD in advisor_mask(masker, f"Table orders: password: {PASSWORD}")) is (exposure == "FULL")
    assert (KEY in advisor_mask(masker, f"GET /reset/{KEY}")) is (exposure == "FULL")


@pytest.mark.parametrize("exposure", EXPOSURES)
def test_the_token_of_the_console_is_in_no_name(exposure: str):
    token = "console-token-" + "0123456789"
    shown = Masker(Exposure(exposure), True, token).mask_text(f"db-{token}") or MASK
    assert token not in shown
