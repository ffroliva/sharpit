"""``{api}/dismissed-findings`` (BootUI 2.2.0 ``DismissedFindingsController``): global read-only only, fixed errors."""

import importlib
import sys
from contextlib import suppress
from pathlib import Path
from typing import Any

import pytest
from fastapi.testclient import TestClient

from fastapi import FastAPI
from sharpit import install
from sharpit.engine.advisors.dismissals import FILE_NAME, MAX_FINDINGS
from sharpit.engine.collectors.pentesting.report import RULE_ORDER as PENTESTING_RULE_ORDER
from sharpit.engine.guard import PANEL_ACCESS_DENIED
from sharpit.fastapi import adapter

LOCAL = ("127.0.0.1", 50000)
PATH = "/sharpit/api/dismissed-findings"
RULE = "RAPI-MAP-001"
IDENTITY = "v1:route=GET:/owners/{id}"
BODY = {"ruleId": RULE, "identity": IDENTITY, "note": "Intentional"}
CANARY = "canary-note-7f3a"
INVALID = "Request body must be a JSON object with string fields ruleId, identity and an optional note."
JSON = {"Content-Type": "application/json"}


def _client(state_dir: Path, **options: Any) -> TestClient:
    app = FastAPI()
    install(app, **{"enabled": "ON", "show_banner": False, "state_dir": str(state_dir), **options})
    return TestClient(app, base_url="http://localhost", client=LOCAL, follow_redirects=False)


def _send(client: TestClient, method: str, body: object, path: str = PATH, **headers: str) -> Any:
    raw = body if isinstance(body, str) else __import__("json").dumps(body)
    return client.request(method, path, content=raw.encode(), headers={**JSON, **headers})


# ported: DismissedFindingsControllerTests.mvcDismissesListsAndRestoresAFindingWithItsNote
def test_mvc_dismisses_lists_and_restores_a_finding_with_its_note(tmp_state_dir: Path):
    client = _client(tmp_state_dir)
    posted = _send(client, "POST", BODY)
    assert posted.status_code == 200
    assert posted.json() == {
        "dismissed": [{"ruleId": RULE, "identity": IDENTITY, "note": "Intentional"}],
        "ignored": 0,
        "withoutNote": 0,
        "noteRequired": False,
    }
    assert client.get(PATH).json() == posted.json()
    restored = _send(client, "DELETE", {"ruleId": RULE, "identity": IDENTITY})
    assert restored.json() == {"dismissed": [], "ignored": 0, "withoutNote": 0, "noteRequired": False}


# ported: DismissedFindingsControllerTests.mvcRefusesBadBodiesWithAFixedMessageThatNeverQuotesTheNote
def test_mvc_refuses_bad_bodies_with_a_fixed_message_that_never_quotes_the_note(tmp_state_dir: Path):
    client = _client(tmp_state_dir)
    for body in (
        f'{{"note":"{CANARY}"}}',
        f'{{"ruleId":"{RULE}","identity":"bad\\tidentity","note":"{CANARY}"}}',
        f'{{"ruleId":"{RULE}","identity":"v1:a=b","note":7}}',
        f'["{CANARY}"]',
        f'{{"ruleId":"{RULE}","identity":["{CANARY}"]}}',
        f'{{"ruleId":"{RULE}", "identity": "{CANARY}',
        "",
    ):
        refused = _send(client, "POST", body)
        assert refused.status_code == 400
        assert isinstance(refused.json()["error"], str)
        assert CANARY not in refused.text
        if '"note":7' not in body:  # a restore reads no note, so only a bad rule id or identity can refuse it
            assert _send(client, "DELETE", body).status_code == 400
    assert _send(client, "POST", "{}").json() == {"error": INVALID}
    assert client.post(PATH, content=b"{}", headers={"Content-Type": "text/plain"}).status_code == 415
    assert client.get(PATH).json() == {"dismissed": [], "ignored": 0, "withoutNote": 0, "noteRequired": False}


# ported: DismissedFindingsControllerTests.mvcGlobalReadOnlyBlocksTheMutationsButNotTheList
def test_mvc_global_read_only_blocks_the_mutations_but_not_the_list(tmp_state_dir: Path):
    client = _client(tmp_state_dir, read_only=True)
    denied = {
        "error": "sharpit panel access denied",
        "panel": "dismissed-findings",
        "reason": "sharpit is read-only via SHARPIT_READ_ONLY=true",
    }
    for method, path in (("POST", PATH), ("DELETE", PATH), ("POST", PATH + "/")):
        resp = _send(client, method, BODY, path)
        assert resp.status_code == 403
        assert resp.json() == denied
    assert client.get(PATH).status_code == 200
    assert not (tmp_state_dir / FILE_NAME).exists()


# ported: DismissedFindingsControllerTests.mvcReadsTheBodyAsBytesSoTheFrameworkNeverLogsTheNote
def test_mvc_reads_the_body_as_bytes_so_the_framework_never_logs_the_note(
    tmp_state_dir: Path, monkeypatch: pytest.MonkeyPatch
):
    caps: list[int] = []
    real = adapter._read_capped  # pyright: ignore[reportPrivateUsage]

    async def recording(request: Any, cap: int) -> bytes | None:
        caps.append(cap)
        return await real(request, cap)

    monkeypatch.setattr(adapter, "_read_capped", recording)
    assert _send(_client(tmp_state_dir), "POST", BODY).status_code == 200
    assert caps == [65_536]


def test_dismissed_findings_requires_json_content_type_and_enforces_409_503(tmp_state_dir: Path):
    client = _client(tmp_state_dir)
    assert client.post(PATH, content=b"{}").status_code == 415  # no Content-Type at all
    charset = _send(client, "POST", BODY, **{"Content-Type": "application/json; charset=utf-8"})
    assert charset.status_code == 200
    too_big = _send(client, "POST", {**BODY, "note": "x" * 70_000})
    assert too_big.status_code == 413
    lines = "".join(f"  - {RULE} v1:m{i}\n" for i in range(MAX_FINDINGS))
    (tmp_state_dir / FILE_NAME).write_text(f"dismissedFindings:\n{lines}", encoding="utf-8")
    full = _send(client, "POST", {"ruleId": RULE, "identity": "v1:overflow"})
    assert full.status_code == 409
    assert full.json() == {"error": "Too many dismissed findings: restore some before dismissing more."}
    long_note = _send(client, "POST", {"ruleId": RULE, "identity": "v1:m1", "note": "x" * 201})
    assert long_note.json() == {"error": "Dismissed finding note must be at most 200 characters."}
    # sharpit: state_dir is always a path (default ".sharpit"), so BootUI's no-store 503 has no sharpit counterpart


BAD_IDENTITY = {"error": "Dismissed finding identity is not a valid finding identity."}


def test_non_encodable_and_control_identities_are_refused_with_400_never_500(tmp_state_dir: Path):
    client = _client(tmp_state_dir)
    client = TestClient(client.app, base_url="http://localhost", client=LOCAL, raise_server_exceptions=False)
    for identity in ("lone\ud800surrogate", "c1\x80x", "c1\x9f", "sep line", " leading", "trailing "):
        for method in ("POST", "DELETE"):
            refused = _send(client, method, {"ruleId": RULE, "identity": identity})
            assert refused.status_code == 400
            assert refused.json() == BAD_IDENTITY
    note = _send(client, "POST", {**BODY, "note": "bad \ud800 note"})
    assert note.json() == {"error": "Dismissed finding note is not valid text."}
    assert not (tmp_state_dir / FILE_NAME).exists()


def _panel_denied(reason: str) -> dict[str, str]:
    return {"error": "sharpit panel access denied", "panel": "dismissed-findings", "reason": reason}


def test_finding_mutations_need_the_owning_panel_enabled_and_writable(tmp_state_dir: Path):
    disabled = _client(tmp_state_dir, panels={"rest-api": {"enabled": False}})
    read_only = _client(tmp_state_dir, panels={"rest-api": {"read_only": True}})
    for method in ("POST", "DELETE"):
        off = _send(disabled, method, BODY)
        assert (off.status_code, off.json()) == (
            403,
            _panel_denied("Panel is disabled via SHARPIT_PANELS_REST_API_ENABLED=false"),
        )
        ro = _send(read_only, method, BODY)
        assert (ro.status_code, ro.json()) == (
            403,
            _panel_denied("Panel is read-only via SHARPIT_PANELS_REST_API_READ_ONLY=true"),
        )
    assert not (tmp_state_dir / FILE_NAME).exists()
    vuln = {"ruleId": "GHSA-aaaa-bbbb-cccc::pypi:jinja2", "identity": "x"}
    assert _send(read_only, "POST", vuln).status_code == 200  # another advisor's finding is unaffected
    assert disabled.get(PATH).status_code == 200  # the list is a read


def test_advisor_dismissals_use_the_reporting_panel_and_suppress_only_that_rule(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    source = tmp_path / "deser_app"
    source.mkdir()
    (source / "__init__.py").write_text("", encoding="utf-8")
    (source / "main.py").write_text("from fastapi import FastAPI\napp = FastAPI()\n", encoding="utf-8")
    (source / "deserialize.py").write_text("import pickle\npickle.loads(data)\n", encoding="utf-8")
    monkeypatch.syspath_prepend(str(tmp_path))
    # teardown removes both: the pytest plugin auto-detects a left-over app
    for name in ("deser_app", "deser_app.main"):
        monkeypatch.setitem(sys.modules, name, None)
        del sys.modules[name]
    app = importlib.import_module("deser_app.main").app
    install(
        app,
        enabled="ON",
        show_banner=False,
        state_dir=str(tmp_path / "state"),
        app_package="deser_app",
        panels={"security": {"read_only": True}},
    )
    client = TestClient(app, base_url="http://localhost", client=LOCAL, follow_redirects=False)

    refused = client.post("/sharpit/api/dismissed-rules/QS-AUTH-004")
    assert refused.status_code == 403
    assert refused.json()["error"] == PANEL_ACCESS_DENIED

    scanned = client.post("/sharpit/api/pentesting/scan")
    assert scanned.status_code == 200
    before = client.get("/sharpit/api/pentesting").json()["findings"]
    assert any(item["id"] == "PT-A08-001" and not item["dismissed"] for item in before)
    assert scanned.json()["findingsFound"] == sum(not item["dismissed"] for item in before)
    assert [item["id"] for item in before] == sorted((item["id"] for item in before), key=PENTESTING_RULE_ORDER.index)

    accepted = client.post("/sharpit/api/dismissed-rules/PT-A08-001")
    assert accepted.status_code == 200
    after_report = client.get("/sharpit/api/pentesting").json()
    after = after_report["findings"]
    assert any(item["id"] == "PT-A08-001" and item["dismissed"] for item in after)
    assert any(item["id"] != "PT-A08-001" and not item["dismissed"] for item in after)
    assert after_report["findingsFound"] == sum(not item["dismissed"] for item in after)


def test_test_runtime_findings_are_refused_with_the_no_panel_message(tmp_state_dir: Path):
    client = _client(tmp_state_dir)
    for method in ("POST", "DELETE"):
        refused = _send(client, method, {"ruleId": "sharpit.n-plus-one", "identity": "x"})
        assert (refused.status_code, refused.json()) == (
            400,
            {"error": "Findings of advisor 'test-runtime' are dismissed in sharpit.yml"},
        )


def test_a_full_fingerprint_is_not_a_finding_rule_id(tmp_state_dir: Path):
    client = _client(tmp_state_dir)
    fingerprint = {"ruleId": f"rest-api:{RULE}:0123456789abcdef", "identity": "x"}
    refused = _send(client, "POST", fingerprint)
    assert (refused.status_code, refused.json()) == (
        400,
        {"error": "Dismissed finding rule id is not a valid advisor rule id."},
    )


def test_restoring_a_finding_whose_rule_no_advisor_owns_still_removes_its_line(tmp_state_dir: Path):
    (tmp_state_dir / FILE_NAME).write_text("dismissedFindings:\n  - RAPI-GONE-999 v1:x n=b2s\n", encoding="utf-8")
    client = _client(tmp_state_dir)
    assert client.get(PATH).json() == {"dismissed": [], "ignored": 1, "withoutNote": 0, "noteRequired": False}
    restored = _send(client, "DELETE", {"ruleId": "RAPI-GONE-999", "identity": "v1:x"})
    assert (restored.status_code, restored.json()) == (
        200,
        {"dismissed": [], "ignored": 0, "withoutNote": 0, "noteRequired": False},
    )
    assert "RAPI-GONE-999" not in (tmp_state_dir / FILE_NAME).read_text(encoding="utf-8")
    unowned = _send(client, "POST", {"ruleId": "RAPI-GONE-999", "identity": "v1:x"})
    assert unowned.status_code == 400  # dismissing still needs an owner


def test_finding_routes_are_appended_when_the_dismissed_rules_anchor_is_absent(
    tmp_state_dir: Path, monkeypatch: pytest.MonkeyPatch
):
    from sharpit.fastapi import routes

    monkeypatch.setattr(routes, "build_routes", lambda _ctx, _app: [])
    app = FastAPI()
    with suppress(ValueError):  # the defect: install crashed here, leaving no sharpit routes
        install(app, enabled="ON", show_banner=False, state_dir=str(tmp_state_dir))
    client = TestClient(app, base_url="http://localhost", client=LOCAL, raise_server_exceptions=False)
    assert client.get(PATH).status_code == 200


REQUIRE_NOTE = "SHARPIT_ADVISORS_REQUIRE_DISMISSAL_NOTE"
NOTE_REQUIRED = (
    f"A dismissal note is required because {REQUIRE_NOTE}=true: name the control or constraint that makes this "
    "finding acceptable and where it is enforced (at most 200 characters)."
)
OTHER_RULE = "RAPI-MAP-002"
OTHER_IDENTITY = "v1:route=POST:/owners"
BLANK_NOTES = (None, "", "   ", "\u00a0\u202f", "\t\n")


# ported: DismissedFindingsControllerTests.requireDismissalNoteRefusesBlankNotesOnMvcAndWebFluxAndCountsExistingOnes
def test_a_blank_note_is_accepted_and_counted_while_the_note_is_not_required(tmp_state_dir: Path):
    client = _client(tmp_state_dir)
    posted = _send(client, "POST", {"ruleId": RULE, "identity": IDENTITY})
    assert posted.status_code == 200
    assert posted.json().get("withoutNote") == 1
    assert posted.json().get("noteRequired") is False
    assert (
        _send(client, "POST", {**BODY, "ruleId": OTHER_RULE, "identity": OTHER_IDENTITY}).json().get("withoutNote") == 1
    )
    assert client.get(PATH).json().get("withoutNote") == 1


# ported: DismissedFindingsStoreTests.requireDismissalNoteRefusesBlankNotesWhileKeepingExistingUnnotedEntriesValidAndCounted  # noqa: E501
def test_a_required_note_refuses_every_blank_form_with_the_contract_400(
    tmp_state_dir: Path, monkeypatch: pytest.MonkeyPatch
):
    _send(_client(tmp_state_dir), "POST", {"ruleId": RULE, "identity": IDENTITY})  # recorded while the note is optional
    monkeypatch.setenv(REQUIRE_NOTE, "true")
    client = _client(tmp_state_dir)
    before = (tmp_state_dir / FILE_NAME).read_bytes()
    for blank in BLANK_NOTES:
        body = {"ruleId": OTHER_RULE, "identity": OTHER_IDENTITY} | ({} if blank is None else {"note": blank})
        refused = _send(client, "POST", body)
        assert refused.status_code == 400
        assert refused.json() == {"error": NOTE_REQUIRED}
    assert (tmp_state_dir / FILE_NAME).read_bytes() == before


# ported: DismissedFindingsStoreTests.requireDismissalNoteRefusesBlankNotesWhileKeepingExistingUnnotedEntriesValidAndCounted  # noqa: E501
def test_a_required_note_keeps_existing_unnoted_entries_valid_counted_and_restorable(
    tmp_state_dir: Path, monkeypatch: pytest.MonkeyPatch
):
    _send(_client(tmp_state_dir), "POST", {"ruleId": RULE, "identity": IDENTITY})
    monkeypatch.setenv(REQUIRE_NOTE, "true")
    client = _client(tmp_state_dir)
    listed = client.get(PATH).json()
    assert listed["dismissed"] == [{"ruleId": RULE, "identity": IDENTITY, "note": None}]
    assert listed.get("withoutNote") == 1
    assert listed.get("noteRequired") is True
    noted = _send(client, "POST", {"ruleId": OTHER_RULE, "identity": OTHER_IDENTITY, "note": "Gateway enforces it"})
    assert noted.status_code == 200
    assert noted.json().get("withoutNote") == 1
    cleared = _send(client, "POST", {"ruleId": OTHER_RULE, "identity": OTHER_IDENTITY, "note": "   "})
    assert (cleared.status_code, cleared.json()) == (400, {"error": NOTE_REQUIRED})
    kept = {(f["identity"], f["note"]) for f in client.get(PATH).json()["dismissed"]}
    assert (OTHER_IDENTITY, "Gateway enforces it") in kept
    restored = _send(client, "DELETE", {"ruleId": RULE, "identity": IDENTITY})
    assert restored.status_code == 200
    assert restored.json().get("withoutNote") == 0
    assert restored.json().get("noteRequired") is True


def test_a_required_note_applies_when_the_architecture_panel_creates_the_store_first(
    tmp_state_dir: Path, monkeypatch: pytest.MonkeyPatch
):
    monkeypatch.setenv(REQUIRE_NOTE, "true")
    client = _client(tmp_state_dir)
    assert client.get("/sharpit/api/architecture").status_code == 200  # the shared store is built here first
    refused = _send(client, "POST", {"ruleId": RULE, "identity": IDENTITY})
    assert (refused.status_code, refused.json()) == (400, {"error": NOTE_REQUIRED})


def test_a_read_only_panel_still_refuses_the_dismissal_before_the_note_is_checked(
    tmp_state_dir: Path, monkeypatch: pytest.MonkeyPatch
):
    monkeypatch.setenv(REQUIRE_NOTE, "true")
    client = _client(tmp_state_dir, panels={"rest-api": {"read_only": True}})
    refused = _send(client, "POST", {"ruleId": RULE, "identity": IDENTITY})
    assert refused.status_code == 403
    assert refused.json()["panel"] == "dismissed-findings"
    assert not (tmp_state_dir / FILE_NAME).exists()


FINGERPRINT = "rest-api:RAPI-DTO-002:173b0f2a9c4d5e6f"


def test_a_required_note_refuses_a_finding_fingerprint_on_the_dismissed_rules_route(
    tmp_state_dir: Path, monkeypatch: pytest.MonkeyPatch
):
    monkeypatch.setenv(REQUIRE_NOTE, "true")
    client = _client(tmp_state_dir)
    refused = client.post(f"/sharpit/api/dismissed-rules/{FINGERPRINT}")
    assert refused.status_code == 400
    assert refused.json() == {"error": NOTE_REQUIRED}
    assert client.get("/sharpit/api/dismissed-rules").json() == {"dismissed": []}


def test_a_required_note_leaves_whole_rule_dismissal_and_fingerprint_restore_unchanged(
    tmp_state_dir: Path, monkeypatch: pytest.MonkeyPatch
):
    _client(tmp_state_dir).post(f"/sharpit/api/dismissed-rules/{FINGERPRINT}")  # recorded while the note is optional
    monkeypatch.setenv(REQUIRE_NOTE, "true")
    client = _client(tmp_state_dir)
    assert client.post(f"/sharpit/api/dismissed-rules/{RULE}").status_code == 200
    assert client.delete(f"/sharpit/api/dismissed-rules/{FINGERPRINT}").json() == {"dismissed": [RULE]}
