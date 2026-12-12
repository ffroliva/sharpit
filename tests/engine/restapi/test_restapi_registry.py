"""REST API rule registry: the ported rules and the skip list together cover every documented BootUI id (spec §7.10).

The id list is committed (``tests/fixtures/restapi/rest_api_check_ids.txt``, with its boot-ui source commit); this test
never reads the boot-ui repository.
"""

from pathlib import Path

from sharpit.engine.advisors.dismissals import owning_panel
from sharpit.engine.collectors.restapi import rules as rules_module
from sharpit.engine.collectors.restapi.rules import RULES, SKIPPED_RULES

IDS_FILE = Path(__file__).parents[2] / "fixtures" / "restapi" / "rest_api_check_ids.txt"
PORTED = [
    "RAPI-MAP-001",
    "RAPI-MAP-002",
    "RAPI-MAP-003",
    "RAPI-MAP-005",
    "RAPI-MAP-007",
    "RAPI-MAP-010",
    "RAPI-MAP-011",
    "RAPI-MAP-014",
    "RAPI-NAME-001",
    "RAPI-NAME-003",
    "RAPI-RESP-001",
    "RAPI-RESP-002",
    "RAPI-RESP-006",
    "RAPI-RESP-011",  # BootUI 2.2.0
    "RAPI-DTO-001",
    "RAPI-DTO-002",
    "RAPI-PAGE-001",
    "RAPI-PAGE-005",
    "RAPI-VER-001",
    "RAPI-ERR-001",
    "RAPI-ERR-004",
    "RAPI-ERR-005",
    "RAPI-ERR-007",
    "RAPI-ERR-008",
    "RAPI-ERR-010",
]


def _documented() -> list[str]:
    lines = IDS_FILE.read_text("utf-8").splitlines()
    return [line.strip() for line in lines if line.strip() and not line.startswith("#")]


def test_registry_covers_every_documented_id():
    documented = _documented()
    assert len(documented) == 63  # 56 at 81d1476, four BootUI 2.2.0 ids, and three 2.7.0 rules
    assert len(set(documented)) == 63
    assert "81d1476af6bccb2b70830d3f1b6ac72b737ae2e2" in IDS_FILE.read_text("utf-8")  # the source commit is recorded
    ported = [r.id for r in RULES]
    assert ported == PORTED  # the ported rules in BootUI order; retired ids are reserved, not registered
    assert set(ported).isdisjoint(SKIPPED_RULES)
    assert set(ported) | set(SKIPPED_RULES) | rules_module.RETIRED_RULE_IDS == set(documented)
    assert all(reason.strip() for reason in SKIPPED_RULES.values())
    assert SKIPPED_RULES.get("RAPI-VALID-008") == "Kotlin constructor parameter annotations; not applicable to Python."


def test_severities_match_bootui_calibration():
    # ported: RestApiRules severities (BootUI calibration), unchanged for sharpit
    expected = {
        "RAPI-MAP-001": "MEDIUM",
        "RAPI-MAP-002": "HIGH",
        "RAPI-MAP-003": "LOW",
        "RAPI-MAP-005": "INFO",
        "RAPI-MAP-007": "MEDIUM",
        "RAPI-MAP-010": "INFO",
        "RAPI-MAP-011": "INFO",
        "RAPI-MAP-014": "MEDIUM",
        "RAPI-NAME-001": "INFO",
        "RAPI-NAME-003": "INFO",
        "RAPI-RESP-001": "LOW",
        "RAPI-RESP-002": "LOW",
        "RAPI-RESP-006": "HIGH",
        "RAPI-RESP-011": "LOW",
        "RAPI-DTO-001": "HIGH",
        "RAPI-DTO-002": "LOW",
        "RAPI-PAGE-001": "LOW",
        "RAPI-PAGE-005": "LOW",
        "RAPI-VER-001": "INFO",
        "RAPI-ERR-001": "INFO",
        "RAPI-ERR-004": "MEDIUM",
        "RAPI-ERR-005": "LOW",
        "RAPI-ERR-007": "INFO",
        "RAPI-ERR-008": "LOW",
        "RAPI-ERR-010": "LOW",
    }
    assert {r.id: r.severity for r in RULES} == expected


def test_rule_texts_are_framework_neutral():
    for rule in RULES:
        text = " ".join((rule.name, rule.description, rule.recommendation))
        if rule.id == "RAPI-MAP-014":
            text = text.replace("@RequestBody", "")  # BootUI's exact request-body example is part of this rule's text.
        if rule.id == "RAPI-PAGE-005":
            text = text.replace("Spring Boot", "").replace("Spring Data", "")
        assert all(
            word not in text for word in ("Spring", "@Request", "@Response", "@Get", "JAX-RS", "JPA", "BootUI")
        ), rule.id
        assert rule.learn_more_url.startswith("https://"), rule.id
        assert rule.category in {
            "Routing & HTTP method mapping",
            "Naming & resource design",
            "Status codes & responses",
            "DTO & payload contracts",
            "Pagination & collections",
            "Versioning & content negotiation",
            "Error handling & documentation",
        }, rule.id


def test_unregistered_rapi_id_has_no_owner():
    # T10 narrows the rest-api dismissal owner from the RAPI- shape to the registered ids
    assert owning_panel("RAPI-MAP-001") == "rest-api"
    assert owning_panel("RAPI-MAP-004") is None  # documented but retired
    assert owning_panel("RAPI-DOC-001") is None  # retired ids are reserved, not owned
    assert owning_panel("RAPI-NOPE-999") is None


def test_registry_lists_bootui_2_2_0_rules():
    # lane D4: the four ids BootUI 2.2.0 added (contract 0.4 drift §19); RESP-011 ported, the rest skipped
    added = ["RAPI-RESP-010", "RAPI-RESP-011", "RAPI-VALID-006", "RAPI-VER-007"]
    assert [i for i in added if i in _documented()] == added
    resp011 = next((r for r in RULES if r.id == "RAPI-RESP-011"), None)
    assert ((resp011.severity, resp011.category) if resp011 else None) == ("LOW", "Status codes & responses")
    assert sorted(i for i in added if i in SKIPPED_RULES) == ["RAPI-RESP-010", "RAPI-VALID-006", "RAPI-VER-007"]


RETIRED_IDS = {
    "RAPI-MAP-004",
    "RAPI-MAP-008",
    "RAPI-NAME-002",
    "RAPI-NAME-004",
    "RAPI-RESP-004",
    "RAPI-RESP-008",
    "RAPI-VALID-005",
    "RAPI-DTO-004",
    "RAPI-VER-002",
    "RAPI-VER-005",
    "RAPI-ERR-002",
    "RAPI-ERR-011",
    "RAPI-DOC-001",
    "RAPI-DOC-002",
    "RAPI-DOC-003",
}


def test_retired_rest_ids_are_reserved_and_never_registered():
    # ported: RestApiRuleRegistryTests.retiredRuleIdsAreNeverRegisteredAgain
    retired = getattr(rules_module, "RETIRED_RULE_IDS", frozenset())
    assert retired == RETIRED_IDS
    assert retired.isdisjoint(rule.id for rule in RULES)
    assert retired.isdisjoint(SKIPPED_RULES)
