"""A secret in a runtime journal event never reaches JSON, MCP or CLI output (W5a scenario 3).

The canary is ``secrets.token_hex(16)``, so only masking by name or position can hide it. It is offered to the live
journal the way a capture source will: a ``password=`` message, an ``Authorization`` header and a ``password`` field.
Every GET route on the mount, every MCP tool and every CLI command (but the OSV scan, which calls out) must not show it.

No surface renders journal events yet (``records()`` has no route), so the control that proves the canary is there to
leak is ``records()`` itself: hidden under the defaults, shown with masking off.
"""

from __future__ import annotations

import contextlib
import json
import secrets
from collections.abc import Iterator
from pathlib import Path
from typing import Any, NamedTuple

import pytest
from fastapi.testclient import TestClient
from starlette.routing import Route

import surface
from conftest import SideEffectGuard
from fastapi import FastAPI
from sharpit import install
from sharpit.engine.capture.journal import RuntimeJournal
from sharpit.fastapi.adapter import SharpitMount

MASKING_OFF: dict[str, Any] = {"expose_values": "FULL", "mask_secrets": False}
TOKEN = "test-token"
PARAM_SAMPLES = {"file": "app.js", "id": "0123456789abcdef", "name": "nope", "rule_id": "RAPI-MAP-001"}
PARAM_SAMPLES |= {"tool": "get_overview", "eventId": "0", "spanId": "0" * 16}
PARAM_SAMPLES |= {"observation_id": "errors-behind-2xx:0000000000"}  # an unknown runtime insight, as conftest
NETWORK = ("/vulnerabilities/scan", "vulnerabilities_scan")  # the OSV scan calls out
DESTRUCTIVE = ("/clear", "clear_", "enable_low_footprint")  # run last: they empty the stores the other calls read


class World(NamedTuple):
    client: TestClient
    app: FastAPI
    journal: RuntimeJournal


@pytest.fixture(scope="module")
def canary() -> str:
    return secrets.token_hex(16)


def _event(canary: str) -> dict[str, object]:
    return {
        "source": "http",
        "message": f"login password={canary}",
        "headers": {"Authorization": f"Bearer {canary}"},
        "password": canary,
    }


FEED_REQUEST = "feed-request-1"  # not a PARAM_SAMPLES id: the profile route must not find these events


def _feed_events(canary: str) -> list[dict[str, object]]:
    """Events the Live Activity feed renders, each holding the canary where only masking by position hides it."""
    thread = f"worker password={canary}"
    return [
        {
            "source": "http",
            "method": "GET",
            "path": f"/owners;jsessionid={canary}/7",  # a matrix segment and no template: the path is the label
            "status": 200,
            "durationNanos": 1_000_000,
            "epochMillis": 1_700_000_000_000,
            "requestId": FEED_REQUEST,
            "thread": thread,
        },
        {
            "source": "sql",
            "sql": f"select * from owner where name = '{canary}'",
            "durationNanos": 500_000,
            "startedAt": 1_700_000_000_001,
            "requestId": FEED_REQUEST,
            "thread": thread,
        },
        {"source": "log", "level": "ERROR", "logger": "app", "template": f"login password={canary}", "thread": thread},
        {"source": "exception", "exceptionClass": "ValueError", "groupId": "g1", "thread": thread},
    ]


def _transaction_event(canary: str) -> dict[str, object]:
    return {
        "source": "transaction",
        "epochMillis": 1_000,
        "durationNanos": 1_000,
        "traceId": None,
        "requestId": "canary-req",
        "thread": "MainThread",
        "endThread": f"worker password={canary}",
        "dataSource": None,
        "failedOrSlow": True,
        "method": f"checkout password={canary}",
        "rolledBack": True,
        "nested": False,
        "savepoint": False,
        "startNanos": 100,
        "readOnly": False,
        "isolation": None,
        "rollbackOnly": False,
        "failureClass": f"AuthError token={canary}",
        "begun": True,
        "boundaryKnown": True,
        "propagation": "REQUIRED",
    }


@contextlib.contextmanager
def _world(canary: str, state_dir: str, *, masking_off: bool) -> Iterator[World]:
    app = FastAPI()
    handle = install(
        app,
        enabled="ON",
        show_banner=False,
        mcp_enabled="ON",
        cli_enabled=True,
        stream_max_seconds=0.05,
        authentication_token=TOKEN,
        state_dir=state_dir,
        **(MASKING_OFF if masking_off else {}),
    )
    try:
        with TestClient(
            app, base_url="http://localhost", client=("127.0.0.1", 50000), headers={"Authorization": f"Bearer {TOKEN}"}
        ) as client:
            journal = handle.context.capture.journal
            assert journal is not None, "the runtime journal is on by default"
            assert journal.offer(_event(canary)) is True
            for event in _feed_events(canary):
                assert journal.offer(event) is True
            assert journal.offer(_transaction_event(canary)) is True
            yield World(client, app, journal)
    finally:
        handle.uninstall_capture()


@pytest.fixture(scope="module")
def masked(canary: str, tmp_path_factory: pytest.TempPathFactory) -> Iterator[World]:
    with _world(canary, str(tmp_path_factory.mktemp("state")), masking_off=False) as world:
        yield world


def _get_routes(app: FastAPI) -> list[str]:
    mount = next(r for r in app.router.routes if isinstance(r, SharpitMount))
    return sorted(
        "/sharpit" + r.path_format.format(**{p: PARAM_SAMPLES[p] for p in r.param_convertors})
        for r in mount.routes
        if isinstance(r, Route) and "GET" in (r.methods or set()) and not r.path_format.endswith("/stream")
    )


def _mcp(world: World) -> dict[str, str]:
    def call(name: str) -> dict[str, Any]:
        return {"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": {"name": name, "arguments": {}}}

    return {
        f"MCP {name}": world.client.post("/sharpit/api/mcp", json=call(name)).text
        for name in surface.expected_mcp_tool_names()
    }


def _cli(world: World) -> dict[str, str]:
    names = sorted(
        (n for n in surface.expected_cli_commands() if n not in NETWORK), key=lambda n: n.startswith(DESTRUCTIVE)
    )
    return {f"CLI {n}": world.client.post(f"/sharpit/api/cli/tools/{n}", json={}).text for n in names}


def _json(world: World) -> dict[str, str]:
    return {f"GET {path}": world.client.get(path).text for path in _get_routes(world.app)}


def test_journal_records_hide_the_canary_and_show_it_with_masking_off(
    canary: str, masked: World, tmp_path: Path
) -> None:
    assert canary not in json.dumps(masked.journal.records("http"))
    with _world(canary, str(tmp_path), masking_off=True) as exposed:
        assert canary in json.dumps(exposed.journal.records("http"))


def test_transaction_journal_records_hide_the_canary_and_show_it_with_masking_off(
    canary: str, masked: World, tmp_path: Path
) -> None:
    masked_records = masked.journal.records("transaction")
    assert len(masked_records) == 1
    assert canary not in str(masked_records[0]["method"])
    assert canary not in str(masked_records[0]["failureClass"])
    assert canary not in json.dumps(masked_records)
    with _world(canary, str(tmp_path), masking_off=True) as exposed:
        exposed_records = exposed.journal.records("transaction")
        assert len(exposed_records) == 1
        assert canary in str(exposed_records[0]["method"])
        assert canary in str(exposed_records[0]["failureClass"])


@pytest.mark.parametrize("surface_name", ["json", "mcp", "cli"])
def test_journal_canary_never_reaches(surface_name: str, masked: World, canary: str) -> None:
    texts = {"json": _json, "mcp": _mcp, "cli": _cli}[surface_name](masked)
    assert texts, f"{surface_name}: no output was checked"
    leaks = sorted(where for where, text in texts.items() if canary in text)
    assert leaks == [], f"{surface_name} shows the journal canary"


# --- the Live Activity feed rendered from the journal (scenarios S1, S3, S19) ----------------------------------------

ACTIVITY = "/sharpit/api/activity"


def _rest_reads(world: World, canary: str, base: dict[str, str]) -> dict[str, str]:
    variants: list[dict[str, str]] = [
        {},
        {"route": "GET /owners"},
        {"requestId": FEED_REQUEST},
        {"q": canary},
        {"q": "jsessionid"},
        {"source": "journal"},
        {"source": "buffers"},
        {"noRequest": "true"},
    ]
    return {f"GET {ACTIVITY} {base | v}": world.client.get(ACTIVITY, params=base | v).text for v in variants}


def _feed_reads(world: World, canary: str, surface_name: str) -> dict[str, str]:
    """Every read of the feed over one surface, the unfiltered read first (the positive control reads it)."""
    if surface_name == "rest-journal":
        return _rest_reads(world, canary, {"source": "journal"})
    if surface_name == "rest-default":
        return _rest_reads(world, canary, {})
    queries: list[dict[str, Any]] = [{}, {"query": canary}, {"query": "jsessionid", "limit": 5}]
    if surface_name == "mcp":
        return {
            f"MCP get_live_activity {args}": world.client.post(
                "/sharpit/api/mcp",
                json={
                    "jsonrpc": "2.0",
                    "id": 1,
                    "method": "tools/call",
                    "params": {"name": "get_live_activity", "arguments": args},
                },
            ).text
            for args in queries
        }
    return {
        f"CLI get_live_activity {args}": world.client.post("/sharpit/api/cli/tools/get_live_activity", json=args).text
        for args in queries
    }


def _journal_rows(world: World, text: str) -> bool:
    """Whether ``text`` holds a row rendered from the journal: its id is ``<runId>-<sequence>``."""
    return f"{world.journal.run_id}-" in text


def test_canary_never_reaches_the_live_activity_feed_through_json_mcp_or_cli(
    surface_name: str, canary: str, tmp_path: Path
) -> None:
    with _world(canary, str(tmp_path), masking_off=False) as world:
        reads = _feed_reads(world, canary, surface_name)
        unfiltered = next(iter(reads.values()))
        assert _journal_rows(world, unfiltered), f"{surface_name}: no journal rows"
    leaks = sorted(where for where, text in reads.items() if canary in text)
    assert leaks == [], f"{surface_name} shows the canary in the Live Activity feed"


def test_live_activity_feed_shows_the_canary_with_masking_off(canary: str, tmp_path: Path) -> None:
    with _world(canary, str(tmp_path), masking_off=True) as world:
        text = world.client.get(ACTIVITY, params={"source": "journal"}).text
        assert _journal_rows(world, text), "no journal rows"
    assert canary in text


def test_the_live_activity_read_has_no_side_effects_over_rest_mcp_and_cli(
    canary: str, no_side_effects: SideEffectGuard
) -> None:
    no_side_effects.unblock_network()  # TestClient's Windows Proactor loop connects a self-pipe socketpair once
    with _world(canary, str(no_side_effects.state_dir), masking_off=False) as world:
        no_side_effects.block_network()
        reads = {
            surface_name: next(iter(_feed_reads(world, canary, surface_name).values()))
            for surface_name in ("rest-default", "mcp", "cli")
        }
        assert {name: _journal_rows(world, text) for name, text in reads.items()} == dict.fromkeys(reads, True)
    assert no_side_effects.violations == []


# The journal feed's tasks remove these marks; applied after the definitions so each test's source is unchanged
_TASK_20 = pytest.mark.xfail(strict=True, reason="journal feed: Task 20")
_TASK_22 = pytest.mark.xfail(strict=True, reason="journal feed: Task 22")
test_canary_never_reaches_the_live_activity_feed_through_json_mcp_or_cli = pytest.mark.parametrize(
    "surface_name",
    [
        pytest.param("rest-journal", marks=_TASK_20),
        pytest.param("rest-default", marks=_TASK_22),
        pytest.param("mcp", marks=_TASK_22),
        pytest.param("cli", marks=_TASK_22),
    ],
)(test_canary_never_reaches_the_live_activity_feed_through_json_mcp_or_cli)
test_live_activity_feed_shows_the_canary_with_masking_off = _TASK_20(
    test_live_activity_feed_shows_the_canary_with_masking_off
)
test_the_live_activity_read_has_no_side_effects_over_rest_mcp_and_cli = _TASK_22(
    test_the_live_activity_read_has_no_side_effects_over_rest_mcp_and_cli
)
