"""SQL-text sink masking and per-value position classification (L3.10 Part A, ported from BootUI SqlSinkText)."""

from __future__ import annotations

import re
from collections.abc import Sequence

from sharpit.engine.masking import Exposure, Masker, is_secret_value, mask_shown
from sharpit.engine.sensors.sinks.values import MAX_SCAN, MAX_SPANS
from sharpit.engine.sqltext import (
    LEXER,
    MASK,
    MASK_MARGIN,
    SPACE_CHARS,
    STRUCTURAL_CHARS,
    Dialect,
    Kind,
    Scan,
    hidden_flags,
    release_name,
    secret_spans,
    secrets,
)

Span = tuple[int, int, int]

# ported: AgentRequestValues position bits (AgentRequestValues.java:103-111)
POSITION_IN_LITERAL = 1
POSITION_OUTSIDE_LITERAL = 2
POSITION_UNKNOWN = 3

FLAG_NUMERIC = 4
FLAG_CROSSES_LITERAL = 8
FLAG_BARE_LITERAL = 16

MAX_TARGET = 1_000
NAME_NOT_KEPT = "(name not kept)"
_SPACE = frozenset(SPACE_CHARS)
_WS_RUN = re.compile(f"[{re.escape(SPACE_CHARS)}]+")


def display_name(name: str | None, masker: Masker | None = None) -> str:
    """Format and mask a parameter name with the same rule as ``display_parameter``."""
    if name is None:
        return NAME_NOT_KEPT
    if masker is not None and masker.holds_never_shown(name):
        return MASK
    if is_secret_value(name):
        return MASK
    return name


def intake_masker(masker: Masker | None) -> Masker:
    """Return a Masker enforcing Exposure.MASKED + secret masking while keeping the console token check (A3)."""
    return Masker(Exposure.MASKED, True) if masker is None else masker.masked_twin()


def cut_target(target: str | None) -> str | None:
    """Truncate a sink target above MAX_TARGET characters (A2)."""
    if target is None or len(target) <= MAX_TARGET:
        return target
    return f"{target[:MAX_TARGET]}…"


def _classify_ranges(
    source: str, dialect: Dialect, intake: Masker
) -> tuple[list[tuple[int, int, bool, bool]], list[int]] | None:
    """Scan ``source`` with SQL Trace's lexer; return ``(ranges, per_char_region)`` or ``None`` to fail closed."""
    if dialect == Dialect.UNSUPPORTED:
        return None
    try:
        scan: Scan = LEXER.scan(source, dialect)
    except Exception:  # noqa: BLE001 - fail closed on any lexer failure
        return None
    length = len(source)
    secret_runs = secrets(scan, lambda inner: is_secret_value(inner) or intake.holds_never_shown(inner))
    region = [-1] * length
    ranges: list[tuple[int, int, bool, bool]] = []
    for run_start, run_end, kind in scan.runs:
        is_dq_lit = kind == Kind.DOUBLE_QUOTED and (scan.hide_double_quoted or run_start in secret_runs)
        is_lit = kind == Kind.LITERAL or is_dq_lit
        is_comment = kind == Kind.COMMENT
        if not is_lit and not is_comment:
            continue
        start = max(0, run_start)
        end = min(length, run_end)
        is_opaque = is_lit and ((0 <= scan.cut <= start) or (start < length and source[start] == "["))
        r_idx = len(ranges)
        ranges.append((start, end, is_lit, is_opaque))
        for pos in range(start, end):
            region[pos] = r_idx
    return ranges, region


def _quoted(sql: str, start: int, end: int) -> bool:
    """Whether a literal is quoted, dollar-quoted, or prefixed rather than numeric/boolean."""
    for idx in range(start, end):
        ch = sql[idx]
        if ch in ("'", '"', "$"):
            return True
        if not ch.isalpha():
            return False
    return False


def _body(sql: str, start: int, end: int) -> tuple[int, int]:
    """Content offsets inside a literal's delimiters (SqlSinkText.java:242-265)."""
    for idx in range(start, end):
        ch = sql[idx]
        if ch in ("'", '"'):
            close = end - 1 if end - 1 > idx and sql[end - 1] == ch else end
            return idx + 1, close
        if ch == "$":
            tag = sql.find("$", idx + 1, end)
            if tag < 0:
                return start, end
            width = tag - idx + 1
            return tag + 1, max(tag + 1, end - width)
        if not ch.isalpha():
            break
    return start, end


def _signed_number(
    sql: str,
    region: list[int],
    ranges: list[tuple[int, int, bool, bool]],
    from_idx: int,
    to_idx: int,
) -> bool:
    """Whether ``[from_idx, to_idx)`` is signs/spaces beside one unquoted literal (e.g. ``-33.8688``)."""
    literal = -1
    for pos in range(from_idx, to_idx):
        reg = region[pos]
        if reg < 0:
            if sql[pos] not in "-+" and sql[pos] not in _SPACE:
                return False
        elif literal < 0:
            literal = reg
        elif literal != reg:
            return False
    if literal < 0:
        return False
    r_start, r_end, is_lit, is_opaque = ranges[literal]
    return is_lit and not is_opaque and not _quoted(sql, r_start, r_end)


def _fill_unassigned(
    contained: bool, value: list[int], outside: list[int], from_idx: int, to_idx: int, val_idx: int
) -> None:
    """Give every still-unassigned character of ``[from_idx, to_idx)`` to ``val_idx`` in ``value`` or ``outside``."""
    target = value if contained else outside
    for pos in range(from_idx, to_idx):
        if value[pos] < 0 and outside[pos] < 0:
            target[pos] = val_idx


def _classify_spans(
    sql: str,
    length: int,
    spans: Sequence[Span],
    region: list[int],
    ranges: list[tuple[int, int, bool, bool]],
    num_names: int,
) -> tuple[list[int], list[int], list[int], list[bool], list[bool], list[bool], list[bool]]:
    """Assign each source character to inside-range ``value`` or boundary-crossing ``outside``."""
    value = [-1] * length
    outside = [-1] * length
    outside_starts: list[int] = []
    crosses = [False] * num_names
    signed = [False] * num_names
    other = [False] * num_names
    reported = [False] * num_names
    for val_idx, span_from, span_to in spans[:MAX_SPANS]:
        if 0 <= val_idx < num_names:
            reported[val_idx] = True
        from_idx = max(0, span_from)
        to_idx = min(length, span_to)
        if from_idx >= to_idx:
            continue
        first = region[from_idx]
        same = all(region[pos] == first for pos in range(from_idx, to_idx))
        contained = same and first >= 0
        if not same and 0 <= val_idx < num_names:
            crosses[val_idx] = True
            kind = signed if _signed_number(sql, region, ranges, from_idx, to_idx) else other
            kind[val_idx] = True
        if not contained:
            outside_starts.append(from_idx)
        _fill_unassigned(contained, value, outside, from_idx, to_idx, val_idx)
    outside_starts.sort()
    return value, outside, outside_starts, crosses, signed, other, reported


def _mark(value: list[int], start: int, end: int, positions: list[int], decided: list[bool], position: int) -> None:
    limit = min(end, len(value))
    for pos in range(start, limit):
        idx = value[pos]
        if 0 <= idx < len(positions) and not decided[idx]:
            positions[idx] = position
            decided[idx] = True


def _mark_value(idx: int, positions: list[int], decided: list[bool], position: int) -> None:
    if idx < len(positions) and not decided[idx]:
        positions[idx] = position
        decided[idx] = True


def _placeholder(names: Sequence[str], idx: int) -> str:
    return f"{{{names[idx] if 0 <= idx < len(names) else 'param'}}}"


def _literal_chunk(
    sql: str,
    value: list[int],
    start: int,
    end: int,
    quoted: bool,
    positions: list[int],
    decided: list[bool],
    names: Sequence[str],
) -> str:
    """Render a literal from ``start`` to ``end`` as ``?`` or placeholders without copying characters."""
    inside: list[str] = []
    last = -1
    gap = False
    b_start, b_end = _body(sql, start, end)
    position = POSITION_IN_LITERAL | (0 if quoted else FLAG_BARE_LITERAL)
    for pos in range(start, end):
        idx = value[pos]
        if idx < 0:
            if b_start <= pos < b_end:
                gap = True
                last = -1
            continue
        if idx != last:
            # a value is marked where its run starts: every assigned position starts or continues a run of its value
            _mark_value(idx, positions, decided, position)
            if gap:
                inside.append("…")
                gap = False
            inside.append(_placeholder(names, idx))
            last = idx
    if not inside:
        return "?"
    if gap:
        inside.append("…")
    joined = "".join(inside)
    return f"'{joined}'" if quoted else joined


def _piece_chunk(
    sql: str,
    value: list[int],
    start: int,
    end: int,
    quoted: bool,
    positions: list[int],
    decided: list[bool],
    names: Sequence[str],
) -> str:
    """Render the remainder of a cut literal, omitting pure delimiters (SqlSinkText.java:177-195)."""
    for pos in range(start, end):
        if value[pos] >= 0 or (sql[pos] not in "'\"$" and sql[pos] not in _SPACE):
            return _literal_chunk(sql, value, start, end, quoted, positions, decided, names)
    return ""


class _SqlEmitter:
    """Buffers emitted SQL segments with whitespace collapsing and a final never-shown safety check."""

    def __init__(self, intake: Masker) -> None:
        self._intake = intake
        self._parts: list[str] = []
        self._last_space = False

    def space(self) -> None:
        if not self._last_space and self._parts:
            self._parts.append(" ")
            self._last_space = True

    def code_char(self, ch: str) -> None:
        if ch in _SPACE:
            self.space()
            return
        self._parts.append(ch)
        self._last_space = False

    def emit_token(self, token: str) -> None:
        if not token:
            return
        self._parts.append(token)
        self._last_space = False

    def emit_code(self, text: str) -> None:
        if not text:
            return
        if text[0] in _SPACE:
            self.space()
        stripped = text.strip(SPACE_CHARS)
        if stripped:
            self._parts.append(_WS_RUN.sub(" ", stripped))
            self._last_space = False
            if text[-1] in _SPACE:
                self.space()

    def finish(self, overflowed: bool) -> str:
        trimmed = mask_shown("".join(self._parts).strip(SPACE_CHARS))
        if overflowed:
            trimmed = f"{trimmed} …" if trimmed else "…"
        return MASK if self._intake.holds_never_shown(trimmed) else trimmed


def _masked_outside_runs(outside: list[int], secret_flags: bytearray, length: int) -> bytearray:
    """Mark every ``outside`` matched-value run that overlaps any secret character."""
    masked_outside = bytearray(length)
    if not any(secret_flags):
        return masked_outside
    pos = 0
    while pos < length:
        idx = outside[pos]
        if idx < 0:
            pos += 1
            continue
        end = pos
        overlaps = False
        while end < length and outside[end] == idx:
            if secret_flags[end]:
                overlaps = True
            end += 1
        if overlaps:
            masked_outside[pos:end] = b"\x01" * (end - pos)
        pos = end
    return masked_outside


def _secret_masks(
    sql: str,
    length: int,
    intake: Masker,
    ranges: list[tuple[int, int, bool, bool]],
    outside: list[int],
) -> tuple[bytearray, bytearray, list[tuple[int, int]]] | None:
    """Compute per-character secret flags over ``sql[:length + MASK_MARGIN]`` and merge overlapping matched spans."""
    raw_secrets = secret_spans(intake, sql[: length + MASK_MARGIN])
    if raw_secrets is None:
        return None
    source = sql[:length]
    secret_flags = hidden_flags(raw_secrets, length)
    if raw_secrets:
        prev_end = 0
        for r_start, r_end, is_lit, _ in ranges:
            if is_lit and r_start < length:
                release_name(source, secret_flags, prev_end, r_start, r_end)
            prev_end = r_end
    masked_outside = _masked_outside_runs(outside, secret_flags, length)
    intervals = sorted((max(0, s), min(length, e)) for s, e in raw_secrets if s < length and e > 0)
    return secret_flags, masked_outside, intervals


def _is_secret_at(source: str, pos: int, region: list[int], secret_flags: bytearray, masked_outside: bytearray) -> bool:
    if masked_outside[pos]:
        return True
    return (
        region[pos] < 0
        and bool(secret_flags[pos])
        and source[pos] not in _SPACE
        and source[pos] not in STRUCTURAL_CHARS
    )


def _emit_secret(
    emitter: _SqlEmitter,
    source: str,
    pos: int,
    length: int,
    region: list[int],
    secret_flags: bytearray,
    masked_outside: bytearray,
    outside: list[int],
    positions: list[int],
    decided: list[bool],
) -> int:
    end = pos
    while end < length and _is_secret_at(source, end, region, secret_flags, masked_outside):
        end += 1
    _mark(outside, pos, end, positions, decided, POSITION_OUTSIDE_LITERAL)
    emitter.emit_token(MASK)
    return end


def _emit_outside(
    emitter: _SqlEmitter,
    outside: list[int],
    masked_outside: bytearray,
    pos: int,
    length: int,
    positions: list[int],
    decided: list[bool],
    formatted_names: Sequence[str],
) -> int:
    idx = outside[pos]
    end = pos
    while end < length and outside[end] == idx and not masked_outside[end]:
        end += 1
    _mark(outside, pos, end, positions, decided, POSITION_OUTSIDE_LITERAL)
    label = formatted_names[idx] if 0 <= idx < len(formatted_names) else "param"
    emitter.emit_token(f"{{{label}}}")
    return end


def _emit_code_chunk(
    emitter: _SqlEmitter,
    source: str,
    pos: int,
    length: int,
    ranges: list[tuple[int, int, bool, bool]],
    outside_starts: list[int],
    secret_intervals: list[tuple[int, int]],
    cursors: list[int],
) -> int:
    r_idx, o_idx, s_idx = cursors
    while s_idx < len(secret_intervals) and secret_intervals[s_idx][1] <= pos:
        s_idx += 1
    if s_idx < len(secret_intervals) and secret_intervals[s_idx][0] <= pos:
        cursors[2] = s_idx
        emitter.code_char(source[pos])
        return pos + 1
    while r_idx < len(ranges) and ranges[r_idx][0] <= pos:
        r_idx += 1
    while o_idx < len(outside_starts) and outside_starts[o_idx] <= pos:
        o_idx += 1
    cursors[0], cursors[1], cursors[2] = r_idx, o_idx, s_idx
    stop = min(
        ranges[r_idx][0] if r_idx < len(ranges) else length,
        outside_starts[o_idx] if o_idx < len(outside_starts) else length,
        secret_intervals[s_idx][0] if s_idx < len(secret_intervals) else length,
    )
    if stop > pos:
        emitter.emit_code(source[pos:stop])
        return stop
    emitter.code_char(source[pos])
    return pos + 1


def _render_range(
    emitter: _SqlEmitter,
    sql: str,
    pos: int,
    end: int,
    reg_bounds: tuple[int, int, bool, bool],
    value: list[int],
    positions: list[int],
    decided: list[bool],
    names: Sequence[str],
) -> None:
    r_start, r_end, is_lit, is_opaque = reg_bounds
    if not is_lit:
        _mark(value, pos, end, positions, decided, POSITION_OUTSIDE_LITERAL)
        emitter.space()
        return
    if is_opaque:
        emitter.emit_token("?")
        return
    quoted = _quoted(sql, r_start, r_end)
    if pos == r_start and end == r_end:
        emitter.emit_token(_literal_chunk(sql, value, pos, end, quoted, positions, decided, names))
    else:
        emitter.emit_token(_piece_chunk(sql, value, pos, end, quoted, positions, decided, names))


def _finalize_positions(
    positions: list[int],
    decided: list[bool],
    reported: list[bool],
    crosses: list[bool],
    signed: list[bool],
    other: list[bool],
) -> None:
    for idx in range(len(positions)):
        if reported[idx] and not decided[idx]:
            positions[idx] = POSITION_UNKNOWN
        elif crosses[idx] and decided[idx]:
            bare_flag = FLAG_BARE_LITERAL if signed[idx] and not other[idx] else 0
            positions[idx] = POSITION_OUTSIDE_LITERAL | FLAG_CROSSES_LITERAL | bare_flag


def _mark_value_position(
    source: str,
    reg_bounds: tuple[int, int, bool, bool],
    val_idx: int,
    positions: list[int],
    decided: list[bool],
) -> bool:
    r_start, r_end, is_lit, is_opaque = reg_bounds
    if not is_lit:
        positions[val_idx] = POSITION_OUTSIDE_LITERAL
        decided[val_idx] = True
        return True
    if is_opaque:
        return False
    positions[val_idx] = POSITION_IN_LITERAL | (0 if _quoted(source, r_start, r_end) else FLAG_BARE_LITERAL)
    decided[val_idx] = True
    return True


def _positions_only(
    source: str,
    length: int,
    spans: Sequence[Span],
    region: list[int],
    ranges: list[tuple[int, int, bool, bool]],
    value: list[int],
    outside: list[int],
    positions: list[int],
    decided: list[bool],
) -> None:
    """Classify each matched value's position without running the secret-span pass or rendering text."""
    for val_idx, span_from, span_to in sorted(spans[:MAX_SPANS], key=lambda s: s[1]):
        if not (0 <= val_idx < len(positions)) or decided[val_idx]:
            continue
        for pos in range(max(0, span_from), min(length, span_to)):
            if outside[pos] == val_idx:
                positions[val_idx] = POSITION_OUTSIDE_LITERAL
                decided[val_idx] = True
                break
            if value[pos] == val_idx and _mark_value_position(source, ranges[region[pos]], val_idx, positions, decided):
                break


def mask_sql(
    sql: str,
    dialect: Dialect,
    spans: Sequence[Span],
    names: Sequence[str | None],
    masker: Masker | None = None,
    *,
    keep_target: bool = True,
) -> tuple[str | None, list[int]]:
    """Mask an SQL statement for a security-sinks row and classify each matched value's position."""
    positions = [0] * len(names)
    length = min(len(sql), MAX_SCAN)
    source = sql[:length]
    intake = intake_masker(masker)
    classified = _classify_ranges(source, dialect, intake)
    if classified is None:
        return None, [POSITION_UNKNOWN] * len(names)
    ranges, region = classified
    value, outside, outside_starts, crosses, signed, other, reported = _classify_spans(
        source, length, spans, region, ranges, len(names)
    )
    decided = [False] * len(names)
    if not keep_target:
        _positions_only(source, length, spans, region, ranges, value, outside, positions, decided)
        _finalize_positions(positions, decided, reported, crosses, signed, other)
        return None, positions
    masks = _secret_masks(sql, length, intake, ranges, outside)
    if masks is None:
        return None, [POSITION_UNKNOWN] * len(names)
    secret_flags, masked_outside, secret_intervals = masks
    formatted_names = [display_name(n, intake) for n in names]
    emitter = _SqlEmitter(intake)
    pos = 0
    cursors = [0, 0, 0]
    while pos < length:
        if _is_secret_at(source, pos, region, secret_flags, masked_outside):
            pos = _emit_secret(
                emitter, source, pos, length, region, secret_flags, masked_outside, outside, positions, decided
            )
            continue
        if outside[pos] >= 0:
            pos = _emit_outside(emitter, outside, masked_outside, pos, length, positions, decided, formatted_names)
            continue
        reg = region[pos]
        if reg >= 0:
            end = pos
            while end < length and region[end] == reg and outside[end] < 0:
                end += 1
            _render_range(emitter, source, pos, end, ranges[reg], value, positions, decided, formatted_names)
            pos = end
            continue
        pos = _emit_code_chunk(emitter, source, pos, length, ranges, outside_starts, secret_intervals, cursors)
    _finalize_positions(positions, decided, reported, crosses, signed, other)
    return emitter.finish(len(sql) > length), positions
