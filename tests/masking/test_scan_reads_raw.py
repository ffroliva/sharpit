"""Spec A5: no output of one job is an input to another, so the scan only ever reads raw text.

A static test cannot follow a string, so this one is dynamic: it wraps the lexer's entry (``sqlscan._read``, which every
scan goes through) in a spy, drives every surface of ``test_statement_surfaces.SURFACES`` over the corpus, and asserts
each text the lexer read is a substring of the raw value handed to the surface. The one named exception is the
ambiguity check's read of the text with its backslashes removed (spec §3, r4). Two groupings that read stored rows,
``activity._groups`` and ``sqlinsights._add``, are driven the same way, with capture on and off.
"""

from __future__ import annotations

import sys
from collections.abc import Callable, Sequence
from dataclasses import replace
from unittest import mock

import pytest
from tests.masking import test_statement_surfaces as gates
from tests.masking.sql_corpus import Row

from sharpit.engine import sqltext
from sharpit.engine.capture import activity, sqlinsights, sqlscan
from sharpit.engine.capture.sqlscan import normalize
from sharpit.engine.masking import Exposure, Masker, Tracked
from sharpit.engine.sqltext import errors, lexer

pytestmark = pytest.mark.timeout(max(300, gates.ROWS // 5))
ACTIVITY_THRESHOLD = 3


def _activity_groups(dialect: gates.Dialect, masker: Masker, statement: str) -> str | None:
    row = gates._recorded(masker, statement, dialect)  # pyright: ignore[reportPrivateUsage]
    groups = activity._groups([row], ACTIVITY_THRESHOLD)  # pyright: ignore[reportPrivateUsage]
    return groups[0]["sql"] if groups else None


def _insights_group(dialect: gates.Dialect, masker: Masker, statement: str) -> str | None:
    groups: dict[str, sqlinsights.Group] = {}
    sqlinsights._add(groups, gates._recorded(masker, statement, dialect))  # pyright: ignore[reportPrivateUsage]
    return next(iter(groups.values())).sql if groups else None


def _grouping_surfaces() -> dict[str, gates.Surface]:
    surfaces: dict[str, gates.Surface] = {}
    for mode, dialect, _ in gates.MODES:
        for name, grouping in (("activity_groups", _activity_groups), ("sql_insights", _insights_group)):
            for capture, flag in (("on", True), ("off", False)):
                masker = Masker(Exposure.MASKED, flag)
                surfaces[f"{name}_capture_{capture}-{mode}"] = (
                    lambda _masker, statement, g=grouping, m=masker, d=dialect: g(d, m, statement)
                )
    return surfaces


GROUPING_SURFACES = _grouping_surfaces()
ALL_SURFACES: dict[str, gates.Surface] = {**gates.SURFACES, **GROUPING_SURFACES}


def _is_raw(text: str, raw: str) -> bool:
    """Raw text, or one of two named reads: the ambiguity check's text without its backslashes (spec §3, r4), and the
    bracket check's sentinel (``_two_way_bracket_end``: a slice of the raw text closed with a ``]`` of its own)."""
    bracket = text.endswith("]") and "[" + text[:-1] in raw  # the body after a ``[`` of the raw text, plus the sentinel
    return text in raw or text in raw.replace("\\", "") or bracket


_READS_THE_LEXER = "\0a masking pass read the lexer: its result cannot serve another surface"  # no row holds it
_reads: dict[tuple[str, int], tuple[lexer._Pass, list[str], lexer.LexRules]] = {}  # pyright: ignore[reportPrivateUsage]
_passes: dict[tuple[object, ...], tuple[str, list[tuple[int, int, int]]]] = {}
_scans: dict[tuple[str, gates.Dialect], tuple[object, list[str]]] = {}
_renders: dict[tuple[object, ...], tuple[str, list[str]]] = {}


def _copied(done: lexer._Pass) -> lexer._Pass:  # pyright: ignore[reportPrivateUsage]
    """A result of its own for each reader: some go on writing to the output they get."""
    out = lexer.Out()
    vars(out).update({part: value.copy() for part, value in vars(done.out).items()})
    return done._replace(out=out)


def _read_once(seen: list[str]) -> Callable[[str, lexer.LexRules], lexer._Pass]:  # pyright: ignore[reportPrivateUsage]
    """The lexer's entry, which puts each text it reads into ``seen``. The surfaces read the same texts, so the scan of
    one runs once: its result, and the reads made inside it, serve the next."""
    read = lexer._read  # pyright: ignore[reportPrivateUsage]

    def spy(source: str, rules: lexer.LexRules) -> lexer._Pass:  # pyright: ignore[reportPrivateUsage]
        key = (source, id(rules))
        known = _reads.get(key)
        if known is None:
            first = len(seen)
            seen.append(source)
            done = read(source, rules)
            known = _reads[key] = _copied(done), seen[first:], rules  # held: its id is the key
        else:
            seen.extend(known[1])
        return _copied(known[0])

    return spy


def _scan_once(seen: list[str]) -> Callable[[object, str, gates.Dialect], object]:
    """The lexer's full scan, run once per ``(source, dialect)``, replaying every ``_read`` it recorded."""
    scan = type(sqltext.LEXER).scan

    def once(self: object, source: str, dialect: gates.Dialect) -> object:
        key = (source, dialect)
        known = _scans.get(key)
        if known is None:
            first = len(seen)
            done = scan(self, source, dialect)  # type: ignore[arg-type]
            known = _scans[key] = done, seen[first:]
        else:
            seen.extend(known[1])
        return known[0]

    return once


def _render_once(seen: list[str]) -> Callable[..., str]:
    """The error renderer, run once per error text and policy, replaying every ``_read`` it recorded."""
    render = errors.render_error

    def once(masker: Masker, text: str, dialect: gates.Dialect, keep_frames: bool = True) -> str:
        settings = (masker._exposure, masker._mask_secrets, masker.capture_parameters, masker._never_shown)  # pyright: ignore[reportPrivateUsage]
        key = (*settings, text, dialect, keep_frames)
        known = _renders.get(key)
        if known is None:
            first = len(seen)
            done = render(masker, text, dialect, keep_frames)
            known = _renders[key] = done, seen[first:]
        else:
            seen.extend(known[1])
        return known[0]

    return once


def _mask_once(seen: list[str]) -> Callable[..., None]:
    """The masking passes, run once for each input: the surfaces mask the same texts too. A surface may swallow an
    error, so a pass that reads the lexer is reported as a read that is not raw text."""
    run = Masker._run_passes  # pyright: ignore[reportPrivateUsage]

    def once(masker: Masker, tracked: Tracked, strict: bool, final: bool = True) -> None:
        settings = (masker._exposure, masker._mask_secrets, masker.capture_parameters, masker._never_shown)  # pyright: ignore[reportPrivateUsage]
        state = (tracked.text, tracked._track, tracked._raw_length, tuple(tracked._kept))  # pyright: ignore[reportPrivateUsage]
        key = (*settings, *state, strict, final)
        if key not in _passes:
            reads = len(seen)
            run(masker, tracked, strict, final)
            if len(seen) != reads:
                seen.append(_READS_THE_LEXER)
            _passes[key] = tracked.text, tracked._kept.copy()  # pyright: ignore[reportPrivateUsage]
        tracked.text, tracked._kept = _passes[key][0], _passes[key][1].copy()  # pyright: ignore[reportPrivateUsage]

    return once


def lexer_reads_off_raw(
    surface: gates.Surface, rows: Sequence[Row], extra_raw: Callable[[Row], Sequence[str]] | None = None
) -> tuple[list[tuple[Row, str]], int]:
    """The (row, text) pairs the lexer read that are not in the row's raw value, and how many reads it saw."""
    seen: list[str] = []
    off: list[tuple[Row, str]] = []
    total = 0
    with (
        mock.patch.object(lexer, "_read", _read_once(seen)),
        mock.patch.object(Masker, "_run_passes", _mask_once(seen)),
        mock.patch.object(type(sqltext.LEXER), "scan", _scan_once(seen)),
        mock.patch.object(errors, "render_error", _render_once(seen)),
    ):
        for row in rows:
            sqlscan._normalized.cache_clear()  # pyright: ignore[reportPrivateUsage]
            seen.clear()
            surface(gates._MASKER, row.text)  # pyright: ignore[reportPrivateUsage]
            allowed = (row.text, *(extra_raw(row) if extra_raw else ()))
            off += [(row, text) for text in seen if not any(_is_raw(text, raw) for raw in allowed)]
            total += len(seen)
    sqlscan._normalized.cache_clear()  # pyright: ignore[reportPrivateUsage]
    return off, total


def _names(names: Sequence[str]) -> list[object]:
    return gates._params(names)  # pyright: ignore[reportPrivateUsage]


ZERO_READS = {
    "log_handler_statement-unsupported": "unsupported statements are hidden before scanning",
    "mysql_last_error-mysql": "the applier's message has no [SQL: block to parse back, so mask_text never scans",
    "query_text-pg_valid": "the PostgreSQL collector masks with its own tokenizer; the lexer reads only a two-way "
    "dollar run (scan.l name rule), and these rows hold none",
    "test_session_exception-mysql": "the test-session exception has no SQL statement to scan",
    **{name: "unsupported SQL is hidden before scanning" for name in ALL_SURFACES if name.endswith("-unsupported")},
}


def assert_reads_raw(
    name: str, surface: gates.Surface, rows: Sequence[Row], zero_reads: Sequence[str] = tuple(ZERO_READS)
) -> None:
    """The one assertion of the gate: every read is raw text, and a surface makes reads unless it is named in
    ``zero_reads`` (and then it must make none, so a stale entry fails)."""

    def raw_inputs(row: Row) -> tuple[str, ...]:
        inputs = []
        if name in gates.ERROR_SURFACES:
            carrier = gates.ERROR_SURFACES[name][1]
            inputs.append(gates.error_text(row.text, carrier))
        if name.startswith("recorder_error_of_another_statement-"):
            inputs.append("SELECT 2")
        return tuple(inputs)

    off, total = lexer_reads_off_raw(surface, rows, raw_inputs)
    assert not off, f"{len(off)} reads; first, of {off[0][1][:120]!r} for raw {off[0][0].text[:120]!r}" if off else ""
    if name in zero_reads:
        assert total == 0, f"{name} is allowed zero reads but made {total}; drop it from ZERO_READS"
    else:
        assert total > 0, f"{name} made no lexer reads: it scans nothing, or is missing from ZERO_READS"


@pytest.mark.parametrize("name", _names(list(ALL_SURFACES)))
def test_the_scan_only_reads_raw_text(name: str) -> None:
    assert_reads_raw(name, ALL_SURFACES[name], gates.gate_rows(gates._mode(name)))  # pyright: ignore[reportPrivateUsage]


def test_the_zero_read_allowlist_names_real_surfaces() -> None:
    assert set(ZERO_READS) <= set(ALL_SURFACES)


def test_a_result_that_serves_twice_is_the_result_itself(monkeypatch: pytest.MonkeyPatch) -> None:
    """Each surface shows the same and reads the same, in the same order, with every scan run and with none."""
    plain, seen = lexer._read, list[str]()  # pyright: ignore[reportPrivateUsage]

    def spy(source: str, rules: lexer.LexRules) -> object:
        seen.append(source)
        return plain(source, rules)

    def shown(name: str) -> list[tuple[str | None, list[str]]]:
        rows, results = gates.gate_rows(gates._mode(name))[::400], []  # pyright: ignore[reportPrivateUsage]
        for row in rows:
            sqlscan._normalized.cache_clear()  # pyright: ignore[reportPrivateUsage]
            seen.clear()
            results.append((ALL_SURFACES[name](gates._MASKER, row.text), seen.copy()))  # pyright: ignore[reportPrivateUsage]
        return results

    reused = _read_once(seen), _mask_once(seen), _scan_once(seen), _render_once(seen)
    monkeypatch.setattr(lexer, "_read", spy)
    expected = {name: shown(name) for name in ALL_SURFACES}
    monkeypatch.setattr(lexer, "_read", reused[0])
    monkeypatch.setattr(Masker, "_run_passes", reused[1])
    monkeypatch.setattr(type(sqltext.LEXER), "scan", reused[2])
    monkeypatch.setattr(errors, "render_error", reused[3])
    for _ in range(2):  # the second time nothing runs again
        assert {name: shown(name) for name in ALL_SURFACES} == expected
    sqlscan._normalized.cache_clear()  # pyright: ignore[reportPrivateUsage]


def test_rules_made_for_one_read_do_not_get_the_result_of_others() -> None:
    """The next rules can take the address of rules that are gone."""
    once = _read_once([])
    for source in ("select $a$x$a$", "select `a`", "select 1 # b"):
        for dialect in (gates.Dialect.MYSQL_FAMILY, gates.Dialect.POSTGRESQL):
            for rules in lexer.readings(dialect):
                shared, own = once(source, replace(rules)), lexer._read(source, rules)  # pyright: ignore[reportPrivateUsage]
                assert vars(shared.out) == vars(own.out), (source, dialect)


def test_a_masking_pass_that_reads_the_lexer_fails_the_gate(monkeypatch: pytest.MonkeyPatch) -> None:
    run = Masker._run_passes  # pyright: ignore[reportPrivateUsage]

    def reading(masker: Masker, tracked: Tracked, strict: bool, final: bool = True) -> None:
        lexer.read_all(tracked.text, lexer.readings(gates.Dialect.MYSQL_FAMILY))
        run(masker, tracked, strict, final)

    monkeypatch.setattr(Masker, "_run_passes", reading)
    _passes.clear()
    _renders.clear()
    rows = gates.gate_rows("mysql")[:5]
    try:
        with pytest.raises(AssertionError, match="masking pass read the lexer"):
            assert_reads_raw("planted", ALL_SURFACES["recorder_sql-mysql"], rows)
    finally:
        _passes.clear()
        _renders.clear()


def _normalised_twice(_masker: object, statement: str) -> str:
    first = normalize(statement, gates.Dialect.MYSQL_FAMILY)
    return normalize(first.sql, gates.Dialect.MYSQL_FAMILY).sql


def test_a_planted_second_normalisation_fails_the_gate() -> None:
    rows = gates.gate_rows("mysql")[:200]
    with pytest.raises(AssertionError, match="reads; first"):
        assert_reads_raw("planted", _normalised_twice, rows)  # type: ignore[arg-type]


def test_a_planted_surface_that_scans_nothing_fails_the_gate() -> None:
    rows = gates.gate_rows("mysql")[:50]
    with pytest.raises(AssertionError, match="made no lexer reads"):
        assert_reads_raw("planted", lambda _masker, statement: statement, rows)


def test_a_stale_zero_read_entry_fails_the_gate() -> None:
    surface, rows = ALL_SURFACES["recorder_sql-mysql"], gates.gate_rows("mysql")[:50]
    with pytest.raises(AssertionError, match="drop it from ZERO_READS"):
        assert_reads_raw("recorder_sql-mysql", surface, rows, ["recorder_sql-mysql"])


def test_the_spy_sees_the_scan_of_a_surface() -> None:
    _, total = lexer_reads_off_raw(ALL_SURFACES["recorder_sql-mysql"], gates.gate_rows("mysql")[:50])
    assert total > 0


def test_the_backslash_read_is_allowed_by_name_only() -> None:
    """The exception is the text with its backslashes removed; a text changed any other way still fails."""
    rows = [row for row in gates.gate_rows("mysql") if "\\" in row.text][:50]
    assert rows
    off, _ = lexer_reads_off_raw(
        lambda _masker, statement: normalize(statement.upper(), gates.Dialect.MYSQL_FAMILY).sql, rows
    )
    assert off


@pytest.mark.parametrize("capture", [True, False])
def test_a_recorded_row_carries_its_shape(capture: bool) -> None:
    row = gates._recorded(Masker(Exposure.MASKED, capture), "SELECT 'x'", gates.Dialect.MYSQL_FAMILY)  # pyright: ignore[reportPrivateUsage]
    assert row["shape"] == sqltext.statement_shape(
        Masker(Exposure.MASKED, capture), "SELECT 'x'", gates.Dialect.MYSQL_FAMILY
    )


def _row_with_other_text() -> dict[str, object]:
    """A recorded row whose stored text is not what its recorded shape says: only the shape may decide the group."""
    row = gates._recorded(Masker(Exposure.MASKED, True), "SELECT 'x' FROM t", gates.Dialect.MYSQL_FAMILY)  # pyright: ignore[reportPrivateUsage]
    return {**row, "sql": "stored text that is not the statement"}


def test_sql_insights_groups_by_the_recorded_shape() -> None:
    groups: dict[str, sqlinsights.Group] = {}
    sqlinsights._add(groups, _row_with_other_text())  # pyright: ignore[reportPrivateUsage,reportArgumentType]
    assert [g.sql for g in groups.values()] == ["SELECT ? FROM t"]


def test_activity_groups_by_the_recorded_shape() -> None:
    groups = activity._groups([_row_with_other_text()], ACTIVITY_THRESHOLD)  # pyright: ignore[reportPrivateUsage,reportArgumentType]
    assert [g["sql"] for g in groups] == ["SELECT ? FROM t"]


def test_shared_surfaces_scan_and_render_each_input_once(monkeypatch: pytest.MonkeyPatch) -> None:
    """Cost pin: surfaces sharing the same rows run LEXER.scan and errors.render_error once per input."""
    from sharpit.engine.sqltext import errors

    rows = gates.gate_rows("mysql")[:20]
    scan_calls = 0
    render_calls = 0
    real_scan = type(sqltext.LEXER).scan
    real_render = errors.render_error

    def counted_scan(self: object, source: str, dialect: gates.Dialect) -> object:
        nonlocal scan_calls
        scan_calls += 1
        return real_scan(self, source, dialect)  # type: ignore[arg-type]

    def counted_render(*args: object, **kwargs: object) -> str:
        nonlocal render_calls
        render_calls += 1
        return real_render(*args, **kwargs)  # type: ignore[arg-type]

    monkeypatch.setattr(type(sqltext.LEXER), "scan", counted_scan)
    monkeypatch.setattr(errors, "render_error", counted_render)
    for kept in ("_reads", "_passes", "_scans", "_renders"):  # what the tests before this one computed does not count
        monkeypatch.setattr(sys.modules[__name__], kept, {})
    for name in ("log_handler_error-mysql", "exception_message-mysql", "trace_status-mysql"):
        assert_reads_raw(name, ALL_SURFACES[name], rows)
    assert 0 < render_calls <= len(rows), f"errors.render_error ran {render_calls} times for {len(rows)} rows"
    assert 0 < scan_calls <= len(rows) * 2, f"LEXER.scan ran {scan_calls} times for {len(rows)} rows"
