"""Check rows of the security-sinks sensor in the Side Effects store, its rows and its status texts."""

from __future__ import annotations

import re
from collections import Counter
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from sharpit.engine.collectors.sideeffects import display, wording
from sharpit.engine.collectors.sideeffects.service import SINKS_OFF_REASON, SideEffectsService
from sharpit.engine.collectors.sideeffects.store import SideEffectsStore
from sharpit.engine.masking import Exposure, Masker
from sharpit.engine.sensors.rows import SensorRows
from sharpit.engine.sensors.sinks.checks import CheckRow, GroupStatus
from sharpit.engine.sensors.sinks.libraries import CHECKS_SCOPE
from sharpit.engine.tools04.side_effects import TOOLS

MASKER = Masker(exposure=Exposure.MASKED, mask_secrets=True)
DIGESTS = GroupStatus("weak digests", None, (), 0, 0, 0)
RENAMED = GroupStatus("weak ciphers", "Cipher.new has no parameter named mode", (), 0, 0, 0)


def _row(kind: str = "weak digest", target: str = "MD5", origin: str = "application", **more: Any) -> dict[str, Any]:
    location = "acme.digests:digest" if origin == "library" else None
    return {**CheckRow(kind, target, origin, "shop:digest", location).journal_row(None), "threadName": "worker", **more}


def _shown(*rows: dict[str, Any], **limits: int) -> list[dict[str, Any]]:
    ring = SensorRows()
    store = SideEffectsStore(ring, display.intake(MASKER), **limits)
    for row in rows:
        ring.append(row)
    store.drain()
    return [display.row_dto(row, MASKER) for row in store.rows_of("security-sinks")]


def test_a_check_row_is_visible_at_once_with_no_parameter() -> None:
    shown = _shown(_row())
    fields = [(row["kind"], row["target"], row["parameter"], row["origin"], row["callSite"]) for row in shown]
    assert fields == [("weak digest", "MD5", None, "application", "shop:digest")]


def test_a_sink_match_outside_a_literal_still_waits_for_its_confirmation() -> None:
    match = {"source": "security-sinks", "kind": "SQL text", "target": "SELECT {q}", "parameter": "q", "at": 1}
    assert _shown({**match, "location": "outside a literal"}) == []
    assert [row["origin"] for row in _shown({**match, "location": "inside a literal"})] == [None]


def test_application_and_library_origins_are_separate_rows() -> None:
    shown = _shown(_row(), _row(origin="library"), _row())
    found = sorted((str(row["origin"]), str(row["location"]), row["count"]) for row in shown)
    assert found == [("application", "None", 2), ("library", "acme.digests:digest", 1)]


def test_checks_past_the_row_limit_are_counted_in_a_row_that_says_so() -> None:
    shown = _shown(_row(), _row(target="SHA1"), max_rows_per_sensor=1)
    [other] = [row for row in shown if row["scope"] == "other"] or [{}]
    assert other.get("count") == 1
    assert other.get("detail") == (
        "More security checks were seen than this table keeps apart; they are counted here."
        " Clear the recording to see them again."
    )


@pytest.mark.parametrize("kind", ["weak digest", "weak cipher", "XML parser with external entities"])
@pytest.mark.parametrize("origin", ["application", "library"])
def test_a_check_row_never_says_request_input(kind: str, origin: str) -> None:
    [row] = _shown(_row(kind, origin=origin))
    assert "equest input" not in str(row["detail"])
    assert "vulnerab" not in str(row["detail"]).lower()
    assert "`shop:digest`" in str(row["detail"])


def test_the_sentences_name_who_asked_and_what_to_check() -> None:
    assert wording.check_detail("weak digest", "MD5", "shop:digest", "application", None) == (
        "Weak algorithm MD5 requested by application code at `shop:digest`. MD5 and SHA-1 remain fine for checksums"
        " and ETags; check that this one protects no password, signature, or token."
    )
    assert wording.check_detail("weak cipher", "DES", "shop:save", "library", "acme:seal") == (
        "Weak algorithm DES requested by library code `acme:seal` for application frame `shop:save`."
        " Check that it protects nothing that matters; AES-GCM is the usual choice."
    )
    assert wording.check_detail(
        "XML parser with external entities", "xml.sax.expatreader.ExpatParser", "shop:read", "application", None
    ) == (
        "Application code at `shop:read` enabled external entity resolution on xml.sax.expatreader.ExpatParser."
        " Disable external entities and DTDs when parsing untrusted XML."
    )


@pytest.mark.parametrize(
    ("kind", "start"),
    [
        (
            "weak digest",
            "Weak algorithm MD5 requested by a caller no longer on the stack, through `asyncio.events:run`.",
        ),
        (
            "XML parser with external entities",
            "A caller no longer on the stack, through `asyncio.events:run`, enabled external entity resolution on MD5.",
        ),
    ],
)
def test_an_unknown_caller_is_not_worded_as_a_librarys(kind: str, start: str) -> None:
    sentence = wording.check_detail(kind, "MD5", None, "unknown", "asyncio.events:run")
    assert sentence[: len(start)] == start


# ported: CheckWordingTests.aLibraryRowWhoseFrameWasNotKeptIsStillWordedAsALibrarys
def test_a_library_row_whose_frame_was_not_kept_is_still_worded_as_a_librarys() -> None:
    assert wording.check_detail("weak digest", "MD5", None, "library", None).startswith(
        "Weak algorithm MD5 requested by library code (frame not kept) (no application frame on the stack)."
    )


@pytest.mark.parametrize(
    "unseen",
    [
        "AESGCM",
        "what these libraries ask of themselves",
        "lxml",
        "a handler set on a pyexpat parser",
        "hashlib.md5()",
        "hashlib.sha1()",
        "hashlib.file_digest()",
        "another cipher in ECB mode",
        "hmac",
    ],
)
def test_a_limitation_names_what_the_checks_cannot_see(unseen: str) -> None:
    _, line = _sinks({"digests": DIGESTS})
    assert unseen in line


ROOT = Path(__file__).parents[4]
PUBLIC_TEXTS = ("SECURITY.md", "skills/sharpit/SKILL.md", "skills/sharpit/references/playbooks/security-review.md")


def _plain(text: str) -> str:
    """One line without code marks or the comma before a last "or" or "and": Markdown wraps anywhere."""
    return re.sub(r",(?= (?:or|and) )", "", " ".join(text.replace("`", "").split()))


def _unseen() -> list[str]:
    """Every limit the shared text names: what stands between a semicolon and "are not seen"."""
    named = re.findall(r"; ([^;]+?) are not seen\.", CHECKS_SCOPE)
    assert len(named) == 3  # digests, ciphers and parsers
    return [limit for part in named for limit in re.split(r", (?:and )?", part)]


def test_the_tool_and_the_limitation_say_the_same_of_what_the_checks_see() -> None:
    _, line = _sinks({"digests": DIGESTS})
    assert CHECKS_SCOPE in line
    assert CHECKS_SCOPE in TOOLS[0].description


def test_the_scope_names_the_source_rule_for_the_digests_it_cannot_see() -> None:
    assert "Security advisor rule SEC-SRC-002 reads the application's source for hashlib.md5()" in CHECKS_SCOPE


@pytest.mark.parametrize("path", PUBLIC_TEXTS)
def test_a_public_text_names_every_limit_of_the_checks(path: str) -> None:
    text = _plain((ROOT / path).read_text(encoding="utf-8"))
    assert [limit for limit in _unseen() if limit not in text] == []


@pytest.mark.parametrize("path", ["the shared text", *PUBLIC_TEXTS])
def test_a_text_names_the_ciphers_whose_ecb_mode_is_reported(path: str) -> None:
    text = CHECKS_SCOPE if path not in PUBLIC_TEXTS else (ROOT / path).read_text(encoding="utf-8")
    assert "AES, Blowfish or RC2 in ECB mode" in _plain(text)


def _sinks(groups: dict[str, GroupStatus], *, on: bool = True, matching: bool = False) -> tuple[dict[str, Any], str]:
    lane = SimpleNamespace(
        rows=SensorRows(),
        is_on=lambda _name: on,
        holder_status=lambda: Counter() if matching else None,
        check_groups=lambda: groups,
        text_sinks=tuple,
        not_recorded=tuple,
    )
    capture = SimpleNamespace(sensors=lane, journal=SimpleNamespace(request_routes=lambda _ids: {}))
    report = SideEffectsService(capture, MASKER).report()
    sensor = next(sensor for sensor in report["sensors"] if sensor["id"] == "security-sinks")
    return sensor, next((line for line in report["limitations"] if line.startswith("Security checks:")), "")


# ported: SecuritySinksReasonTests.theReasonNamesTheCheckGroupsOnAndOffAndRequestValueMatching
def test_the_reason_names_the_check_groups_on_and_off_and_request_value_matching() -> None:
    waiting = GroupStatus("XML parsers", None, ("lxml.etree",), 0, 0, 0)
    sensor, _ = _sinks({"digests": DIGESTS, "ciphers": RENAMED, "xml": waiting})
    assert sensor["state"] == "recording"
    assert sensor["reason"] == (
        "Security checks: weak digests, XML parsers (waiting for lxml.etree); off: weak ciphers"
        f" (Cipher.new has no parameter named mode). {SINKS_OFF_REASON}"
    )


def test_the_reason_says_that_a_watched_function_was_replaced() -> None:
    group = GroupStatus("weak digests", None, ("late",), 0, 0, 0, ("hashlib.new",))
    sensor, _ = _sinks({"digests": group})
    start = (
        "Security checks: weak digests (waiting for late; hashlib.new was replaced after it was first watched: a call"
        " to the earlier or the new one can be missing, or listed as a library's). "
    )
    assert str(sensor["reason"])[: len(start)] == start


# ported: SecuritySinksReasonTests.anAgentReportingNoGroupsRunsNone
@pytest.mark.parametrize(
    ("groups", "matching", "state", "start"),
    [
        ({}, False, "disabled", "Security checks: none run. Request-value matching is off"),
        ({}, True, "recording", "Security checks: none run. Checks SQL text"),
        ({"ciphers": RENAMED}, False, "disabled", "Security checks: none run; off: weak ciphers (Cipher.new"),
    ],
)
def test_without_a_running_group_the_state_is_request_value_matchings(
    groups: dict[str, GroupStatus], matching: bool, state: str, start: str
) -> None:
    sensor, _ = _sinks(groups, matching=matching)
    assert sensor["state"] == state
    assert str(sensor["reason"])[: len(start)] == start


@pytest.mark.parametrize(("matching", "tail"), [(False, f" {SINKS_OFF_REASON}"), (True, "")])
def test_a_sensor_that_is_off_says_so(matching: bool, tail: str) -> None:
    sensor, _ = _sinks({"digests": DIGESTS}, on=False, matching=matching)
    assert (sensor["state"], sensor["reason"]) == ("disabled", f"The sensor is off.{tail}")


def test_what_the_checks_left_out_is_counted_in_a_limitation() -> None:
    _, line = _sinks({"digests": GroupStatus("a", None, (), 1, 2, 3), "ciphers": GroupStatus("b", None, (), 1, 2, 3)})
    _, none = _sinks({})
    assert line.endswith(
        "Not listed: 4 calls made by Python's standard library or sharpit, 6 calls whose argument was not of a type"
        " the check reads, 2 internal errors."
    )
    assert none == ""
