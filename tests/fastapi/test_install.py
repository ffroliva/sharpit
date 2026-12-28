import asyncio
import importlib
import itertools
import json
import logging
import os
import sys
import textwrap
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from importlib.metadata import version
from pathlib import Path
from typing import Any

import pytest
from fastapi.middleware.cors import CORSMiddleware
from fastapi.testclient import TestClient
from pydantic_settings import BaseSettings, SettingsConfigDict
from starlette.applications import Starlette
from starlette.middleware.trustedhost import TrustedHostMiddleware
from starlette.responses import JSONResponse
from starlette.routing import Route
from uvicorn.middleware.proxy_headers import ProxyHeadersMiddleware

from conftest import golden
from fastapi import FastAPI, Request
from inactivity_texts import AUTO_TEXT, DISABLED_PROFILE_TEXT, INVALID_TEXT, OFF_TEXT
from sharpit import install
from sharpit.engine.collectors.security.report import SecurityService
from sharpit.engine.guard import (
    MESSAGE_CROSS_SITE,
    MESSAGE_DISALLOWED_HOST,
    MESSAGE_FORWARDED_SOURCE,
)
from sharpit.engine.headers import CSP
from sharpit.engine.sqltext import identity
from sharpit.fastapi.adapter import SharpitMount
from sharpit.fastapi.introspector import FastApiIntrospector
from surface import BASE_PANEL_IDS, expected_panel_ids

LOCAL = ("127.0.0.1", 50000)
REMOTE = ("10.0.0.5", 50000)
TOKEN = "test-token"
STREAM_SWEEP_SECONDS = 0.05
AUTH_REQUIRED = {"error": "sharpit authentication required"}
STATIC_ONLY_REASON = (
    "No FastAPI application was found to inspect. A Security scan checks local static analyzer declarations only."
)


def _app(**options: Any) -> FastAPI:
    app = FastAPI(title="petclinic")
    install(app, **{"enabled": "ON", "show_banner": False, **options})
    return app


def _client(app: Any, client: tuple[str, int] = LOCAL, base_url: str = "http://localhost", **kw: Any) -> TestClient:
    return TestClient(app, base_url=base_url, client=client, follow_redirects=False, **kw)


def test_inactive_404_every_path_and_method():
    app = FastAPI()
    install(app, enabled="OFF")
    client = _client(app)
    host_404 = client.get("/definitely-not-a-route")
    assert host_404.status_code == 404
    for path in ("/sharpit", "/sharpit/", "/sharpit/api/overview", "/sharpit/api/nope"):
        for method in ("GET", "POST", "DELETE"):
            resp = client.request(method, path)
            assert resp.status_code == 404, (method, path)
            assert resp.json() == host_404.json() == {"detail": "Not Found"}
            assert "content-security-policy" not in resp.headers
            assert "x-frame-options" not in resp.headers


def test_inactive_logs_a_fixed_text(caplog: pytest.LogCaptureFixture):
    # ported: BootUiInactiveStartupDiagnosticTests.explicitOffOnlyLogsAtDebug
    with caplog.at_level(logging.DEBUG, logger="sharpit"):
        install(FastAPI(), enabled="OFF")
    assert [r.getMessage() for r in caplog.records] == [OFF_TEXT]


def test_an_inactive_install_creates_no_key(tmp_path: Any) -> None:
    install(FastAPI(), enabled="OFF", state_dir=str(tmp_path))
    assert not (tmp_path / "identity.key").exists()


def test_the_env_key_overrides_the_file(tmp_path: Any, monkeypatch: pytest.MonkeyPatch) -> None:
    key = "k" * 32
    (tmp_path / "identity.key").write_bytes(b"f" * 32)
    monkeypatch.setenv("SHARPIT_IDENTITY_KEY", key)
    handle = install(FastAPI(), enabled="ON", show_banner=False, state_dir=str(tmp_path))
    assert handle.context.masker.identity_key == key.encode()
    assert (tmp_path / "identity.key").read_bytes() == b"f" * 32


def test_no_key_leaves_sqlite_statements_ungrouped(
    tmp_path: Any, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    from sharpit.fastapi import install as install_module

    monkeypatch.setattr(install_module, "load_key", lambda *_args, **_kw: None)
    handle = install(FastAPI(), enabled="ON", show_banner=False, state_dir=str(tmp_path))
    assert handle.context.masker.identity_key is None
    assert len([row for row in caplog.records if "SQLite statement identities are unavailable" in row.message]) == 1
    from sharpit.engine.capture.sqltrace import SqlTraceRecorder
    from sharpit.engine.sqltext import Dialect

    recorder = SqlTraceRecorder(handle.context.masker)
    recorder.record(
        'select "id" from "users"', duration_ns=1, thread="main", connection_id=None, dialect=Dialect.SQLITE
    )
    assert recorder.aggregate_count == 0


def test_install_creates_the_key_in_a_fresh_directory(tmp_path: Any) -> None:
    state_dir = tmp_path / "fresh"
    handle = install(FastAPI(), enabled="ON", show_banner=False, state_dir=str(state_dir))
    assert handle.context.masker.identity_key == (state_dir / "identity.key").read_bytes()


def _spy_on_load_key(monkeypatch: pytest.MonkeyPatch) -> list[bool]:
    """Every ``create`` a read passes. With the key on disk, ``create=True`` writes nothing: only the argument shows."""
    real, calls = identity.load_key, []

    def spy(state_dir: Any, *, create: bool) -> bytes | None:
        calls.append(create)
        return real(state_dir, create=create)

    for name, module in list(sys.modules.items()):
        if name.startswith("sharpit") and hasattr(module, "load_key"):
            monkeypatch.setattr(module, "load_key", spy)
    return calls


def _get_routes(app: FastAPI) -> list[str]:
    mount = next(route for route in app.router.routes if isinstance(route, SharpitMount))
    found = [route.path_format for route in mount.routes if isinstance(route, Route) and "GET" in (route.methods or ())]
    return ["/sharpit" + path for path in found if "{" not in path]


def test_a_read_creates_no_key(no_side_effects: Any, monkeypatch: pytest.MonkeyPatch) -> None:
    app = FastAPI()
    install(
        app,
        enabled="ON",
        show_banner=False,
        state_dir=str(no_side_effects.state_dir),
        stream_max_seconds=STREAM_SWEEP_SECONDS,
    )
    assert (no_side_effects.state_dir / "identity.key").is_file()
    no_side_effects.rebaseline()
    calls = _spy_on_load_key(monkeypatch)
    no_side_effects.unblock_network()
    with _client(app) as client:
        no_side_effects.block_network()
        statuses = {path: client.get(path).status_code for path in _get_routes(app)}
        no_side_effects.finish()  # before the shutdown, which is no read
    assert statuses["/sharpit/api/overview"] == 200
    assert no_side_effects.violations == []
    assert True not in calls, "a GET asked to create the key"


def test_bare_path_goes_through_guard():
    resp = _client(_app()).get("/sharpit", headers={"Host": "evil.example"})
    assert resp.status_code == 403
    assert resp.json() == {"error": MESSAGE_DISALLOWED_HOST}


def test_redirect_to_trailing_slash():
    resp = _client(_app()).get("/sharpit")
    assert resp.status_code == 307
    assert resp.headers["location"].endswith("/sharpit/")


def test_shell_served_with_csp_and_no_cache():
    resp = _client(_app()).get("/sharpit/")
    assert resp.status_code == 200
    assert resp.headers["content-type"].startswith("text/html")
    assert resp.headers["content-security-policy"] == CSP
    assert resp.headers["cache-control"] == "no-cache"


def test_asset_traversal_is_404():
    assert _client(_app()).get("/sharpit/assets/index.html").status_code == 404
    for path in ("/sharpit/assets/..", r"/sharpit/assets/..\index.html"):  # raw: httpx would normalise ".."
        assert _status_and_body(_raw(_app(), [(b"host", b"localhost")], path=path))[0] == 404


def test_overview_shape_matches_golden_keys():
    resp = _client(_app()).get("/sharpit/api/overview")
    assert resp.status_code == 200
    assert resp.headers["cache-control"] == "no-store, must-revalidate"
    assert resp.headers["pragma"] == "no-cache"
    body = resp.json()
    assert set(body) == set(golden("overview")) | {
        "run",
        "securityAdvisorStatus",
        "securityAdvisorReason",
        "sharpitVersion",
        "pythonVersion",
        "pythonImplementation",
    }  # BootUI 2.2.0 OverviewDto.run; sharpit 0.13.0 securityAdvisor* and Python-named overview keys
    assert body["frameworkName"] == "FastAPI"
    assert body["webApplicationType"] == "ASGI"
    assert body["managementPort"] is None
    assert body["applicationName"] == "petclinic"
    assert body["openApiUrl"] == "/docs"


def test_panels_platform_fastapi_and_ids():
    resp = _client(_app(panels={"loggers": {"read_only": True}}, read_only=False)).get("/sharpit/api/panels")
    assert resp.status_code == 200
    body = resp.json()
    assert body["platform"] == "fastapi"
    assert [p["id"] for p in body["panels"]] == expected_panel_ids()  # the base panels, then implemented 0.4 panels
    live_memory = next(p for p in body["panels"] if p["id"] == "live-memory")
    assert live_memory["title"] == "Live Memory"
    assert live_memory["enabled"] is True
    assert live_memory["readOnly"] is False
    loggers = body["panels"][3]
    assert loggers["readOnly"] is True
    assert loggers["readOnlyReason"] == "Panel is read-only via SHARPIT_PANELS_LOGGERS_READ_ONLY=true"


def test_mvp_panels_stay_available():
    body = _client(_app()).get("/sharpit/api/panels").json()
    # sql-trace depends on whether SQLAlchemy is imported: test_sql_trace_api and test_sqla_absent cover both states
    # alembic depends on whether an Alembic config is found: test_alembic_api covers both states
    # database-connection-pools depends on whether SQLAlchemy is imported: test_panel_availability covers both states
    excluded = ("sql-trace", "alembic", "database-connection-pools")
    mvp = [p for p in body["panels"] if p["id"] in BASE_PANEL_IDS and p["id"] not in excluded]
    assert len(mvp) == 17  # the live-memory panel is included alongside the 0.2.0 additions
    # activity (Task 6), health (Task 7), threads (Task 8), rest-api (Task 10), http-probe (Task 11)
    assert all(p["available"] and p["unavailableReason"] is None for p in mvp)


def test_catch_all_does_not_shadow():
    app = FastAPI()

    @app.api_route("/{p:path}", methods=["GET", "POST"])
    def spa(p: str) -> dict[str, str]:  # pyright: ignore[reportUnusedFunction]
        return {"host": p}

    install(app, enabled="ON", show_banner=False)
    client = _client(app)
    assert client.get("/sharpit").status_code == 307
    assert client.get("/sharpit/api/overview").json()["frameworkName"] == "FastAPI"
    assert client.get("/elsewhere").json() == {"host": "elsewhere"}


def test_custom_paths():
    app = _app(path="/dev/console", api_path="/dev/console/rest", allow_non_localhost=True, authentication_token=TOKEN)
    assert _client(app).get("/dev/console/rest/overview").status_code == 200
    assert _client(app).get("/sharpit/api/overview").status_code == 404
    resp = _client(app, REMOTE).post("/dev/console/rest/auth/session", headers={"Authorization": f"Bearer {TOKEN}"})
    assert resp.status_code == 204
    assert resp.headers["set-cookie"] == f"SHARPIT_SESSION={TOKEN}; Path=/dev/console/rest; HttpOnly; SameSite=Strict"


def test_host_cors_wildcard_cannot_read():
    app = _app()
    app.add_middleware(CORSMiddleware, allow_origins=["*"])
    resp = _client(app).get("/sharpit/api/overview", headers={"Origin": "https://evil.example"})
    assert resp.status_code == 403
    assert resp.json() == {"error": MESSAGE_CROSS_SITE}


def test_host_trusted_host_middleware_with_localhost_allowed():
    app = _app()
    app.add_middleware(TrustedHostMiddleware, allowed_hosts=["localhost"])
    assert _client(app).get("/sharpit/api/overview").status_code == 200


def test_remote_needs_token_and_session_cookie():
    app = _app(allow_non_localhost=True, authentication_token=TOKEN)
    client = _client(app, REMOTE)

    denied = client.get("/sharpit/api/overview")
    assert denied.status_code == 401
    assert denied.json() == AUTH_REQUIRED
    assert denied.headers["www-authenticate"] == 'Bearer realm="sharpit"'
    assert denied.headers["cache-control"] == "no-store"

    session = client.post("/sharpit/api/auth/session", headers={"Authorization": f"Bearer {TOKEN}"})
    assert session.status_code == 204
    cookie = session.headers["set-cookie"]
    assert cookie.startswith("SHARPIT_SESSION=")
    assert cookie.endswith("; Path=/sharpit/api; HttpOnly; SameSite=Strict")

    client.cookies.clear()
    ok = client.get("/sharpit/api/overview", headers={"Cookie": f"SHARPIT_SESSION={TOKEN}"})
    assert ok.status_code == 200

    wrong = client.post("/sharpit/api/auth/session", headers={"Authorization": "Bearer nope"})
    assert wrong.status_code == 401
    assert wrong.json() == AUTH_REQUIRED
    assert "set-cookie" not in wrong.headers

    secure = _client(app, REMOTE, base_url="https://localhost").post(
        "/sharpit/api/auth/session", headers={"Authorization": f"Bearer {TOKEN}"}
    )
    assert secure.headers["set-cookie"].endswith("; SameSite=Strict; Secure")


# ported: ApiAuthenticationFilterTests.validBearerTokenCreatesAnHttpOnlyBrowserSession
def test_valid_bearer_token_creates_an_http_only_browser_session():
    app = _app(allow_non_localhost=True, authentication_token=TOKEN)
    resp = _client(app, REMOTE).post("/sharpit/api/auth/session", headers={"Authorization": f"Bearer {TOKEN}"})
    assert resp.status_code == 204
    assert resp.headers["set-cookie"] == "SHARPIT_SESSION=test-token; Path=/sharpit/api; HttpOnly; SameSite=Strict"


# ported: ApiAuthenticationFilterTests.sessionCookieIncludesTheServletContextAndConfiguredApiPath
# The servlet context path is the ASGI root_path; sharpit requires api_path under path, so /internal/bootui-api
# becomes /console/internal-api.
def test_session_cookie_includes_the_root_path_and_configured_api_path():
    app = _app(path="/console", api_path="/console/internal-api", allow_non_localhost=True, authentication_token=TOKEN)
    resp = _client(app, REMOTE, root_path="/host").post(
        "/host/console/internal-api/auth/session", headers={"Authorization": f"Bearer {TOKEN}"}
    )
    assert resp.status_code == 204
    expected = "SHARPIT_SESSION=test-token; Path=/host/console/internal-api; HttpOnly; SameSite=Strict"
    assert resp.headers["set-cookie"] == expected


def test_trusted_source_session_sets_no_cookie():
    resp = _client(_app()).post("/sharpit/api/auth/session")
    assert resp.status_code == 204
    assert "set-cookie" not in resp.headers


def test_xff_spoof_through_uvicorn_proxy_headers():
    wrapped = ProxyHeadersMiddleware(_app(), trusted_hosts="*")
    resp = _client(wrapped, REMOTE).get("/sharpit/api/overview", headers={"X-Forwarded-For": "127.0.0.1"})
    assert resp.status_code == 403
    assert resp.json() == {"error": MESSAGE_FORWARDED_SOURCE}


def test_startup_time_set_after_lifespan():
    @asynccontextmanager
    async def lifespan(_app: FastAPI) -> AsyncIterator[dict[str, str]]:
        yield {"flag": "host-state"}

    app = FastAPI(lifespan=lifespan)

    @app.get("/flag")
    def flag(request: Request) -> str:  # pyright: ignore[reportUnusedFunction]
        return request.state.flag

    # not ``lifespan`` itself: FastAPI >= 0.166 merges its own dependency startup into the router's context
    before = app.router.lifespan_context
    handle = install(app, enabled="ON", show_banner=False)
    assert handle.original_lifespan is before
    assert _client(app).get("/sharpit/api/overview").json()["startupTimeMillis"] is None
    with _client(app) as client:
        assert client.get("/flag").json() == "host-state"
        startup = client.get("/sharpit/api/overview").json()["startupTimeMillis"]
    assert isinstance(startup, int)
    assert startup >= 0


def test_banner_prints_generated_token(capsys: pytest.CaptureFixture[str]):
    handle = install(FastAPI(), enabled="ON", allow_non_localhost=True)
    token = handle.context.token
    assert token
    assert token in capsys.readouterr().err


def test_generated_token_printed_once_without_banner(capsys: pytest.CaptureFixture[str]):
    handle = install(FastAPI(), enabled="ON", allow_non_localhost=True, show_banner=False)
    token = handle.context.token
    assert token
    err = capsys.readouterr().err
    assert err.count(token) == 1
    assert err.count("\n") == 1
    assert "sharpit active at" not in err


def test_no_output_without_banner_or_generated_token(capsys: pytest.CaptureFixture[str]):
    install(FastAPI(), enabled="ON", allow_non_localhost=True, authentication_token="configured", show_banner=False)
    assert capsys.readouterr().err == ""


def test_banner_never_prints_configured_token(capsys: pytest.CaptureFixture[str]):
    install(FastAPI(), enabled="ON", allow_non_localhost=True, authentication_token="configured-secret")
    err = capsys.readouterr().err
    assert "sharpit" in err
    assert "configured-secret" not in err


def test_expose_full_logs_warning(caplog: pytest.LogCaptureFixture):
    with caplog.at_level(logging.WARNING, logger="sharpit"):
        install(FastAPI(), enabled="ON", show_banner=False, expose_values="FULL")
    assert any(r.levelno == logging.WARNING and "FULL" in r.getMessage() for r in caplog.records)


# --- raw ASGI: duplicate headers and non-HTTP scopes (httpx would normalise these) ----------------------------------


def _raw(
    app: Any, headers: list[tuple[bytes, bytes]], scope_type: str = "http", path: str = "/sharpit/api/overview"
) -> list[dict[str, Any]]:
    scope: dict[str, Any] = {
        "type": scope_type,
        "asgi": {"version": "3.0"},
        "http_version": "1.1",
        "method": "GET",
        "scheme": "http" if scope_type == "http" else "ws",
        "path": path,
        "raw_path": path.encode(),
        "root_path": "",
        "query_string": b"",
        "headers": headers,
        "client": LOCAL,
        "server": ("localhost", 80),
    }
    sent: list[dict[str, Any]] = []

    async def receive() -> dict[str, Any]:
        return {"type": "http.request", "body": b"", "more_body": False}

    async def send(message: dict[str, Any]) -> None:
        sent.append(message)

    asyncio.run(app(scope, receive, send))
    return sent


def _status_and_body(sent: list[dict[str, Any]]) -> tuple[int, bytes]:
    return sent[0]["status"], b"".join(m.get("body", b"") for m in sent[1:])


def test_raw_single_localhost_host_is_allowed():
    assert _status_and_body(_raw(_app(), [(b"host", b"localhost")]))[0] == 200


def test_duplicate_host_header_is_denied_as_disallowed_host():
    status, body = _status_and_body(_raw(_app(), [(b"host", b"localhost"), (b"host", b"evil.example")]))
    assert status == 403
    assert MESSAGE_DISALLOWED_HOST.encode() in body


def test_duplicate_origin_header_is_denied_as_cross_site():
    headers = [(b"host", b"localhost"), (b"origin", b"http://localhost"), (b"origin", b"http://localhost")]
    status, body = _status_and_body(_raw(_app(), headers))
    assert status == 403
    assert MESSAGE_CROSS_SITE.encode() in body


def test_websocket_scope_is_closed():
    sent = _raw(_app(), [(b"host", b"localhost")], scope_type="websocket")
    assert sent == [{"type": "websocket.close", "code": 1000, "reason": ""}]


def test_inactive_websocket_scope_is_closed():
    app = FastAPI()
    install(app, enabled="OFF")
    sent = _raw(app, [(b"host", b"localhost")], scope_type="websocket")
    assert sent == [{"type": "websocket.close", "code": 1000, "reason": ""}]


# --- Task P1 items 4-7: install() robustness ----------------------------------------------------------------------


class _AppSettings(BaseSettings):
    model_config = SettingsConfigDict(env_prefix="P1APP_")
    region: str = "eu"


def _config_names(app: FastAPI) -> set[str]:
    body = _client(app).get("/sharpit/api/config", params={"q": "p1app_", "limit": 500}).json()
    return {p["name"] for p in body["properties"]}


def test_settings_accepts_a_single_instance():
    assert "P1APP_REGION" in _config_names(_app(config_scan=False, settings=_AppSettings()))
    assert "P1APP_REGION" in _config_names(_app(config_scan=False, settings=[_AppSettings()]))


def test_settings_rejects_a_non_settings_object():
    with pytest.raises(TypeError, match="settings"):
        _app(settings=[object()])


def test_second_install_is_a_noop_with_a_warning(caplog: pytest.LogCaptureFixture, capsys: pytest.CaptureFixture[str]):
    app = FastAPI()
    first = install(app, enabled="ON")
    with caplog.at_level(logging.WARNING, logger="sharpit"):
        second = install(app, enabled="ON")
    assert second is first
    assert sum(getattr(r, "name", None) == "sharpit" for r in app.router.routes) == 1
    assert capsys.readouterr().err.count("sharpit active at") == 1
    assert any("already" in r.getMessage() for r in caplog.records if r.levelno == logging.WARNING)


def test_settings_warnings_are_logged(caplog: pytest.LogCaptureFixture, monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setenv("SHARPIT_MCP_MAX_RESULTS", "lots")
    with caplog.at_level(logging.WARNING, logger="sharpit"):
        install(FastAPI(), enabled="ON", show_banner=False)
    assert "Ignoring invalid SHARPIT_MCP_MAX_RESULTS value 'lots'" in [
        r.getMessage() for r in caplog.records if r.levelno == logging.WARNING
    ]


def test_auto_inactivity_is_one_info_record(caplog: pytest.LogCaptureFixture, monkeypatch: pytest.MonkeyPatch):
    _clear_activation_env(monkeypatch)
    with caplog.at_level(logging.INFO, logger="sharpit"):
        install(FastAPI())
    assert [r.levelno for r in caplog.records] == [logging.INFO]


# --- inactivity log: fixed texts, no configured value (BootUI 2.6.0) ----------------------------------------------

SECRET = "secret-token-xyz"


def _clear_activation_env(monkeypatch: pytest.MonkeyPatch) -> None:
    for name in ("SHARPIT_ENABLED", "SHARPIT_PROFILES", "APP_ENV", "ENVIRONMENT"):
        monkeypatch.delenv(name, raising=False)
    for name in [n for n in os.environ if n.upper().startswith(("SHARPIT_ENABLED_", "SHARPIT_DISABLED_"))]:
        monkeypatch.delenv(name)


def _everything(record: logging.LogRecord) -> str:
    return f"{record.getMessage()}|{record.msg}|{record.args}"


def _sharpit_records(caplog: pytest.LogCaptureFixture) -> list[tuple[int, str]]:
    return [(r.levelno, r.getMessage()) for r in caplog.records if r.name.startswith("sharpit")]


def test_inactivity_log_carries_no_invalid_enabled_value(
    caplog: pytest.LogCaptureFixture, monkeypatch: pytest.MonkeyPatch
):
    _clear_activation_env(monkeypatch)
    monkeypatch.setenv("SHARPIT_ENABLED", SECRET)
    caplog.set_level(logging.DEBUG)
    install(FastAPI())
    assert caplog.records
    assert [r for r in caplog.records if SECRET in _everything(r)] == []


def test_inactivity_log_carries_no_profile_name(caplog: pytest.LogCaptureFixture, monkeypatch: pytest.MonkeyPatch):
    _clear_activation_env(monkeypatch)
    monkeypatch.setenv("SHARPIT_PROFILES", "secret-profile")
    monkeypatch.setenv("SHARPIT_DISABLED_PROFILES", "secret-profile")
    caplog.set_level(logging.DEBUG)
    install(FastAPI())
    assert caplog.records
    assert [r for r in caplog.records if "secret-profile" in _everything(r)] == []


def test_invalid_enabled_value_cannot_forge_a_log_line(
    caplog: pytest.LogCaptureFixture, monkeypatch: pytest.MonkeyPatch
):
    # ported: BootUiInactiveStartupDiagnosticTests.invalidConfigurationStaysClosedAndLogsOnlyAFixedSafeWarning
    _clear_activation_env(monkeypatch)
    monkeypatch.setenv("SHARPIT_ENABLED", "x\nforged " + "a" * 4096)
    caplog.set_level(logging.DEBUG)
    install(FastAPI())
    assert [r for r in caplog.records if "\n" in r.getMessage()] == []
    assert [r for r in caplog.records if "forged" in _everything(r)] == []
    assert [r for r in caplog.records if len(r.getMessage()) >= 300] == []
    assert _sharpit_records(caplog) == [(logging.WARNING, INVALID_TEXT)]


def test_invalid_enabled_value_still_counts_other_warnings(
    caplog: pytest.LogCaptureFixture, monkeypatch: pytest.MonkeyPatch
):
    _clear_activation_env(monkeypatch)
    monkeypatch.setenv("SHARPIT_ENABLED", SECRET)
    monkeypatch.setenv("SHARPIT_STREAM_MAX_SECONDS", "leak")
    caplog.set_level(logging.DEBUG)
    install(FastAPI())
    count = "sharpit is inactive; 1 configuration warning(s) are not shown while it is inactive."
    assert _sharpit_records(caplog) == [(logging.WARNING, INVALID_TEXT), (logging.WARNING, count)]


def test_auto_inactivity_does_not_echo_custom_profiles_or_path(
    caplog: pytest.LogCaptureFixture, monkeypatch: pytest.MonkeyPatch
):
    # ported: BootUiInactiveStartupDiagnosticTests.ordinaryAutoDiagnosticDoesNotEchoCustomProfilesOrPaths
    _clear_activation_env(monkeypatch)
    monkeypatch.setenv("SHARPIT_PROFILES", "private-active-profile")
    monkeypatch.setenv("SHARPIT_ENABLED_PROFILES", "private-enabled")
    monkeypatch.setenv("SHARPIT_DISABLED_PROFILES", "private-disabled")
    monkeypatch.setenv("SHARPIT_PATH", "/private-console")
    monkeypatch.setenv("SHARPIT_API_PATH", "/private-console/api")
    caplog.set_level(logging.DEBUG)
    install(FastAPI())
    assert _sharpit_records(caplog) == [(logging.INFO, AUTO_TEXT)]
    assert [r for r in caplog.records if "private-" in _everything(r)] == []


@pytest.mark.parametrize(
    ("mode", "profile"),
    [
        pytest.param("OFF", "dev", id="OFF-with-dev-active"),
        pytest.param("AUTO", "prod", id="AUTO-with-prod-active"),
        pytest.param("AUTO", "production", id="AUTO-with-production-active"),
    ],
)
def test_deliberate_disablement_is_silent_at_info(
    caplog: pytest.LogCaptureFixture, monkeypatch: pytest.MonkeyPatch, mode: str, profile: str
):
    # ported: BootUiInactiveStartupDiagnosticTests.deliberateDisablementIsSilentAtInfo
    _clear_activation_env(monkeypatch)
    monkeypatch.setenv("SHARPIT_ENABLED", mode)
    monkeypatch.setenv("SHARPIT_PROFILES", profile)
    caplog.set_level(logging.INFO)
    install(FastAPI())
    assert _sharpit_records(caplog) == []


@pytest.mark.parametrize(
    ("mode", "profiles"),
    [
        pytest.param("OFF", "", id="OFF"),
        pytest.param("false", "", id="false"),
        pytest.param("no", "", id="no"),
        pytest.param(" off ", "", id="padded"),
        pytest.param("OFF", "dev", id="OFF-with-dev-active"),
    ],
)
def test_explicit_off_only_logs_at_debug(
    caplog: pytest.LogCaptureFixture, monkeypatch: pytest.MonkeyPatch, mode: str, profiles: str
):
    # ported: BootUiInactiveStartupDiagnosticTests.explicitOffOnlyLogsAtDebug
    _clear_activation_env(monkeypatch)
    monkeypatch.setenv("SHARPIT_ENABLED", mode)
    if profiles:
        monkeypatch.setenv("SHARPIT_PROFILES", profiles)
    caplog.set_level(logging.DEBUG)
    install(FastAPI())
    assert _sharpit_records(caplog) == [(logging.DEBUG, OFF_TEXT)]


@pytest.mark.parametrize("profile", ["prod", "production", "private-profile-secret"])
def test_disabled_profile_only_logs_at_debug(
    caplog: pytest.LogCaptureFixture, monkeypatch: pytest.MonkeyPatch, profile: str
):
    # ported: BootUiInactiveStartupDiagnosticTests.disabledProfileOnlyLogsAtDebugWithoutEchoingTheProfile
    _clear_activation_env(monkeypatch)
    monkeypatch.setenv("SHARPIT_PROFILES", f"{profile},dev")
    monkeypatch.setenv("SHARPIT_DISABLED_PROFILES", profile)
    caplog.set_level(logging.DEBUG)
    install(FastAPI())
    assert _sharpit_records(caplog) == [(logging.DEBUG, DISABLED_PROFILE_TEXT)]
    assert [r for r in caplog.records if profile in _everything(r)] == []


def test_inactive_install_logs_warning_count_not_values(
    caplog: pytest.LogCaptureFixture, monkeypatch: pytest.MonkeyPatch
):
    _clear_activation_env(monkeypatch)
    monkeypatch.setenv("SHARPIT_STREAM_MAX_SECONDS", "leak\nx")
    caplog.set_level(logging.DEBUG)
    install(FastAPI(), enabled="OFF")
    count = "sharpit is inactive; 1 configuration warning(s) are not shown while it is inactive."
    assert [(r.levelno, r.getMessage()) for r in caplog.records if r.getMessage() == count] == [
        (logging.WARNING, count)
    ]
    assert [r for r in caplog.records if "leak" in _everything(r)] == []


def test_repeated_install_log_carries_no_configured_value(
    caplog: pytest.LogCaptureFixture, monkeypatch: pytest.MonkeyPatch
):
    _clear_activation_env(monkeypatch)
    monkeypatch.setenv("SHARPIT_ENABLED", SECRET)
    app = FastAPI()
    install(app)
    caplog.set_level(logging.DEBUG)
    install(app)
    again = [r.getMessage() for r in caplog.records if "already called" in r.getMessage()]
    assert again == [
        "sharpit.install() was already called on this app; ignoring this call (that install left sharpit inactive)"
    ]
    assert [r for r in caplog.records if SECRET in _everything(r)] == []


def _nested(**options: Any) -> FastAPI:
    outer, inner = FastAPI(), FastAPI()
    install(inner, **{"enabled": "ON", "show_banner": False, **options})
    outer.mount("/v1", inner)
    return outer


def test_nested_mount_cookie_path_includes_the_mount_prefix():
    client = _client(_nested(allow_non_localhost=True, authentication_token=TOKEN), REMOTE)
    resp = client.post("/v1/sharpit/api/auth/session", headers={"Authorization": f"Bearer {TOKEN}"})
    assert resp.status_code == 204
    assert "Path=/v1/sharpit/api;" in resp.headers["set-cookie"]
    assert client.get("/v1/sharpit/api/overview").status_code == 200  # the cookie comes back


def test_advertised_endpoints_include_the_root_path():
    client = _client(_nested())
    assert client.get("/v1/sharpit/api/cli").json()["endpoint"] == "/v1/sharpit/api/cli"
    assert client.get("/v1/sharpit/api/mcp-server").json()["endpoint"] == "/v1/sharpit/api/mcp"
    toggled = client.post("/v1/sharpit/api/mcp-server/toggle", json={"enabled": False}).json()
    assert toggled["endpoint"] == "/v1/sharpit/api/mcp"
    plain = _client(_app())
    assert plain.get("/sharpit/api/cli").json()["endpoint"] == "/sharpit/api/cli"


def test_app_root_path_prefixes_the_advertised_endpoints():
    app = FastAPI(root_path="/proxy")
    install(app, enabled="ON", show_banner=False)
    client = _client(app)
    assert client.get("/proxy/sharpit/api/cli").json()["endpoint"] == "/proxy/sharpit/api/cli"
    assert client.get("/proxy/sharpit/api/mcp-server").json()["endpoint"] == "/proxy/sharpit/api/mcp"


def test_install_on_an_app_without_a_router_says_what_it_needs():
    with pytest.raises((AttributeError, TypeError)) as raised:
        install(object())

    assert type(raised.value) is TypeError, raised.value
    assert "FastAPI or Starlette app" in str(raised.value)


_STARLETTE_PKG_COUNTER = itertools.count()


def test_overview_names_starlette_for_a_starlette_app(tmp_path: Path) -> None:
    async def hello(_request: Any) -> JSONResponse:
        return JSONResponse({"ok": True})

    app = Starlette(routes=[Route("/hello", hello)])
    install(app, enabled="ON", show_banner=False, config_scan=False, state_dir=str(tmp_path))
    body = _client(app).get("/sharpit/api/overview").json()
    assert body["frameworkName"] == "Starlette"
    assert body["frameworkVersion"] == version("starlette")


def test_overview_names_fastapi_for_a_fastapi_subclass(tmp_path: Path) -> None:
    accessed: list[str] = []
    armed = [False]

    class SubFastAPI(FastAPI):
        @property
        def __class__(self) -> type:  # pyright: ignore[reportIncompatibleMethodOverride]
            if armed[0]:
                accessed.append("__class__")
            return SubFastAPI

        @property
        def custom_trap(self) -> str:
            if armed[0]:
                accessed.append("custom_trap")
            return "trap"

    app = SubFastAPI(title="sub-petclinic")
    install(app, enabled="ON", show_banner=False, config_scan=False, state_dir=str(tmp_path))
    with _client(app) as client:
        armed[0] = True
        try:
            body = client.get("/sharpit/api/overview").json()
        finally:
            armed[0] = False
    assert body["frameworkName"] == "FastAPI"
    assert body["frameworkVersion"] == version("fastapi")
    assert body.get("securityAdvisorStatus") == "AVAILABLE"
    assert body.get("securityAdvisorReason") is None
    assert accessed == []


@pytest.mark.parametrize("pyproject", [False, True])
def test_surfaces_agree_on_the_framework(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, pyproject: bool) -> None:
    if pyproject:
        (tmp_path / "pyproject.toml").write_text('[project]\nname = "surface"\n', encoding="utf-8")
    name = f"starlette_surface_app_{next(_STARLETTE_PKG_COUNTER)}"
    root = tmp_path / "src" / name
    root.mkdir(parents=True)
    (root / "__init__.py").write_text("", encoding="utf-8")
    (root / "main.py").write_text(
        textwrap.dedent(
            """
            from starlette.applications import Starlette
            from starlette.responses import JSONResponse
            from starlette.routing import Route

            async def hello(_request):
                return JSONResponse({"ok": True})

            app = Starlette(routes=[Route("/hello", hello)])
            """
        ),
        encoding="utf-8",
    )
    monkeypatch.syspath_prepend(str(tmp_path / "src"))
    module = importlib.import_module(f"{name}.main")
    try:
        app = module.app
        install(
            app,
            enabled="ON",
            show_banner=False,
            config_scan=False,
            mcp_enabled="ON",
            cli_enabled=True,
            state_dir=str(tmp_path / "state"),
        )
        client = _client(app)
        overview = client.get("/sharpit/api/overview").json()
        mcp_raw = client.post(
            "/sharpit/api/mcp",
            json={
                "jsonrpc": "2.0",
                "id": 1,
                "method": "tools/call",
                "params": {"name": "get_overview", "arguments": {}},
            },
        ).json()
        mcp_overview = json.loads(mcp_raw["result"]["content"][0]["text"])
        client.post("/sharpit/api/security/scan")
        security_report = client.get("/sharpit/api/security").json()
        client.post("/sharpit/api/fastapi/scan")
        fastapi_report = client.get("/sharpit/api/fastapi").json()

        assert overview["frameworkName"] == "Starlette"
        assert overview["frameworkVersion"] == version("starlette")
        scanned = client.get("/sharpit/api/overview").json()
        assert scanned.get("securityAdvisorStatus") == security_report["scan"]["status"]
        assert scanned.get("securityAdvisorReason") == security_report["scan"]["message"]
        assert security_report["scan"]["status"] == ("PARTIAL" if pyproject else "DISABLED")
        assert overview.get("securityAdvisorStatus") == "NOT_SCANNED"
        assert overview.get("securityAdvisorReason") == STATIC_ONLY_REASON
        assert mcp_overview["frameworkName"] == "Starlette"
        assert mcp_overview["frameworkVersion"] == version("starlette")
        assert mcp_overview.get("securityAdvisorStatus") == "NOT_SCANNED"
        assert mcp_overview.get("securityAdvisorReason") == STATIC_ONLY_REASON
        assert security_report["rulesEvaluated"] == (1 if pyproject else 0)
        assert fastapi_report["scan"]["status"] == "DISABLED"
        assert fastapi_report["rulesEvaluated"] == 0
        assert fastapi_report["evidence"]["coverageComplete"] is False
        assert any("not a FastAPI" in line for line in fastapi_report["evidence"]["limitations"])
    finally:
        for key in [k for k in sys.modules if k == name or k.startswith(f"{name}.")]:
            del sys.modules[key]


def test_overview_reports_security_advisor_not_scanned_for_starlette_without_scanning(
    no_side_effects: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    app = Starlette()
    install(app, enabled="ON", show_banner=False, config_scan=False, state_dir=str(no_side_effects.state_dir))
    calls: list[str] = []

    def forbid(name: str) -> Any:
        def wrapped(*_args: Any, **_kwargs: Any) -> Any:
            calls.append(name)
            raise AssertionError(f"{name} must not run during GET /overview")

        return wrapped

    no_side_effects.unblock_network()
    with _client(app) as client:
        no_side_effects.block_network()
        no_side_effects.rebaseline()
        monkeypatch.setattr(FastApiIntrospector, "security_model", forbid("security_model"))
        monkeypatch.setattr(FastApiIntrospector, "security_facts", forbid("security_facts"))
        monkeypatch.setattr(SecurityService, "scan", forbid("SecurityService.scan"))
        overview = client.get("/sharpit/api/overview").json()
        security_before = client.get("/sharpit/api/security").json()
        no_side_effects.finish()  # before the shutdown, which is no read

    assert overview.get("securityAdvisorStatus") == "NOT_SCANNED"
    assert overview.get("securityAdvisorReason") == STATIC_ONLY_REASON
    assert calls == []
    assert no_side_effects.violations == []
    assert security_before["scan"]["status"] == "NOT_SCANNED"


@pytest.mark.parametrize("register", ["add_api_route", "add_route"])  # add_route lists a plain Starlette Route
def test_fastapi_advisor_scans_a_fastapi_app_mounted_in_starlette(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, register: str
) -> None:
    name = f"starlette_surface_app_{next(_STARLETTE_PKG_COUNTER)}"
    root = tmp_path / "src" / name
    root.mkdir(parents=True)
    (root / "__init__.py").write_text("", encoding="utf-8")
    (root / "main.py").write_text(
        textwrap.dedent(
            f"""
            import time

            from fastapi import FastAPI
            from starlette.applications import Starlette
            from starlette.routing import Mount

            api = FastAPI()

            async def slow(request=None):
                time.sleep(1)

            api.{register}("/slow", slow)

            app = Starlette(routes=[Mount("/api", app=api)])
            """
        ),
        encoding="utf-8",
    )
    monkeypatch.syspath_prepend(str(tmp_path / "src"))
    module = importlib.import_module(f"{name}.main")
    try:
        install(module.app, enabled="ON", show_banner=False, config_scan=False, state_dir=str(tmp_path / "state"))
        client = _client(module.app)
        client.post("/sharpit/api/fastapi/scan")
        report = client.get("/sharpit/api/fastapi").json()
        assert report["scan"]["status"] == "SCANNED"
        assert report["componentsAnalyzed"] == 1
        assert report["violationsFound"] > 0
    finally:
        for key in [k for k in sys.modules if k == name or k.startswith(f"{name}.")]:
            del sys.modules[key]
