"""Service facade for Side Effects observations."""

from __future__ import annotations

import threading
import time
from collections.abc import Callable, Mapping, Sequence
from typing import Any, cast

from sharpit.engine.collectors.sideeffects import display
from sharpit.engine.collectors.sideeffects.agent_report import (
    LIMITATION_FILES,
    LIMITATION_NETWORK,
    LIMITATION_VALUES,
    agent_dto,
    agent_limitations,
    clamp,
    matching,
    no_match_line,
    request_values,
)
from sharpit.engine.collectors.sideeffects.store import RINGED, SideEffectsStore
from sharpit.engine.sensors.floor import (
    SIDE_EFFECT_SENSORS,
    SIDE_EFFECTS_LIMITATIONS,
    SensorRefusal,
)
from sharpit.engine.sensors.sinks.checks import GroupStatus
from sharpit.engine.sensors.sinks.libraries import CHECKS_SCOPE

# SideEffectsService.holderLine (SV:1772-1790): after the two fixed counts, each skip only when it happened
_HOLDER_SKIPS = (
    ("valuesTooLong", " values longer than 256 characters were not held."),
    ("valuesOverCount", " values past 32 in a request were not held."),
    (
        "credentialsNotHeld",
        " values of a parameter named exactly like a credential were not held and can be shown in a process, file, SQL,"
        " or outbound URL row: shorter than 4 characters, longer than 256, or past 32 in a request.",
    ),
    ("tableFull", " requests held nothing: 128 requests held values already."),
    ("stopped", " requests reached their matching budget: later sinks were not checked."),
    ("partial", " texts were checked in their first 16 KB only."),
    ("busy", " checks were skipped while another check of the same request ran."),
    ("pairsSkipped", " query strings or parameters were not read: too long, too many, or not decodable."),
    ("expired", " requests ran for over 60 seconds: their later sinks were not checked."),
    ("refusedHandoff", " matches gave no row: not made by the request's own endpoint or its dependencies."),
    ("errors", " checks failed with an internal error."),
    ("notKept", " targets or names were not kept: too many distinct ones in this run."),
    ("dropped", " matches were dropped: the agent's ring was full."),
    ("requestsNotSampled", " requests that the request sampling did not select were not checked in full."),
)


SINKS_OFF_REASON = (
    "Request-value matching is off: set SHARPIT_AGENT_SECURITY_SINKS_REQUEST_VALUES=true and restart the application "
    "to check whether request input reaches SQL text, a command, a file path, an outbound URL, an expression, or "
    "a template."
)


def _sinks_reason(processes: bool, files: bool, text_sinks: Sequence[GroupStatus] = ()) -> str:
    """JavaAgentService.securitySinksCoverage (JavaAgentService.java:289-336), adapted to audit events."""
    base = (
        "Checks SQL text where SQL Trace captures it and outbound URLs through audit events"
        " (urllib, http.client, urllib3, requests); expressions given to eval, exec, and compile"
    )
    for sink in text_sinks:
        unchecked = [f"{sink.unread} not checked: {sink.why_unread}"] if sink.unread else []
        if sink.errors:
            unchecked.append(f"{sink.errors} not checked: internal error")
        notes = _notes(sink, unchecked)
        base += f"; {sink.label}{notes}" if sink.reason is None else f"; not {sink.label} ({sink.reason})"
    proc = "; commands through the processes sensor" if processes else "; not commands: the processes sensor is off"
    fil = "; file paths through the files sensor." if files else "; not file paths: the files sensor is off."
    return base + proc + fil


def _notes(group: GroupStatus, unchecked: Sequence[str] = ()) -> str:
    notes = [f"waiting for {', '.join(group.waiting)}"] if group.waiting else []
    notes += unchecked
    if group.replaced:
        notes.append(
            f"{', '.join(group.replaced)} was replaced after it was first watched: a call to the earlier or the new"
            " one can be missing, or listed as a library's"
        )
    return f" ({'; '.join(notes)})" if notes else ""


def _checks_reason(groups: Mapping[str, GroupStatus]) -> str:
    """JavaAgentService.securitySinksReason: the check groups that run, then those that do not and why."""
    on = [group.label + _notes(group) for group in groups.values() if group.reason is None]
    off = [f"{group.label} ({group.reason})" for group in groups.values() if group.reason is not None]
    return f"Security checks: {', '.join(on) or 'none run'}{f'; off: {"; ".join(off)}' if off else ''}. "


def checks_line(groups: Mapping[str, GroupStatus]) -> str:
    """What the check rows cannot show, with the counts of what was seen and left out."""
    runtime = sum(group.runtime_calls for group in groups.values())
    unread = sum(group.unread for group in groups.values())
    errors = sum(group.errors for group in groups.values())
    return (
        "Security checks: a function is watched from the first request after its module was imported, and only while"
        " it is Python code. A call by a library is listed apart from the application's own."
        f" {CHECKS_SCOPE}"
        f" Not listed: {runtime} calls made by Python's standard library or sharpit, {unread} calls whose argument"
        f" was not of a type the check reads, {errors} internal errors."
    )


def holder_line(holder: Mapping[str, int]) -> str:
    line = f"Request-value matching: {holder.get('requests', 0)} requests held values, "
    line += f"{holder.get('checks', 0)} sink checks ran."
    return line + "".join(f" {holder[key]}{text}" for key, text in _HOLDER_SKIPS if holder.get(key, 0) > 0)


class SideEffectsService:
    def __init__(
        self,
        capture: Any,
        masker: Any = None,
        ready_at: Any = None,
        exchanges_enabled: Callable[[], bool] = lambda: True,
    ) -> None:
        self.capture = capture
        self._ready_at = ready_at or (lambda: None)
        self._exchanges_enabled = exchanges_enabled
        self.masker = masker
        self.lock = threading.Lock()
        lane = getattr(capture, "sensors", None)
        self.store = (
            SideEffectsStore(
                lane.rows,
                display.intake(masker),
                route_reader=capture.journal.request_routes,
                ready_at=self._ready_at,
                routes_hidden=self._routes_hidden,
            )
            if lane is not None and masker is not None
            else None
        )

    def report(self) -> dict[str, Any]:
        if self.store is None:
            from sharpit.engine.sensors.floor import side_effects_report

            return side_effects_report()
        with self.lock:
            return self._report_locked(self.store)

    def _report_locked(self, store: SideEffectsStore) -> dict[str, Any]:
        """One drain, then the counts and limitations of that drain: the caller holds ``self.lock``."""
        store.drain()
        sensors = [
            self.report_sensor(sensor_id, (sensor_id, group, label)) for sensor_id, group, label in SIDE_EFFECT_SENSORS
        ]
        holder = self._holder()
        return {
            "available": True,
            "unavailableReason": None,
            "sensors": sensors,
            "limitations": self.limitations(
                folded=store.folded(),
                cleared=store.clears() > 0,
                unconfirmed=store.unconfirmed(),
                holder=holder,
                checks=self.capture.sensors.check_groups(),
                routes_hidden=self._routes_hidden(),
            ),
            "requestsNotSampled": self._requests_not_sampled(holder),
        }

    def sensor(self, sensor_id: str | None, offset: int | None, limit: int | None) -> dict[str, Any]:
        if self.store is None:
            from sharpit.engine.sensors.floor import side_effects_sensor

            return side_effects_sensor(sensor_id, offset, limit)
        wanted = sensor_id.strip() if sensor_id is not None else None
        sensor = next((item for item in SIDE_EFFECT_SENSORS if item[0] == wanted), None)
        if sensor is None:
            known = ", ".join(item[0] for item in SIDE_EFFECT_SENSORS)
            raise SensorRefusal(
                400,
                f"Unknown Side Effects sensor '{'null' if sensor_id is None else sensor_id}'; the sensors are {known}.",
            )
        if (offset is not None and offset < 0) or (limit is not None and limit < 0):
            raise SensorRefusal(400, "offset and limit must not be negative.")
        size = 100 if not limit else min(limit, 500)
        with self.lock:
            store = self.store
            store.drain()
            raw = store.rows_of(wanted) if wanted in RINGED else []
            rows = [display.row_dto(row, self.masker) for row in raw]
            start = offset or 0
            selected = rows[start : start + size]
            summary = self.report_sensor(sensor[0], sensor)
            holder = self._holder()
            return {
                "available": True,
                "unavailableReason": None,
                "sensor": summary,
                "rows": selected,
                "page": {
                    "total": len(rows),
                    "matched": len(rows),
                    "offset": start,
                    "limit": size,
                    "returned": len(selected),
                    "hasMore": start + len(selected) < len(rows),
                },
                "limitations": self.limitations(
                    folded=store.folded(),
                    cleared=store.clears() > 0,
                    unconfirmed=store.unconfirmed(),
                    holder=holder,
                    checks=self.capture.sensors.check_groups(),
                    routes_hidden=self._routes_hidden(),
                ),
                "requestsNotSampled": self._requests_not_sampled(holder),
            }

    def report_sensor(self, wanted: str, item: tuple[str, str, str]) -> dict[str, Any]:
        lane = self.capture.sensors
        if wanted in RINGED:
            store = cast("SideEffectsStore", self.store)
            count, occurrences = store.counts(wanted)
            state, reason = self._state(wanted)
            dropped = lane.rows.dropped(wanted) + store.dropped(wanted)
        else:
            state, reason, count, occurrences, dropped = "not-available", "Not available in this version.", 0, 0, 0
        return {
            "id": item[0],
            "group": item[1],
            "label": item[2],
            "state": state,
            "reason": reason,
            "rows": count,
            "occurrences": occurrences,
            "dropped": dropped,
            "hooks": [],
            "toggle": None,
        }

    def _routes_hidden(self) -> bool:
        """BootUI's ``!read.requests()``: route rows cannot be named while HTTP Exchanges does not record."""
        accepts = getattr(self.capture.journal, "accepts", None)
        return not self._exchanges_enabled() or (accepts is not None and not accepts("http"))

    def _state(self, sensor_id: str) -> tuple[str, str | None]:
        lane = self.capture.sensors
        if sensor_id == "security-sinks":
            return self._sinks_state()
        if lane.is_on(sensor_id):
            return "recording", None
        return "disabled", "The sensor is off."

    def _sinks_state(self) -> tuple[str, str]:
        """The checks run without request-value matching, so each half names its own state."""
        lane = self.capture.sensors
        matching = lane.holder_status() is not None
        if not lane.is_on("security-sinks"):
            return "disabled", "The sensor is off." + ("" if matching else f" {SINKS_OFF_REASON}")
        groups = lane.check_groups()
        values = SINKS_OFF_REASON
        if matching:
            values = _sinks_reason(lane.is_on("processes"), lane.is_on("files"), lane.text_sinks())
        running = matching or any(group.reason is None for group in groups.values())
        return "recording" if running else "disabled", _checks_reason(groups) + values

    def _holder(self) -> dict[str, int] | None:
        """The request-value holder's counters; None while the setting is off (the lane then has no such sensor), and
        while the sensor has not been on since the start: what was not measured is not zero. A count above zero was
        measured, also while the sensor is being switched off and the lane has not noted the interruption yet."""
        lane = self.capture.sensors
        status = lane.holder_status()
        if status is None or not (lane.is_on("security-sinks") or lane.interrupted or any(status.values())):
            return None
        return {**status, "dropped": lane.rows.dropped("security-sinks")}

    def _requests_not_sampled(self, holder: Mapping[str, int] | None) -> int | None:
        """Requests skipped in part by adaptive sampling, or ``None`` when not measured or interrupted."""
        journal = getattr(self.capture, "journal", None)
        sampler = getattr(journal, "sampler", None)
        if sampler is None:
            return 0
        if holder is None:
            return 0 if sampler.unsampled == 0 else None
        if self.capture.sensors.interrupted:
            return None
        raw = holder.get("requestsNotSampled")
        return raw if isinstance(raw, int) and not isinstance(raw, bool) and raw >= 0 else None

    def limitations(
        self,
        *,
        folded: int = 0,
        cleared: bool = False,
        unconfirmed: int = 0,
        holder: Mapping[str, int] | None = None,
        checks: Mapping[str, GroupStatus] | None = None,
        routes_hidden: bool = False,
    ) -> list[str]:
        sinks = (
            "Security sinks: request input is matched only while SHARPIT_AGENT_SECURITY_SINKS_REQUEST_VALUES is on, "
            "against the current request's query and path parameter values of 4 to 256 characters, at most 32 of "
            "them, never form values, headers, or bodies, and only verbatim: a value encoded, trimmed, or changed in "
            "case is not seen; only a file path may write / for \\ or \\ for /. The values are compared, never stored, "
            "and forgotten when the response completes. SQL "
            "text is checked where SQL Trace captures a statement; a command where the processes sensor sees it "
            "start; a file path only with the files sensor; an outbound URL through audit events (urllib, "
            "http.client, urllib3, requests; a body chunk shaped like an HTTP/1.x request line is also read as one), "
            "where http.client, urllib3, and requests are seen only after they connect, so a host that does not "
            "resolve gives no row, or where httpx, httpx2, and aiohttp are seen before they connect, from the first "
            "request after their import, httpx and httpx2 with the URL a call starts with, not one a redirect leads "
            "to, and a call the application makes to itself in process (ASGITransport) is listed too. These clients, "
            "requests, and urllib3 rewrite a URL before they send it: they resolve ../, write the host in small "
            "letters, encode an international host, and may drop a default port. A call of httpx, httpx2, or aiohttp "
            "is also compared with the URL text it was given; a URL object, a request built before the call, and any "
            "call of requests or urllib3 are compared only as rewritten, so a value such as ../admin gives no row "
            "there. Input is also matched in an expression where eval, exec, or compile with the file name <string> "
            "is given text, not in code Python's standard library writes itself, under another file name, or in a "
            "parser that compiles under another name (simpleeval, numexpr); a template where Jinja2 is given its "
            "source as a plain str (from_string, Template, compile_expression) from the first request after its "
            "import (the request that imports it is not checked), not text a loader returns (DictLoader, "
            "FunctionLoader), and not Mako, string.Template, Django, "
            "or Chameleon; a parameter named like a credential (one of its words is password, secret, token, API key,"
            " session, auth, cookie, or similar) gives neither an expression nor a template row, and one named "
            "exactly password, passwd, secret, token, apikey, api-key, api_key, authorization, proxy-authorization, "
            "or cookie gives no row of any kind: its value is only redacted, and only when it was held, so one of "
            "under 4 or over 256 characters, past the 32 values, or in a part of the query that was not read, can be "
            "shown in a process, file, SQL, or outbound URL row. Work the request "
            "hands off, to a thread, a task, a background task, or a streamed body, is checked only while the request"
            " is live: work that runs after the response completes, or after 60 seconds, is not checked and its rows "
            "keep the raw text. Hand-off work publishes no security-sinks row: only the request's own endpoint and "
            "its dependencies do. A row's target is the redacted text, the value replaced by the parameter's name, "
            "and SQL literals masked; a host that holds a secret is hidden, except a JWT or a Google API key (AIza) "
            "in a host the client wrote in small letters, which only its capitals tell; an expression or template row"
            " holds the parameters' names only, none of its text; when a text was scanned only in part, held more "
            "matches than could be redacted, or exceeded a request's 64 KiB SQL-target masking budget, no text is "
            "kept. A value outside an SQL literal, made of digits only, or one whose place in the text is not known, "
            "is shown once a second request confirms the text varies with it. An expression or template row always "
            "waits for that second request, and is never shown for a text over 16 KB or with more than 8 matches."
        )
        attribution = (
            "A row is attributed to its request's route as HTTP Exchanges names it, else to startup, or to its "
            "thread's family. Work handed to another thread without sharpit's request context shows under its "
            "thread's family."
        )
        lines = [
            SIDE_EFFECTS_LIMITATIONS[0],
            LIMITATION_VALUES,
            LIMITATION_NETWORK,
            LIMITATION_FILES,
            sinks,
            attribution,
        ]
        if routes_hidden:
            lines.append(
                "HTTP Exchanges is disabled: Side Effects attributes rows to the request's route only while "
                "HTTP Exchanges records; without it, rows are attributed to startup or their thread's family."
            )
        if folded:
            lines.append(
                f"{folded} operation{'s are' if folded != 1 else ' is'} counted in an Other row: a sensor keeps "
                "at most 500 rows and the run 2000."
            )
        if cleared:
            lines.append(
                "The recording was cleared: rows recorded before then were dropped, and so is a record the agent "
                "still held whose first occurrence came before the clear."
            )
        if checks:
            lines.append(checks_line(checks))
        if holder is not None:
            lines.append(holder_line(holder))
        if unconfirmed:
            noun = "match is" if unconfirmed == 1 else "matches are"
            lines.append(
                f"{unconfirmed} security-sinks {noun} not shown yet: a value outside an SQL literal, a number, or "
                "one whose place in the text is not known, as in an expression or a template, may be a word the "
                "text always holds, until a second request confirms the text varies with it."
            )
        return lines

    def clear_recording(self) -> None:
        with self.lock:
            if self.store is not None:
                now = time.time_ns() // 1_000_000
                for sensor in RINGED:
                    self.capture.sensors.rows.clear(sensor, now)
                self.store.clear(now)

    def agent_report(self, query: str | None, limit: int | None) -> dict[str, Any]:
        """``SideEffectsService.agentReport``: every sensor's coverage, then the matching rows, most frequent first."""
        asked = (query or "").strip()
        if self.store is None:
            report = self.report()
            return agent_dto(False, report["unavailableReason"], asked, report["sensors"], [], 0, [])
        with self.lock:  # counts and rows of one drain, so a row arriving between them cannot disagree
            store = self.store
            report = self._report_locked(store)
            sensors = report["sensors"]
            by_sensor = any(sensor["id"] == asked for sensor in sensors)
            built = [
                display.row_dto(row, self.masker)
                for sensor_id, _group, _label in SIDE_EFFECT_SENSORS
                if sensor_id in RINGED and (not by_sensor or sensor_id == asked)
                for row in store.rows_of(sensor_id)
            ]
            values = self._request_values(store)
        found = matching(built, asked, by_sensor)
        listed = found[: clamp(limit)]
        shown: set[str] = {str(row["sensor"]) for row in listed}
        if by_sensor:
            shown.add(asked)
        limitations = agent_limitations(report["limitations"], shown)
        if asked and not found:
            limitations.append(no_match_line(asked))
        return agent_dto(True, None, asked, sensors, listed, len(found), limitations, values)

    def _request_values(self, store: SideEffectsStore) -> dict[str, int | None]:
        lane = self.capture.sensors
        if (holder := self._holder()) is None:
            return request_values(None, False, store.unconfirmed(), (), False)
        holder["dropped"] += store.dropped("security-sinks")
        interrupted = lane.interrupted or store.clears() > 0
        return request_values(holder, lane.is_on("security-sinks"), store.unconfirmed(), lane.text_sinks(), interrupted)
