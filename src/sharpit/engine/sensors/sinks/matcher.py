"""The security-sinks matcher: joins request context, holder and an injected ownership port; builds sink rows."""

from __future__ import annotations

import threading
import time
from collections import Counter
from collections.abc import Callable, Mapping
from typing import TYPE_CHECKING, Any

from sharpit.engine.capture.correlation import INTERNAL, REQUEST, RequestInfo, left_out
from sharpit.engine.sensors.sinks.sql import (
    FLAG_BARE_LITERAL,
    FLAG_CROSSES_LITERAL,
    POSITION_IN_LITERAL,
    POSITION_OUTSIDE_LITERAL,
    POSITION_UNKNOWN,
    cut_target,
    display_name,
    mask_sql,
)
from sharpit.engine.sensors.sinks.text import check_text, expression_text
from sharpit.engine.sensors.sinks.url import (
    MAX_FIRST_LINE,
    SEPARATOR,
    Url,
    send_match_text,
    unmatched_send,
    url_match_text,
)
from sharpit.engine.sensors.sinks.values import (
    F_BUSY,
    F_SEEN,
    MAX_SCAN,
    MIN_LENGTH,
    Kind,
    Match,
    RequestValues,
    keyed_hash,
)

if TYPE_CHECKING:
    from sharpit.engine.masking import Masker
    from sharpit.engine.sqltext import Dialect

Row = Mapping[str, object]
_EMPTY_SCOPE: Mapping[str, Any] = {}
_BUSY = Match((), (), F_BUSY, None, frozenset())
_NOT_SAMPLED = Match((), (), 0, None, frozenset())
# the kinds whose check gives only security-sinks rows. A file, a process or a kept statement has its own row, which
# the check redacts, so it is checked whatever the sampler answered for its request.
_NO_OWN_ROW: frozenset[Kind] = frozenset({"url", "expression", "template"})
_INTERNAL_GET = INTERNAL.get
_REQUEST_GET = REQUEST.get
_UNSET: Any = object()
MAX_REQUEST_RENDER_CHARS = 64 * 1024
_KIND_LABELS: dict[Kind, str] = {
    "file": "file-path",
    "command": "command",
    "sql": "SQL text",
    "url": "outbound URL",
    "expression": "expression",
    "template": "template",
}
_LOCATION_LABELS = {
    POSITION_IN_LITERAL: "inside a literal",
    POSITION_OUTSIDE_LITERAL: "outside a literal",
}


def _canonical_seen_key(request_id: str, text: str) -> tuple[str, int]:
    sep = text.find(SEPARATOR)
    if sep > 0:
        origin = text[:sep]
        if not origin.islower() or origin.endswith((":80", ":443")):
            low = origin.lower()
            if low.startswith("http://") and low.endswith(":80"):
                low = low[:-3]
            elif low.startswith("https://") and low.endswith(":443"):
                low = low[:-4]
            if low != origin:
                return (request_id, hash(low + text[sep:]))
    return (request_id, hash(text))


def _keep(match: Match) -> bool:
    """Whether every occurrence was reported, so a redacted target covers them all (RequestInputSinks.java:98-101)."""
    return (match.flags & ~F_SEEN) == 0 and bool(match.spans)


type _Position = tuple[str | None, bool, bool, bool]  # location, bare literal, crosses a literal, unknown


def _position_bits(pos: int, *, unreported: bool) -> _Position:
    base = pos & 3
    location = _LOCATION_LABELS.get(base)
    bare = bool(pos & FLAG_BARE_LITERAL)
    crosses = bool(pos & FLAG_CROSSES_LITERAL)
    unknown = unreported or base in (0, POSITION_UNKNOWN)
    return location, bare, crosses, unknown


def _build_row(
    row_kind: str,
    target: str | None,
    parameter: str,
    *,
    position: _Position,
    numeric: bool,
    call_site: str,
    at: int,
    request_id: str,
    raw_hash: int,
    parameter_hash: int,
    redacted_hash: int,
) -> dict[str, object]:
    location, bare_literal, crosses_literal, position_unknown = position
    return {
        "source": "security-sinks",
        "kind": row_kind,
        "target": target,
        "parameter": parameter,
        "location": location,
        "numeric": numeric,
        "bareLiteral": bare_literal,
        "crossesLiteral": crosses_literal,
        "positionUnknown": position_unknown,
        "callSite": call_site,
        "at": at,
        "requestId": request_id,
        "rawHash": raw_hash,
        "parameterHash": parameter_hash,
        "redactedHash": redacted_hash,
    }


def _not_handed_over(row: dict[str, Any]) -> None:
    del row


def _no_owner(scope: Mapping[str, Any]) -> str | None:
    del scope
    return None


class SinkMatcher:
    def __init__(
        self,
        context_id: str,
        on: bool = True,
        values: RequestValues | None = None,
        owner: Callable[[Mapping[str, Any]], str | None] = _no_owner,
        masker: Masker | None = None,
        publish: Callable[[dict[str, Any]], object] | None = None,
        hand_over: Callable[[dict[str, Any]], object] = _not_handed_over,
    ) -> None:
        self.context_id = context_id
        self.enabled = on
        self._values = values if values is not None else RequestValues()
        self.gaps = self._values.gaps
        self.plain = self._values.plain
        self._owner = owner
        self.masker = masker
        self._publish = publish
        self.hand_over = hand_over  # leaves a row without a lock, for a check inside the host's own call

    def _resolve_request_and_owner(self, request: RequestInfo | None) -> tuple[RequestInfo, str] | None:
        if request is _UNSET:
            request = _REQUEST_GET()
        if request is None or request.context_id != self.context_id:
            return None
        scope: Mapping[str, Any] = request.scope if request.scope is not None else _EMPTY_SCOPE
        try:
            call_site = self._owner(scope)
        except Exception:  # noqa: BLE001
            self.failed()
            return None
        if call_site is None:
            return None
        return request, call_site

    def _publishable(self, match: Match, request: RequestInfo | None) -> tuple[RequestInfo, str] | None:
        """The request and call site ``match`` is published for; None for a text seen before, or with no row to give."""
        if match.flags & F_SEEN or not match.names:
            return None
        silent = match.redact_only.issuperset(match.names)
        if match.redact_only:
            self.not_reported()
        if (resolved := self._resolve_request_and_owner(request)) is None:
            if not silent:
                self.gaps["refusedHandoff"] += 1
            return None
        self._values.mark_seen(resolved[0].id, match)
        if silent:
            return None
        resolved[0].rescued = True  # the row takes its route from the event of the request, sampled or not
        return resolved

    def check(self, text: str, kind: Kind, request: RequestInfo | None = _UNSET) -> Match | None:
        # ported: RequestValues.java:680-725, check order per spec
        if not self.enabled:
            return None
        if request is _UNSET:
            request = _REQUEST_GET()
        if request is None or request.context_id != self.context_id or len(text) < MIN_LENGTH or _INTERNAL_GET():
            return None
        return self.match_trusted(request, text, kind)

    def match_trusted(self, request: RequestInfo, text: str, kind: Kind) -> Match:
        """Match ``text`` for an already-validated ``request``."""
        if not request.sampled and kind in _NO_OWN_ROW and left_out(request):
            self.skipped(request)
            return _NOT_SAMPLED
        try:
            return self._values.match(request, text, kind)
        except Exception:  # noqa: BLE001
            self.failed()
            return _BUSY

    def not_reported(self) -> None:
        """Count a text that held the value of a parameter named like a credential: no row says so."""
        self.gaps["notReported"] += 1

    def failed(self) -> None:
        """Count a check that an error of sharpit ended."""
        self.gaps["errors"] += 1

    def missed(self, request: RequestInfo | None, reason: str) -> None:
        """Count a text of ``request`` that was not compared, or only in part, when the request holds a value."""
        if self.holds(request):
            self.gaps[reason] += 1

    def holds(self, request: RequestInfo | None) -> bool:
        """Whether ``request`` is one of this application and holds a value to compare."""
        if not self.enabled or request is None or request.context_id != self.context_id or _INTERNAL_GET():
            return False
        return self._values.holds(request)

    def skipped(self, request: RequestInfo) -> None:
        """Count ``request`` once: it is not sampled, and a text of it was not checked (BootUI
        ``AgentRequestValues.recordUnsampledRequest``)."""
        if self.enabled and not request.unchecked:
            request.unchecked = True
            self.gaps["requestsNotSampled"] += 1

    def check_sql(self, sql: str, dialect: Dialect, request: RequestInfo | None = _UNSET) -> tuple[Row, ...]:
        """Check an SQL statement against request values and publish matching security-sinks rows."""
        match = self.check(sql, "sql", request)
        if match is None or (resolved := self._publishable(match, request)) is None:
            return ()
        req, call_site = resolved
        keep_target = _keep(match) and self._values.charge_render_budget(
            req.id, min(len(sql), MAX_SCAN), MAX_REQUEST_RENDER_CHARS
        )
        masked, positions = mask_sql(sql, dialect, match.spans, match.names, self.masker, keep_target=keep_target)
        target = cut_target(masked) if keep_target and masked is not None else None
        at = time.time_ns() // 1_000_000
        raw_hash = keyed_hash(sql)
        redacted_hash = keyed_hash(match.redacted) if keep_target and match.redacted is not None else 0
        built: list[dict[str, object]] = []
        for idx, name in enumerate(match.names):
            if name in match.redact_only:
                continue
            built.append(
                _build_row(
                    "SQL text",
                    target,
                    display_name(name, self.masker),
                    position=_position_bits(positions[idx], unreported=name in match.unreported),
                    numeric=name in match.numeric,
                    call_site=call_site,
                    at=at,
                    request_id=req.id,
                    raw_hash=raw_hash,
                    parameter_hash=match.hashes[idx] if match.hashes else raw_hash,
                    redacted_hash=redacted_hash,
                )
            )
        if self._publish is not None:
            for row in built:
                self._publish(row)
        return tuple(built)

    def _build_rows(
        self,
        row_kind: str,
        match: Match,
        text: str,
        target: str | None,
        req: RequestInfo,
        call_site: str,
        *,
        keep_redacted_hash: bool = True,
    ) -> tuple[Row, ...]:
        at = time.time_ns() // 1_000_000
        raw_hash = keyed_hash(text)
        redacted_hash = keyed_hash(match.redacted) if keep_redacted_hash and match.redacted is not None else 0
        return tuple(
            _build_row(
                row_kind,
                target,
                display_name(name, self.masker),
                position=(None, False, False, name in match.unreported),
                numeric=name in match.numeric,
                call_site=call_site,
                at=at,
                request_id=req.id,
                raw_hash=raw_hash,
                parameter_hash=match.hashes[idx] if match.hashes else raw_hash,
                redacted_hash=redacted_hash,
            )
            for idx, name in enumerate(match.names)
            if name not in match.redact_only
        )

    def check_url(
        self,
        parsed: Url,
        request: RequestInfo,
        match: Match,
        *,
        matched_text: str | None = None,
    ) -> tuple[Row, ...]:
        """Check a parsed outbound URL against request values and return matching security-sinks rows."""
        if (resolved := self._publishable(match, request)) is None:
            return ()
        req, call_site = resolved
        keep_target = (
            not parsed.truncated
            and not parsed.bad_escape
            and (matched_text is None or parsed.text == matched_text)
            and _keep(match)
        )
        raw_target = parsed.target(match.spans, match.names, self.masker) if keep_target else None
        target = cut_target(raw_target)
        return self._build_rows(
            "outbound URL",
            match,
            parsed.text,
            target,
            req,
            call_site,
            keep_redacted_hash=target is not None,
        )

    def rows(
        self, kind: Kind, match: Match, text: str, target: str | None, request: RequestInfo | None = _UNSET
    ) -> tuple[Row, ...]:
        if (resolved := self._publishable(match, request)) is None:
            return ()
        req, call_site = resolved
        return self._build_rows(_KIND_LABELS[kind], match, text, target, req, call_site)

    def holder_status(self) -> Counter[str]:
        return Counter({"requestsNotSampled": 0, **self._values.status()})  # a known zero, not a missing count

    def request_ended(self, request_id: str) -> None:
        self._values.end(request_id)

    def clear(self) -> None:
        self._values.clear()

    def __repr__(self) -> str:
        return "SinkMatcher()"


_SEEN_MAX = 256
_HTTP_SEND = "http.client.send"
# the call, as a pass of the runtime gate names it -> its event
_CALLS: Mapping[str, str] = {
    "urllib.request.urlopen": "urllib.Request",
    "http.client": _HTTP_SEND,
    "eval": "compile",
    "exec": "compile",
    'compile as "<string>"': "compile",
}
WATCHED = tuple(_CALLS)


class SecuritySinksSensor:
    name = "security-sinks"
    events: tuple[str, ...] = tuple(dict.fromkeys(_CALLS.values()))
    matcher: SinkMatcher

    def __init__(self, matcher: SinkMatcher) -> None:
        self.matcher = matcher
        self._context_id: str = matcher.context_id
        self._seen: dict[tuple[str, int], None] = {}
        self._seen_lock = threading.Lock()

    def _is_seen(self, key: tuple[str, int]) -> bool:
        if not self._seen_lock.acquire(False):
            return False
        try:
            return key in self._seen
        finally:
            self._seen_lock.release()

    def _remember_seen(self, key: tuple[str, int]) -> None:
        if not self._seen_lock.acquire(False):
            return
        try:
            if len(self._seen) >= _SEEN_MAX:
                self._seen.pop(next(iter(self._seen)))
            self._seen[key] = None
        finally:
            self._seen_lock.release()

    def record(  # NOSONAR - per-event path under the URL sink budgets; a split adds a call per event, unmeasured
        self, event: str, args: tuple[Any, ...]
    ) -> tuple[Row, ...]:
        matcher = self.matcher
        if not matcher.enabled:
            return ()
        req = _REQUEST_GET()
        if req is None or req.context_id != self._context_id or _INTERNAL_GET():
            return ()
        # the literal, not the module constant: a global lookup per event on a budgeted path
        if event == "http.client.send" and len(args) >= 2:
            text = send_match_text(args[0], args[1])
        elif event == "urllib.Request" and args and type(args[0]) is str:
            text = url_match_text(args[0]) if len(args[0]) <= MAX_FIRST_LINE else self._cut_url(args[0], req)
        else:
            return self._record_expression(event, args, req)
        if text is None or len(text) < MIN_LENGTH:
            return self._not_compared(event, args, req, text)
        if self._seen:
            seen_key = _canonical_seen_key(req.id, text)
            if self._is_seen(seen_key):
                return ()
        else:
            seen_key = None
        match = matcher.match_trusted(req, text, "url")
        if not match.names or match.flags & F_SEEN:
            return ()
        if seen_key is None:
            seen_key = _canonical_seen_key(req.id, text)
        return self._publish_url(event, args, req, text, seen_key, match)

    def _cut_url(self, url: str, req: RequestInfo) -> str | None:
        self.matcher.missed(req, "urlsCut")
        return url_match_text(url)

    def _not_compared(self, event: str, args: tuple[Any, ...], req: RequestInfo, text: str | None) -> tuple[()]:
        """A text that is too short holds no value; one that could not be read may."""
        if text is not None:
            return ()
        why = unmatched_send(args[1]) if event == _HTTP_SEND else "unread"
        if why is not None:
            self.matcher.missed(req, why)
        return ()

    def _record_expression(self, event: str, args: tuple[Any, ...], req: RequestInfo) -> tuple[Row, ...]:
        """The rows are handed over, not returned: the hub would wait for the journal's lock."""
        if event == "compile" and (source := expression_text(args)) is not None:
            check_text(self.matcher, "expression", source, req)
        return ()

    def _publish_url(
        self,
        event: str,
        args: tuple[Any, ...],
        req: RequestInfo,
        matched_text: str,
        seen_key: tuple[str, int],
        match: Match,
    ) -> tuple[Row, ...]:
        parsed = Url.from_request_line(args[0], args[1]) if event == _HTTP_SEND else Url.of(args[0])
        if parsed is None:
            self.matcher.missed(req, "unread")
            return ()
        rows = self.matcher.check_url(parsed, req, match, matched_text=matched_text)
        if rows:
            self._remember_seen(seen_key)
        return rows

    def wipe(self) -> None:
        self.matcher.clear()
        if self._seen_lock.acquire(False):
            try:
                self._seen.clear()
            finally:
                self._seen_lock.release()

    def __repr__(self) -> str:
        return "SecuritySinksSensor()"
