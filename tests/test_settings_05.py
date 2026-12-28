"""0.5.0 settings for the committed lanes (spec §4.5): defaults, env override, fail-safe on an invalid value.

Names follow the settings rule (`bootui.mysql.max-sessions` -> `mysql_max_sessions`, env `SHARPIT_MYSQL_MAX_SESSIONS`).
MySQL bounds are BootUI's (WAVE-A §6, 1..2147483646); the database-advisor bounds are BootUI's fixed scan bounds
(WAVE-A §4: no ``bootui.database-advisor.*`` property, sharpit makes them settable); the architecture bounds are the
app-source index bounds (spec §4.2); ``app_package`` names the app package when it cannot be found (spec §4.2).
"""

from __future__ import annotations

import dataclasses

import pytest

from sharpit.settings import SharpitSettings, load_settings

# (name, default, env value, parsed, invalid env value)
SETTINGS_05: list[tuple[str, object, str, object, str]] = [
    ("mysql_max_sessions", 100, "7", 7, "0"),
    ("mysql_max_statements", 100, "7", 7, "-1"),
    ("mysql_max_indexes", 500, "7", 7, "2147483647"),
    ("mysql_max_tables", 200, "7", 7, "x"),
    ("mysql_max_lock_waits", 100, "7", 7, "0"),
    ("mysql_max_replication_channels", 10, "7", 7, "0"),
    ("mysql_max_settings", 40, "7", 7, "0"),
    ("oracle_max_sessions", 100, "7", 7, "0"),
    ("oracle_max_statements", 100, "7", 7, "-1"),
    ("oracle_max_waits", 50, "7", 7, "2147483647"),
    ("oracle_max_indexes", 500, "7", 7, "x"),
    ("oracle_max_tables", 200, "2147483646", 2147483646, "2147483647"),
    ("oracle_max_tablespaces", 50, "7", 7, "0"),
    ("oracle_max_locks", 100, "7", 7, "x"),
    ("oracle_max_settings", 40, "7", 7, "-1"),
    ("database_advisor_max_tables", 300, "7", 7, "0"),
    ("database_advisor_max_columns", 300, "7", 7, "0"),
    ("database_advisor_max_indexes_per_table", 100, "7", 7, "0"),
    ("database_advisor_max_vendor_rows", 500, "7", 7, "0"),
    ("architecture_max_files", 2000, "7", 7, "0"),
    ("architecture_max_file_bytes", 524288, "7", 7, "0"),
    ("app_package", None, " myapp.web ", "myapp.web", "my-app/../x"),
]


@pytest.mark.parametrize(("name", "default", "raw", "parsed", "invalid"), SETTINGS_05, ids=[s[0] for s in SETTINGS_05])
def test_05_settings_defaults_and_env(name: str, default: object, raw: str, parsed: object, invalid: str) -> None:
    env = "SHARPIT_" + name.upper()

    assert name in {f.name for f in dataclasses.fields(SharpitSettings)}
    assert getattr(load_settings({}, {}), name) == default
    assert getattr(load_settings({}, {env: raw}), name) == parsed
    bad = load_settings({}, {env: invalid})
    assert getattr(bad, name) == default
    assert f"Ignoring invalid {env} value '{invalid}'" in bad.warnings


_BASE_URIS = ("vulnerabilities_osv_base_uri", "vulnerabilities_epss_base_uri")


@pytest.mark.parametrize("name", _BASE_URIS)
@pytest.mark.parametrize(
    "raw",
    [
        "file:///etc/passwd",
        "ftp://mirror.example/osv",
        "localhost:8000",
        "https://",
        "https://:8080",
        "https://osv.internal:port",
        "https://osv.internal:99999",
        "https://user:pass@osv.internal",
        "https://user@osv.internal",
        "https://@osv.internal",
        pytest.param("https://user%3Asecret%40mirror", id="percent-userinfo"),
        pytest.param("https://api.osv.dev%40other-host", id="percent-host"),
        "https://osv.internal?key=1",
        "https://osv.internal?",
        "https://osv.internal#part",
        "https://osv.internal/#",
        "https://osv.inter nal",
        "https://osv.inter\nnal",
        "https://osv.internal\\.example",
        "https://osv.internal/%zz",
        "https://[osv.internal",
    ],
)
# ported: VulnerabilityScanServiceTests.scoresCvssVectorsAndValidatesSafeBaseUris
def test_an_invalid_base_uri_never_takes_the_public_default(name: str, raw: str) -> None:
    env = "SHARPIT_" + name.upper()

    bad = load_settings({}, {env: raw})

    assert getattr(bad, name) is None
    assert f"Ignoring invalid {env} value" in bad.warnings


@pytest.mark.parametrize("name", _BASE_URIS)
def test_an_invalid_env_base_uri_does_not_fall_back_to_the_kwarg(name: str) -> None:
    settings = load_settings({name: "https://mirror.example"}, {"SHARPIT_" + name.upper(): "ftp://mirror.example"})

    assert getattr(settings, name) is None


@pytest.mark.parametrize("name", _BASE_URIS)
@pytest.mark.parametrize("blank", ["", "  "])
def test_a_blank_env_leaves_an_invalid_kwarg_failed_closed(name: str, blank: str) -> None:
    settings = load_settings({name: "ftp://mirror.example"}, {"SHARPIT_" + name.upper(): blank})

    assert getattr(settings, name) is None


@pytest.mark.parametrize("name", [case[0] for case in SETTINGS_05 if case[0].startswith("oracle_max_")])
@pytest.mark.parametrize("raw", ["0", "-1", "2147483647", "many"])
def test_an_invalid_oracle_limit_is_the_default_with_a_warning(name: str, raw: str) -> None:
    settings = load_settings({}, {"SHARPIT_" + name.upper(): raw})

    assert getattr(settings, name) == getattr(SharpitSettings(), name)
    assert len(settings.warnings) == 1
    assert "SHARPIT_" + name.upper() in settings.warnings[0]


@pytest.mark.parametrize("name", _BASE_URIS)
@pytest.mark.parametrize("raw", ["", "  "])
def test_a_blank_base_uri_is_unset(name: str, raw: str) -> None:
    settings = load_settings({}, {"SHARPIT_" + name.upper(): raw})

    assert getattr(settings, name) == getattr(SharpitSettings(), name)
    assert not settings.warnings


@pytest.mark.parametrize("name", _BASE_URIS)
@pytest.mark.parametrize("scheme", ["ftp", "https"])
def test_a_rejected_base_uri_is_not_echoed(name: str, scheme: str) -> None:
    env = "SHARPIT_" + name.upper()

    bad = load_settings({}, {env: f"{scheme}://mirror-user:hunter2@mirror.example/"})

    assert bad.warnings
    assert not any("hunter2" in warning for warning in bad.warnings)


@pytest.mark.parametrize("name", _BASE_URIS)
@pytest.mark.parametrize(
    "raw", ["http://127.0.0.1:9", "http://[::1]:9/", "https://osv.internal:8070/mirror/", "HTTPS://OSV.INTERNAL"]
)
def test_an_http_base_uri_is_kept(name: str, raw: str) -> None:
    settings = load_settings({}, {"SHARPIT_" + name.upper(): raw})

    assert getattr(settings, name) == raw
    assert not settings.warnings
