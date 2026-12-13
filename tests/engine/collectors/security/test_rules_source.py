"""Source rules over the app package (``engine/appsource.py``): passlib hashing and literal secrets."""

from __future__ import annotations

from collections.abc import Callable
from pathlib import Path

import pytest

from fastapi import FastAPI
from sharpit.engine.advisors.dismissals import DismissalStore
from sharpit.engine.collectors.security.report import RULES as SECURITY_RULES
from sharpit.engine.collectors.security.report import SecurityService
from sharpit.engine.masking import Exposure, Masker
from sharpit.engine.singleflight import SingleFlight

RuleRun = Callable[..., list[tuple[str, str]]]
STRIPE_KEY = "sk_live_" + "4eC39HqLyjWDarjtT1zdp7dc"  # in pieces: GitHub push protection
NAMED_SECRET = "hunter2-correct-horse"


def _package(root: Path) -> Path:
    package = root / "shop"
    package.mkdir()
    (package / "__init__.py").write_text("", encoding="utf-8")
    (package / "hashing.py").write_text(
        "import bcrypt\n"
        "from passlib.context import CryptContext\n"
        'plain = CryptContext(schemes=["plaintext"])\n'
        'legacy = CryptContext(schemes=["md5_crypt", "bcrypt"])\n'
        'migrating = CryptContext(schemes=["bcrypt", "md5_crypt"], deprecated="auto")\n'
        'cheap = CryptContext(schemes=["bcrypt"], bcrypt__rounds=4)\n'
        "salt = bcrypt.gensalt(rounds=6)\n"
        "strong = bcrypt.gensalt(12)\n",
        encoding="utf-8",
    )
    (package / "keys.py").write_text(
        f'STRIPE = "{STRIPE_KEY}"\nSECRET_KEY = "{NAMED_SECRET}"\nTIMEOUT = "30"\npassword = ""\nLABEL = "secret"\n',
        encoding="utf-8",
    )
    return package


def _targets(found: list[tuple[str, str]]) -> list[str]:
    return [target for target, _ in found]


def _run(run_rule: RuleRun, rule_id: str, tmp_path: Path) -> list[tuple[str, str]]:
    return run_rule(rule_id, FastAPI(), source=_package(tmp_path))


def test_plaintext_password_context(run_rule: RuleRun, tmp_path: Path):
    # ported: SecurityRulesTests.noOpPasswordEncoder
    assert _targets(_run(run_rule, "SEC-AUTH-001", tmp_path)) == ["shop/hashing.py:3"]


def test_legacy_default_password_scheme(run_rule: RuleRun, tmp_path: Path):
    # ported: SecurityRulesTests.weakPasswordEncoder (only the default, first, scheme hashes new passwords)
    assert _targets(_run(run_rule, "SEC-AUTH-002", tmp_path)) == ["shop/hashing.py:4"]


def test_bcrypt_work_factor_below_10(run_rule: RuleRun, tmp_path: Path):
    # ported: SecurityRulesTests.weakBcryptStrength
    assert _targets(_run(run_rule, "SEC-AUTH-006", tmp_path)) == ["shop/hashing.py:6", "shop/hashing.py:7"]


def test_literal_secret_in_source(run_rule: RuleRun, tmp_path: Path):
    assert _targets(_run(run_rule, "SEC-SRC-001", tmp_path)) == ["shop/keys.py:1", "shop/keys.py:2"]


def test_literal_secret_in_source_message_has_no_value(run_rule: RuleRun, tmp_path: Path):
    found = _run(run_rule, "SEC-SRC-001", tmp_path)
    assert found != []
    assert STRIPE_KEY not in repr(found)
    assert NAMED_SECRET not in repr(found)


def test_jwt_decode_with_audience_verification_disabled_fires(run_rule: RuleRun, tmp_path: Path):
    package = _package(tmp_path)
    (package / "auth.py").write_text(
        'import jwt\nclaims = jwt.decode(token, key, audience="api", options={"verify_aud": False})\n',
        encoding="utf-8",
    )
    found = run_rule("SEC-OAUTH-002", FastAPI(), source=package)
    assert _targets(found) == ["shop/auth.py:2"]
    assert "jwt.decode disables audience validation with verify_aud=False." in found[0][1]


def test_jwt_decode_with_audience_verification_enabled_does_not_fire(run_rule: RuleRun, tmp_path: Path):
    assert "SEC-OAUTH-002" in {rule.definition.id for rule in SECURITY_RULES}
    package = _package(tmp_path)
    (package / "auth.py").write_text(
        'import jwt\nclaims = jwt.decode(token, key, audience="api", options={"verify_aud": True})\n',
        encoding="utf-8",
    )
    found = run_rule("SEC-OAUTH-002", FastAPI(), source=package)
    assert found == []


@pytest.mark.parametrize(
    "arguments",
    [
        pytest.param('audience="api", options={"verify_signature": False}', id="audience"),
        pytest.param('options={"verify_signature": False}', id="no-audience"),
        pytest.param('audience="api", options={"verify_signature": False, "verify_aud": True}', id="verify-aud-on"),
        pytest.param('audience="api", options={"verify_aud": False, "verify_signature": False}', id="both-off"),
    ],
)
def test_jwt_decode_with_signature_verification_disabled_fires(run_rule: RuleRun, tmp_path: Path, arguments: str):
    package = _package(tmp_path)
    (package / "auth.py").write_text(f"import jwt\njwt.decode(token, key, {arguments})\n", encoding="utf-8")
    messages = [message for _, message in run_rule("SEC-OAUTH-002", FastAPI(), source=package)]
    assert messages == ["shop/auth.py line 2: jwt.decode disables signature verification with verify_signature=False."]


def test_jwt_decode_with_signature_verification_enabled_does_not_fire(run_rule: RuleRun, tmp_path: Path):
    package = _package(tmp_path)
    (package / "auth.py").write_text(
        'import jwt\njwt.decode(token, key, audience="api", options={"verify_signature": True})\n', encoding="utf-8"
    )
    assert run_rule("SEC-OAUTH-002", FastAPI(), source=package) == []


def test_jwt_message_survives_masking_in_a_file_named_auth(
    inputs_of,
    service_for,
    tmp_path: Path,
):
    package = _package(tmp_path)
    (package / "auth.py").write_text(
        'import jwt\njwt.decode(token, key, audience="api", options={"verify_signature": False})\n', encoding="utf-8"
    )
    service = service_for(lambda: inputs_of(FastAPI(), source=package))
    results = service.scan()["results"]
    result = next(row for row in results if row["id"] == "SEC-OAUTH-002")
    assert result["sampleViolations"] == [
        "shop/auth.py line 2: jwt.decode disables signature verification with verify_signature=False."
    ]


@pytest.mark.parametrize(
    "options",
    [
        pytest.param('{"verify_signature": False, "verify_signature": True}', id="overwritten"),
        pytest.param('{"verify_signature": False, **{"verify_signature": True}}', id="overwritten-by-unpack"),
        pytest.param('{"verify_signature": False, **overrides}', id="unknown-unpack"),
    ],
)
def test_jwt_option_that_may_be_overwritten_does_not_fire(run_rule: RuleRun, tmp_path: Path, options: str):
    package = _package(tmp_path)
    (package / "auth.py").write_text(
        f'import jwt\njwt.decode(token, key, audience="api", options={options})\n', encoding="utf-8"
    )
    assert run_rule("SEC-OAUTH-002", FastAPI(), source=package) == []


@pytest.mark.parametrize(
    "options",
    [
        pytest.param('{"verify_signature": False, **{"verify_exp": True}}', id="unrelated-unpack"),
        pytest.param('{"verify_aud": False, **{"verify_exp": True}}', id="unrelated-unpack-aud"),
        pytest.param('{**{"verify_signature": False}}', id="nested"),
        pytest.param('{**base, "verify_signature": False}', id="earlier-unpack"),
    ],
)
def test_jwt_option_that_stays_disabled_fires(run_rule: RuleRun, tmp_path: Path, options: str):
    package = _package(tmp_path)
    (package / "auth.py").write_text(
        f'import jwt\njwt.decode(token, key, audience="api", options={options})\n', encoding="utf-8"
    )
    assert _targets(run_rule("SEC-OAUTH-002", FastAPI(), source=package)) == ["shop/auth.py:2"]


def test_decode_from_a_project_jwt_module_does_not_fire(run_rule: RuleRun, tmp_path: Path):
    package = _package(tmp_path)
    (package / "auth.py").write_text("from .jwt import decode\ndecode(token, key)\n", encoding="utf-8")
    assert run_rule("SEC-OAUTH-002", FastAPI(), source=package) == []


def test_jwt_decode_with_explicit_none_audience_fires(run_rule: RuleRun, tmp_path: Path):
    package = _package(tmp_path)
    (package / "auth.py").write_text("import jwt\njwt.decode(token, key, audience=None)\n", encoding="utf-8")
    assert _targets(run_rule("SEC-OAUTH-002", FastAPI(), source=package)) == ["shop/auth.py:2"]


def test_jwt_decode_with_kwargs_skips_unknown_audience(run_rule: RuleRun, tmp_path: Path):
    package = _package(tmp_path)
    (package / "auth.py").write_text("import jwt\njwt.decode(token, key, **kwargs)\n", encoding="utf-8")
    assert run_rule("SEC-OAUTH-002", FastAPI(), source=package) == []


def test_jwt_decode_module_alias_fires(run_rule: RuleRun, tmp_path: Path):
    package = _package(tmp_path)
    (package / "auth.py").write_text("import jwt as pyjwt\npyjwt.decode(token, key)\n", encoding="utf-8")
    assert _targets(run_rule("SEC-OAUTH-002", FastAPI(), source=package)) == ["shop/auth.py:2"]


def test_jwt_decode_imported_name_fires(run_rule: RuleRun, tmp_path: Path):
    package = _package(tmp_path)
    (package / "auth.py").write_text("from jwt import decode\ndecode(token, key)\n", encoding="utf-8")
    assert _targets(run_rule("SEC-OAUTH-002", FastAPI(), source=package)) == ["shop/auth.py:2"]


def test_jwt_decode_import_alias_fires(run_rule: RuleRun, tmp_path: Path):
    package = _package(tmp_path)
    (package / "auth.py").write_text("from jwt import decode as d\nd(token, key)\n", encoding="utf-8")
    assert _targets(run_rule("SEC-OAUTH-002", FastAPI(), source=package)) == ["shop/auth.py:2"]


def test_unrelated_decode_does_not_fire(run_rule: RuleRun, tmp_path: Path):
    package = _package(tmp_path)
    (package / "auth.py").write_text("from other import decode\ndecode(token, key)\n", encoding="utf-8")
    assert run_rule("SEC-OAUTH-002", FastAPI(), source=package) == []


def test_tls_unverified_calls_fire_tls003(run_rule: RuleRun, tmp_path: Path):
    # ported: QuarkusSecurityScannerTest.trustAllFlagsTls003AndDowngradesUnreferencedNamedBucketsToMedium
    package = _package(tmp_path)
    (package / "tls.py").write_text(
        "import requests\nimport httpx\nimport ssl\n"
        "requests.get(url, verify=False)\nhttpx.Client(verify=False)\nssl._create_unverified_context()\n",
        encoding="utf-8",
    )

    found = run_rule("QS-TLS-003", FastAPI(), source=package)

    assert [target for target, _ in found] == ["shop/tls.py:4", "shop/tls.py:5", "shop/tls.py:6"]
    definition = next(item.definition for item in SECURITY_RULES if item.definition.id == "QS-TLS-003")
    assert definition.severity == "HIGH"


def test_tls_imports_inside_functions_and_dotted_imports_fire(run_rule: RuleRun, tmp_path: Path):
    package = _package(tmp_path)
    (package / "tls.py").write_text(
        "def fetch(url):\n"
        "    import requests.adapters\n"
        "    requests.get(url, verify=False)\n"
        "    import requests as req\n"
        "    req.get(url, verify=False)\n"
        "    requests.get(url, verify=False)\n"
        "    import requests.adapters as adapters\n"
        "    adapters.get(url, verify=False)\n"
        "try:\n"
        "    import httpx as client\n"
        "except ImportError:\n"
        "    client = None\n"
        "if client:\n"
        "    client.get(url, verify=False)\n",
        encoding="utf-8",
    )
    (package / "aliases.py").write_text(
        "import requests as req\n"
        "req.get(url, verify=False)\n"
        "requests.get(url, verify=False)\n"
        "import requests.adapters as adapters\n"
        "adapters.get(url, verify=False)\n",
        encoding="utf-8",
    )

    found = run_rule("QS-TLS-003", FastAPI(), source=package)

    assert _targets(found) == ["shop/aliases.py:2", "shop/tls.py:3", "shop/tls.py:5", "shop/tls.py:6", "shop/tls.py:14"]


def test_deserialization_import_inside_try_fires(run_rule: RuleRun, tmp_path: Path):
    package = _package(tmp_path)
    (package / "serialization.py").write_text(
        "try:\n    import pickle as serializer\nexcept ImportError:\n    serializer = None\n"
        "if serializer:\n    serializer.loads(payload)\n",
        encoding="utf-8",
    )

    assert _targets(run_rule("PT-A08-001", FastAPI(), source=package)) == ["shop/serialization.py:6"]


def test_tls_hostname_checks_fire_tls005(run_rule: RuleRun, tmp_path: Path):
    # ported: QuarkusSecurityScannerTest.disabledTlsHostnameVerificationFlagsTls005
    package = _package(tmp_path)
    (package / "tls.py").write_text(
        "import ssl\ncontext = ssl.create_default_context()\n"
        "context.check_hostname = False\ncontext.verify_mode = ssl.CERT_NONE\n"
        "context.check_hostname = True\ncontext.verify_mode = ssl.CERT_REQUIRED\n"
        "other.check_hostname = False\n",
        encoding="utf-8",
    )

    found = run_rule("QS-TLS-005", FastAPI(), source=package)

    assert [target for target, _ in found] == ["shop/tls.py:3", "shop/tls.py:4"]
    definition = next(item.definition for item in SECURITY_RULES if item.definition.id == "QS-TLS-005")
    assert definition.severity == "HIGH"


def test_tls_unrelated_verify_false_and_verified_clients_stay_quiet(run_rule: RuleRun, tmp_path: Path):
    # ported: QuarkusSecurityScannerTest.trustAllFlagsTls003AndDowngradesUnreferencedNamedBucketsToMedium
    assert "QS-TLS-003" in {rule.definition.id for rule in SECURITY_RULES}
    package = _package(tmp_path)
    (package / "tls.py").write_text(
        "import requests\nrequests.get(url, verify=True)\ncustom(verify=False)\nrequests.get(url, verify=verify_tls)\n",
        encoding="utf-8",
    )

    assert run_rule("QS-TLS-003", FastAPI(), source=package) == []


def test_unsafe_deserialization_sinks_fire_pt_a08_001(run_rule: RuleRun, tmp_path: Path):
    # ported: PentestingScannerTests.unsafeDeserializationConfigCheckFlagsDefaultTypingAndRootWildcardSerialFilterOnly
    package = _package(tmp_path)
    (package / "deserialize.py").write_text(
        "import pickle as p\nfrom dill import loads as decode_dill\nimport dill as d\n"
        "import jsonpickle\nimport yaml as y\n"
        "p.loads(data)\np.load(stream)\ndecode_dill(data)\nd.load(stream)\n"
        "jsonpickle.decode(data)\njsonpickle.loads(data)\ny.load(data)\ny.full_load(data)\n",
        encoding="utf-8",
    )

    found = run_rule("PT-A08-001", FastAPI(), source=package)

    assert [target for target, _ in found] == [
        "shop/deserialize.py:6",
        "shop/deserialize.py:7",
        "shop/deserialize.py:8",
        "shop/deserialize.py:9",
        "shop/deserialize.py:10",
        "shop/deserialize.py:11",
        "shop/deserialize.py:12",
        "shop/deserialize.py:13",
    ]
    definition = next(item.definition for item in SECURITY_RULES if item.definition.id == "PT-A08-001")
    assert definition.severity == "HIGH"


def test_safe_yaml_loaders_and_unrelated_decode_stay_quiet(run_rule: RuleRun, tmp_path: Path):
    # ported: PentestingScannerTests.unsafeDeserializationConfigCheckFlagsDefaultTypingAndRootWildcardSerialFilterOnly
    assert "PT-A08-001" in {rule.definition.id for rule in SECURITY_RULES}
    package = _package(tmp_path)
    (package / "deserialize.py").write_text(
        "import yaml\nfrom yaml import SafeLoader as Loader\n"
        "yaml.safe_load(data)\nyaml.load(data, Loader=Loader)\n"
        "yaml.load(data, Loader=yaml.CSafeLoader)\nyaml.load(data, Loader=loader)\n"
        "yaml.load(data, **kwargs)\nother.decode(data)\n",
        encoding="utf-8",
    )

    assert run_rule("PT-A08-001", FastAPI(), source=package) == []


def test_jwt_decode_without_issuer_fires_qs_auth_004(run_rule: RuleRun, tmp_path: Path):
    # ported: QuarkusSecurityScannerTest.jwtWithoutIssuerFlagsAuth004
    package = _package(tmp_path)
    (package / "auth.py").write_text(
        "import jwt\njwt.decode(token, key)\njwt.decode(token, key, issuer=None)\n"
        'jwt.decode(token, key, options={"verify_iss": False})\n',
        encoding="utf-8",
    )

    found = run_rule("QS-AUTH-004", FastAPI(), source=package)

    assert [target for target, _ in found] == ["shop/auth.py:2", "shop/auth.py:3", "shop/auth.py:4"]
    definition = next(item.definition for item in SECURITY_RULES if item.definition.id == "QS-AUTH-004")
    assert definition.severity == "MEDIUM"


def test_jwt_decode_with_expected_issuer_stays_quiet(run_rule: RuleRun, tmp_path: Path):
    # ported: QuarkusSecurityScannerTest.jwtWithIssuerDoesNotFlagAuth004
    assert "QS-AUTH-004" in {rule.definition.id for rule in SECURITY_RULES}
    package = _package(tmp_path)
    (package / "auth.py").write_text(
        'import jwt\njwt.decode(token, key, issuer="https://issuer.example")\njwt.decode(token, key, **kwargs)\n',
        encoding="utf-8",
    )

    assert run_rule("QS-AUTH-004", FastAPI(), source=package) == []


PLAINTEXT_CONTEXT = 'from passlib.context import CryptContext\npwd = CryptContext(schemes=["plaintext"])\n'


def _shopapp(root: Path, files: dict[str, str]) -> Path:
    package = root / "shopapp"
    for name, text in files.items():
        path = package / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text, encoding="utf-8")
        init = path.parent / "__init__.py"
        init.exists() or init.write_text("", encoding="utf-8")
    return package


def _samples(service, rule_id: str) -> list[str]:
    return next(row for row in service.scan()["results"] if row["id"] == rule_id)["sampleViolations"]


def test_source_finding_in_a_file_named_tokens_keeps_its_line_and_message(inputs_of, service_for, tmp_path: Path):
    package = _shopapp(tmp_path, {"crypto.py": PLAINTEXT_CONTEXT, "tokens.py": PLAINTEXT_CONTEXT})
    service = service_for(lambda: inputs_of(FastAPI(), source=package))
    assert _samples(service, "SEC-AUTH-001") == [
        "shopapp/crypto.py line 2: a CryptContext lists a plaintext scheme.",
        "shopapp/tokens.py line 2: a CryptContext lists a plaintext scheme.",
    ]


def test_source_finding_target_and_fingerprint_are_unchanged(inputs_of, service_for, tmp_path: Path):
    package = _shopapp(tmp_path, {"crypto.py": PLAINTEXT_CONTEXT, "tokens.py": PLAINTEXT_CONTEXT})
    service = service_for(lambda: inputs_of(FastAPI(), source=package))
    occurrences = service._scan_once(None).occurrences["SEC-AUTH-001"]
    assert [(fingerprint, message, identity) for fingerprint, message, identity, _ in occurrences] == [
        (
            "security:SEC-AUTH-001:719f7214e56b8204",
            "shopapp/crypto.py line 2: a CryptContext lists a plaintext scheme.",
            "shopapp/crypto.py:2",
        ),
        (
            "security:SEC-AUTH-001:a5fe0463eb900859",
            "shopapp/tokens.py line 2: a CryptContext lists a plaintext scheme.",
            "shopapp/tokens.py:2",
        ),
    ]


def test_two_source_findings_in_a_sensitive_named_file_have_distinct_fingerprints(
    inputs_of, service_for, tmp_path: Path
):
    package = _shopapp(
        tmp_path,
        {"tokens.py": f'SECRET_ONE = "{NAMED_SECRET}"\nSECRET_TWO = "{NAMED_SECRET}-2"\n'},
    )
    service = service_for(lambda: inputs_of(FastAPI(), source=package))
    scan_id = service.scan()["violationDetails"]["scanId"]
    fingerprints = service.violations("SEC-SRC-001", scan_id, 0, 100)["fingerprints"]
    assert len(fingerprints) == 2
    assert len(set(fingerprints)) == 2


# adapted from: AdvisorViolationCollectorTests.evaluationGradesSurviveIdentitySanitizationAndLocationCompletionWithoutChangingPublicDetails  # noqa: E501
def test_dismissing_one_finding_in_a_sensitive_named_file_keeps_the_other(inputs_of, service_for, tmp_path: Path):
    package = _shopapp(
        tmp_path,
        {"tokens.py": f'SECRET_ONE = "{NAMED_SECRET}"\nSECRET_TWO = "{NAMED_SECRET}-2"\n'},
    )
    service = service_for(lambda: inputs_of(FastAPI(), source=package))
    scan_id = service.scan()["violationDetails"]["scanId"]
    first_fingerprint = service.violations("SEC-SRC-001", scan_id, 0, 100)["fingerprints"][0]
    service.dismissals.add(first_fingerprint)
    row = next((r for r in service.report()["results"] if r["id"] == "SEC-SRC-001"), None)
    assert row is not None
    assert row["violationCount"] == 1
    assert row["sampleViolations"] == [
        "shopapp/tokens.py line 2: assigns a literal to the secret-like name SECRET_TWO."
    ]
    service.dismissals.remove(first_fingerprint)
    service.dismissals.dismiss_finding("SEC-SRC-001", "shopapp/tokens.py:1")
    by_identity = next((r for r in service.report()["results"] if r["id"] == "SEC-SRC-001"), None)
    assert by_identity is not None
    assert by_identity["violationCount"] == 1


def test_source_finding_fingerprint_does_not_depend_on_exposure(inputs_of, tmp_path: Path):
    package = _shopapp(tmp_path, {"tokens.py": PLAINTEXT_CONTEXT})

    def fingerprints(exposure: Exposure) -> list[str]:
        service = SecurityService(
            lambda: inputs_of(FastAPI(), source=package),
            DismissalStore(tmp_path / exposure.value),
            Masker(exposure, True),
            SingleFlight(),
            max_retained=10000,
        )
        scan_id = service.scan()["violationDetails"]["scanId"]
        return service.violations("SEC-AUTH-001", scan_id, 0, 100)["fingerprints"]

    assert fingerprints(Exposure.MASKED) == fingerprints(Exposure.METADATA_ONLY)


@pytest.mark.parametrize(
    ("rule_id", "code"),
    [
        pytest.param("SEC-AUTH-001", PLAINTEXT_CONTEXT, id="contexts"),
        pytest.param("SEC-AUTH-006", "import bcrypt\nsalt = bcrypt.gensalt(rounds=6)\n", id="cheap-bcrypt"),
        pytest.param("SEC-SRC-001", f'SECRET_KEY = "{NAMED_SECRET}"\n', id="named-secret"),
        pytest.param("SEC-SRC-001", f'STRIPE = "{STRIPE_KEY}"\n', id="value-secret"),
        pytest.param(
            "SEC-OAUTH-002", 'import jwt\njwt.decode(t, k, audience="a", options={"verify_aud": False})\n', id="jwt"
        ),
    ],
)
def test_every_source_rule_fingerprint_does_not_depend_on_exposure(inputs_of, tmp_path: Path, rule_id: str, code: str):
    package = _shopapp(tmp_path, {"tokens.py": code})

    def fingerprints(exposure: Exposure) -> list[str]:
        service = SecurityService(
            lambda: inputs_of(FastAPI(), source=package),
            DismissalStore(tmp_path / exposure.value),
            Masker(exposure, True),
            SingleFlight(),
            max_retained=10000,
        )
        scan_id = service.scan()["violationDetails"]["scanId"]
        return service.violations(rule_id, scan_id, 0, 100)["fingerprints"]

    assert fingerprints(Exposure.MASKED) == fingerprints(Exposure.METADATA_ONLY)


def test_a_path_holding_a_secret_shaped_pair_stays_masked(inputs_of, service_for, tmp_path: Path):
    package = _shopapp(tmp_path, {"token=abc12345678/crypto.py": PLAINTEXT_CONTEXT})
    service = service_for(lambda: inputs_of(FastAPI(), source=package))
    samples = _samples(service, "SEC-AUTH-001")
    assert samples != []
    assert "abc12345678" not in repr(samples)


SECRET_SHAPED_NAMES = [
    pytest.param("token=abc12345678", "abc12345678", id="pair"),
    pytest.param("password hunter2xyz", "hunter2xyz", id="space"),
    pytest.param("secret/hunter2xyz", "hunter2xyz", id="slash"),
]


@pytest.mark.parametrize(("name", "tail"), SECRET_SHAPED_NAMES)
def test_a_secret_shaped_name_in_the_message_slot_stays_masked(inputs_of, service_for, tmp_path: Path, name, tail):
    package = _shopapp(tmp_path, {"keys.py": f'CONFIG = {{"{name}": "literal-value-1234"}}\n'})
    service = service_for(lambda: inputs_of(FastAPI(), source=package))
    samples = _samples(service, "SEC-SRC-001")
    assert samples != []
    assert tail not in repr(samples)


@pytest.mark.parametrize(("name", "tail"), SECRET_SHAPED_NAMES)
def test_a_secret_shaped_environment_key_stays_masked(inputs_of, service_for, tmp_path: Path, name, tail):
    package = _shopapp(tmp_path, {"settings.py": f'import os\nKEY = os.getenv("{name}", "dev-secret")\n'})
    service = service_for(lambda: inputs_of(FastAPI(), source=package))
    samples = _samples(service, "SEC-CONFIG-007")
    assert samples != []
    assert tail not in repr(samples)


@pytest.mark.parametrize(
    ("rule_id", "files", "expected"),
    [
        pytest.param(
            "SEC-AUTH-001",
            {"tokens.py": PLAINTEXT_CONTEXT},
            ["shopapp/tokens.py line 2: a CryptContext lists a plaintext scheme."],
            id="plaintext",
        ),
        pytest.param(
            "SEC-AUTH-002",
            {"tokens.py": 'from passlib.context import CryptContext\nc = CryptContext(schemes=["md5_crypt"])\n'},
            ["shopapp/tokens.py line 2: a CryptContext hashes new passwords with a legacy scheme."],
            id="legacy",
        ),
        pytest.param(
            "SEC-AUTH-006",
            {"tokens.py": "import bcrypt\nsalt = bcrypt.gensalt(rounds=6)\n"},
            ["shopapp/tokens.py line 2: bcrypt runs with fewer than 10 rounds."],
            id="bcrypt",
        ),
        pytest.param(
            "SEC-SRC-001",
            {"tokens.py": f'STRIPE = "{STRIPE_KEY}"\nSECRET_KEY = "{NAMED_SECRET}"\n'},
            [
                "shopapp/tokens.py line 1: holds a literal the secret detectors flag.",
                "shopapp/tokens.py line 2: assigns a literal to the secret-like name SECRET_KEY.",
            ],
            id="literal-secret",
        ),
        pytest.param(
            "SEC-CONFIG-007",
            {"tokens.py": 'import os\nKEY = os.getenv("SECRET_KEY", "dev-secret")\n'},
            ["shopapp/tokens.py line 2: reads SECRET_KEY with a literal default."],
            id="literal-default",
        ),
        pytest.param(
            "SEC-OAUTH-002",
            {"tokens.py": 'import jwt\njwt.decode(t, k, audience="a", options={"verify_aud": False})\n'},
            ["shopapp/tokens.py line 2: jwt.decode disables audience validation with verify_aud=False."],
            id="jwt",
        ),
    ],
)
def test_source_rule_text_leads_with_the_location(run_rule: RuleRun, tmp_path: Path, rule_id, files, expected):
    package = _shopapp(tmp_path, files)
    assert [message for _, message in run_rule(rule_id, FastAPI(), source=package)] == expected


@pytest.mark.parametrize("name", ["KEY٣", "clé", "ＡPI_KEY"])
def test_a_name_with_characters_outside_ascii_is_not_plain(name: str) -> None:
    from sharpit.engine.collectors.security import is_plain

    assert is_plain(name) is False
