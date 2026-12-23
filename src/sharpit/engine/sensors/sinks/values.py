"""The request value holder of the security-sinks sensor: the query and path values of the requests running now.

A request's values are read from its ASGI scope at its first sink check, held only so that a command or a file path
the request reaches can be checked for one of them appearing verbatim, and dropped when the request ends. Only
parameter names, span offsets and redacted texts leave this module: never a value. Nothing here has a ``repr`` that
shows a value, logs, or waits for a lock.
"""

from __future__ import annotations

import contextlib
import hashlib
import os
import re
import threading
import time
import uuid
from collections import deque
from collections.abc import Callable
from dataclasses import dataclass, field
from itertools import pairwise
from typing import Literal, cast
from urllib.parse import unquote_plus

from sharpit.engine.capture.correlation import RequestInfo
from sharpit.engine.masking import is_credential_name

# ported: RequestValues.java:62-98,166 (limits) and AgentRequestValues.java:55-59 (query limits)
MIN_LENGTH = 4
MAX_LENGTH = 256
MAX_VALUES = 32
ENTRIES = 128
MAX_CHECKS = 256
MAX_SCAN = 16 * 1024
MAX_COMPARISONS = 4 * 1024 * 1024
HASHES = 32
MATCHED_HASHES = 8
MAX_SPANS = 8
MAX_NAME = 64
DEADLINE_SECONDS = 60
MAX_ARGUMENTS = 32
MAX_QUERY = 8 * 1024
MAX_PAIRS = 64

# ported: RequestValues.java:109-129
F_PARTIAL = 1
F_OVERFLOW = 2
F_STOPPED = 4
F_REPEATED = 8
F_BUSY = 16
F_SEEN = 32

# ported: RequestValues.java:157,163
FROM_REQUEST_INPUT = "(not kept: it held request input)"
NOT_CHECKED = "(not kept: not checked for request input)"

Kind = Literal["sql", "command", "file", "url", "expression", "template"]

_HASH_KEY = os.urandom(32)
_BAD_ESCAPE = re.compile(r"%(?![0-9A-Fa-f]{2})")
_NAME = re.compile(rf"[A-Za-z0-9_.\-\[\]:]{{1,{MAX_NAME}}}")
_NOT_PLAIN = re.compile(r"[^a-z0-9_\-]")
_PATH_TYPES = (str, int, float, uuid.UUID)
# ported: RequestValues.bridgeSensitiveName and AgentRequestValues.isExactCredentialName. BootUI does not hold these
# values; they are held here because a held value is what hides it in a process or file row.
_CREDENTIAL_NAMES = frozenset(
    {
        "password",
        "passwd",
        "secret",
        "token",
        "apikey",
        "api-key",
        "api_key",
        "authorization",
        "proxy-authorization",
        "cookie",
    }
)

type _Pair = tuple[str | None, str]
type _Hashes = tuple[int, ...]


@dataclass(frozen=True, slots=True, repr=False)
class Match:
    names: tuple[str, ...]  # matched parameters, in the order held
    spans: tuple[tuple[int, int, int], ...]  # (index into the held values, start, end)
    flags: int
    redacted: str | None  # None when it may not cover every occurrence
    numeric: frozenset[str]  # names whose first span is a number
    text_hash: int = field(default=0)  # the text's repeat key, for mark_seen
    unreported: frozenset[str] = field(default=frozenset())  # names none of whose spans is among the reported ones
    hashes: tuple[int, ...] = field(default=())  # one per name (_parameter_hashes); empty: the text's own hash serves
    credentials: tuple[bool, ...] = field(default=())  # one per name: the request named it like a credential
    redact_only: frozenset[str] = field(default=frozenset())  # names held to hide their value: no row and no hash


_EMPTY = Match((), (), 0, None, frozenset())
_PARTIAL = Match((), (), F_PARTIAL, None, frozenset())
_BUSY = Match((), (), F_BUSY, None, frozenset())
_STOPPED = Match((), (), F_STOPPED, None, frozenset())
_REPEATED = Match((), (), F_REPEATED, None, frozenset())
_EMPTY_MISSES: tuple[None, ...] = (None,) * HASHES
_KIND_SALTS: dict[Kind, int] = {
    "sql": 0x51A1,
    "command": 0x62B2,
    "file": 0x73C3,
    "url": 0x84D4,
    "expression": 0x95E5,
    "template": 0xA6F6,
}


def _redact_only(name: str | None) -> bool:
    return name is not None and name.lower() in _CREDENTIAL_NAMES


class _Entry:
    """One request's values; written under ``lock`` except ``lock`` itself and a retiring ``generation = -1``."""

    __slots__ = (
        "begun",
        "checks",
        "comparisons",
        "file_prefix",
        "file_values",
        "generation",
        "lock",
        "matchable",
        "misses",
        "misses_order",
        "names",
        "path_pending",
        "plain",
        "prefix",
        "raw_names",
        "render_chars",
        "seen",
        "stopped",
        "value_chars",
        "values",
    )

    def __init__(self, generation: int, begun: float, path_pending: bool) -> None:
        self.lock = threading.Lock()
        self.generation = generation
        self.begun = begun
        self.path_pending = path_pending
        self.values: list[str] = []
        self.names: list[str] = []
        self.raw_names: list[str | None] = []  # as the request gave them, None for one that does not decode
        self.plain: bool | None = None  # asked for by the HTTP clients only
        self.prefix = ""
        self.matchable = 0  # values held for more than redaction
        self.file_values: list[str] | None = None  # with ``/`` for ``\``; empty without a separator, None if not known
        self.file_prefix = ""
        self.value_chars = 0
        self.misses: set[object] = set()
        self.misses_order: deque[object] = deque(_EMPTY_MISSES, maxlen=HASHES)
        self.seen: dict[int, None] = {}
        self.render_chars = 0
        self.checks = 0
        self.comparisons = 0
        self.stopped = False

    def add(self, name: str | None, value: str) -> str | None:
        # ported: RequestValues.add (:561-590); a credential's value that is not held is no gap in matching
        vlen = len(value)
        if vlen < MIN_LENGTH:
            return None
        redact_only = _redact_only(name)
        if vlen > MAX_LENGTH:
            return None if redact_only else "valuesTooLong"
        shown = name if name is not None and valid_name(name) else fallback_name(name)
        if value in self.values:
            at = self.values.index(value)
            if not redact_only and _redact_only(self.raw_names[at]):  # BootUI holds it under this name only
                self.names[at], self.raw_names[at] = shown, name
                self.matchable += 1
            return None
        if len(self.values) >= MAX_VALUES:
            return None if redact_only else "valuesOverCount"
        self.values.append(value)
        self.names.append(shown)
        self.raw_names.append(name)
        self.value_chars += vlen
        self.matchable += not redact_only
        return None

    def file_view(self, text: str) -> tuple[str, list[str], str]:
        """``text``, the values and their prefix for a file path, where a slash and a backslash are one separator."""
        # ported: RequestValues.indexOfSink (:1169-1186): every length stays, so a span is one of ``text`` as given
        if self.file_values is None:
            joined = "\n".join(self.values)
            self.file_values = []
            if "/" in joined or "\\" in joined:
                self.file_values = [_slashes(value) for value in self.values]
                self.file_prefix = _slashes(self.prefix)
        if not self.file_values:
            return text, self.values, self.prefix
        return _slashes(text), self.file_values, self.file_prefix


def _slashes(text: str) -> str:
    return text.replace("\\", "/")


def _remember(ring: dict[int, None], size: int, key: int) -> None:
    """Keeps the last ``size`` keys, as BootUI's rings (RequestValues.java:1030-1034)."""
    if len(ring) >= size:
        del ring[next(iter(ring))]
    ring[key] = None


def _path_pairs(path_params: object, room: int) -> tuple[list[_Pair], int] | None:
    """A plain dict's values of exact str, int, float or UUID type, never another type converted (D7)."""
    if type(path_params) is not dict:
        return None
    if not path_params:
        return [], 0
    pairs: list[_Pair] = []
    skipped = 0
    for key, value in path_params.items():  # pyright: ignore[reportUnknownVariableType]
        if len(pairs) < room and type(key) is str and type(value) in _PATH_TYPES:  # pyright: ignore[reportUnknownArgumentType]
            pairs.append((key, value if type(value) is str else str(value)))  # pyright: ignore[reportUnknownArgumentType]
        else:
            skipped += 1
    return pairs, skipped


def _decode(text: str) -> str | None:
    # ported: AgentRequestValues.Values.decode (:312-318); invalid UTF-8 becomes U+FFFD, as URLDecoder does (D6)
    if "%" not in text:
        return text.replace("+", " ") if "+" in text else text
    return None if _BAD_ESCAPE.search(text) else unquote_plus(text, errors="replace")


def _decoded_query_pairs(raw: str, room: int, skipped: int) -> tuple[list[_Pair], int]:
    pairs: list[_Pair] = []
    for part in raw.split("&"):
        if len(pairs) >= room:
            return pairs, skipped + 1
        name, equals, value = part.partition("=")
        if not equals:
            continue
        if (decoded := _decode(value)) is None:
            skipped += 1
        else:
            pairs.append((_decode(name), decoded))
    return pairs, skipped


def _query_pairs(query_string: object, room: int) -> tuple[list[_Pair], int]:
    """The query's pairs, cut to MAX_QUERY characters, split by hand, and how often a part of it was not read (D6)."""
    # ported: AgentRequestValues.Values.addQuery (:634-664); latin-1, as Starlette reads query_string
    if type(query_string) is not bytes or not query_string:
        return [], 0
    skipped = 1 if len(query_string) > MAX_QUERY else 0
    raw = query_string[:MAX_QUERY].decode("latin-1")
    if "%" in raw or "+" in raw:
        return _decoded_query_pairs(raw, room, skipped)
    pairs: list[_Pair] = []
    for part in raw.split("&"):
        if len(pairs) >= room:
            return pairs, skipped + 1
        name, equals, value = part.partition("=")
        if equals:
            pairs.append((name, value))
    return pairs, skipped


def _scope_value(scope: object, key: str) -> object:
    """A key of an ASGI scope that is a plain dict; never a host mapping's own lookup."""
    return cast("dict[str, object]", scope).get(key) if type(scope) is dict else None


def _read_values(scope: object) -> tuple[list[_Pair], int, bool]:
    """Path values before query values (D4), how many were not read, and whether the path values are still to come."""
    path = _path_pairs(_scope_value(scope, "path_params"), MAX_PAIRS)
    if path is None:
        return *_query_pairs(_scope_value(scope, "query_string"), MAX_PAIRS), True
    pairs, skipped = path
    query, query_skipped = _query_pairs(_scope_value(scope, "query_string"), MAX_PAIRS - len(pairs))
    return pairs + query, skipped + query_skipped, False


def _scan(scanned: str, values: list[str]) -> tuple[list[tuple[int, int, int]], list[int], bool] | None:
    """Every value's non-overlapping occurrences, in value order, at most MAX_SPANS; or None when none appear."""
    # ported: RequestValues.compare (:998-1017)
    for value in values:
        if value in scanned:
            break
    else:
        return None
    spans: list[tuple[int, int, int]] = []
    matched: list[int] = []
    overflow = False
    for index, value in enumerate(values):
        at = scanned.find(value)
        if at >= 0:
            matched.append(index)
        while at >= 0:
            if len(spans) >= MAX_SPANS:
                overflow = True
                break
            spans.append((index, at, at + len(value)))
            at = scanned.find(value, at + len(value))
    return spans, matched, overflow


def _redact(text: str, spans: list[tuple[int, int, int]], names: list[str], flags: int) -> str | None:
    """``text`` with every span replaced by ``{name}``, overlapping spans merged under the first one's name."""
    # ported: RequestValues.redactChecked (:1211-1263)
    if flags & ~F_SEEN or not spans:
        return None
    out: list[str] = []
    position = 0
    for index, start, end in sorted(spans, key=lambda span: (span[1], -span[2])):
        if end <= position:
            continue
        if start >= position:
            out.extend((text[position:start], "{", names[index], "}"))
        position = end
    out.append(text[position:])
    return "".join(out)


def _parameter_hashes(
    text: str, spans: list[tuple[int, int, int]], names: list[str], matched: list[int], redact_only: frozenset[str]
) -> _Hashes:
    """Per matched value, the keyed hash of ``text`` without the spans of the other parameters, 0 for a credential's.

    It changes between two texts of one redacted form only when the parameter itself does. A parameter given twice is
    one parameter, and a span two parameters share stays in the text of both.
    """
    # ported: RequestValues.publishEach (:851-852), which hides a shared span from a parameter that varies in it
    if len({names[index] for index in matched}) == 1:
        return ()
    bounds = sorted({0, len(text), *(at for _, start, end in spans for at in (start, end))})
    parts = [
        (text[low:high], {names[index] for index, start, end in spans if start <= low and high <= end})
        for low, high in pairwise(bounds)
    ]
    hashes = {
        name: keyed_hash("".join(part for part, owners in parts if not owners or name in owners))
        for name in {names[index] for index in matched} - redact_only
    }
    return tuple(hashes.get(names[index], 0) for index in matched)


def _numeric(text: str, spans: list[tuple[int, int, int]], names: list[str], matched: list[int]) -> frozenset[str]:
    # ported: RequestValues.numericFlag (:815-830)
    first = {index: (start, end) for index, start, end in reversed(spans)}
    return frozenset(names[i] for i in matched if i in first and number(text, *first[i]))


def _unreported(spans: list[tuple[int, int, int]], names: list[str], matched: list[int]) -> frozenset[str]:
    # ported: RequestValues.reported (:801-809)
    reported = {index for index, _, _ in spans}
    return frozenset(names[i] for i in matched if i not in reported)


class RequestValues:
    """The values of the requests running now, keyed by request id, bounded in entries, values and work."""

    def __init__(self, clock: Callable[[], float] = time.monotonic) -> None:
        self._clock = clock
        self._entries: dict[str, _Entry] = {}
        self._swept: dict[str, None] = {}
        self._table = threading.Lock()
        self._generation = 0
        # shortcut: an increment racing another may be lost; the line is advisory (BootUI uses LongAdder);
        # move to per-entry counters if an exact count is ever asserted under concurrency.
        self._requests = 0
        self._values_held = 0
        self._pairs_skipped = 0
        self._expired = 0
        self._overflow = 0
        self._table_full = 0
        self._values_too_long = 0
        self._values_over_count = 0
        self._checks = 0
        self._partial = 0
        self._stopped = 0
        self._busy = 0

    def _live_values(self, info: RequestInfo, entry: _Entry) -> bool:
        """Whether the entry is live and holds values; path values are pulled only for a live entry (BootUI order)."""
        if entry.generation != self._generation or info.finished_ns is not None:
            return False
        if entry.path_pending:
            self._pull_path(entry, info.scope)
        return bool(entry.values)

    def match(self, info: RequestInfo, text: str, kind: Kind) -> Match:
        """Which of ``info``'s values appear verbatim in ``text``, within the request's budgets. Never waits."""
        # ported: RequestValues.compare (:912-1060), same order of checks
        if (entry := self._entries.get(info.id)) is None and not isinstance(entry := self._insert(info), _Entry):
            return entry
        text_len = len(text)
        if text_len > MAX_SCAN:
            return self._match_partial(info, entry, text, kind)
        if not entry.lock.acquire(False):
            self._busy += 1
            return _BUSY
        try:
            if not self._live_values(info, entry):
                return _EMPTY
            if entry.stopped:
                return _STOPPED
            key = hash(text) ^ _KIND_SALTS[kind]
            misses = entry.misses
            if key in misses:
                return _REPEATED
            seen = bool(entry.seen) and key in entry.seen
            entry.checks += not seen
            entry.comparisons += text_len * entry.value_chars
            if entry.checks > MAX_CHECKS or entry.comparisons > MAX_COMPARISONS:
                entry.stopped = True
                self._stopped += 1
                return _STOPPED
            if entry.matchable:
                self._checks += 1
            scanned, values, prefix = text, entry.values, entry.prefix
            if kind == "file" and entry.file_values != []:
                scanned, values, prefix = entry.file_view(text)
            if prefix not in scanned or (scan := _scan(scanned, values)) is None:
                order = entry.misses_order
                misses.discard(order[0])
                order.append(key)
                misses.add(key)
                return _EMPTY
            spans, matched, overflow = scan
            names = list(entry.names)
        finally:
            entry.lock.release()
        return self._matched(info, entry, text, spans, matched, names, key, False, overflow, seen)

    def _match_partial(self, info: RequestInfo, entry: _Entry, text: str, kind: Kind) -> Match:
        scanned = text[:MAX_SCAN]
        if not entry.lock.acquire(False):
            self._busy += 1
            return _BUSY
        try:
            if entry.generation != self._generation or info.finished_ns is not None:
                return _EMPTY
            if entry.path_pending:
                self._pull_path(entry, info.scope)
            if not entry.values:
                return _EMPTY
            if entry.stopped:
                return _STOPPED
            key = hash((kind, len(text), scanned))
            seen = bool(entry.seen) and key in entry.seen
            entry.checks += not seen
            entry.comparisons += MAX_SCAN * entry.value_chars
            if entry.checks > MAX_CHECKS or entry.comparisons > MAX_COMPARISONS:
                entry.stopped = True
                self._stopped += 1
                return _STOPPED
            if entry.matchable:
                self._checks += 1
            self._partial += 1
            values, prefix = entry.values, entry.prefix
            if kind == "file":
                scanned, values, prefix = entry.file_view(scanned)
            if prefix not in scanned or (scan := _scan(scanned, values)) is None:
                return _PARTIAL if self._live(info, entry) else _EMPTY
            spans, matched, overflow = scan
            names = list(entry.names)
        finally:
            entry.lock.release()
        return self._matched(info, entry, text, spans, matched, names, key, True, overflow, seen)

    def _insert(self, info: RequestInfo) -> _Entry | Match:
        generation = self._generation
        if info.finished_ns is not None or info.id in self._swept:
            return _EMPTY
        pairs, skipped, path_pending = _read_values(info.scope)
        if not pairs and not skipped:
            return _EMPTY
        if not self._table.acquire(False):
            self._busy += 1
            return _BUSY
        try:
            if generation != self._generation:
                return _EMPTY
            self._sweep()
            entry = self._entries.get(info.id)
            if entry is None:
                if info.id in self._swept:
                    return _EMPTY
                if len(self._entries) >= ENTRIES:
                    self._table_full += 1
                    return _EMPTY
                entry = _Entry(generation, self._clock(), path_pending)
                self._add_pairs(entry, pairs, skipped)
                self._entries[info.id] = entry
                self._requests += 1
        finally:
            self._table.release()
        if info.finished_ns is not None or generation != self._generation:
            self._drop(info.id, entry)
            return _EMPTY
        return entry

    def _add_pairs(self, entry: _Entry, pairs: list[_Pair], skipped: int) -> None:
        before = entry.matchable
        for name, value in pairs:
            self._count_add(entry, name, value)
        self._values_held += entry.matchable - before
        self._pairs_skipped += skipped
        entry.plain = entry.file_values = None
        entry.prefix = entry.values[0] if len(entry.values) == 1 else os.path.commonprefix(entry.values)

    def _sweep(self) -> None:
        """Pops the entries past the deadline; their requests hold no values again (RequestValues.java:438)."""
        if not self._entries:
            return
        now = self._clock()
        # The list() snapshot is required: end() and clear() change the dict without the table lock (iterating it
        # live raises).
        for request_id, current in list(self._entries.items()):  # NOSONAR - snapshot needed, see above
            if now - current.begun <= DEADLINE_SECONDS:
                continue
            if (entry := self._entries.pop(request_id, None)) is not None:
                entry.generation = -1
                self._expired += 1
            if len(self._swept) >= ENTRIES:
                # end and clear change the dict without the table lock: an eviction they race is skipped
                with contextlib.suppress(RuntimeError, StopIteration):
                    self._swept.pop(next(iter(self._swept)), None)
            self._swept[request_id] = None

    def _drop(self, request_id: str, entry: _Entry) -> None:
        if self._entries.get(request_id) is entry:
            self._entries.pop(request_id, None)
            entry.generation = -1

    def _live(self, info: RequestInfo, entry: _Entry) -> bool:
        return entry.generation == self._generation and info.finished_ns is None

    def _matched(
        self,
        info: RequestInfo,
        entry: _Entry,
        text: str,
        spans: list[tuple[int, int, int]],
        matched: list[int],
        names: list[str],
        key: int,
        partial: bool,
        overflow: bool,
        seen: bool,
    ) -> Match:
        flags = (F_PARTIAL if partial else 0) | (F_OVERFLOW if overflow else 0) | (F_SEEN if seen else 0)
        self._overflow += overflow
        redact_only = frozenset([names[i] for i in matched if _redact_only(entry.raw_names[i])])
        redacted = _redact(text, spans, names, flags)
        remap = {orig: pos for pos, orig in enumerate(matched)}
        mapped_spans = tuple((remap[index], start, end) for index, start, end in spans)
        result = Match(
            tuple(names[i] for i in matched),
            mapped_spans,
            flags,
            redacted,
            _numeric(text, spans, names, matched),
            key,
            _unreported(spans, names, matched),
            () if seen or redacted is None else _parameter_hashes(text, spans, names, matched, redact_only),
            tuple((raw := entry.raw_names[i]) is None or is_credential_name(raw) for i in matched),
            redact_only,
        )
        return result if self._live(info, entry) else _EMPTY

    def _pull_path(self, entry: _Entry, scope: object) -> None:
        """Path values routing set after the first check: added once, and remembered texts checked again."""
        # ported: RequestValues.compare (:948-957)
        path = _path_pairs(_scope_value(scope, "path_params"), MAX_VALUES)
        if path is None:
            return
        self._add_pairs(entry, *path)
        entry.misses.clear()
        entry.misses_order.extend(_EMPTY_MISSES)
        entry.seen.clear()
        entry.path_pending = False

    def mark_seen(self, request_id: str, match: Match) -> None:
        """Remembers an owned match's text, so the request's next check of it reports ``F_SEEN`` (D2)."""
        entry = self._entries.get(request_id)
        if entry is None or not match.names or match.flags & F_SEEN or entry.generation != self._generation:
            return
        if not entry.lock.acquire(False):
            return
        try:
            if entry.generation == self._generation:
                _remember(entry.seen, MATCHED_HASHES, match.text_hash)
        finally:
            entry.lock.release()

    def plain(self, request_id: str) -> bool:
        """Whether every value of the request holds small letters, digits, ``-`` and ``_`` only.

        An HTTP client writes such a value as it is given, or drops it with the path segment a ``..`` removes. One with
        a dot, a capital, a colon or a space may be written in another way.
        """
        entry = self._entries.get(request_id)
        if entry is None:
            return True
        if entry.plain is None:
            entry.plain = _NOT_PLAIN.search("-".join(entry.values)) is None
        return entry.plain

    def charge_render_budget(self, request_id: str, chars: int, budget: int) -> bool:
        """Charge ``chars`` against this request's target-render budget; return False once spent (fail closed)."""
        entry = self._entries.get(request_id)
        if entry is None or entry.generation != self._generation:
            return False
        if not entry.lock.acquire(False):
            return False
        try:
            if entry.generation != self._generation or entry.render_chars + chars > budget:
                entry.render_chars = budget + 1
                return False
            entry.render_chars += chars
            return True
        finally:
            entry.lock.release()

    def end(self, request_id: str) -> None:
        """The request ended: the expired entries are swept, then its values are dropped (RequestValues.java:419)."""
        if self._table.acquire(False):  # a sweep never waits, as BootUI's
            try:
                self._sweep()
            finally:
                self._table.release()
        if (entry := self._entries.pop(request_id, None)) is not None:
            entry.generation = -1
        self._swept.pop(request_id, None)

    def clear(self) -> None:
        """Every value is dropped, and a check under way publishes and inserts nothing. Takes no lock (D5)."""
        self._generation += 1
        self._entries.clear()
        self._swept.clear()

    def held(self) -> int:
        """The number of requests whose values are held: a status and test helper, never read on a request path."""
        return len(self._entries)

    def status(self) -> dict[str, int]:
        return {
            "requests": self._requests,
            "tableFull": self._table_full,
            "valuesTooLong": self._values_too_long,
            "valuesOverCount": self._values_over_count,
            "checks": self._checks,
            "partial": self._partial,
            "stopped": self._stopped,
            "busy": self._busy,
            "values": self._values_held,
            "expired": self._expired,
            "overflow": self._overflow,
            "pairsSkipped": self._pairs_skipped,
            "notKept": 0,
            "dropped": 0,
        }

    def _count_add(self, entry: _Entry, name: str | None, value: str) -> None:
        if (result := entry.add(name, value)) is not None:
            if result == "valuesTooLong":
                self._values_too_long += 1
            else:
                self._values_over_count += 1


def unchecked(match: Match) -> bool:
    """Whether a check that matched nothing compared nothing, or not the whole text (RequestValues.java:730)."""
    return bool(match.flags & (F_STOPPED | F_BUSY | F_PARTIAL))


def keyed_hash(text: str) -> int:
    """A per-process keyed hash of a text's first MAX_SCAN characters, in 1..2**63-1 (D5)."""
    digest = hashlib.blake2b(text[:MAX_SCAN].encode("utf-8", "surrogatepass"), key=_HASH_KEY, digest_size=8).digest()
    return (int.from_bytes(digest) & (2**63 - 1)) or 1


def valid_name(name: str) -> bool:
    """1 to MAX_NAME characters of ``[A-Za-z0-9_.\\-\\[\\]:]`` (RequestValues.validName, :604)."""
    if 0 < len(name) <= MAX_NAME and name.isascii() and name.isalnum():
        return True
    return _NAME.fullmatch(name) is not None


def fallback_name(name: str | None) -> str:
    """``param#`` and 4 hex digits of Java's ``String.hashCode`` of the name, ``param#0000`` for none (:558-562)."""
    code = 0
    if name:
        data = name.encode("utf-16-be", "surrogatepass")
        for i in range(0, len(data), 2):
            code = (31 * code + (data[i] << 8 | data[i + 1])) & 0xFFFFFFFF
    return f"param#{code & 0xFFFF:04x}"


def number(text: str, start: int, end: int) -> bool:
    """Digits, with an optional leading sign and at most one decimal point (RequestValues.number, :1063-1081)."""
    body = text[start:end]
    body = body[1:] if body[:1] in ("-", "+") else body
    integer, _, fraction = body.partition(".")
    digits = integer + fraction
    return digits.isascii() and digits.isdigit() and "." not in fraction
