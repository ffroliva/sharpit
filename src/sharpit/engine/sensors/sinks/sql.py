"""SQL-text sink masking and per-value position classification (L3.10 Part A, ported from BootUI SqlSinkText)."""

from __future__ import annotations

from collections.abc import Sequence

from sharpit.engine.masking import Exposure, Masker, is_secret_value
from sharpit.engine.sensors.sinks.values import MAX_SCAN, MAX_SPANS
from sharpit.engine.sqltext import LEXER, MASK, SPACE_CHARS, Dialect, Kind, Scan, secrets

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
    if masker is None:
        return Masker(Exposure.MASKED, True)
    if getattr(masker, "_exposure", None) == Exposure.MASKED and getattr(masker, "_mask_secrets", False) is True:
        return masker
    token = getattr(masker, "_token", None)
    return Masker(Exposure.MASKED, True, token, identity_key=masker.identity_key)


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
    for idx, (run_start, run_end, kind) in enumerate(scan.runs):
        is_dq_lit = kind == Kind.DOUBLE_QUOTED and (scan.hide_double_quoted or idx in secret_runs)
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


def _classify_spans(
    sql: str,
    length: int,
    spans: Sequence[Span],
    region: list[int],
    ranges: list[tuple[int, int, bool, bool]],
    num_names: int,
) -> tuple[list[int], list[int], list[bool], list[bool], list[bool], list[bool]]:
    """Assign each source character to inside-range ``value`` or boundary-crossing ``outside``."""
    value = [-1] * length
    outside = [-1] * length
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
            if _signed_number(sql, region, ranges, from_idx, to_idx):
                signed[val_idx] = True
            else:
                other[val_idx] = True
        target_arr = value if contained else outside
        for pos in range(from_idx, to_idx):
            if value[pos] < 0 and outside[pos] < 0:
                target_arr[pos] = val_idx
    return value, outside, crosses, signed, other, reported


def _mark(value: list[int], start: int, end: int, positions: list[int], decided: list[bool], position: int) -> None:
    limit = min(end, len(value))
    for pos in range(start, limit):
        idx = value[pos]
        if 0 <= idx < len(positions) and not decided[idx]:
            positions[idx] = position
            decided[idx] = True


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
    pos_flag = POSITION_IN_LITERAL | (0 if quoted else FLAG_BARE_LITERAL)
    for pos in range(start, end):
        idx = value[pos]
        if (pos < b_start or pos >= b_end) and idx < 0:
            continue
        if idx < 0:
            gap = True
            last = -1
            continue
        if idx < len(positions) and not decided[idx]:
            positions[idx] = pos_flag
            decided[idx] = True
        if idx != last:
            if gap:
                inside.append("…")
                gap = False
            inside.append(f"{{{names[idx] if 0 <= idx < len(names) else 'param'}}}")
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
    """Buffers code text for A3 statement masking while preserving literal/placeholder segments."""

    def __init__(self, intake: Masker) -> None:
        self._intake = intake
        self._code: list[str] = []
        self._parts: list[str] = []
        self._last_space = False

    def space(self) -> None:
        if not self._last_space and (self._code or self._parts):
            self._code.append(" ")
            self._last_space = True

    def code_char(self, ch: str) -> None:
        if ch in _SPACE:
            self.space()
            return
        self._code.append(ch)
        self._last_space = False

    def _flush_code(self) -> None:
        if self._code:
            masked = self._intake.mask_statement("".join(self._code))
            if masked is not None:
                self._parts.append(masked)
            self._code.clear()

    def emit_token(self, token: str) -> None:
        if not token:
            return
        self._flush_code()
        self._parts.append(token)
        self._last_space = False

    def finish(self, overflowed: bool) -> str:
        self._flush_code()
        trimmed = "".join(self._parts).strip(SPACE_CHARS)
        if overflowed:
            trimmed = f"{trimmed} …" if trimmed else "…"
        return MASK if self._intake.holds_never_shown(trimmed) else trimmed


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


def mask_sql(
    sql: str,
    dialect: Dialect,
    spans: Sequence[Span],
    names: Sequence[str | None],
    masker: Masker | None = None,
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
    value, outside, crosses, signed, other, reported = _classify_spans(
        source, length, spans, region, ranges, len(names)
    )
    formatted_names = [display_name(n, intake) for n in names]
    decided = [False] * len(names)
    emitter = _SqlEmitter(intake)
    pos = 0
    while pos < length:
        if outside[pos] >= 0:
            idx = outside[pos]
            end = pos
            while end < length and outside[end] == idx:
                end += 1
            _mark(outside, pos, end, positions, decided, POSITION_OUTSIDE_LITERAL)
            label = formatted_names[idx] if 0 <= idx < len(formatted_names) else "param"
            emitter.emit_token(f"{{{label}}}")
            pos = end
            continue
        reg = region[pos]
        if reg >= 0:
            end = pos
            while end < length and region[end] == reg and outside[end] < 0:
                end += 1
            _render_range(emitter, source, pos, end, ranges[reg], value, positions, decided, formatted_names)
            pos = end
            continue
        emitter.code_char(source[pos])
        pos += 1
    _finalize_positions(positions, decided, reported, crosses, signed, other)
    return emitter.finish(len(sql) > length), positions
