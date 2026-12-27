"""Statement text of the Oracle panel: no literal and no password in it, and no text at all where one could remain."""

from __future__ import annotations

import time

import pytest
from tests.masking import sql_corpus

from sharpit.engine.collectors.oracle import querytext
from sharpit.engine.collectors.oracle.querytext import oracle_query_text
from sharpit.engine.masking import Exposure, Masker

FULL = Masker(Exposure.FULL, True)
MASKED = Masker(Exposure.MASKED, True)
SHOWING = {"masked": MASKED, "full": FULL, "masking off": Masker(Exposure.MASKED, False)}
PASSWORD = "".join(["ti", "ger", "42"])
OTHER = "".join(["sc", "ott", "77"])


def shown(sql: str | None, masker: Masker = FULL, cut: bool = False) -> str | None:
    return oracle_query_text(masker, sql, Exposure.FULL if masker is FULL else Exposure.MASKED, cut)


# ---- ported ---------------------------------------------------------------------------------------------------------


# ported: OracleQueryTextTests.masksOracleAlternativeQuotedLiteralsAcrossAllBracketAndCustomDelimiters
@pytest.mark.parametrize(
    ("masker", "sql", "expected"),
    [
        (
            FULL,
            "select * from users where note = q'[it's my password: hunter2]' and tag = nq'{O'Brien 123}'",
            "select * from users where note = ? and tag = ?",
        ),
        (
            MASKED,
            "select * from users where a = Q'<secret>' and b = q'(token)' and c = q'!val!'",
            "select * from users where a = ? and b = ? and c = ?",
        ),
    ],
)
def test_alternative_quoting_is_one_literal_with_every_delimiter(masker: Masker, sql: str, expected: str) -> None:
    assert shown(sql, masker) == expected


# ported: OracleQueryTextTests.doesNotTreatBackslashAsSingleQuoteEscapeInOracleSql
def test_a_backslash_does_not_escape_a_quote() -> None:
    sql = "select * from files where dir = 'C:\\' and api_key = 'hunter2'"
    assert shown(sql) == "select * from files where dir = ? and api_key = ?"


# ported: OracleQueryTextTests.masksTruncatedSingleQuotedAlternativeQuotedDoubleQuotedAndCommentTails
@pytest.mark.parametrize(
    ("sql", "expected"),
    [
        ("select * from t where secret = 'unterminated_secret_value", "select * from t where secret = ?"),
        ("select * from t where secret = q'[unterminated_alt_secret", "select * from t where secret = ?"),
        ('alter user app identified by "Summer2026Secret', "alter user app identified by ?"),
        ("select /*+ opt_param('x','secret_hint_cut_at_1000", "select"),
    ],
)
def test_what_the_server_cut_is_hidden_to_its_end(sql: str, expected: str) -> None:
    assert shown(sql, cut=True) == expected


# ported: OracleQueryTextTests.masksIdentifiedByDoubleQuotedPasswordsWhileKeepingQuotedColumnNames
def test_a_quoted_password_is_hidden() -> None:
    assert shown('alter user scott identified by "TigerSecret99"') == "alter user scott identified by ?"


# ported: OracleQueryTextTests.masksIdentifiedByDoubleQuotedPasswordsWhileKeepingQuotedColumnNames
def test_quoted_names_are_shown() -> None:
    sql = 'select "firstName", emp# from "OrderItems" where id = 42'
    assert shown(sql, MASKED) == 'select "firstName", emp# from "OrderItems" where id = ?'


# ported: OracleQueryTextTests.foldsInListsStripsCommentsAndWithholdsTextInMetadataOnlyMode
def test_in_lists_are_folded_and_comments_are_left_out() -> None:
    sql = "/* comment */ select id from orders -- trailing\nwhere id in (10, 20, 30) and active = true"
    assert shown(sql, MASKED) == "select id from orders where id in (?) and active = ?"


# ported: OracleQueryTextTests.foldsInListsStripsCommentsAndWithholdsTextInMetadataOnlyMode
@pytest.mark.parametrize("masker", [Masker(Exposure.METADATA_ONLY, True), MASKED], ids=["same policy", "older policy"])
def test_metadata_only_shows_no_text(masker: Masker) -> None:
    assert oracle_query_text(masker, "select id from orders", Exposure.METADATA_ONLY, False) is None


# ---- passwords ------------------------------------------------------------------------------------------------------


@pytest.mark.parametrize("masker", SHOWING.values(), ids=SHOWING.keys())
@pytest.mark.parametrize(
    ("sql", "expected"),
    [
        ("alter user u identified by {p}", "alter user u identified by ?"),
        ("ALTER USER u IDENTIFIED  BY\n{p}", "ALTER USER u IDENTIFIED BY ?"),
        ("alter user u identified/**/by/* x */{p}", "alter user u identified by ?"),
        ('alter user u identified by /**/ "{p}"', "alter user u identified by ?"),
        ('alter user u identified by"{p}"', "alter user u identified by ?"),
        ("alter user u identified by {p} replace {q}", "alter user u identified by ?"),
        ('alter user u identified by "{p}" replace "{q}"', "alter user u identified by ?"),
        ("create user u identified by values 'S:{p};T:{q}'", "create user u identified by ?"),
        ("grant connect to a, b identified by {p}, {q}", "grant connect to a, b identified by ?"),
        ("set role r identified by {p}, s identified by {q}", "set role r identified by ?"),
        (
            "create database link l connect to u identified by {p} using 'db'",
            "create database link l connect to u identified by ?",
        ),
        (
            "create database link l authenticated by u identified by {p} connect to v identified by {q}",
            "create database link l authenticated by u identified by ?",
        ),
        (
            "administer key management export keys with secret {p} to 'f' identified by {q}",
            "administer key management ?",
        ),
        (
            "create pluggable database p using 'f' decrypt using {p}",
            "create pluggable database p using ? decrypt using ?",
        ),
    ],
)
def test_a_password_is_hidden_quoted_or_not(masker: Masker, sql: str, expected: str) -> None:
    assert shown(sql.format(p=PASSWORD, q=OTHER), masker) == expected


def test_a_quoted_run_after_by_is_hidden_as_in_bootui() -> None:
    assert shown('select a from t order by "createdAt", "b"') == 'select a from t order by ?, "b"'


@pytest.mark.parametrize(
    "sql",
    [
        "select replace(a, b, c) from t",
        "create or replace view v as select id from t",
        "select identified, by_whom from t",
        "alter table t modify (a encrypt using ? no salt)",
        "select t.true from t",
        "select a into :1 from t where b = :name and c = :2",
    ],
)
def test_ordinary_statements_are_shown_whole(sql: str) -> None:
    assert shown(sql) == sql


# ---- literals -------------------------------------------------------------------------------------------------------


@pytest.mark.parametrize("prefix", ["q", "Q", "nq", "nQ", "Nq", "NQ"])
@pytest.mark.parametrize("quotes", ["[]", "{}", "<>", "()", "!!", "||", "xx", '""', "''"])
def test_every_prefix_and_delimiter_of_alternative_quoting(prefix: str, quotes: str) -> None:
    literal = f"{prefix}'{quotes[0]}it's {PASSWORD} {quotes[1]}'"
    assert shown(f"select {literal}, a from t") == "select ?, a from t"


@pytest.mark.parametrize(
    ("literal", "expected"),
    [
        ("n'x'", "?"),
        ("'it''s'", "?"),
        ("42", "?"),
        ("4.2e-7f", "?"),
        (".12345", "?"),
        ("-7", "-?"),
        ("123abc", "?"),
        ("FALSE", "?"),
        ('"two words"', "?"),
        (f'"{"a" * 129}"', "?"),
        ("a" * 129, "?"),
        ("größe", "?"),
        ("json {'id':12345}", "json {?:?}"),
        ("json {'id' :12345}", "json {? :?}"),
        ("json {'id':1.5, 'on':true}", "json {?:?, ?:?}"),
        ('json {"id":12e5}', 'json {"id":?}'),
    ],
)
def test_a_value_is_hidden_in_every_spelling(literal: str, expected: str) -> None:
    assert shown(f"select {literal} from t") == f"select {expected} from t"


def test_a_line_comment_ends_at_a_windows_line_end() -> None:
    assert shown("select a -- it's\r\nfrom t") == "select a from t"


def test_a_connection_string_in_a_literal_does_not_move_the_quotes() -> None:
    """Taken out before the literals are read, ``a:b'||c@`` leaves an odd quote, and the next literal is shown."""
    assert shown(f"select 'x://a:b'||c@d, '{PASSWORD}' from t") == "select ?||c@d, ? from t"


# ---- no text --------------------------------------------------------------------------------------------------------


@pytest.mark.parametrize(
    "sql",
    [
        "select 'open",
        "select q'[open'",
        "select q'",
        'select "open',
        "select /* open",
        "select q' it's ' from t",
        "select 1q'[it's tiger 'x]' from t",
        "select a\u00a0b from t",
        "alter user u identified by\u3000 tiger",
        "select \u2018x\u2019 from t",
        "select u://a:b@c from t",
        "select jdbc:oracle:thin:u/p@h from t",
        "-- only a comment",
        "select a -- it's\r tiger from t",
        " \n ",
        None,
    ],
)
def test_a_text_that_was_not_understood_is_not_shown(sql: str | None) -> None:
    assert shown(sql) is None


@pytest.mark.parametrize("masker", SHOWING.values(), ids=SHOWING.keys())
def test_a_statement_with_sharpits_own_token_is_not_shown(masker: Masker) -> None:
    token = "-".join(["own", "console", "token"])
    own = Masker(Exposure.FULL if masker is FULL else Exposure.MASKED, True, token)
    assert shown(f"select {token} from t", own) is None


# ---- lengths --------------------------------------------------------------------------------------------------------


@pytest.mark.parametrize("opened", ["'", "q'[", '"', "/*"])
def test_a_text_cut_at_1000_characters_inside_a_literal_shows_none_of_it(opened: str) -> None:
    sql = f"select a from t where b = {opened}".ljust(1000, "s")
    assert shown(sql, cut=True) == ("select a from t where b =" if opened == "/*" else "select a from t where b = ?")


def test_only_the_first_1000_characters_are_read() -> None:
    """The quote that closes stands past them, so the literal counts as cut, and what follows it is not read."""
    assert shown(f"select '{'s' * 1000}', a from t") == "select ?"


def test_the_cut_to_400_characters_comes_last() -> None:
    """Cut first, the token of a known vendor is not recognised any more, and its beginning is shown."""
    token = "".join(["gh", "p_", "A1b2" * 9])
    assert token[:8] not in (shown(f"select {'a, ' * 126}{token} from t", MASKED) or token)


def test_a_shown_text_has_at_most_400_characters() -> None:
    assert len(shown("select " + "a, " * 300 + "b from t") or "") == 400


@pytest.mark.parametrize(
    "unit",
    ["'", '"', "/*", "/**/", "--", "q'[", "nq'", "in (?,", "in (1,2) ", "identified ", 'by "', "1e-", ".1", ":1", "a "],
    ids=repr,
)
def test_reading_a_hostile_text_takes_linear_time(unit: str) -> None:
    """512 KB read below the limit of 1,000 characters. Time that grows with the square would be minutes."""
    hostile = unit * (512 * 1024 // len(unit))
    started = time.perf_counter()
    text = querytext._scrub(hostile, True)
    assert time.perf_counter() - started < 10
    assert text != "stub"


# ---- fuzz -----------------------------------------------------------------------------------------------------------

SEED = 20261227


def test_a_random_secret_in_every_literal_position_is_never_shown() -> None:
    rows = sql_corpus.oracle_rows(SEED, 3000)
    wrong = [r for r in rows if shown(r.text, cut=r.shape == "cut") != r.expected]
    assert wrong[:3] == []


@pytest.mark.parametrize("masker", SHOWING.values(), ids=SHOWING.keys())
def test_no_part_of_a_random_secret_is_shown_under_any_exposure(masker: Masker) -> None:
    rows = sql_corpus.oracle_rows(SEED + 1, 1000)
    texts = [(r, shown(r.text, masker, r.shape == "cut") or "") for r in rows]
    assert [(r.text, text) for r, text in texts if any(m[:8] in text for m in r.markers)] == []
