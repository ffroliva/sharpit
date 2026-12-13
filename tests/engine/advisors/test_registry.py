"""The advisor registry (0.3.0 spec §5.4)."""

import subprocess
import sys
from pathlib import Path

import pytest

from sharpit.engine.advisors.dismissals import BadRequest, DismissalStore, owning_panel
from sharpit.engine.advisors.http_security import RULE_IDS as HTTP_SECURITY_RULE_IDS
from sharpit.engine.advisors.registry import ADVISORS, advisor_for
from sharpit.engine.collectors.architecture.rules import RULES as ARCHITECTURE_RULES
from sharpit.engine.collectors.database_advisor import RULES as DATABASE_RULES
from sharpit.engine.collectors.fastapi_advisor.report import RULES as FASTAPI_RULES
from sharpit.engine.collectors.pentesting.report import RULE_ORDER as PENTESTING_RULE_ORDER
from sharpit.engine.collectors.restapi.rules import RULE_IDS
from sharpit.engine.collectors.security.report import RULES as SECURITY_RULES
from sharpit.engine.panels04 import IMPLEMENTED

_FP = "{advisor}:{rule}:0123456789abcdef"


def _owner(rule: str) -> str | None:
    spec = advisor_for(rule)
    return spec.id if spec else None


def test_registry_owns_today_ids():
    assert {_owner(rule) for rule in RULE_IDS} == {"rest-api"}
    assert _owner("GHSA-aaaa::pypi:jinja2") == "vulnerabilities"
    assert _owner("QUARKUS-WEB-001") is None
    assert _owner("RAPI-NOPE") is None  # an unported RAPI- id has no owner


def test_registry_specs():
    by_id = {a.id: a for a in ADVISORS}
    assert {k: v.panel for k, v in by_id.items()} == {
        "rest-api": "rest-api",
        "vulnerabilities": "vulnerabilities",
        "test-runtime": None,
        "http-security": None,
        "database-advisor": "database-advisor",
        "security": "security",
        "architecture": "architecture",
        "fastapi": "fastapi",
        "pentesting": "pentesting",
    }


def test_0_4_advisor_specs_are_registered_and_gated():
    advisor_ids = {"database-advisor", "security", "architecture", "fastapi"}
    by_id = {spec.id: spec for spec in ADVISORS}

    assert advisor_ids <= set(by_id)
    assert all(by_id[advisor_id].implemented is IMPLEMENTED[advisor_id] for advisor_id in advisor_ids)
    assert advisor_for("ZZ-TEST-001") is None


@pytest.mark.parametrize(
    ("advisor", "rule"),
    [("rest-api", "RAPI-MAP-001"), ("test-runtime", "sharpit.n-plus-one")],
)
def test_registry_owns_fingerprints_by_prefix(advisor: str, rule: str):
    assert _owner(_FP.format(advisor=advisor, rule=rule)) == advisor


def test_test_runtime_prefix_wins_over_vulnerability_shape(tmp_path: Path):
    fingerprint = "test-runtime:sharpit.x::pypi:y"
    assert _owner(fingerprint) != "vulnerabilities"
    assert owning_panel(fingerprint) is None
    store = DismissalStore(tmp_path)
    with pytest.raises(BadRequest):
        store.add(fingerprint)  # refused, not filed under the vulnerabilities panel


def test_fingerprint_with_unknown_rule_is_refused():
    assert advisor_for("rest-api:RAPI-NOPE:0123456789abcdef") is None


@pytest.mark.parametrize("digest", ["zz", "0123456789abcde", "0123456789abcdef0", "0123456789ABCDEF"])
def test_fingerprint_needs_16_hex(digest: str):
    assert advisor_for(f"rest-api:RAPI-MAP-001:{digest}") is None


def test_registry_owns_sharpit_rule_ids_for_test_runtime():
    assert _owner("sharpit.n-plus-one") == "test-runtime"


def test_registry_unknown_prefix_is_unowned():
    assert _owner(_FP.format(advisor="nope", rule="X-1")) is None


def test_registry_is_static():
    """No import-order dependence: a process that imports only ``dismissals`` gets the same owners."""
    code = (
        "from sharpit.engine.advisors.dismissals import owning_panel as o;"
        "print(o('RAPI-MAP-001'), o('V-1::pypi:w'), o('test-runtime:sharpit.x:0123456789abcdef'))"
    )
    # fixed interpreter and code
    out = subprocess.run([sys.executable, "-c", code], capture_output=True, text=True, check=True)
    assert out.stdout.split() == ["rest-api", "vulnerabilities", "None"]


def test_vulnerability_fingerprint_is_refused():
    assert advisor_for("vulnerabilities:GHSA-1::pypi:jinja2:0123456789abcdef") is None


def test_pentesting_checks_are_not_owned_by_the_security_advisor():
    # PT-A05-041 and PT-A05-044 belong to the pentesting panel; SEC-FAPI-002 and -003 stay the security advisor's
    assert [_owner(rule) for rule in ("PT-A05-041", "PT-A05-044")] == ["pentesting", "pentesting"]
    assert [_owner(rule) for rule in ("SEC-FAPI-002", "SEC-FAPI-003")] == ["security", "security"]


def test_each_reportable_rule_id_and_fingerprint_resolves_to_its_reporting_advisor():
    reportable = {
        "rest-api": RULE_IDS,
        "security": tuple(rule.definition.id for rule in SECURITY_RULES),
        "pentesting": PENTESTING_RULE_ORDER,
        "http-security": HTTP_SECURITY_RULE_IDS,
        "database-advisor": tuple(rule.definition.id for rule in DATABASE_RULES),
        "architecture": tuple(rule.id for rule in ARCHITECTURE_RULES),
        "fastapi": tuple(rule.id for rule in FASTAPI_RULES),
        "vulnerabilities": ("GHSA-aaaa-bbbb-cccc::pypi:jinja2",),
        "test-runtime": ("sharpit.n-plus-one",),
    }

    for advisor, rule_ids in reportable.items():
        spec = next(spec for spec in ADVISORS if spec.id == advisor)
        for rule_id in rule_ids:
            assert _owner(rule_id) == advisor
            if spec.fingerprint is not None:
                fingerprint_owner = advisor_for(f"{advisor}:{rule_id}:0123456789abcdef")
                assert fingerprint_owner is not None
                assert fingerprint_owner.id == advisor
