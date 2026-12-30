"""SQL-text sink masking, A2 caps/opaque cuts, A3 code masking, A4 parameter names, and A8 dialect corpus."""

from __future__ import annotations

import pytest

from sharpit.engine.masking import Exposure, Masker
from sharpit.engine.sensors.sinks.sql import (
    FLAG_BARE_LITERAL,
    FLAG_CROSSES_LITERAL,
    MAX_TARGET,
    NAME_NOT_KEPT,
    POSITION_IN_LITERAL,
    POSITION_OUTSIDE_LITERAL,
    POSITION_UNKNOWN,
    cut_target,
    display_name,
    mask_sql,
)
from sharpit.engine.sensors.sinks.values import MAX_SCAN, MAX_SPANS
from sharpit.engine.sqltext import LEXER, MASK, Dialect


def _spans(text: str, *pairs: tuple[str, int]) -> list[tuple[int, int, int]]:
    collected: list[tuple[int, int, int]] = []
    for value, value_index in pairs:
        pos = 0
        while len(collected) < MAX_SPANS:
            at = text.find(value, pos)
            if at < 0:
                break
            collected.append((value_index, at, at + len(value)))
            pos = at + len(value)
    return collected


# ported: SinkTextTests.literalsAreMaskedAndAMatchedValueIsNamedInsideOrOutsideALiteral
def test_literals_are_masked_and_a_matched_value_is_named_inside_or_outside_a_literal() -> None:
    sql = "SELECT *  FROM users\n WHERE name = 'x alice y' AND id = 42 ORDER BY created_at -- alice\n"
    spans = _spans(sql, ("alice", 0), ("created_at", 1))
    masked, positions = mask_sql(sql, Dialect.POSTGRESQL, spans, ("name", "sort"))
    assert masked == "SELECT * FROM users WHERE name = '…{name}…' AND id = ? ORDER BY {sort}"
    assert positions == [POSITION_IN_LITERAL, POSITION_OUTSIDE_LITERAL]


# ported: SinkTextTests.everyLiteralSqlTraceMasksIsMaskedNeverCopied
def test_every_literal_sql_trace_masks_is_masked_never_copied() -> None:
    sql = (
        "select * from t where a = \"12 secret1\" and b = 'O''Brien secret2' and c = $$secret3$$"
        " and d = $tag$secret4$tag$ and e = E'secret5' and f = X'0A1B' and g = 1e10 and h = 'it''s secret6'"
        " and k = 'alice'"
    )
    masked, positions = mask_sql(sql, Dialect.POSTGRESQL, _spans(sql, ("alice", 0)), ("name",))
    assert masked is not None
    assert "secret" not in masked
    assert "Brien" not in masked
    assert "0A1B" not in masked
    assert "1e10" not in masked
    assert masked.endswith("and k = '{name}'")
    assert positions == [POSITION_IN_LITERAL]


# ported: SinkTextTests.numbersInIdentifiersAreNotLiteralsAndAMatchedNumberIsNamed
def test_numbers_in_identifiers_are_not_literals_and_a_matched_number_is_named() -> None:
    sql = "select col2 from t2 where note = 'it''s 1234' and v = 1234"
    masked, positions = mask_sql(sql, Dialect.POSTGRESQL, _spans(sql, ("1234", 0)), ("n",))
    assert masked == "select col2 from t2 where note = '…{n}' and v = {n}"
    assert positions == [POSITION_IN_LITERAL]


# ported: SinkTextTests.aValueClosingAStringLiteralKeepsEveryLaterLiteralMasked
def test_a_value_closing_a_string_literal_keeps_every_later_literal_masked() -> None:
    sql = "select * from users where name = 'x' OR '1'='1' and p = 'secret'"
    masked, positions = mask_sql(sql, Dialect.POSTGRESQL, _spans(sql, ("x' OR '1'='1", 0)), ("name",))
    assert masked == "select * from users where name = {name} and p = ?"
    assert positions == [POSITION_OUTSIDE_LITERAL | FLAG_CROSSES_LITERAL]


# ported: SinkTextTests.aValueRunningPastANumberKeepsEveryLaterLiteralMasked
def test_a_value_running_past_a_number_keeps_every_later_literal_masked() -> None:
    sql = "select * from t where id = 5 OR 1=1 and t='acme'"
    masked, positions = mask_sql(sql, Dialect.POSTGRESQL, _spans(sql, ("5 OR 1=1", 0)), ("id",))
    assert masked == "select * from t where id = {id} and t=?"
    assert positions == [POSITION_OUTSIDE_LITERAL | FLAG_CROSSES_LITERAL]


# ported: SinkTextTests.aValueInsideANumberOrTrueOrFalseIsABareLiteral
def test_a_value_inside_a_number_or_true_or_false_is_a_bare_literal() -> None:
    sql = "select * from t where active = true and v = 4242"
    masked, positions = mask_sql(sql, Dialect.POSTGRESQL, _spans(sql, ("true", 0), ("4242", 1)), ("on", "n"))
    assert masked == "select * from t where active = {on} and v = {n}"
    assert positions == [POSITION_IN_LITERAL | FLAG_BARE_LITERAL, POSITION_IN_LITERAL | FLAG_BARE_LITERAL]


# ported: SinkTextTests.aValueInsideAnotherValuesSpanIsUnknownSoItsRowWaitsForConfirmation
def test_a_value_inside_another_values_span_is_unknown_so_its_row_waits_for_confirmation() -> None:
    sql = "select * from orders order by created_at"
    masked, positions = mask_sql(
        sql, Dialect.POSTGRESQL, _spans(sql, ("created_at", 0), ("created", 1)), ("sort", "field")
    )
    assert masked == "select * from orders order by {sort}"
    assert positions == [POSITION_OUTSIDE_LITERAL, POSITION_UNKNOWN]


# ported: SinkTextTests.aSignedNumberIsABareLiteralThatWaitsForConfirmation
def test_a_signed_number_is_a_bare_literal_that_waits_for_confirmation() -> None:
    sql = "select * from places where lat = -33.8688 and lon = 151.2093 and name = 'sydney'"
    masked, positions = mask_sql(sql, Dialect.POSTGRESQL, _spans(sql, ("-33.8688", 0), ("151.2093", 1)), ("lat", "lon"))
    assert masked == "select * from places where lat = {lat} and lon = {lon} and name = ?"
    assert positions == [
        POSITION_OUTSIDE_LITERAL | FLAG_CROSSES_LITERAL | FLAG_BARE_LITERAL,
        POSITION_IN_LITERAL | FLAG_BARE_LITERAL,
    ]


# ported: SinkTextTests.noSpanPairOfTwoValuesEverCopiesACharacterOfALiteralOrAComment
def test_no_span_pair_of_two_values_ever_copies_a_character_of_a_literal_or_a_comment() -> None:
    sql = "select * from t where a = 'zq' and b = 7 /* q */ and c = 'qz'"
    for from_idx in range(0, len(sql), 3):
        for to_idx in range(from_idx + 1, len(sql) + 1, 3):
            for other in range(0, len(sql), 5):
                spans = [(0, from_idx, to_idx), (1, other, min(len(sql), other + 6))]
                masked, _positions = mask_sql(sql, Dialect.POSTGRESQL, spans, ("v", "w"))
                assert masked is not None
                cleaned = masked.replace("{v}", "").replace("{w}", "")
                assert "q" not in cleaned
                assert "z" not in cleaned
                assert "7" not in cleaned


# ported: SinkTextTests.noSpanEverCopiesACharacterOfALiteralOrAComment
def test_no_span_ever_copies_a_character_of_a_literal_or_a_comment() -> None:
    sql = (
        "select * from t where a = 'zqxzqx' and b = 'zq''w' or c = 7 and d = true /* zqz */ and e = \"zq xq\""
        " and f = $$zz$$ and g = 9.9 -- qq\n and h = 'end'"
    )
    for from_idx in range(len(sql)):
        for to_idx in range(from_idx + 1, len(sql) + 1):
            masked, _positions = mask_sql(sql, Dialect.POSTGRESQL, [(0, from_idx, to_idx)], ("v",))
            assert masked is not None
            cleaned = masked.replace("{v}", "")
            assert "q" not in cleaned
            assert "z" not in cleaned
            assert "7" not in cleaned
            assert "9" not in cleaned


def test_long_sql_slices_at_max_scan_and_cut_target_caps_at_max_target() -> None:
    head = "SELECT * FROM users WHERE name = 'alice' AND padding = '"
    sql = head + ("z" * (MAX_SCAN + 500)) + "'"
    masked, positions = mask_sql(sql, Dialect.SQLITE, _spans(sql, ("alice", 0)), ("name",))
    assert masked == "SELECT * FROM users WHERE name = '{name}' AND padding = ? …"
    assert positions == [POSITION_IN_LITERAL]
    wide_code = "SELECT " + ", ".join(f"c{i}" for i in range(400)) + " FROM t WHERE name = 'alice'"
    wide_masked, _ = mask_sql(wide_code, Dialect.SQLITE, _spans(wide_code, ("alice", 0)), ("name",))
    assert wide_masked is not None
    truncated = cut_target(wide_masked)
    assert truncated is not None
    assert len(truncated) == MAX_TARGET + 1
    assert truncated.endswith("…")
    assert cut_target(None) is None


def test_opaque_cut_and_two_way_brackets_are_unknown_and_never_leak() -> None:
    cut_sql = "select * from t where b = 'O\\'Brien secret' and k = 'alice'"
    masked, positions = mask_sql(cut_sql, Dialect.POSTGRESQL, _spans(cut_sql, ("alice", 0)), ("name",))
    assert masked is not None
    assert "Brien" not in masked
    assert "secret" not in masked
    assert "alice" not in masked
    assert masked == "select * from t where b = ?"
    assert positions == [POSITION_UNKNOWN]

    bracket_sql = "select [it's secret] from t where k = 'alice'"
    b_masked, b_positions = mask_sql(bracket_sql, Dialect.MYSQL_FAMILY, _spans(bracket_sql, ("secret", 0)), ("name",))
    assert b_masked is not None
    assert "secret" not in b_masked
    assert "alice" not in b_masked
    assert b_positions == [POSITION_UNKNOWN]


def test_unsupported_dialect_and_lexer_error_fail_closed(monkeypatch: pytest.MonkeyPatch) -> None:
    sql = "SELECT * FROM users WHERE name = 'alice'"
    masked, positions = mask_sql(sql, Dialect.UNSUPPORTED, _spans(sql, ("alice", 0)), ("name",))
    assert masked is None
    assert positions == [POSITION_UNKNOWN]

    def _boom(_source: str, _dialect: Dialect) -> object:
        raise RuntimeError("lexer boom")

    monkeypatch.setattr(LEXER, "scan", _boom)
    masked2, positions2 = mask_sql(sql, Dialect.POSTGRESQL, _spans(sql, ("alice", 0)), ("name",))
    assert masked2 is None
    assert positions2 == [POSITION_UNKNOWN]


def test_a3_code_credentials_and_token_are_masked_under_full_keeping_placeholders() -> None:
    token = "tok_console_" + "987654321"
    bearer = "Bearer " + "_".join(("ghp", "1234567890abcdefghijklmnop"))
    full_unmasked = Masker(Exposure.FULL, mask_secrets=False, token=token)
    sql = (
        f"SELECT * FROM users WHERE name = 'alice' AND pass = mypass123 "
        f"AND auth = {bearer} AND tok = {token} ORDER BY created_at"
    )
    masked, positions = mask_sql(
        sql,
        Dialect.POSTGRESQL,
        _spans(sql, ("alice", 0), ("created_at", 1)),
        ("password", "sort"),
        full_unmasked,
    )
    assert masked is not None
    assert "'{password}'" in masked
    assert "{sort}" in masked
    assert "mypass123" not in masked
    assert token not in masked
    assert "1234567890" not in masked
    assert positions == [POSITION_IN_LITERAL, POSITION_OUTSIDE_LITERAL]


@pytest.mark.parametrize(
    ("code", "shown"),
    [
        ("jdbc:oracle:thin:scott/tiger@h", f"jdbc:oracle:thin:{MASK}@h"),
        ("bootui-assessment-id=run41", f"bootui-assessment-id={MASK}"),
    ],
)
def test_the_rules_for_shown_text_read_a_statement_outside_its_literals(code: str, shown: str) -> None:
    assert mask_sql(f"SELECT 1 /{code}", Dialect.POSTGRESQL, (), ())[0] == f"SELECT ? /{shown}"


def test_a4_parameter_names_mask_secrets_and_console_tokens() -> None:
    token = "console_tok_" + "xyz789"
    secret_param = "_".join(("sk", "live", "abcdef1234567890abcdef12"))
    masker = Masker(Exposure.FULL, mask_secrets=False, token=token)

    assert display_name(None, masker) == NAME_NOT_KEPT
    assert display_name(secret_param, masker) == MASK
    assert display_name(token, masker) == MASK
    assert display_name("name", masker) == "name"

    sql = "SELECT * FROM users WHERE a = 'alice' AND b = 'bob' ORDER BY created_at"
    masked, _ = mask_sql(
        sql,
        Dialect.POSTGRESQL,
        _spans(sql, ("alice", 0), ("bob", 1), ("created_at", 2)),
        (secret_param, token, None),
        masker,
    )
    assert masked == f"SELECT * FROM users WHERE a = '{{{MASK}}}' AND b = '{{{MASK}}}' ORDER BY {{{NAME_NOT_KEPT}}}"


@pytest.mark.parametrize("dialect", [Dialect.SQLITE, Dialect.MYSQL_FAMILY, Dialect.POSTGRESQL])
def test_a8_dialect_corpus_never_copies_literals_or_comments(dialect: Dialect) -> None:
    corpus = (
        "SELECT * FROM tbl WHERE "
        "s1 = 'secret_sq' AND "
        's2 = "secret_dq" AND '
        "h1 = 0xDEADBEEF AND "
        "h2 = X'CAFEBABE' AND "
        "e1 = E'escaped_lit' AND "
        "d1 = $$dollar_body$$ AND "
        "d2 = $tag$tagged_body$tag$ AND "
        "n1 = 98765 "
        "/* block_comment_secret */ "
        "-- line_comment_secret\n"
        "# hash_comment_secret\n"
        "AND ok = 'alice'"
    )
    for needle in ("secret_sq", "DEADBEEF", "CAFEBABE", "block_comment", "line_comment", "alice"):
        spans = _spans(corpus, (needle, 0))
        masked, _ = mask_sql(corpus, dialect, spans, ("p",))
        assert masked is not None
        cleaned = masked.replace("{p}", "")
        for forbidden in ("secret_sq", "DEADBEEF", "CAFEBABE", "block_comment_secret", "line_comment_secret", "alice"):
            assert forbidden not in cleaned
        if dialect in (Dialect.SQLITE, Dialect.MYSQL_FAMILY):
            assert "secret_dq" not in cleaned
        if dialect == Dialect.POSTGRESQL:
            assert "dollar_body" not in cleaned
            assert "tagged_body" not in cleaned


def test_secret_double_quoted_identifier_renders_as_literal() -> None:
    token = "tok_console_" + "secret987654"
    stripe = "_".join(("sk", "live", "1234567890abcdef12"))
    ghp = "gh" + "p_" + "abcdefghijklmnopqrstuvwxyz0123456789"
    masker = Masker(Exposure.FULL, mask_secrets=False, token=token)

    sql_no_inner = f"SELECT \"{stripe}\".col FROM t WHERE name = 'alice'"
    masked_no_inner, pos_no_inner = mask_sql(
        sql_no_inner,
        Dialect.POSTGRESQL,
        _spans(sql_no_inner, ("alice", 0)),
        ("name",),
        masker,
    )
    assert masked_no_inner == f"SELECT ?{MASK} FROM t WHERE name = '{{name}}'"
    assert pos_no_inner == [POSITION_IN_LITERAL]

    sql_inner = f'SELECT "{ghp}" FROM t'
    masked_inner, pos_inner = mask_sql(
        sql_inner,
        Dialect.POSTGRESQL,
        _spans(sql_inner, ("klmnopq", 0)),
        ("v",),
        masker,
    )
    assert masked_inner == "SELECT '…{v}…' FROM t"
    assert pos_inner == [POSITION_IN_LITERAL]


def test_double_quoted_identifier_index_matching_secret_start_is_not_a_literal() -> None:
    aws = "AKIA" + "IOSFODNN7EXAMPLE"
    masker = Masker(Exposure.FULL, mask_secrets=False)
    sql = f"SELECT \"{aws}\", 'a', 'b', 'c', 'd', 'e', 'f', \"created_at\" FROM t"
    masked, positions = mask_sql(
        sql,
        Dialect.POSTGRESQL,
        _spans(sql, ("created_at", 0)),
        ("sort",),
        masker,
    )
    assert masked == 'SELECT ?, ?, ?, ?, ?, ?, ?, "{sort}" FROM t'
    assert positions == [POSITION_OUTSIDE_LITERAL]


def test_key_value_secret_stays_masked_when_key_is_matched() -> None:
    masker = Masker(Exposure.FULL, mask_secrets=False)
    sql = "SELECT * FROM users WHERE password = my_very_secret_val"
    masked, positions = mask_sql(
        sql,
        Dialect.POSTGRESQL,
        _spans(sql, ("password", 0)),
        ("col",),
        masker,
    )
    assert masked == f"SELECT * FROM users WHERE {{col}} = {MASK}"
    assert positions == [POSITION_OUTSIDE_LITERAL]


def test_split_secrets_by_matched_value_render_as_one_mask() -> None:
    token = "tok_console_" + "secret987654"
    ghp = "gh" + "p_" + "abcdefghijklmnopqrstuvwxyz0123456789"
    jwt = ".".join(
        (
            "eyJ" + "hbGciOiJIUzI1NiJ9",
            "eyJ" + "zdWIiOiIxMjM0NTY3ODkwIn0",
            "dozjgNryP4J3jVmNHl0w5N_XgL0n3I9PlFUP0THsR8U",
        )
    )
    masker = Masker(Exposure.FULL, mask_secrets=False, token=token)

    cases = [
        (f"SELECT * FROM users WHERE tok = {token}", "console", f"SELECT * FROM users WHERE tok = {MASK}"),
        (f"SELECT {ghp} FROM t", "klmnopq", f"SELECT {MASK} FROM t"),
        (f"SELECT {jwt} FROM t", "NHl0w5N", f"SELECT {MASK} FROM t"),
    ]
    for sql, needle, expected in cases:
        masked, positions = mask_sql(sql, Dialect.POSTGRESQL, _spans(sql, (needle, 0)), ("n",), masker)
        assert masked == expected
        assert positions == [POSITION_OUTSIDE_LITERAL]


@pytest.mark.parametrize(
    "secret",
    [
        "tok_console_" + "secret987654",
        "_".join(("sk", "live", "1234567890abcdef12")),
        "AKIA" + "IOSFODNN7EXAMPLE",
    ],
)
def test_secret_straddling_max_scan_cut_is_masked(secret: str) -> None:
    token = "tok_console_" + "secret987654"
    masker = Masker(Exposure.FULL, mask_secrets=False, token=token)
    head = "SELECT 'alice' WHERE '"
    mid = "' = 'x' AND k = "
    pad_len = MAX_SCAN - len(head) - len(mid) - 10
    sql = f"{head}{'z' * pad_len}{mid}{secret} AND y = 1"
    idx = sql.index(secret)
    assert idx < MAX_SCAN
    assert idx + len(secret) > MAX_SCAN
    masked, positions = mask_sql(sql, Dialect.POSTGRESQL, _spans(sql, ("alice", 0)), ("name",), masker)
    assert masked == f"SELECT '{{name}}' WHERE ? = ? AND k = {MASK} …"
    assert positions == [POSITION_IN_LITERAL]


@pytest.mark.parametrize("dialect", [Dialect.MYSQL_FAMILY, Dialect.POSTGRESQL])
def test_name_secret_literal_ending_at_max_scan_does_not_raise_or_leak(dialect: Dialect) -> None:
    secret = "_".join(("sk", "live", "1234567890abcdef12"))
    masker = Masker(Exposure.FULL, mask_secrets=False)
    literal = f'bio="{secret}"'
    prefix = "SELECT " + ("x," * ((MAX_SCAN - 7 - len(literal)) // 2))
    pad = " " * (MAX_SCAN - len(prefix) - len(literal))
    sql = f"{prefix}{pad}{literal} FROM t"
    assert len(sql) > MAX_SCAN
    assert sql[:MAX_SCAN].endswith(literal)

    exc_text: str | None = None
    try:
        masked, _positions = mask_sql(sql, dialect, [], (), masker)
    except IndexError as exc:
        exc_text = f"{type(exc).__name__}: {exc}"
        masked = None
    assert exc_text is None
    assert masked is not None
    assert secret not in masked
    assert secret[:8] not in masked
    assert masked.endswith("…")


@pytest.mark.parametrize("dialect", [Dialect.MYSQL_FAMILY, Dialect.POSTGRESQL])
def test_name_secret_literal_straddling_max_scan_does_not_raise_or_leak(dialect: Dialect) -> None:
    secret = "_".join(("sk", "live", "1234567890abcdef12"))
    masker = Masker(Exposure.FULL, mask_secrets=False)
    literal = f'bio="{secret}123456"'
    prefix = "SELECT " + ("x," * ((MAX_SCAN - 7 - len(literal)) // 2))
    pad = " " * (MAX_SCAN - len(prefix) - len(literal) + 4)
    sql = f"{prefix}{pad}{literal} FROM t"
    assert len(sql) > MAX_SCAN
    assert sql.index(literal) < MAX_SCAN
    assert sql.index(literal) + len(literal) > MAX_SCAN

    exc_text: str | None = None
    try:
        masked, _positions = mask_sql(sql, dialect, [], (), masker)
    except IndexError as exc:
        exc_text = f"{type(exc).__name__}: {exc}"
        masked = None
    assert exc_text is None
    assert masked is not None
    assert secret not in masked
    assert secret[:8] not in masked
    assert masked.endswith("…")
