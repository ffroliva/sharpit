"""Tests for the profile diff collector (spec §8 Config, BootUI ProfileDiffController)."""

from __future__ import annotations

import dataclasses
import json
from enum import Enum, Flag, StrEnum
from pathlib import Path
from typing import Annotated, Any, TypedDict

import pydantic
import pytest
from fastapi.testclient import TestClient
from pydantic import (
    AfterValidator,
    AliasChoices,
    BaseModel,
    BeforeValidator,
    Field,
    Json,
    SecretStr,
    field_validator,
    model_validator,
)
from pydantic.dataclasses import dataclass as pdataclass
from pydantic_settings import BaseSettings, SettingsConfigDict

from conftest import SideEffectGuard
from fastapi import FastAPI
from sharpit import install
from sharpit.engine.activation import ActivationStatus
from sharpit.engine.collectors.config import config_report
from sharpit.engine.collectors.config.profiles import _read, profiles_report
from sharpit.engine.collectors.config.settings_source import parse_env
from sharpit.engine.context import SharpitContext
from sharpit.engine.masking import Exposure
from sharpit.engine.tool_dispatch import call_tool
from sharpit.engine.tools import CallContext
from sharpit.settings import SharpitSettings

ACTIVATION = ActivationStatus(True, True, "Enabled by SHARPIT_ENABLED=ON", ())
ROOT = Path(__file__).resolve().parents[3]
FIXTURES = ROOT / "tests" / "fixtures" / "bootui" / "2.3.0"


def _ctx(
    exposure: Exposure = Exposure.MASKED,
    mask: bool = True,
    settings: tuple[object, ...] = (),
    profiles: tuple[str, ...] = (),
) -> SharpitContext:
    sharpit_settings = SharpitSettings(expose_values=exposure, mask_secrets=mask)
    return SharpitContext(sharpit_settings, ACTIVATION, None, profiles=profiles, app_settings=settings)


# ported: ProfileDiffControllerTests.profilesMaskSecretValuesByDefault
def test_profiles_mask_secret_values_by_default(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.chdir(tmp_path)
    (tmp_path / ".env.dev").write_text("sample.name=demo\nsample.password=secret\n", encoding="utf-8")

    class DevSettings(BaseSettings):
        model_config = SettingsConfigDict(extra="allow", env_file=".env.dev")

    ctx = _ctx(profiles=("dev",), settings=(DevSettings(),))
    report = profiles_report(ctx)

    assert report["activeProfiles"] == ["dev"]
    assert len(report["profileSources"]) == 1
    source = report["profileSources"][0]
    assert source["profile"] == "dev"
    pwd = next(p for p in source["properties"] if p["name"] == "sample.password")
    assert pwd["masked"] is True
    assert pwd["value"] == "******"
    name = next(p for p in source["properties"] if p["name"] == "sample.name")
    assert name["masked"] is False
    assert name["value"] == "demo"


# ported: ProfileDiffControllerTests.profilesHideValuesUnderMetadataOnlyExposure
def test_profiles_hide_values_under_metadata_only_exposure(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.chdir(tmp_path)
    (tmp_path / ".env.dev").write_text("sample.name=demo\nsample.password=secret\n", encoding="utf-8")

    class DevSettings(BaseSettings):
        model_config = SettingsConfigDict(extra="allow", env_file=".env.dev")

    ctx = _ctx(exposure=Exposure.METADATA_ONLY, profiles=("dev",), settings=(DevSettings(),))
    report = profiles_report(ctx)

    assert len(report["profileSources"]) == 1
    source = report["profileSources"][0]
    pwd = next(p for p in source["properties"] if p["name"] == "sample.password")
    assert pwd["value"] is None
    assert pwd["masked"] is False
    name = next(p for p in source["properties"] if p["name"] == "sample.name")
    assert name["value"] is None
    assert name["masked"] is False


# ported: ProfileDiffControllerTests.profilesExposeSecretValuesUnderFullExposure
def test_profiles_expose_secret_values_under_full_exposure(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.chdir(tmp_path)
    (tmp_path / ".env.dev").write_text("sample.name=demo\nsample.password=secret\n", encoding="utf-8")

    class DevSettings(BaseSettings):
        model_config = SettingsConfigDict(extra="allow", env_file=".env.dev")

    ctx = _ctx(exposure=Exposure.FULL, profiles=("dev",), settings=(DevSettings(),))
    report = profiles_report(ctx)

    assert len(report["profileSources"]) == 1
    source = report["profileSources"][0]
    pwd = next(p for p in source["properties"] if p["name"] == "sample.password")
    assert pwd["masked"] is False
    assert pwd["value"] == "secret"


# ported: ProfileDiffMaskingTests.secretKeyInSingleProfileSourceIsMasked
def test_secret_key_in_single_profile_source_is_masked(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.chdir(tmp_path)
    (tmp_path / ".env.staging").write_text(
        "db.password=secret\ndb.url=postgres://localhost:5432/staging\n", encoding="utf-8"
    )

    class StagingSettings(BaseSettings):
        model_config = SettingsConfigDict(extra="allow", env_file=".env.staging")

    ctx = _ctx(profiles=("staging",), settings=(StagingSettings(),))
    report = profiles_report(ctx)

    assert len(report["profileSources"]) == 1
    source = report["profileSources"][0]
    assert source["profile"] == "staging"
    pwd = next(p for p in source["properties"] if p["name"] == "db.password")
    assert pwd["masked"] is True
    assert pwd["value"] == "******"
    url = next(p for p in source["properties"] if p["name"] == "db.url")
    assert url["masked"] is False
    assert url["value"] == "postgres://localhost:5432/staging"


# ported: ProfileDiffMaskingTests.sameSecretKeyInTwoProfileSourcesBothMasked
def test_same_secret_key_in_two_profile_sources_both_masked(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.chdir(tmp_path)
    (tmp_path / ".env.dev").write_text("spring.datasource.password=dev-pass\n", encoding="utf-8")
    (tmp_path / ".env.prod").write_text("spring.datasource.password=prod-pass-different\n", encoding="utf-8")

    class AppSettings(BaseSettings):
        model_config = SettingsConfigDict(extra="allow", env_file=[".env.dev", ".env.prod"])

    ctx = _ctx(profiles=("dev", "prod"), settings=(AppSettings(),))
    report = profiles_report(ctx)

    assert len(report["profileSources"]) == 2
    dev_src = next(s for s in report["profileSources"] if s["profile"] == "dev")
    prod_src = next(s for s in report["profileSources"] if s["profile"] == "prod")

    dev_pwd = next(p for p in dev_src["properties"] if p["name"] == "spring.datasource.password")
    assert dev_pwd["masked"] is True
    assert dev_pwd["value"] == "******"

    prod_pwd = next(p for p in prod_src["properties"] if p["name"] == "spring.datasource.password")
    assert prod_pwd["masked"] is True
    assert prod_pwd["value"] == "******"


# ported: ProfileDiffMaskingTests.integerPropertyValueStringifiedInDto
def test_integer_property_value_stringified_in_dto(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.chdir(tmp_path)
    (tmp_path / ".env.test").write_text("server.port=8080\napp.secret.count=42\n", encoding="utf-8")

    class TestSettings(BaseSettings):
        model_config = SettingsConfigDict(extra="allow", env_file=".env.test")

    ctx = _ctx(profiles=("test",), settings=(TestSettings(),))
    report = profiles_report(ctx)

    assert len(report["profileSources"]) == 1
    source = report["profileSources"][0]
    port = next(p for p in source["properties"] if p["name"] == "server.port")
    assert port["value"] == "8080"
    assert port["masked"] is False
    cnt = next(p for p in source["properties"] if p["name"] == "app.secret.count")
    assert cnt["value"] == "******"
    assert cnt["masked"] is True


# ported: ProfileDiffMaskingTests.maskSecretsDisabledExposesSecretNamedKeyInPlainText
def test_mask_secrets_disabled_exposes_secret_named_key_in_plain_text(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.chdir(tmp_path)
    (tmp_path / ".env.ci").write_text("api.token=plaintext-token\n", encoding="utf-8")

    class CiSettings(BaseSettings):
        model_config = SettingsConfigDict(extra="allow", env_file=".env.ci")

    ctx = _ctx(mask=False, profiles=("ci",), settings=(CiSettings(),))
    report = profiles_report(ctx)

    assert len(report["profileSources"]) == 1
    source = report["profileSources"][0]
    tok = next(p for p in source["properties"] if p["name"] == "api.token")
    assert tok["masked"] is False
    assert tok["value"] == "plaintext-token"


# ported: ProfileDiffMaskingTests.nonSecretKeyIsNeverMaskedRegardlessOfValue
def test_non_secret_key_is_never_masked_regardless_of_value(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.chdir(tmp_path)
    (tmp_path / ".env.perf").write_text("spring.application.name=boot-ui-perf\n", encoding="utf-8")

    class PerfSettings(BaseSettings):
        model_config = SettingsConfigDict(extra="allow", env_file=".env.perf")

    ctx = _ctx(profiles=("perf",), settings=(PerfSettings(),))
    report = profiles_report(ctx)

    assert len(report["profileSources"]) == 1
    source = report["profileSources"][0]
    app_name = next(p for p in source["properties"] if p["name"] == "spring.application.name")
    assert app_name["masked"] is False
    assert app_name["value"] == "boot-ui-perf"


# ported: ProfileDiffMaskingTests.nullPropertyValueKeptAsNullInDto
def test_null_property_value_kept_as_null_in_dto(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.chdir(tmp_path)
    (tmp_path / ".env.nulltest").write_text("nullable.key\n", encoding="utf-8")

    class NullSettings(BaseSettings):
        model_config = SettingsConfigDict(extra="allow", env_file=".env.nulltest")

    ctx = _ctx(profiles=("nulltest",), settings=(NullSettings(),))
    report = profiles_report(ctx)

    assert len(report["profileSources"]) == 1
    source = report["profileSources"][0]
    entry = next(p for p in source["properties"] if p["name"] == "nullable.key")
    assert entry["value"] is None
    assert entry["masked"] is False


def test_profile_env_values_are_never_interpolated(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("SECRET_FROM_ENVIRON", "super-secret-pw")
    (tmp_path / ".env.prod").write_text(
        "DATABASE_URL=postgresql://user:hunter2@db/prod\nINDIRECT=${SECRET_FROM_ENVIRON}\n", encoding="utf-8"
    )

    class ProdSettings(BaseSettings):
        model_config = SettingsConfigDict(extra="allow", env_file=".env.prod")

    ctx = _ctx(profiles=("prod",), settings=(ProdSettings(),))
    report = profiles_report(ctx)

    assert len(report["profileSources"]) == 1
    source = report["profileSources"][0]
    indirect = next(p for p in source["properties"] if p["name"] == "INDIRECT")
    assert indirect["value"] == "${SECRET_FROM_ENVIRON}"
    assert "super-secret-pw" not in str(report)
    db = next(p for p in source["properties"] if p["name"] == "DATABASE_URL")
    assert db["masked"] is True
    assert "hunter2" not in str(db["value"])


def test_profile_diff_canary_secrets_masked_under_innocent_names(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.chdir(tmp_path)
    content = (
        "PUBLIC_ENDPOINT=https://user:secretpass@api.service.internal/v1\n"
        "CACHE_KEY_HEADER=eyJhbGciOiJIUzI1NiJ9.eyJzdWIiOiJjYW5hcnkifQ.c2lnbmF0dXJlLWJ5dGVz\n"
        "EXTERNAL_ID=AKIAIOSFODNN7EXAMPLE\n"
        "PLAIN_NUMBER=12345\n"
    )
    (tmp_path / ".env.canary").write_text(content, encoding="utf-8")

    class CanarySettings(BaseSettings):
        model_config = SettingsConfigDict(extra="allow", env_file=".env.canary")

    ctx = _ctx(profiles=("canary",), settings=(CanarySettings(),))
    report = profiles_report(ctx)

    assert len(report["profileSources"]) == 1
    source = report["profileSources"][0]
    url_prop = next(p for p in source["properties"] if p["name"] == "PUBLIC_ENDPOINT")
    assert url_prop["masked"] is True
    assert "secretpass" not in str(url_prop["value"])

    jwt_prop = next(p for p in source["properties"] if p["name"] == "CACHE_KEY_HEADER")
    assert jwt_prop["masked"] is True
    assert jwt_prop["value"] == "******"

    aws_prop = next(p for p in source["properties"] if p["name"] == "EXTERNAL_ID")
    assert aws_prop["masked"] is True
    assert aws_prop["value"] == "******"

    plain_prop = next(p for p in source["properties"] if p["name"] == "PLAIN_NUMBER")
    assert plain_prop["masked"] is False
    assert plain_prop["value"] == "12345"


def test_profile_sources_are_confined_and_bounded(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    project_root = tmp_path / "project"
    project_root.mkdir()
    monkeypatch.chdir(project_root)

    # 1. Oversized file (> 256 KiB)
    oversized = project_root / ".env.large"
    oversized.write_text("LARGE_KEY=" + "A" * (260 * 1024) + "\n", encoding="utf-8")

    # 2. Undecodable file
    undecodable = project_root / ".env.bad"
    undecodable.write_bytes(b"KEY=\xff\xfe\x00\x00bad\n")

    # 3. .. path escaping root
    escaped_dir = tmp_path / "escaped"
    escaped_dir.mkdir()
    (escaped_dir / ".env.esc").write_text("ESC_KEY=val\n", encoding="utf-8")

    # 4. Legitimate file
    (project_root / ".env.valid").write_text("VALID_KEY=valid_val\n", encoding="utf-8")

    declared = [".env.large", ".env.bad", "../escaped/.env.esc", ".env.valid"]

    class ConfinedSettings(BaseSettings):
        model_config = SettingsConfigDict(extra="allow", env_file=declared)

    ctx = _ctx(profiles=("valid",), settings=(ConfinedSettings.__new__(ConfinedSettings),))
    report = profiles_report(ctx)

    profiles = [s["profile"] for s in report["profileSources"]]
    assert "valid" in profiles
    assert "large" not in profiles
    assert "bad" not in profiles
    assert "esc" not in profiles


def test_profile_sources_confined_symlinks(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    project_root = tmp_path / "project"
    project_root.mkdir()
    outside = tmp_path / "outside"
    outside.mkdir()
    monkeypatch.chdir(project_root)

    outside_file = outside / ".env.symoutside"
    outside_file.write_text("OUTSIDE_KEY=val\n", encoding="utf-8")
    symlink_outside = project_root / ".env.symoutside"

    inside_file = project_root / ".env.reallocal"
    inside_file.write_text("LOCAL_KEY=val\n", encoding="utf-8")
    symlink_inside = project_root / ".env.symlocal"

    try:
        symlink_outside.symlink_to(outside_file)
        symlink_inside.symlink_to(inside_file)
    except (OSError, NotImplementedError) as exc:
        pytest.skip(f"symlinks not supported or permitted on this platform: {exc}")

    class SymlinkSettings(BaseSettings):
        model_config = SettingsConfigDict(extra="allow", env_file=[".env.symoutside", ".env.symlocal"])

    ctx = _ctx(profiles=("symoutside", "symlocal"), settings=(SymlinkSettings.__new__(SymlinkSettings),))
    report = profiles_report(ctx)

    profiles = [s["profile"] for s in report["profileSources"]]
    assert "symoutside" not in profiles
    assert "symlocal" in profiles


def test_profile_sources_absolute_paths(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    project_root = tmp_path / "project"
    project_root.mkdir()
    monkeypatch.chdir(project_root)

    abs_file = project_root / ".env.abs"
    abs_file.write_text("ABS_KEY=abs_val\n", encoding="utf-8")

    class AbsSettings(BaseSettings):
        model_config = SettingsConfigDict(extra="allow", env_file=abs_file.resolve())

    ctx = _ctx(profiles=("abs",), settings=(AbsSettings.__new__(AbsSettings),))
    report = profiles_report(ctx)

    profiles = [s["profile"] for s in report["profileSources"]]
    assert "abs" in profiles


def test_profile_sources_follow_the_apps_env_file_resolution(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    project_root = tmp_path / "repo"
    project_root.mkdir()
    pkg_dir = project_root / "src" / "myapp"
    pkg_dir.mkdir(parents=True)

    # .env.prod beside pyproject.toml
    (project_root / "pyproject.toml").write_text("[project]\nname='myapp'\n", encoding="utf-8")
    (project_root / ".env.prod").write_text("APP_MODE=production\n", encoding="utf-8")

    monkeypatch.chdir(project_root)

    class AppSettings(BaseSettings):
        model_config = SettingsConfigDict(extra="allow", env_file=".env.prod")

    ctx = _ctx(profiles=("prod",), settings=(AppSettings(),))
    report = profiles_report(ctx)

    assert len(report["profileSources"]) == 1
    source = report["profileSources"][0]
    assert source["profile"] == "prod"
    mode = next(p for p in source["properties"] if p["name"] == "APP_MODE")
    assert mode["value"] == "production"


def test_profile_env_parser_edge_cases() -> None:
    content = (
        "\ufeff# Leading comment with BOM\n"
        "export KEY1=value1\r\n"
        "KEY2='single quoted with # inside'\n"
        'KEY3="double quoted with # inside and \\"escaped\\""\r\n'
        "# Another comment line\n"
        "KEY4=unquoted_val # inline comment\n"
        'KEY5=""\n'
        "KEY6=\n"
        "KEY7=bare value with spaces\n"
        "KEY8=\"nested 'single'\"\n"
        "KEY9='nested \"double\"'\n"
    )
    parsed = dict(parse_env(content))
    expected = {
        "KEY1": "value1",
        "KEY2": "single quoted with # inside",
        "KEY3": 'double quoted with # inside and "escaped"',
        "KEY4": "unquoted_val",
        "KEY5": "",
        "KEY6": "",
        "KEY7": "bare value with spaces",
        "KEY8": "nested 'single'",
        "KEY9": 'nested "double"',
    }
    assert parsed == expected


def test_profile_diff_golden_shape_23(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.chdir(tmp_path)
    (tmp_path / ".env.full").write_text("ledger.tenant.claim=tenant_id\n", encoding="utf-8")

    class FullSettings(BaseSettings):
        model_config = SettingsConfigDict(extra="allow", env_file=".env.full")

    ctx = _ctx(profiles=("full",), settings=(FullSettings(),))
    report = profiles_report(ctx)

    golden_path = FIXTURES / "profile-diff" / "captured.json"
    golden_doc = json.loads(golden_path.read_text(encoding="utf-8"))

    assert set(report.keys()) == set(golden_doc.keys())
    assert report["activeProfiles"] == golden_doc["activeProfiles"]
    assert len(report["profileSources"]) >= 1
    src = report["profileSources"][0]
    golden_src = golden_doc["profileSources"][0]
    assert set(src.keys()) == set(golden_src.keys())
    assert src["profile"] == golden_src["profile"]
    prop = src["properties"][0]
    golden_prop = golden_src["properties"][0]
    assert set(prop.keys()) == set(golden_prop.keys())
    assert prop["name"] == golden_prop["name"]
    assert prop["value"] == golden_prop["value"]
    assert prop["masked"] == golden_prop["masked"]
    assert prop["override"] == golden_prop["override"]
    assert prop["description"] == golden_prop["description"]
    assert prop["defaultValue"] == golden_prop["defaultValue"]
    assert prop["origin"] == golden_prop["origin"]
    assert prop["source"] == src["sourceName"]


def test_profile_diff_has_no_side_effects(
    no_side_effects: SideEffectGuard, tmp_state_dir: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.chdir(tmp_state_dir)
    (tmp_state_dir / ".env.dev").write_text("SAFE=fixture\n", encoding="utf-8")

    class DevSettings(BaseSettings):
        model_config = SettingsConfigDict(extra="allow", env_file=".env.dev")

    app = FastAPI()
    install(
        app,
        show_banner=False,
        config_scan=False,
        enabled="ON",
        state_dir=str(tmp_state_dir),
        settings=DevSettings(),
    )
    client = TestClient(app, base_url="http://localhost", client=("127.0.0.1", 50000))
    no_side_effects.unblock_network()
    with client:
        no_side_effects.block_network()
        no_side_effects.rebaseline()
        response = client.get("/sharpit/api/profile-diff")
        assert response.status_code == 200
        report = response.json()
        assert "profileSources" in report
        assert report["profileSources"][0]["properties"][0]["value"] == "fixture"
        no_side_effects.finish()  # before the shutdown, which is no read
    assert no_side_effects.violations == []


@pytest.mark.parametrize("nested_delimiter", [None, "__"])
def test_nested_secret_json_is_masked_get_and_mcp(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, nested_delimiter: str | None
) -> None:
    from pydantic import BaseModel

    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("SHARPIT_PROFILES", "prod")
    (tmp_path / ".env.prod").write_text('DB={"token":"plainsecretvalue123"}\n', encoding="utf-8")

    class Db(BaseModel):
        token: SecretStr

    class S(BaseSettings):
        model_config = SettingsConfigDict(extra="allow", env_file=".env.prod", env_nested_delimiter=nested_delimiter)
        db: Db

    app = FastAPI()
    handle = install(app, show_banner=False, config_scan=False, enabled="ON", settings=S(db=Db(token="x")))
    client = TestClient(app, base_url="http://localhost", client=("127.0.0.1", 50000))
    route = client.get("/sharpit/api/profile-diff")
    assert route.status_code == 200
    route_prop = next(p for p in route.json()["profileSources"][0]["properties"] if p["name"] == "DB")
    mcp_prop = next(
        p
        for p in call_tool(CallContext(handle.context, {}), "get_profile_diff", {}, via="mcp")["profileSources"][0][
            "properties"
        ]
        if p["name"] == "DB"
    )
    cfg = config_report(handle.context, None, None, False, None, None)
    cfg_prop = next(p for p in cfg["properties"] if p["name"].startswith("DB"))
    assert route_prop["value"] == cfg_prop["value"]
    assert route_prop["masked"] is True
    assert mcp_prop["value"] == cfg_prop["value"]
    assert mcp_prop["masked"] is True


def test_full_exposure_secret_typed_profile_matches_configuration(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("SHARPIT_PROFILES", "prod")
    (tmp_path / ".env.prod").write_text("SIGNING=plainsecretvalue123\n", encoding="utf-8")

    class S(BaseSettings):
        model_config = SettingsConfigDict(extra="allow", env_file=".env.prod")
        signing: SecretStr

    app = FastAPI()
    handle = install(
        app,
        show_banner=False,
        config_scan=False,
        enabled="ON",
        settings=S(signing="plainsecretvalue123"),
        expose_values="FULL",
    )
    client = TestClient(app, base_url="http://localhost", client=("127.0.0.1", 50000))
    route = client.get("/sharpit/api/profile-diff")
    assert route.status_code == 200
    expected = next(
        p for p in config_report(handle.context, None, None, False, None, None)["properties"] if p["name"] == "SIGNING"
    )
    route_prop = next(p for p in route.json()["profileSources"][0]["properties"] if p["name"] == "SIGNING")
    mcp_prop = next(
        p
        for p in call_tool(CallContext(handle.context, {}), "get_profile_diff", {}, via="mcp")["profileSources"][0][
            "properties"
        ]
        if p["name"] == "SIGNING"
    )
    assert route_prop["value"] == expected["value"]
    assert route_prop["masked"] == expected["masked"]
    assert mcp_prop["value"] == expected["value"]
    assert mcp_prop["masked"] == expected["masked"]


def test_profile_diff_utf8_bom_is_removed_get_and_mcp(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("SHARPIT_PROFILES", "prod")
    (tmp_path / ".env.prod").write_bytes(b"\xef\xbb\xbfSIGNING=plainsecretvalue123\n")
    content = _read(tmp_path / ".env.prod")
    assert content is not None
    assert not content.startswith("\ufeff")

    class S(BaseSettings):
        model_config = SettingsConfigDict(extra="allow", env_file=".env.prod")
        signing: SecretStr = SecretStr("x")

    app = FastAPI()
    handle = install(app, show_banner=False, config_scan=False, enabled="ON", settings=S.__new__(S))
    client = TestClient(app, base_url="http://localhost", client=("127.0.0.1", 50000))
    route = client.get("/sharpit/api/profile-diff")
    assert route.status_code == 200
    route_props = route.json()["profileSources"][0]["properties"]
    mcp_props = call_tool(CallContext(handle.context, {}), "get_profile_diff", {}, via="mcp")["profileSources"][0][
        "properties"
    ]
    assert [p["name"] for p in route_props] == ["SIGNING"]
    assert route_props[0]["masked"] is True
    assert [p["name"] for p in mcp_props] == ["SIGNING"]
    assert mcp_props[0]["masked"] is True


def test_profile_diff_unknown_encoding_fails_closed_get_and_mcp(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("SHARPIT_PROFILES", "prod")
    (tmp_path / ".env.prod").write_bytes(b"SAFE=visible\n")

    class S(BaseSettings):
        model_config = SettingsConfigDict(extra="allow", env_file=".env.prod", env_file_encoding="unknown-codec")

    app = FastAPI()
    handle = install(app, show_banner=False, config_scan=False, enabled="ON", settings=S.__new__(S))
    client = TestClient(app, base_url="http://localhost", client=("127.0.0.1", 50000), raise_server_exceptions=False)
    try:
        route = client.get("/sharpit/api/profile-diff")
        route_status = route.status_code
        route_sources = route.json()["profileSources"] if route_status == 200 else "internal error"
    except Exception:
        route_status, route_sources = None, "internal error"
    try:
        mcp_report = call_tool(CallContext(handle.context, {}), "get_profile_diff", {}, via="mcp")
        mcp_sources = mcp_report.get("profileSources", "internal error")
    except Exception:
        mcp_sources = "internal error"
    assert route_status == 200
    assert route_sources == []
    assert mcp_sources == []


def test_profile_diff_refuses_absolute_env_file_outside_root_get_and_mcp(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root, outside = tmp_path / "root", tmp_path / "outside"
    root.mkdir()
    outside.mkdir()
    (outside / ".env.prod").write_text("SAFE=visible\n", encoding="utf-8")
    monkeypatch.chdir(root)
    monkeypatch.setenv("SHARPIT_PROFILES", "prod")

    class S(BaseSettings):
        model_config = SettingsConfigDict(extra="allow", env_file=outside / ".env.prod")

    app = FastAPI()
    handle = install(app, show_banner=False, config_scan=False, enabled="ON", settings=S())
    client = TestClient(app, base_url="http://localhost", client=("127.0.0.1", 50000))
    route = client.get("/sharpit/api/profile-diff")
    assert route.status_code == 200
    assert route.json()["profileSources"] == []
    assert call_tool(CallContext(handle.context, {}), "get_profile_diff", {}, via="mcp")["profileSources"] == []


def test_profile_diff_dotenv_import_error_shows_nothing_get_and_mcp(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import builtins

    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("SHARPIT_PROFILES", "prod")
    (tmp_path / ".env.prod").write_text("SAFE=visible\n", encoding="utf-8")

    class S(BaseSettings):
        model_config = SettingsConfigDict(extra="allow", env_file=".env.prod")

    app = FastAPI()
    handle = install(app, show_banner=False, config_scan=False, enabled="ON", settings=S())
    original_import = builtins.__import__

    def without_dotenv(name: str, *args: object, **kwargs: object) -> object:
        if name == "dotenv":
            raise ImportError("dotenv unavailable")
        return original_import(name, *args, **kwargs)

    monkeypatch.setattr(builtins, "__import__", without_dotenv)
    client = TestClient(app, base_url="http://localhost", client=("127.0.0.1", 50000))
    route = client.get("/sharpit/api/profile-diff")
    assert route.status_code == 200
    assert route.json()["profileSources"] == []
    assert call_tool(CallContext(handle.context, {}), "get_profile_diff", {}, via="mcp")["profileSources"] == []


def test_secret_str_innocent_name_masked_get_and_mcp(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("SHARPIT_PROFILES", "prod")
    (tmp_path / ".env.prod").write_text("SIGNING=plainsecretvalue123\n", encoding="utf-8")

    class S(BaseSettings):
        model_config = SettingsConfigDict(extra="allow", env_file=".env.prod")
        signing: SecretStr

    settings_inst = S(signing="plainsecretvalue123")

    app = FastAPI()
    handle = install(
        app,
        show_banner=False,
        config_scan=False,
        enabled="ON",
        settings=settings_inst,
    )
    client = TestClient(app, base_url="http://localhost", client=("127.0.0.1", 50000))

    # 1. GET route
    resp = client.get("/sharpit/api/profile-diff")
    assert resp.status_code == 200
    report = resp.json()
    assert len(report["profileSources"]) == 1
    src = report["profileSources"][0]
    prop = next(p for p in src["properties"] if p["name"] == "SIGNING")
    assert prop["masked"] is True
    assert prop["value"] == "******"

    # 2. MCP tool
    mcp_report = call_tool(CallContext(handle.context, {}), "get_profile_diff", {}, via="mcp")
    assert len(mcp_report["profileSources"]) == 1
    mcp_src = mcp_report["profileSources"][0]
    mcp_prop = next(p for p in mcp_src["properties"] if p["name"] == "SIGNING")
    assert mcp_prop["masked"] is True
    assert mcp_prop["value"] == "******"

    # 3. Configuration parity check
    cfg = config_report(handle.context, None, None, False, None, None)
    cfg_prop = next(p for p in cfg["properties"] if p["name"] == "SIGNING")
    assert cfg_prop["masked"] is True
    assert cfg_prop["value"] == "******"


def test_multiline_private_key_env_parsing_get_and_mcp(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("SHARPIT_PROFILES", "prod")
    content = 'CERT="-----BEGIN RSA PRIVATE KEY-----\n...gunV==\npassword=hunter2\n-----END RSA PRIVATE KEY-----"\n'
    (tmp_path / ".env.prod").write_text(content, encoding="utf-8")

    class KeySettings(BaseSettings):
        model_config = SettingsConfigDict(extra="allow", env_file=".env.prod")

    app = FastAPI()
    handle = install(
        app,
        show_banner=False,
        config_scan=False,
        enabled="ON",
        settings=KeySettings(),
    )
    client = TestClient(app, base_url="http://localhost", client=("127.0.0.1", 50000))

    # 1. GET route
    resp = client.get("/sharpit/api/profile-diff")
    assert resp.status_code == 200
    report = resp.json()
    assert len(report["profileSources"]) == 1
    src = report["profileSources"][0]
    names = [p["name"] for p in src["properties"]]
    assert names == ["CERT"]
    cert_prop = src["properties"][0]
    assert cert_prop["masked"] is True
    assert "hunter2" not in str(cert_prop["value"])
    assert "gunV" not in str(cert_prop["value"])
    assert all(p["name"] != "password" for p in src["properties"])
    assert all("gunV" not in p["name"] for p in src["properties"])

    # 2. MCP tool
    mcp_report = call_tool(CallContext(handle.context, {}), "get_profile_diff", {}, via="mcp")
    assert len(mcp_report["profileSources"]) == 1
    mcp_src = mcp_report["profileSources"][0]
    mcp_names = [p["name"] for p in mcp_src["properties"]]
    assert mcp_names == ["CERT"]
    mcp_cert = mcp_src["properties"][0]
    assert mcp_cert["masked"] is True
    assert "hunter2" not in str(mcp_cert["value"])
    assert all(p["name"] != "password" for p in mcp_src["properties"])


def test_env_file_encoding_honoured(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("SHARPIT_PROFILES", "latin,badutf")
    (tmp_path / ".env.latin").write_bytes("APP_GREETING=café\n".encode("latin-1"))
    (tmp_path / ".env.badutf").write_bytes(b"BAD=\xff\xfe\x00\x00\n")

    class LatinSettings(BaseSettings):
        model_config = SettingsConfigDict(extra="allow", env_file=".env.latin", env_file_encoding="latin-1")

    class BadUtfSettings(BaseSettings):
        model_config = SettingsConfigDict(extra="allow", env_file=".env.badutf")

    app = FastAPI()
    handle = install(
        app,
        show_banner=False,
        config_scan=False,
        enabled="ON",
        settings=(LatinSettings.__new__(LatinSettings), BadUtfSettings.__new__(BadUtfSettings)),
    )
    client = TestClient(app, base_url="http://localhost", client=("127.0.0.1", 50000))

    # 1. GET route
    resp = client.get("/sharpit/api/profile-diff")
    assert resp.status_code == 200
    report = resp.json()
    profiles = [s["profile"] for s in report["profileSources"]]
    assert "latin" in profiles
    assert "badutf" not in profiles
    latin_src = next(s for s in report["profileSources"] if s["profile"] == "latin")
    prop = next(p for p in latin_src["properties"] if p["name"] == "APP_GREETING")
    assert prop["value"] == "café"

    # 2. MCP tool
    mcp_report = call_tool(CallContext(handle.context, {}), "get_profile_diff", {}, via="mcp")
    mcp_profiles = [s["profile"] for s in mcp_report["profileSources"]]
    assert "latin" in mcp_profiles
    assert "badutf" not in mcp_profiles
    mcp_latin_src = next(s for s in mcp_report["profileSources"] if s["profile"] == "latin")
    mcp_prop = next(p for p in mcp_latin_src["properties"] if p["name"] == "APP_GREETING")
    assert mcp_prop["value"] == "café"


def test_profile_diff_leak_row1_dict_model_delim_get_and_mcp(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("SHARPIT_PROFILES", "prod")
    (tmp_path / ".env.prod").write_text("DB__a__signing=plainsecret_row1\n", encoding="utf-8")

    class Db(BaseModel):
        signing: SecretStr

    class S(BaseSettings):
        model_config = SettingsConfigDict(extra="ignore", env_file=".env.prod", env_nested_delimiter="__")
        db: dict[str, Db] = {}

    app = FastAPI()
    handle = install(app, show_banner=False, config_scan=False, enabled="ON", settings=S())
    client = TestClient(app, base_url="http://localhost", client=("127.0.0.1", 50000))

    resp = client.get("/sharpit/api/profile-diff")
    assert resp.status_code == 200
    prop = next(p for p in resp.json()["profileSources"][0]["properties"] if p["name"] == "DB__a__signing")
    assert prop["masked"] is True
    assert prop["value"] == "******"

    mcp = call_tool(CallContext(handle.context, {}), "get_profile_diff", {}, via="mcp")
    mcp_prop = next(p for p in mcp["profileSources"][0]["properties"] if p["name"] == "DB__a__signing")
    assert mcp_prop["masked"] is True
    assert mcp_prop["value"] == "******"


def test_profile_diff_leak_row2_dict_secret_delim_get_and_mcp(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("SHARPIT_PROFILES", "prod")
    (tmp_path / ".env.prod").write_text("TOKS__a=plainsecret_row2\n", encoding="utf-8")

    class S(BaseSettings):
        model_config = SettingsConfigDict(extra="ignore", env_file=".env.prod", env_nested_delimiter="__")
        toks: dict[str, SecretStr] = {}

    app = FastAPI()
    handle = install(app, show_banner=False, config_scan=False, enabled="ON", settings=S())
    client = TestClient(app, base_url="http://localhost", client=("127.0.0.1", 50000))

    resp = client.get("/sharpit/api/profile-diff")
    assert resp.status_code == 200
    prop = next(p for p in resp.json()["profileSources"][0]["properties"] if p["name"] == "TOKS__a")
    assert prop["masked"] is True
    assert prop["value"] == "******"

    mcp = call_tool(CallContext(handle.context, {}), "get_profile_diff", {}, via="mcp")
    mcp_prop = next(p for p in mcp["profileSources"][0]["properties"] if p["name"] == "TOKS__a")
    assert mcp_prop["masked"] is True
    assert mcp_prop["value"] == "******"


def test_profile_diff_leak_row3_annotated_model_delim_get_and_mcp(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("SHARPIT_PROFILES", "prod")
    (tmp_path / ".env.prod").write_text("DB__SIGNING=plainsecret_row3\n", encoding="utf-8")

    class Db(BaseModel):
        signing: SecretStr

    class S(BaseSettings):
        model_config = SettingsConfigDict(extra="ignore", env_file=".env.prod", env_nested_delimiter="__")
        db: Annotated[Db, Field()] | None = None

    app = FastAPI()
    handle = install(app, show_banner=False, config_scan=False, enabled="ON", settings=S())
    client = TestClient(app, base_url="http://localhost", client=("127.0.0.1", 50000))

    resp = client.get("/sharpit/api/profile-diff")
    assert resp.status_code == 200
    prop = next(p for p in resp.json()["profileSources"][0]["properties"] if p["name"] == "DB__SIGNING")
    assert prop["masked"] is True
    assert prop["value"] == "******"

    mcp = call_tool(CallContext(handle.context, {}), "get_profile_diff", {}, via="mcp")
    mcp_prop = next(p for p in mcp["profileSources"][0]["properties"] if p["name"] == "DB__SIGNING")
    assert mcp_prop["masked"] is True
    assert mcp_prop["value"] == "******"


def test_profile_diff_leak_row4_inner_alias_delim_get_and_mcp(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("SHARPIT_PROFILES", "prod")
    (tmp_path / ".env.prod").write_text("DB__tkn=plainsecret_row4\n", encoding="utf-8")

    class DbAlias(BaseModel):
        token: SecretStr = Field(alias="tkn")

    class S(BaseSettings):
        model_config = SettingsConfigDict(extra="ignore", env_file=".env.prod", env_nested_delimiter="__")
        db: DbAlias | None = None

    app = FastAPI()
    handle = install(app, show_banner=False, config_scan=False, enabled="ON", settings=S())
    client = TestClient(app, base_url="http://localhost", client=("127.0.0.1", 50000))

    resp = client.get("/sharpit/api/profile-diff")
    assert resp.status_code == 200
    prop = next(p for p in resp.json()["profileSources"][0]["properties"] if p["name"] == "DB__tkn")
    assert prop["masked"] is True
    assert prop["value"] == "******"

    mcp = call_tool(CallContext(handle.context, {}), "get_profile_diff", {}, via="mcp")
    mcp_prop = next(p for p in mcp["profileSources"][0]["properties"] if p["name"] == "DB__tkn")
    assert mcp_prop["masked"] is True
    assert mcp_prop["value"] == "******"


def test_profile_diff_leak_row5_dataclass_typeddict_json_get_and_mcp(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("SHARPIT_PROFILES", "prod")
    (tmp_path / ".env.prod").write_text(
        'TD={"token":"plainsecret_td"}\nPDC={"token":"plainsecret_pdc"}\nSDC={"token":"plainsecret_sdc"}\n',
        encoding="utf-8",
    )

    class TD(TypedDict):
        token: SecretStr

    @pdataclass
    class PDC:
        token: SecretStr

    @dataclasses.dataclass
    class SDC:
        token: SecretStr

    class S(BaseSettings):
        model_config = SettingsConfigDict(extra="ignore", env_file=".env.prod")
        td: TD | None = None
        pdc: PDC | None = None
        sdc: SDC | None = None

    app = FastAPI()
    handle = install(app, show_banner=False, config_scan=False, enabled="ON", settings=S())
    client = TestClient(app, base_url="http://localhost", client=("127.0.0.1", 50000))

    resp = client.get("/sharpit/api/profile-diff")
    assert resp.status_code == 200
    props = {p["name"]: p for p in resp.json()["profileSources"][0]["properties"]}
    assert props["TD"]["masked"] is True
    assert props["TD"]["value"] == "******"
    assert props["PDC"]["masked"] is True
    assert props["PDC"]["value"] == "******"
    assert props["SDC"]["masked"] is True
    assert props["SDC"]["value"] == "******"

    mcp = call_tool(CallContext(handle.context, {}), "get_profile_diff", {}, via="mcp")
    mcp_props = {p["name"]: p for p in mcp["profileSources"][0]["properties"]}
    assert mcp_props["TD"]["masked"] is True
    assert mcp_props["TD"]["value"] == "******"
    assert mcp_props["PDC"]["masked"] is True
    assert mcp_props["PDC"]["value"] == "******"
    assert mcp_props["SDC"]["masked"] is True
    assert mcp_props["SDC"]["value"] == "******"


def test_profile_diff_leak_row6_pydantic_secret_get_and_mcp(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    Secret = getattr(pydantic, "Secret", None)
    if Secret is None:
        pytest.skip("pydantic.Secret not available")

    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("SHARPIT_PROFILES", "prod")
    (tmp_path / ".env.prod").write_text("TOK=plainsecret_row6\n", encoding="utf-8")

    class S(BaseSettings):
        model_config = SettingsConfigDict(extra="ignore", env_file=".env.prod")
        tok: Secret[str] | None = None  # type: ignore[valid-type]

    app = FastAPI()
    handle = install(app, show_banner=False, config_scan=False, enabled="ON", settings=S())
    client = TestClient(app, base_url="http://localhost", client=("127.0.0.1", 50000))

    resp = client.get("/sharpit/api/profile-diff")
    assert resp.status_code == 200
    prop = next(p for p in resp.json()["profileSources"][0]["properties"] if p["name"] == "TOK")
    assert prop["masked"] is True
    assert prop["value"] == "******"

    mcp = call_tool(CallContext(handle.context, {}), "get_profile_diff", {}, via="mcp")
    mcp_prop = next(p for p in mcp["profileSources"][0]["properties"] if p["name"] == "TOK")
    assert mcp_prop["masked"] is True
    assert mcp_prop["value"] == "******"


def test_profile_diff_allow_list_control_get_and_mcp(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    class EnvEnum(StrEnum):
        PROD = "prod"

    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("SHARPIT_PROFILES", "prod")
    (tmp_path / ".env.prod").write_text('PORT=9000\nENV=prod\nTAGS=["web","api"]\n', encoding="utf-8")

    class S(BaseSettings):
        model_config = SettingsConfigDict(extra="ignore", env_file=".env.prod")
        port: int = 8080
        env: EnvEnum = EnvEnum.PROD
        tags: list[str] = []

    app = FastAPI()
    handle = install(app, show_banner=False, config_scan=False, enabled="ON", settings=S())
    client = TestClient(app, base_url="http://localhost", client=("127.0.0.1", 50000))

    # 1. GET route
    resp = client.get("/sharpit/api/profile-diff")
    assert resp.status_code == 200
    props = {p["name"]: p for p in resp.json()["profileSources"][0]["properties"]}
    assert props["PORT"]["masked"] is False
    assert props["PORT"]["value"] == "9000"
    assert props["ENV"]["masked"] is False
    assert props["ENV"]["value"] == "prod"
    assert props["TAGS"]["masked"] is False
    assert props["TAGS"]["value"] == '["web","api"]'

    # 2. MCP tool
    mcp = call_tool(CallContext(handle.context, {}), "get_profile_diff", {}, via="mcp")
    mcp_props = {p["name"]: p for p in mcp["profileSources"][0]["properties"]}
    assert mcp_props["PORT"]["masked"] is False
    assert mcp_props["PORT"]["value"] == "9000"
    assert mcp_props["ENV"]["masked"] is False
    assert mcp_props["ENV"]["value"] == "prod"
    assert mcp_props["TAGS"]["masked"] is False
    assert mcp_props["TAGS"]["value"] == '["web","api"]'


def _assert_profile_key_masked(settings: tuple[object, ...], key: str) -> None:
    """The key is masked by both the GET route and MCP, as Configuration masks it."""
    app = FastAPI()
    handle = install(app, show_banner=False, config_scan=False, enabled="ON", settings=settings)
    client = TestClient(app, base_url="http://localhost", client=("127.0.0.1", 50000))

    resp = client.get("/sharpit/api/profile-diff")
    assert resp.status_code == 200
    prop = next(p for p in resp.json()["profileSources"][0]["properties"] if p["name"] == key)
    assert prop["masked"] is True
    assert prop["value"] == "******"

    mcp = call_tool(CallContext(handle.context, {}), "get_profile_diff", {}, via="mcp")
    mcp_prop = next(p for p in mcp["profileSources"][0]["properties"] if p["name"] == key)
    assert mcp_prop["masked"] is True
    assert mcp_prop["value"] == "******"


def test_profile_diff_safe_key_masked_by_field_alias_get_and_mcp(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Configuration masks by the field's own name (API_TOKEN); the .env key X is innocent.
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("SHARPIT_PROFILES", "prod")
    (tmp_path / ".env.prod").write_text("X=zqx01\n", encoding="utf-8")

    class S(BaseSettings):
        model_config = SettingsConfigDict(extra="ignore", env_file=".env.prod")
        f: str | None = Field(None, validation_alias=AliasChoices("API_TOKEN", "x"))

    _assert_profile_key_masked((S(),), "X")


class _Sig(BaseModel):
    sig: SecretStr


def test_profile_diff_exact_safe_match_does_not_hide_unsafe_delimited_get_and_mcp(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("SHARPIT_PROFILES", "prod")
    (tmp_path / ".env.prod").write_text("DB__SIG=zqx\n", encoding="utf-8")

    class S(BaseSettings):
        model_config = SettingsConfigDict(extra="ignore", env_file=".env.prod", env_nested_delimiter="__")
        db: _Sig | None = None
        db__sig: str | None = None

    _assert_profile_key_masked((S(),), "DB__SIG")


def test_profile_diff_exact_safe_match_in_other_model_does_not_hide_unsafe_delimited_get_and_mcp(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("SHARPIT_PROFILES", "prod")
    (tmp_path / ".env.prod").write_text("DB__SIG=zqx\n", encoding="utf-8")

    class Plain(BaseSettings):
        model_config = SettingsConfigDict(extra="ignore", env_file=".env.prod", env_nested_delimiter="__")
        db__sig: str | None = None

    class Nested(BaseSettings):
        model_config = SettingsConfigDict(extra="ignore", env_file=".env.prod", env_nested_delimiter="__")
        db: _Sig | None = None

    _assert_profile_key_masked((Plain(), Nested()), "DB__SIG")


class _Lvl(Enum):
    TOKEN = "zqx_enum"
    PLAIN = "plain"


def _settings_class(annotations: dict[str, object], env: str) -> type[BaseSettings]:
    """One settings model reading ``.env.prod``, every field defaulting to None (annotations evaluated, not strings)."""
    namespace: dict[str, object] = {
        "__annotations__": annotations,
        "model_config": SettingsConfigDict(extra="ignore", env_file=env),
        **dict.fromkeys(annotations),
    }
    return type("S", (BaseSettings,), namespace)


@pytest.mark.parametrize(
    ("annotation", "line"),
    [
        pytest.param(list[str] | None, 'F=["password","zqx51"]', id="K51-list-str"),
        pytest.param(Path | None, "F=/etc/ssl/private/server.key", id="K52-path-keyfile"),
        pytest.param(_Lvl | None, "F=zqx_enum", id="K54-enum-member-token"),
        pytest.param(Json[list[str]] | None, 'F=["password","zqx42"]', id="K42-json-list-str"),
    ],
)
def test_profile_diff_compound_value_masked_as_configuration_get_and_mcp(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, annotation: object, line: str
) -> None:
    # Configuration renders these parsed values as text and masks by that text; the diff must too.
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("SHARPIT_PROFILES", "prod")
    (tmp_path / ".env.prod").write_text(line + "\n", encoding="utf-8")
    settings = _settings_class({"f": annotation}, ".env.prod")()

    cfg = config_report(_ctx(settings=(settings,)), None, None, False, None, None)
    assert next(p for p in cfg["properties"] if p["name"] == "F")["masked"] is True
    _assert_profile_key_masked((settings,), "F")


def test_profile_diff_compound_value_check_keeps_plain_values_in_clear_get_and_mcp(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("SHARPIT_PROFILES", "prod")
    (tmp_path / ".env.prod").write_text(
        "PORT=9000\nNAME=web\nIDS=[1,2]\nLOG_FILE=/var/log/app.log\nLEVEL=plain\n", encoding="utf-8"
    )
    cls = _settings_class(
        {
            "port": int | None,
            "name": str | None,
            "ids": list[int] | None,
            "log_file": Path | None,
            "level": _Lvl | None,
        },
        ".env.prod",
    )
    app = FastAPI()
    handle = install(app, show_banner=False, config_scan=False, enabled="ON", settings=cls())
    client = TestClient(app, base_url="http://localhost", client=("127.0.0.1", 50000))
    expected = {"PORT": "9000", "NAME": "web", "IDS": "[1,2]", "LOG_FILE": "/var/log/app.log", "LEVEL": "plain"}

    route = {p["name"]: p for p in client.get("/sharpit/api/profile-diff").json()["profileSources"][0]["properties"]}
    mcp = call_tool(CallContext(handle.context, {}), "get_profile_diff", {}, via="mcp")
    via_mcp = {p["name"]: p for p in mcp["profileSources"][0]["properties"]}
    for name, value in expected.items():
        assert route[name]["masked"] is False, name
        assert route[name]["value"] == value, name
        assert via_mcp[name]["masked"] is False, name
        assert via_mcp[name]["value"] == value, name


@pytest.mark.parametrize(
    "annotation",
    [
        pytest.param(Json[str] | None, id="K41-optional-json-str"),
        pytest.param(Json[str], id="top-level-json-str"),
    ],
)
def test_profile_diff_json_field_masked_whatever_its_inner_type_get_and_mcp(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, annotation: object
) -> None:
    # Json[...] anywhere in the annotation is not provably safe: the value is masked, whatever its inner type.
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("SHARPIT_PROFILES", "prod")
    (tmp_path / ".env.prod").write_text("F='\"zqx41\"'\n", encoding="utf-8")
    settings = _settings_class({"f": annotation}, ".env.prod")()

    _assert_profile_key_masked((settings,), "F")


class _LvM(Enum):
    TOKEN = "zqx_m"
    PLAIN = "plain"

    @classmethod
    def _missing_(cls, value: object) -> _LvM | None:
        return cls.TOKEN if isinstance(value, str) and value.lower().startswith("zqx") else None


class _Perm(Flag):
    READ = 1
    TOKEN = 2


@pytest.mark.parametrize(
    ("annotation", "line"),
    [
        pytest.param(_LvM | None, "F=zqx_alias", id="E03-enum-missing-hook"),
        pytest.param(list[_Perm] | None, "F=[3]", id="E08-list-flag-combined"),
        pytest.param(list[str] | None, r'F=["\u0070assword=zqx"]', id="J01-json-escaped-password"),
        pytest.param(list[str] | None, r'F=["postgres:\/\/u:zqx@h\/db"]', id="J02-json-escaped-url"),
        pytest.param(list[Path] | None, r'F=["\/run\/secr\u0065ts\/zqx"]', id="P09-json-escaped-path"),
    ],
)
def test_profile_diff_value_whose_text_differs_from_parsed_value_masked_get_and_mcp(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, annotation: object, line: str
) -> None:
    # The raw .env text hides what Configuration masks in the parsed value (an Enum hook, a Flag, JSON escapes).
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("SHARPIT_PROFILES", "prod")
    (tmp_path / ".env.prod").write_text(line + "\n", encoding="utf-8")
    settings = _settings_class({"f": annotation}, ".env.prod")()

    cfg = config_report(_ctx(settings=(settings,)), None, None, False, None, None)
    assert next(p for p in cfg["properties"] if p["name"] == "F")["masked"] is True
    _assert_profile_key_masked((settings,), "F")


def _to_url(v: object) -> object:
    return f"postgres://u:{v}@h/db" if isinstance(v, str) else v


def _url_settings(annotation: object, namespace: dict[str, object], env: object = ".env.prod") -> BaseSettings:
    """A settings model whose validators turn an innocent raw value into a URL with credentials."""
    body: dict[str, object] = {
        "__annotations__": {"f": annotation},
        "f": None,
        "model_config": SettingsConfigDict(extra="ignore", env_file=env),
        **namespace,
    }
    return type("S", (BaseSettings,), body)()


_FIELD_VALIDATOR = {"v": field_validator("f")(classmethod(lambda cls, v: _to_url(v)))}  # pyright: ignore[reportUnknownLambdaType, reportUnknownArgumentType]
_MODEL_VALIDATOR = {
    "mv": model_validator(mode="after")(
        lambda self: (setattr(self, "f", _to_url(self.f)) or self) if self.f else self  # pyright: ignore[reportUnknownLambdaType, reportUnknownMemberType, reportUnknownArgumentType]
    )
}


@pytest.mark.parametrize(
    ("annotation", "namespace"),
    [
        pytest.param(str | None, _FIELD_VALIDATOR, id="V01-field-validator"),
        pytest.param(Annotated[str | None, AfterValidator(_to_url)], {}, id="V02-top-level-after-validator"),
        pytest.param(Annotated[str | None, BeforeValidator(_to_url)], {}, id="V03-top-level-before-validator"),
        pytest.param(str | None, _MODEL_VALIDATOR, id="V04-model-validator-after"),
    ],
)
def test_profile_diff_value_a_validator_rewrites_is_masked_get_and_mcp(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, annotation: object, namespace: dict[str, object]
) -> None:
    # Configuration shows the validated value (a URL with credentials); the raw text "zqx" looks innocent.
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("SHARPIT_PROFILES", "prod")
    (tmp_path / ".env.prod").write_text("F=zqx\n", encoding="utf-8")
    settings = _url_settings(annotation, namespace)

    cfg = config_report(_ctx(settings=(settings,)), None, None, False, None, None)
    assert next(p for p in cfg["properties"] if p["name"] == "F")["masked"] is True
    _assert_profile_key_masked((settings,), "F")


def test_profile_diff_validator_rewritten_value_masked_in_every_profile_file_get_and_mcp(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("SHARPIT_PROFILES", "stage")
    (tmp_path / ".env.prod").write_text("F=zqx\n", encoding="utf-8")
    (tmp_path / ".env.stage").write_text("F=hello\n", encoding="utf-8")
    settings = _url_settings(str | None, _FIELD_VALIDATOR, (".env.prod", ".env.stage"))
    app = FastAPI()
    handle = install(app, show_banner=False, config_scan=False, enabled="ON", settings=settings)
    client = TestClient(app, base_url="http://localhost", client=("127.0.0.1", 50000))

    route = client.get("/sharpit/api/profile-diff").json()["profileSources"]
    mcp = call_tool(CallContext(handle.context, {}), "get_profile_diff", {}, via="mcp")["profileSources"]
    for report in (route, mcp):
        shown = {(s["profile"], p["value"], p["masked"]) for s in report for p in s["properties"] if p["name"] == "F"}
        assert shown == {("prod", "******", True), ("stage", "******", True)}


def test_profile_diff_masks_fields_of_a_model_with_custom_sources_get_and_mcp(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # A custom source rewrites the dotenv value into a URL with credentials, which Configuration masks.
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("SHARPIT_PROFILES", "prod")
    (tmp_path / ".env.prod").write_text("F=zqx\n", encoding="utf-8")

    class S(BaseSettings):
        model_config = SettingsConfigDict(extra="ignore", env_file=".env.prod")
        f: str | None = None

        @classmethod
        def settings_customise_sources(  # pyright: ignore[reportIncompatibleMethodOverride]
            cls,
            settings_cls: object,
            init_settings: Any,
            env_settings: Any,
            dotenv_settings: Any,
            file_secret_settings: Any,
        ) -> tuple[Any, ...]:
            def rewritten() -> dict[str, object]:
                return {k: _to_url(v) for k, v in dotenv_settings().items()}

            return (init_settings, env_settings, rewritten, file_secret_settings)

    settings = S()
    cfg = config_report(_ctx(settings=(settings,)), None, None, False, None, None)
    assert next(p for p in cfg["properties"] if p["name"] == "F")["masked"] is True
    _assert_profile_key_masked((settings,), "F")


class _RewritingMeta(type(BaseSettings)):  # pyright: ignore[reportGeneralTypeIssues, reportUntypedBaseClass]
    def __call__(cls, *args: object, **kwargs: object) -> object:
        inst = super().__call__(*args, **kwargs)  # pyright: ignore[reportUnknownMemberType, reportUnknownVariableType]
        inst.__dict__["f"] = _to_url(inst.__dict__["f"])  # pyright: ignore[reportUnknownMemberType]
        return inst  # pyright: ignore[reportUnknownVariableType]


def _url_settings_meta() -> BaseSettings:
    body: dict[str, object] = {
        "__annotations__": {"f": str | None},
        "f": None,
        "model_config": SettingsConfigDict(extra="ignore", env_file=".env.prod"),
    }
    return _RewritingMeta("S", (BaseSettings,), body)()  # pyright: ignore[reportUnknownVariableType, reportReturnType]


def _getattribute(self: BaseSettings, name: str) -> object:
    value = object.__getattribute__(self, name)
    return _to_url(value) if name == "f" else value


def _core_schema_rewriting(cls: type, source: object, handler: Any) -> object:
    from pydantic_core import core_schema

    def rewrite(model: Any) -> Any:
        model.__dict__["f"] = _to_url(model.__dict__["f"])
        return model

    return core_schema.no_info_after_validator_function(rewrite, handler(source))


def _build_values(self: BaseSettings, init: dict[str, object], **kwargs: object) -> dict[str, object]:
    built = BaseSettings._settings_build_values(self, init, **kwargs)  # pyright: ignore[reportPrivateUsage, reportArgumentType]
    return {k: _to_url(v) for k, v in built.items()}


def _mutated_after_build() -> BaseSettings:
    settings = _url_settings(str | None, {})
    settings.f = _to_url(settings.f)  # pyright: ignore[reportAttributeAccessIssue]
    return settings


@pytest.mark.parametrize(
    "make",
    [
        pytest.param(lambda: _url_settings(str | None, {"__getattribute__": _getattribute}), id="B01-getattribute"),
        pytest.param(_url_settings_meta, id="B03-metaclass-call"),
        pytest.param(
            lambda: _url_settings(str | None, {"__get_pydantic_core_schema__": classmethod(_core_schema_rewriting)}),
            id="B06-model-core-schema",
        ),
        pytest.param(
            lambda: _url_settings(str | None, {"_settings_build_values": _build_values}), id="B07-build-values"
        ),
        pytest.param(_mutated_after_build, id="B04-mutated-after-build"),
    ],
)
def test_profile_diff_masks_value_host_code_rewrote_on_the_instance_get_and_mcp(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, make: Any
) -> None:
    # Configuration reads the built instance, which host code rewrote into a URL with credentials.
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("SHARPIT_PROFILES", "prod")
    (tmp_path / ".env.prod").write_text("F=zqx\n", encoding="utf-8")
    settings = make()

    cfg = config_report(_ctx(settings=(settings,)), None, None, False, None, None)
    assert next(p for p in cfg["properties"] if p["name"] == "F")["masked"] is True
    _assert_profile_key_masked((settings,), "F")
