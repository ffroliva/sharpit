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
from collections import Counter, defaultdict, deque
from collections.abc import Callable
from dataclasses import dataclass, field
from itertools import pairwise
from typing import Literal, cast
from urllib.parse import unquote_plus

from sharpit.engine.capture.correlation import RequestInfo
from sharpit.engine.masking import is_credential_name
from sharpit.engine.sensors.gaps import Gaps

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
MEASURES = ("requests", "values", "checks", "sqlChecks", "valuesTooShort", "credentialsNotHeld")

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
        "path",
        "path_unread",
        "plain",
        "prefix",
        "raw_names",
        "redact_only",
        "render_chars",
        "seen",
        "stopped",
        "value_chars",
        "values",
    )

    def __init__(self, generation: int, begun: float, path: object) -> None:
        self.lock = threading.Lock()
        self.generation = generation
        self.begun = begun
        self.path = path  # the scope's ``path_params`` when they were read: a mounted application's route sets others
        self.path_unread = False  # path parameters of another type than a plain dict are counted once in a request
        self.values: list[str] = []
        self.names: list[str] = []
        self.raw_names: list[str | None] = []  # as the request gave them, None for one that does not decode
        self.plain: bool | None = None  # asked for by the HTTP clients only
        self.prefix = ""
        self.redact_only: list[bool] = []  # one per value: held only to hide it, under a credential's name
        self.matchable = False  # whether a value is held for more than redaction
        self.file_values: list[str] | None = None  # with ``/`` for ``\``; None when no value has a separator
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
        """What was not held, or None."""
        # ported: RequestValues.add (:561-590); a credential's value that is not held is counted on its own: it can be
        # shown in a process or file row
        vlen = len(value)
        if not vlen:
            return None
        redact_only = _redact_only(name)
        if vlen < MIN_LENGTH:
            return "credentialsTooShort" if redact_only else "valuesTooShort"
        if vlen > MAX_LENGTH:
            return "credentialsNotCompared" if redact_only else "valuesTooLong"
        shown = name if name is not None and valid_name(name) else fallback_name(name)
        if value in self.values:
            if not redact_only:
                self._give_name(self.values.index(value), shown, name)
            return None
        if len(self.values) >= MAX_VALUES:
            return "credentialsNotCompared" if redact_only else "valuesOverCount"
        self.values.append(value)
        self.names.append(shown)
        self.raw_names.append(name)
        self.redact_only.append(redact_only)
        self.value_chars += vlen
        return None

    def _give_name(self, at: int, shown: str, name: str | None) -> None:
        """Hold a value that was held only to hide it under the name of its other parameter, BootUI's only one."""
        if self.redact_only[at]:
            self.names[at], self.raw_names[at], self.redact_only[at] = shown, name, False


def _slashes(text: str) -> str:
    return text.replace("\\", "/")


def _remember(ring: dict[int, None], size: int, key: int) -> None:
    """Keeps the last ``size`` keys, as BootUI's rings (RequestValues.java:1030-1034)."""
    if len(ring) >= size:
        del ring[next(iter(ring))]
    ring[key] = None


def _path_pairs(path_params: object, room: int) -> tuple[list[_Pair], int]:
    """A plain dict's values of exact str, int, float or UUID type, never another type converted (D7)."""
    if type(path_params) is not dict:
        return [], 0 if path_params is None else 1
    if not path_params:
        return [], 0
    pairs: list[_Pair] = []
    skipped = 0
    for key, value in path_params.items():  # pyright: ignore[reportUnknownVariableType]
        kind = type(value)  # pyright: ignore[reportUnknownArgumentType, reportUnknownVariableType]
        # ``is``, never ``in``: that one asks the metaclass of a class of the application
        plain = kind is str or kind is int or kind is float or kind is uuid.UUID
        if len(pairs) < room and type(key) is str and plain:  # pyright: ignore[reportUnknownArgumentType]
            pairs.append((key, value if kind is str else str(value)))  # pyright: ignore[reportUnknownArgumentType]
        else:
            skipped += 1
    return pairs, skipped


def _decode(text: str) -> str | None:
    # ported: AgentRequestValues.Values.decode (:312-318); invalid UTF-8 becomes U+FFFD, as URLDecoder does (D6)
    if "%" not in text:
        return text.replace("+", " ") if "+" in text else text
    return None if _BAD_ESCAPE.search(text) else unquote_plus(text, errors="replace")


def _query_pairs(query_string: object, room: int) -> tuple[list[_Pair], int]:
    """The query's pairs, cut to MAX_QUERY characters, split by hand, and how often a part of it was not read (D6)."""
    # ported: AgentRequestValues.Values.addQuery (:634-664); latin-1, as Starlette reads query_string
    if type(query_string) is not bytes:
        return [], 0 if query_string is None else 1
    if not query_string:
        return [], 0
    skipped = 1 if len(query_string) > MAX_QUERY else 0
    raw = query_string[:MAX_QUERY].decode("latin-1")
    encoded = "%" in raw or "+" in raw
    pairs: list[_Pair] = []
    for part in raw.split("&"):
        if len(pairs) >= room:
            return pairs, skipped + 1
        name, equals, value = part.partition("=")
        if not equals:
            continue
        if not encoded:
            pairs.append((name, value))
        elif (decoded := _decode(value)) is None:
            skipped += 1
        else:
            pairs.append((_decode(name), decoded))
    return pairs, skipped


def _scope_value(scope: object, key: str) -> object:
    """A key of an ASGI scope that is a plain dict, else the scope itself; never a host mapping's own lookup."""
    return cast("dict[str, object]", scope).get(key) if type(scope) is dict else scope


def _brings(source: object, read: type) -> bool:
    """Whether a value source holds something, or is of a type that is not read; never asks a class of the host."""
    return source is not None and (type(source) is not read or bool(source))


def _read_values(scope: object) -> tuple[list[_Pair], int, object]:
    """Path values before query values (D4), how many were not read, and the path parameters they were read from."""
    if type(scope) is not dict:
        return [], 0 if scope is None else 1, scope
    known = cast("dict[str, object]", scope)
    path = known.get("path_params")
    pairs, skipped = _path_pairs(path, MAX_PAIRS)
    query, query_skipped = _query_pairs(known.get("query_string"), MAX_PAIRS - len(pairs))
    return pairs + query, skipped + query_skipped, path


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
        self.gaps = Gaps()  # the ledger of the application's session
        # shortcut: an increment racing another may be lost; the line is advisory (BootUI uses LongAdder);
        # move to per-entry counters if an exact count is ever asserted under concurrency.
        self._requests = 0
        self._values_held = 0
        self._too_short = {"valuesTooShort": 0, "credentialsTooShort": 0}
        self._checks = defaultdict[Kind, int](int, dict.fromkeys(_KIND_SALTS, 0))  # storing in a Counter is slower

    def _refusal(self, info: RequestInfo, entry: _Entry) -> Match | None:
        """The answer for an entry that is not live, holds no value or was stopped; None for one to compare with. Path
        values are pulled only for a live entry (BootUI order)."""
        if entry.generation != self._generation or info.finished_ns is not None:
            return self._too_late(info)
        if (path := _scope_value(info.scope, "path_params")) is not entry.path:
            self._pull_path(entry, path)
        if not entry.values:
            return _EMPTY
        return _STOPPED if entry.stopped else None

    def match(self, info: RequestInfo, text: str, kind: Kind) -> Match:
        """Which of ``info``'s values appear verbatim in ``text``, within the request's budgets. Never waits."""
        # ported: RequestValues.compare (:912-1060), same order of checks
        if (entry := self._entries.get(info.id)) is None and not isinstance(entry := self._insert(info), _Entry):
            return entry
        partial = (text_len := len(text)) > MAX_SCAN
        scanned = text[:MAX_SCAN] if partial else text
        if not entry.lock.acquire(False):
            self.gaps["busy"] += 1
            return _BUSY
        try:
            if (refused := self._refusal(info, entry)) is not None:
                return refused
            key = hash((kind, text_len, scanned)) if partial else hash(text) ^ _KIND_SALTS[kind]
            misses = entry.misses
            if key in misses:
                return _REPEATED
            seen = key in entry.seen
            entry.checks += not seen
            entry.comparisons += len(scanned) * entry.value_chars
            if entry.checks > MAX_CHECKS or entry.comparisons > MAX_COMPARISONS:
                entry.stopped = True
                self.gaps["stopped"] += 1
                return _STOPPED
            self._checks[kind] += entry.matchable
            values, prefix = entry.values, entry.prefix
            if kind == "file" and entry.file_values is not None:
                # ported: RequestValues.indexOfSink (:1169-1186): every length stays, so a span is one of ``text``
                scanned, values, prefix = _slashes(scanned), entry.file_values, entry.file_prefix
            if prefix not in scanned or (scan := _scan(scanned, values)) is None:
                if partial:  # never remembered: the rest of the text was not read
                    return self._partial_miss(info, entry)
                order = entry.misses_order
                misses.discard(order[0])
                order.append(key)
                misses.add(key)
                return _EMPTY
            spans, matched, overflow = scan
            names = list(entry.names)
        finally:
            entry.lock.release()
        return self._matched(info, entry, text, spans, matched, names, key, partial, overflow, seen)

    def _partial_miss(self, info: RequestInfo, entry: _Entry) -> Match:
        self.gaps["partial"] += 1
        return _PARTIAL if self._live(info, entry) else self._too_late(info)

    def _too_late(self, info: RequestInfo) -> Match:
        """Nothing is compared; counted when the request had ended and brought anything that could have been."""
        scope = info.scope
        if info.finished_ns is not None and (
            _brings(_scope_value(scope, "path_params"), dict) or _brings(_scope_value(scope, "query_string"), bytes)
        ):
            self.gaps["late"] += 1
        return _EMPTY

    def _insert(self, info: RequestInfo) -> _Entry | Match:
        generation = self._generation
        if info.finished_ns is not None or info.id in self._swept:
            return self._too_late(info)
        pairs, skipped, path = _read_values(info.scope)
        if not pairs and not skipped:
            return _EMPTY
        if not self._table.acquire(False):
            self.gaps["busy"] += 1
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
                    self.gaps["tableFull"] += 1
                    return _EMPTY
                entry = _Entry(generation, self._clock(), path)
                self._add_pairs(entry, pairs, skipped)
                self._entries[info.id] = entry
        finally:
            self._table.release()
        if info.finished_ns is not None or generation != self._generation:
            self._drop(info.id, entry)
            return self._too_late(info)
        return entry

    def _add_pairs(self, entry: _Entry, pairs: list[_Pair], skipped: int) -> None:
        before = entry.redact_only.count(False)
        for name, value in pairs:
            if (why := entry.add(name, value)) in self._too_short:
                self._too_short[why] += 1
            elif why is not None:
                self.gaps[why] += 1
        held = entry.redact_only.count(False)
        self._values_held += held - before
        if skipped:
            if type(entry.path) is not dict and entry.path is not None:
                skipped -= entry.path_unread
                entry.path_unread = True
            self.gaps["pairsSkipped"] += skipped
        entry.plain = None
        entry.matchable = held > 0
        self._requests += before == 0 < held
        entry.prefix = entry.values[0] if len(entry.values) == 1 else os.path.commonprefix(entry.values)
        joined = "\n".join(entry.values)
        if "/" in joined or "\\" in joined:
            entry.file_values, entry.file_prefix = [_slashes(value) for value in entry.values], _slashes(entry.prefix)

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
                self.gaps["expired"] += 1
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
        if partial:
            self.gaps["partial"] += 1
        if overflow:
            self.gaps["overflow"] += 1
        redact_only = frozenset([names[i] for i in matched if entry.redact_only[i]])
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
        return result if self._live(info, entry) else self._too_late(info)

    def _pull_path(self, entry: _Entry, path: object) -> None:
        """Path values routing set after the last check: added, and remembered texts checked again."""
        # ported: RequestValues.compare (:948-957)
        entry.path = path
        self._add_pairs(entry, *_path_pairs(path, MAX_VALUES))
        entry.misses.clear()
        entry.misses_order.extend(_EMPTY_MISSES)
        entry.seen.clear()

    def holds(self, info: RequestInfo) -> bool:
        """Whether the request holds a value, a credential's included, or routing has set path values that no check has
        read yet."""
        entry = self._entries.get(info.id) or self._insert(info)
        return isinstance(entry, _Entry) and (
            bool(entry.values) or _scope_value(info.scope, "path_params") is not entry.path
        )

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

    def status(self) -> Counter[str]:
        """What was compared (``MEASURES``), and the ledger of what was not."""
        measures = {
            "requests": self._requests,
            "values": self._values_held,
            "checks": sum(self._checks.values()),
            "sqlChecks": self._checks["sql"],
            "valuesTooShort": sum(self._too_short.values()),
            "credentialsNotHeld": self._too_short["credentialsTooShort"] + self.gaps["credentialsNotCompared"],
        }
        return Counter({**measures, **self.gaps})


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
