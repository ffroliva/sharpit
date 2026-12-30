"""Capture and verify the real server responses used as fixtures by the sampling UI component tests.

Pattern: ``tests/engine/vulns/test_dependency_track_upload.py::test_the_page_is_tested_with_the_texts_of_the_server``.
Each scenario runs a real FastAPI + SQLAlchemy application with sharpit installed behind ``TestClient`` and reads
every route Live Activity, Runtime Insights, and Side Effects fetch. If any route changes its keys, types, counts,
or wording, this test fails so the UI tests cannot drift from the server.
"""

from __future__ import annotations

import collections
import itertools
import json
import os
import re
import sys
import time
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import pytest
from fastapi.testclient import TestClient

from fastapi import FastAPI, HTTPException
from sharpit import install
from sharpit.engine import sqla
from sharpit.engine.capture.journal import RuntimeJournal
from sharpit.engine.capture.request_sampler import RequestSampler, SamplingSettings
from sharpit.engine.collectors.insights.kinds import route_time_breakdown
from sharpit.engine.sensors.sinks import checks
from sharpit.engine.sqla import leases
from sharpit.fastapi.adapter import SharpitHandle

sa = pytest.importorskip("sqlalchemy")

pytestmark = pytest.mark.needs_sqlalchemy

FIXTURE_PATH = Path(__file__).parents[1] / "fixtures" / "sampling_ui_responses.json"
NEVER_SLOW_MS = 3_600_000
LOCAL = ("127.0.0.1", 50000)
API = "/sharpit/api"
SINKS = ("processes", "files", "security-sinks")
QUERY = "SELECT name FROM owners WHERE id = :id"
_HEX16 = re.compile(r"^[0-9a-f]{16}$")
_HEX32 = re.compile(r"^[0-9a-f]{32}$")
_ISO_TS = re.compile(r"^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}\.\d{3}Z$")
_TIMING_NUM = re.compile(r"\b\d+(?:\.\d+)?(?=\s*(?:ms|%))")
_OPEN: list[tuple[SharpitHandle, Any]] = []
_KPI_DEFAULTS = (
    ("requestsPerMinute", 12.0),
    ("sqlPerMinute", 12.0),
    ("p50LatencyMs", 3),
    ("p95LatencyMs", 15),
    ("slowestEndpointMs", 15),
    ("slowestQueryMs", 2),
    ("slowestEndpoint", "/owners/1"),  # which one is slowest is measured too
    ("slowestEndpointRoute", "/owners/{owner_id}"),
    ("slowestEndpointRouteId", "GET /owners/{owner_id}"),
)


@pytest.fixture(autouse=True)
def _cleanup() -> Iterator[None]:
    yield
    while _OPEN:
        handle, engine = _OPEN.pop()
        handle.uninstall_capture()
        engine.dispose()
    sqla.detach_all()


def _forget_watched_libraries(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(checks, "CHECK_GROUPS", ())
    for name in ("sqlalchemy.orm", "jinja2.environment", "httpx", "httpx2", "aiohttp.connector"):
        monkeypatch.delitem(sys.modules, name, raising=False)


def _forget_earlier_pools(monkeypatch: pytest.MonkeyPatch) -> None:
    """The record of the pools is one per process: the pools of earlier tests change the words of an insight."""
    monkeypatch.setattr(leases, "_marks", {})
    for name in ("_gone", "_leaks"):
        monkeypatch.setattr(leases, name, collections.deque[leases.PoolMarks]())
    for name in ("_left_out", "_lost", "_leaks_lost"):
        monkeypatch.setattr(leases, name, False)


def _each_reading_moves_the_clocks(monkeypatch: pytest.MonkeyPatch) -> None:
    """The feed sorts by wall-clock milliseconds, and a request ends at its wall-clock start plus its
    ``perf_counter_ns`` duration. Both clocks read one counter, so the speed of the machine changes neither."""
    readings = itertools.count()

    def now_ns() -> int:
        return 1_700_000_000_000_000_000 + next(readings) * 1_000_000

    monkeypatch.setattr(time, "time_ns", now_ns)
    monkeypatch.setattr(time, "time", lambda: now_ns() / 1e9)
    monkeypatch.setattr(time, "perf_counter_ns", now_ns)


def _no_route_counts_as_slow(monkeypatch: pytest.MonkeyPatch) -> None:
    """The insight of a route has other words above these medians, which a busy machine reaches."""
    for name in ("PROMINENT_MEDIAN_NANOS", "SLOW_FEW_WARM_MEDIAN_NANOS"):
        monkeypatch.setattr(route_time_breakdown, name, sys.maxsize)


class _Normalizer:
    """Replaces only non-deterministic ids, wall-clock timestamps, and measured durations while preserving every key,
    type, count, nullability, warning, note, and server sentence verbatim."""

    def __init__(self) -> None:
        self._ids: dict[str, str] = {}
        self._runs: dict[str, str] = {}

    def req_id(self, value: str) -> str:
        if value not in self._ids:
            self._ids[value] = f"{len(self._ids) + 1:016x}"
        return self._ids[value]

    def _run_id(self, value: str) -> str:
        if value not in self._runs:
            self._runs[value] = f"{len(self._runs) + 1:032x}"
        return self._runs[value]

    def _id_str(self, value: str) -> str:
        if _HEX32.fullmatch(value):
            return self._run_id(value)
        if _HEX16.fullmatch(value):
            return self.req_id(value)
        head, sep, tail = value.partition("-")
        if sep and _HEX32.fullmatch(head) and tail.isdigit():
            return f"{self._run_id(head)}{sep}{tail}"
        return value

    def _activity_entry(self, entry: dict[str, Any]) -> dict[str, Any]:
        item = dict(entry)
        item["id"] = self._id_str(str(item["id"]))
        for key in ("correlationId", "parentId"):
            if isinstance(item.get(key), str):
                item[key] = self._id_str(item[key])
        if isinstance(item.get("timestamp"), int):
            item["timestamp"] = 1_700_000_000_000
        if item.get("durationMs") is not None:
            item["durationMs"] = 60 if item.get("path") == "/fail" else 2
        if item.get("thread") is not None:
            item["thread"] = "MainThread"
        return item

    def activity(self, report: dict[str, Any]) -> dict[str, Any]:
        kpis = dict(report["kpis"])
        for key, fixed in _KPI_DEFAULTS:
            if kpis.get(key) is not None:
                kpis[key] = fixed
        return {**report, "entries": [self._activity_entry(e) for e in report["entries"]], "kpis": kpis}

    def _profile_request(self, raw: dict[str, Any]) -> dict[str, Any]:
        req = dict(raw)
        for key in ("id", "traceId", "requestId"):
            if isinstance(req.get(key), str):
                req[key] = self._id_str(req[key])
        if isinstance(req.get("timestamp"), str) and _ISO_TS.fullmatch(req["timestamp"]):
            req["timestamp"] = "2026-01-01T00:00:00.000Z"
        if req.get("durationMs") is not None:
            req["durationMs"] = 60 if req.get("path") == "/fail" else 10
        req["responseHeaders"] = [
            {**hdr, "values": [self._id_str(v) for v in hdr["values"]]}
            if hdr.get("name") == "x-sharpit-request-id"
            else hdr
            for hdr in req.get("responseHeaders", [])
        ]
        return req

    def _profile_sql_row(self, raw: dict[str, Any]) -> dict[str, Any]:
        item = dict(raw)
        if isinstance(item.get("timestamp"), int):
            item["timestamp"] = 1_700_000_000_000
        if item.get("durationMillis") is not None:
            item["durationMillis"] = 2
        if item.get("durationMicros") is not None:
            item["durationMicros"] = 2000
        if item.get("connectionId") is not None:
            item["connectionId"] = "0x1"
        for key in ("traceId", "requestId"):
            if isinstance(item.get(key), str):
                item[key] = self._id_str(item[key])
        if item.get("callSite") is not None:
            item["callSite"] = "app.py:1"
        if item.get("thread") is not None:
            item["thread"] = "MainThread"
        return item

    def _profile_group(self, raw: dict[str, Any]) -> dict[str, Any]:
        item = dict(raw)
        executions = int(item["executions"])
        item["totalDurationMillis"] = 2 * executions
        item["maxDurationMillis"] = 2
        if item.get("callSites"):
            item["callSites"] = ["app.py:1"]
        return item

    def _profile_timing(self, raw: dict[str, Any], request: dict[str, Any] | None) -> dict[str, Any]:
        timing = dict(raw)
        total_ms = 60 if request is not None and request.get("path") == "/fail" else 10
        sql_count = int(timing["sqlCount"]) if timing.get("sqlCount") is not None else 0
        sql_ms = 2 * sql_count
        timing["totalMs"] = total_ms
        timing["sqlMs"] = sql_ms
        if timing.get("sqlPercent") is not None:
            timing["sqlPercent"] = round(10000 * sql_ms / total_ms) / 100
        return timing

    def profile(self, data: dict[str, Any]) -> dict[str, Any]:
        out = dict(data)
        req = self._profile_request(out["request"]) if isinstance(out.get("request"), dict) else None
        out["request"] = req
        out["sql"] = [self._profile_sql_row(row) for row in out["sql"]]
        out["sqlGroups"] = [self._profile_group(group) for group in out["sqlGroups"]]
        if isinstance(out.get("timing"), dict):
            out["timing"] = self._profile_timing(out["timing"], req)
        return out

    def journal_profile(self, data: dict[str, Any]) -> dict[str, Any]:
        out = dict(data)
        if isinstance(out.get("requestId"), str):
            out["requestId"] = self._id_str(out["requestId"])
        if isinstance(out.get("unavailableReason"), str):
            out["unavailableReason"] = re.sub(
                r"\b[0-9a-f]{16}\b", lambda m: self._id_str(m.group(0)), out["unavailableReason"]
            )
        if isinstance(out.get("startedAt"), int):
            out["startedAt"] = 1_700_000_000_000
        is_fail = out.get("route") == "GET /fail"
        if isinstance(out.get("durationMicros"), int):
            out["durationMicros"] = 60_000 if is_fail else 10_000
        out["timeline"] = [self._timeline_item(item, index) for index, item in enumerate(out.get("timeline", []))]
        if isinstance(out.get("routeComparison"), dict):
            cmp = dict(out["routeComparison"])
            for key in ("p50Micros", "p95Micros", "durationMicros"):
                if isinstance(cmp.get(key), int):
                    cmp[key] = 60_000 if is_fail else 10_000
            out["routeComparison"] = cmp
        if isinstance(out.get("touched"), dict):
            touched = dict(out["touched"])
            touched["dataSources"] = [
                re.sub(r"sqlite\+pysqlite:///.*owners\.db", "sqlite+pysqlite:///owners.db", ds)
                for ds in touched.get("dataSources", [])
            ]
            touched["transactions"] = [re.sub(r":\d+\b", ":1", t) for t in touched.get("transactions", [])]
            out["touched"] = touched
        return out

    @staticmethod
    def _timeline_item(raw: dict[str, Any], index: int) -> dict[str, Any]:
        item = dict(raw)
        if isinstance(item.get("offsetMillis"), int):
            item["offsetMillis"] = index + 1
        if isinstance(item.get("durationMicros"), int):
            item["durationMicros"] = 2_000
        if item.get("thread") is not None:
            item["thread"] = "MainThread"
        if item.get("source") == "connection" and isinstance(item.get("label"), str):
            item["label"] = re.sub(r"sqlite\+pysqlite:///.*owners\.db", "sqlite+pysqlite:///owners.db", item["label"])
        if item.get("source") == "transaction" and isinstance(item.get("label"), str):
            item["label"] = re.sub(r":\d+\b", ":1", item["label"])
        return item

    def runtime_insights(self, report: dict[str, Any]) -> dict[str, Any]:
        out = dict(report)
        if isinstance(out.get("window"), dict):
            win = dict(out["window"])
            if isinstance(win.get("runId"), str):
                win["runId"] = self._run_id(win["runId"])
            for key in ("firstEventAt", "lastEventAt"):
                if isinstance(win.get(key), int):
                    win[key] = 1_700_000_000_000
            out["window"] = win
        out["observations"] = [self._observation(obs) for obs in out["observations"]]
        return out

    def _observation(self, obs: dict[str, Any]) -> dict[str, Any]:
        """The sentence names the phases by their time and the first check is that of the longest: both are measured."""
        head, semicolon, rest = _TIMING_NUM.sub("5", str(obs["sentence"])).partition("; ")
        phases, stop, tail = rest.partition(". ")
        return {
            **obs,
            "sentence": f"{head}{semicolon}{', '.join(sorted(phases.split(', ')))}{stop}{tail}",
            "whatToCheck": obs["whatToCheck"][-1:],
            "exemplarRequestIds": [f"{i + 1:016x}" for i in range(len(obs["exemplarRequestIds"]))],
        }

    def evidence(self, data: dict[str, Any]) -> dict[str, Any]:
        """The cells hold request ids and measured times, in the order of the times: only their number is kept."""
        rows = [{**row, "cells": ["5"] * len(row["cells"])} for row in data["rows"]]
        return {**data, "observation": self._observation(data["observation"]), "rows": rows}


def _make_app(
    root: Path,
    *,
    sampling_enabled: bool,
    clock: list[int] | None = None,
) -> tuple[TestClient, RuntimeJournal]:
    sqla.detach_all()
    root.mkdir(parents=True, exist_ok=True)
    engine = sa.create_engine(f"sqlite:///{root / 'owners.db'}", connect_args={"check_same_thread": False})
    with engine.begin() as conn:
        conn.execute(sa.text("CREATE TABLE owners (id INTEGER PRIMARY KEY, name TEXT)"))
        conn.execute(sa.text("INSERT INTO owners (id, name) VALUES (1, 'Alice'), (2, 'Bob')"))

    app = FastAPI()

    @app.get("/owners/{owner_id}")
    def owner(owner_id: int) -> dict[str, int]:  # pyright: ignore[reportUnusedFunction]
        with engine.begin() as conn:
            conn.execute(sa.text(QUERY), {"id": owner_id})
        return {"id": owner_id}

    @app.get("/fail")
    def fail() -> None:  # pyright: ignore[reportUnusedFunction]
        raise HTTPException(503, detail="upstream down")

    @app.get("/handled")
    def handled() -> dict[str, bool]:  # pyright: ignore[reportUnusedFunction]
        try:
            with engine.begin() as conn:
                conn.exec_driver_sql("SELECT name FROM nowhere")
        except sa.exc.OperationalError:
            pass
        return {"ok": True}

    @app.get("/text")
    def text(q: str) -> dict[str, bool]:  # pyright: ignore[reportUnusedFunction]
        with engine.connect() as conn:
            conn.exec_driver_sql(f"SELECT name FROM owners WHERE name = '{q}'")
        return {"ok": True}

    @app.get("/unused")
    def unused() -> dict[str, bool]:  # pyright: ignore[reportUnusedFunction]
        return {"ok": True}

    handle = install(
        app,
        enabled="ON",
        show_banner=False,
        config_scan=False,
        engines=[engine],
        state_dir=str(root / "state"),
        activity_request_slow_threshold_ms=NEVER_SLOW_MS,
        sql_trace_slow_query_threshold_millis=NEVER_SLOW_MS,
        transactions_slow_transaction_threshold_millis=NEVER_SLOW_MS,
        http_exchanges_expose_request_id_header=True,
        agent_sensors=SINKS,
        agent_security_sinks_request_values=True,
        runtime_journal_sampling_enabled=sampling_enabled,
        runtime_journal_sampling_threshold_per_second=5,
        runtime_journal_sampling_target_per_second=2,
        runtime_journal_sampling_per_route_floor_per_second=0,
    )
    _OPEN.append((handle, engine))
    journal = handle.context.capture.journal
    assert journal is not None
    if sampling_enabled and clock is not None:
        journal.sampler = RequestSampler(SamplingSettings(5, 2, 0), clock=lambda: clock[0])
    client = TestClient(app, base_url="http://localhost", client=LOCAL, raise_server_exceptions=False)
    return client, journal


def _side_effects(client: TestClient) -> dict[str, Any]:
    def sensor(sensor_id: str) -> Any:
        params: dict[str, str | int] = {"sensor": sensor_id, "offset": 0, "limit": 50}
        return client.get(f"{API}/side-effects/sensor", params=params).json()

    return {
        "sideEffects": client.get(f"{API}/side-effects").json(),
        "sideEffectsProcesses": sensor("processes"),
        "sideEffectsFiles": sensor("files"),
        "sideEffectsSecuritySinks": sensor("security-sinks"),
    }


def _insights(client: TestClient, norm: _Normalizer) -> dict[str, Any]:
    report = client.get(f"{API}/runtime-insights").json()
    evidence = client.get(f"{API}/runtime-insights/insights/{report['observations'][0]['id']}").json()
    return {"runtimeInsights": norm.runtime_insights(report), "runtimeInsightsEvidence": norm.evidence(evidence)}


def _capture_off(root: Path) -> dict[str, Any]:
    norm = _Normalizer()
    client, _ = _make_app(root, sampling_enabled=False)
    with client:
        owner1_id = client.get("/owners/1").headers["x-sharpit-request-id"]
        client.get("/owners/1")
        return {
            "activity": norm.activity(client.get(f"{API}/activity").json()),
            "activityEmpty": norm.activity(client.get(f"{API}/activity", params={"q": "nomatch"}).json()),
            "profileSampled": norm.profile(client.get(f"{API}/activity/request/{owner1_id}").json()),
            "profileSampledJournal": norm.journal_profile(
                client.get(f"{API}/activity/request/{owner1_id}/journal").json()
            ),
            "profileEvicted": norm.profile(client.get(f"{API}/activity/request/ffffffffffffffff").json()),
            "profileEvictedJournal": norm.journal_profile(
                client.get(f"{API}/activity/request/ffffffffffffffff/journal").json()
            ),
            **_insights(client, norm),
            **_side_effects(client),
        }


def _capture_quiet(root: Path) -> dict[str, Any]:
    norm = _Normalizer()
    clock = [1_000_000_000]
    client, _ = _make_app(root, sampling_enabled=True, clock=clock)
    with client:
        owner1_id = client.get("/owners/1").headers["x-sharpit-request-id"]
        clock[0] += 300_000_000
        client.get("/owners/1")
        return {
            "activity": norm.activity(client.get(f"{API}/activity").json()),
            "activityEmpty": norm.activity(client.get(f"{API}/activity", params={"q": "nomatch"}).json()),
            "profileSampled": norm.profile(client.get(f"{API}/activity/request/{owner1_id}").json()),
            "profileSampledJournal": norm.journal_profile(
                client.get(f"{API}/activity/request/{owner1_id}/journal").json()
            ),
            **_insights(client, norm),
            **_side_effects(client),
        }


def _capture_load_and_fall(root: Path) -> tuple[dict[str, Any], dict[str, Any]]:
    norm = _Normalizer()
    clock = [1_000_000_000]
    client, _ = _make_app(root, sampling_enabled=True, clock=clock)
    with client:
        left_out_id = ""
        for i in range(10):
            clock[0] += 1_000_000
            resp = client.get("/owners/1")
            if i == 5:
                left_out_id = resp.headers["x-sharpit-request-id"]
        clock[0] += 1_000_000
        fail_id = client.get("/fail").headers["x-sharpit-request-id"]
        clock[0] += 1_000_000
        handled_id = client.get("/handled").headers["x-sharpit-request-id"]
        for _ in range(2):
            clock[0] += 1_000_000
            client.get("/text", params={"q": "canary-value"})

        under_load = {
            "leftOutRequestId": norm.req_id(left_out_id),
            "activity": norm.activity(client.get(f"{API}/activity").json()),
            "activityEmpty": norm.activity(client.get(f"{API}/activity", params={"q": "nomatch"}).json()),
            "profileRescuedNoSql": norm.profile(client.get(f"{API}/activity/request/{fail_id}").json()),
            "profileRescuedNoSqlJournal": norm.journal_profile(
                client.get(f"{API}/activity/request/{fail_id}/journal").json()
            ),
            "profileRescuedWithSql": norm.profile(client.get(f"{API}/activity/request/{handled_id}").json()),
            "profileRescuedWithSqlJournal": norm.journal_profile(
                client.get(f"{API}/activity/request/{handled_id}/journal").json()
            ),
            "profileLeftOut": norm.profile(client.get(f"{API}/activity/request/{left_out_id}").json()),
            "profileLeftOutJournal": norm.journal_profile(
                client.get(f"{API}/activity/request/{left_out_id}/journal").json()
            ),
            "profileEvicted": norm.profile(client.get(f"{API}/activity/request/ffffffffffffffff").json()),
            "profileEvictedJournal": norm.journal_profile(
                client.get(f"{API}/activity/request/ffffffffffffffff/journal").json()
            ),
            **_insights(client, norm),
            **_side_effects(client),
        }

        clock[0] += 2_000_000_000  # idle past the rolling second: load has fallen back below threshold
        activity_idle = norm.activity(client.get(f"{API}/activity").json())

        clock[0] += 10_000_000
        client.get("/owners/1")
        after_load_fell = {
            "activityIdle": activity_idle,
            "activityAfterQuietRequest": norm.activity(client.get(f"{API}/activity").json()),
            **_insights(client, norm),
            **_side_effects(client),
        }
        return under_load, after_load_fell


def capture_scenarios(tmp_path: Path) -> dict[str, Any]:
    under_load, after_load_fell = _capture_load_and_fall(tmp_path / "load")
    return {
        "off": _capture_off(tmp_path / "off"),
        "quiet": _capture_quiet(tmp_path / "quiet"),
        "underLoad": under_load,
        "afterLoadFell": after_load_fell,
    }


@pytest.mark.usefixtures("no_early_sqlite")
def test_the_sampling_pages_are_tested_with_the_answers_of_the_server(
    tmp_path: Path, recorded_audit_hook: list[Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    del recorded_audit_hook
    _forget_watched_libraries(monkeypatch)
    _forget_earlier_pools(monkeypatch)
    _no_route_counts_as_slow(monkeypatch)
    _each_reading_moves_the_clocks(monkeypatch)
    actual = capture_scenarios(tmp_path)
    if os.environ.get("SHARPIT_WRITE_UI_FIXTURES"):  # writes the file again after an intended change of an answer
        FIXTURE_PATH.write_text(json.dumps(actual, indent=2) + "\n", encoding="utf-8", newline="\n")
    assert actual == json.loads(FIXTURE_PATH.read_text(encoding="utf-8"))
