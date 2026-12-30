"""Oracle connection strings hold ``user/password@`` with no ``//`` before it, which no URL rule reads.

The pass runs last, on text that is already masked, so it can hide more and never show more.
"""

from __future__ import annotations

import pytest

from sharpit.engine.masking import MASK, Exposure, Masker, is_secret_value
from sharpit.engine.sqltext import Dialect, mask_error, statement_text

MASKER = Masker(Exposure.MASKED, True)
HOST = "//db.internal:1521/FREEPDB1"
THIN = "jdbc:oracle:thin:"

# ported: CredentialRedactionTests.redactsOracleJdbcCredentialsWithoutDoubleSlashAuthority
PORTED = {
    "thin": (f"{THIN}scott/tiger@{HOST}", f"{THIN}{MASK}@{HOST}"),
    "quoted password": (f'{THIN}scott/"p@ssword"@db.internal:1521:XE', f"{THIN}{MASK}@db.internal:1521:XE"),
    "wrapped driver": ("jdbc:p6spy:oracle:oci:scott/tiger@tnsalias", f"jdbc:p6spy:oracle:oci:{MASK}@tnsalias"),
}
# derived: shapes BootUI's test does not hold
DERIVED = {
    "two quoted parts": (f'{THIN}"sc ott"/"ti ger"@h:1521:XE', f"{THIN}{MASK}@h:1521:XE"),
    "no user": (f"{THIN}/tiger@h", f"{THIN}{MASK}@h"),
    "upper case": ("JDBC:ORACLE:THIN:scott/tiger@h", f"JDBC:ORACLE:THIN:{MASK}@h"),
    "underscore in a wrapper": (
        "jdbc:aws_wrapper:oracle:thin:scott/tiger@h",
        f"jdbc:aws_wrapper:oracle:thin:{MASK}@h",
    ),
    "raw at signs": (f"{THIN}scott/p@ss@db", f"{THIN}{MASK}@db"),
    "escaped quotes": (f'{THIN}scott/\\"p@s s\\"@h:1521:XE', f"{THIN}{MASK}@h:1521:XE"),
    "SQLAlchemy driver": ("oracle+oracledb://scott/tiger@h:1521/s", f"oracle+oracledb://{MASK}@h:1521/s"),
    "SQLAlchemy dialect": ("oracle://scott/tiger@tnsalias", f"oracle://{MASK}@tnsalias"),
    "slash in a URL password": ("oracle://scott:ti/ger@h", f"oracle://{MASK}@h"),
    "quoted URL user": ('oracle://"sc ott"/tiger@h', f"oracle://{MASK}@h"),
    "escaped quoted URL user": ('oracle://\\"sc ott\\"/tiger@h', f"oracle://{MASK}@h"),
    "URL without a user": ("oracle:///tiger@h", f"oracle://{MASK}@h"),
    "URL proxy user in quotes": ('oracle://scott["pr oxy"]/tiger@h', f"oracle://{MASK}@h"),
    "both at signs": (f"{THIN}scott/ti@ger%40h", f"{THIN}{MASK}%40h"),
    "encoded at sign": (f"{THIN}scott/tiger%40h", f"{THIN}{MASK}%40h"),
    "proxy user in quotes": (f'{THIN}scott["pr oxy"]/tiger@h', f"{THIN}{MASK}@h"),
    "proxy user in single quotes": (f"{THIN}scott['proxy']/tiger@h", f"{THIN}{MASK}@h"),
    "four wrappers": ("jdbc:a:b:c:d:oracle:thin:scott/tiger@h", f"jdbc:a:b:c:d:oracle:thin:{MASK}@h"),
    "double quote inside a password": (f'{THIN}scott/ti"ger@h', f"{THIN}{MASK}@h"),
    "single quote inside a password": (f"{THIN}scott/p@ti'ger@h", f"{THIN}{MASK}@h"),
}
LOGINS = PORTED | DERIVED
NO_LOGIN = (
    f"{THIN}@{HOST}",  # ported: CredentialRedactionTests.redactsOracleJdbcCredentialsWithoutDoubleSlashAuthority
    f"{THIN}scott",
    f"{THIN}/@tnsalias",  # a wallet holds the login, and the URL names none
    "oracle+oracledb://h:1521/s",
    "an oracle: write to alice@example.com",
    f'{{"url":"{THIN}@db:1521/x","level":"error","email":"bob@example.com"}}',
    f'{{"url":"{THIN}/@tnsalias","email":"bob@example.com"}}',
    f'{{"url":"{THIN}scott","email":"bob@example.com"}}',
    f"{THIN}@{HOST}?owner=bob@example.com",
    f"{THIN}%40h/x?owner=bob%40example.com",
    f"{THIN}/%40tnsalias?owner=bob%40example.com",
    "oracle+oracledb://db/svc?a=b&who=a@b",
    "oracle://h:1521/s,bob@example.com",
    "oracle+oracledb:///@tnsalias",
    "oracle:///svc?who=a@b",
    "oracle://[::1]:1521/s,bob@example.com",
    f'{THIN}scott/"tiger\nmail "bob@example.com',
    f'{THIN}scott/"tiger\rmail "bob@example.com',
)
# what the connect-string form without a scheme shares its shape with
SAME_SHAPE = (
    "users/alice@example.com:8080/inbox",
    "deploy/git@github.com:22/org/repo",
    "library/redis@sha256:12345/layer",
    "mod/gin@v1.9.1:12/x",
    "pool/db@db.internal:5432/orders",
    "npm i @scope/name@1.2",
)


@pytest.mark.parametrize("shape", LOGINS)
def test_text_shows_the_host_and_hides_the_login(shape: str) -> None:
    raw, shown = LOGINS[shape]

    assert MASKER.mask_text(f"connect to {raw} failed") == f"connect to {shown} failed"


@pytest.mark.parametrize("shape", LOGINS)
def test_a_statement_hides_the_login(shape: str) -> None:
    raw, shown = LOGINS[shape]

    assert MASKER.mask_statement(f"-- {raw} x") == f"-- {shown} x"


@pytest.mark.parametrize("shape", LOGINS)
def test_a_configuration_value_with_a_login_is_masked(shape: str) -> None:
    assert MASKER.mask("url", LOGINS[shape][0]) == (MASK, True)


def test_the_hidden_span_is_the_login() -> None:
    assert MASKER.mask_spans(f"{THIN}scott/tiger@h") == [(len(THIN), len(THIN) + len("scott/tiger"))]


@pytest.mark.parametrize("text", NO_LOGIN + SAME_SHAPE)
def test_text_without_a_login_is_unchanged(text: str) -> None:
    assert MASKER.mask_text(text) == text


@pytest.mark.parametrize("value", NO_LOGIN + SAME_SHAPE)
def test_a_value_without_a_login_is_no_secret(value: str) -> None:
    assert not is_secret_value(value)


@pytest.mark.parametrize(
    ("text", "shown"),
    [
        (f"url={THIN}scott/tiger@h", f"url={THIN}{MASK}@h"),
        (f"see {THIN}scott/tiger@h?password=x", f"see {MASK}"),  # the word rule hides the whole word
        (f"{THIN}scott/tiger@//key-db:1521/X", f"{THIN}{MASK}@//key-db:{MASK}"),
    ],
)
def test_the_login_is_hidden_beside_what_another_rule_hides(text: str, shown: str) -> None:
    assert MASKER.mask_text(text) == shown


# the string that holds the login ends at its closing quote: what follows it is another value
@pytest.mark.parametrize(
    ("text", "shown"),
    [
        (
            f'{{"url":"{THIN}scott/tiger@db:1521/x","email":"bob@example.com"}}',
            f'{{"url":"{THIN}{MASK}@db:1521/x","email":"bob@example.com"}}',
        ),
        (
            f'{{\\"url\\":\\"{THIN}scott/tiger@h\\",\\"email\\":\\"bob@example.com\\"}}',
            f'{{\\"url\\":\\"{THIN}{MASK}@h\\",\\"email\\":\\"bob@example.com\\"}}',
        ),
        (f'{{"{THIN}scott/tiger@h":"bob@example.com"}}', f'{{"{THIN}{MASK}@h":"bob@example.com"}}'),
        (f'{{"a":{{"u":"{THIN}scott/tiger@h"}},"c@d":1}}', f'{{"a":{{"u":"{THIN}{MASK}@h"}},"c@d":1}}'),
        (f'[["{THIN}scott/tiger@h"],"c@d"]', f'[["{THIN}{MASK}@h"],"c@d"]'),
        (f"('{THIN}scott/tiger@h','c@d')", f"('{THIN}{MASK}@h','c@d')"),
        (f'"{THIN}scott/tiger@h" or "c@d"', f'"{THIN}{MASK}@h" or "c@d"'),
        (f'["{THIN}@h","{THIN}scott/tiger@h"]', f'["{THIN}@h","{THIN}{MASK}@h"]'),
        (f"oracle://h/s?u={THIN}scott/tiger@h", f"oracle://h/s?u={THIN}{MASK}@h"),
    ],
)
def test_the_login_ends_inside_its_own_string(text: str, shown: str) -> None:
    assert MASKER.mask_text(text) == shown


# another rule can hide the ``@`` with the text around it: what is left before that mask is still a login
@pytest.mark.parametrize(
    ("text", "shown"),
    [
        (f"{THIN}scott/pw=tiger@h", f"{THIN}{MASK}"),
        (f"{THIN}scott/tiger'{MASK}','a@b", f"{THIN}{MASK}','a@b"),
    ],
)
def test_a_login_whose_at_sign_another_rule_hid_is_hidden(text: str, shown: str) -> None:
    assert MASKER.mask_text(text) == shown


# guard: run before the pair rules, the login pass would take their key and show the rest of its value
@pytest.mark.parametrize(
    ("text", "value"),
    [
        (f'{{"url":"{THIN}a/b","password":"p@ss word"}}', "ss word"),
        (f"x {THIN}a/b;password=x,y@z w", "z w"),
        (f"a=/{THIN}u@h,token: x yy", "yy"),
    ],
)
def test_the_login_pass_takes_no_key_from_another_rule(text: str, value: str) -> None:
    assert value not in (MASKER.mask_text(text) or "")


# the usual ``user:password@`` form is a URL's, and an address with no login keeps its host
@pytest.mark.parametrize(
    ("text", "shown"),
    [
        (
            '{"url":"oracle+oracledb://scott:tiger@h/s","mail":"a@b.c"}',
            f'{{"url":"oracle+oracledb://{MASK}@h/s","mail":"a@b.c"}}',
        ),
        ("oracle://h:1521/s?x=a@b", "oracle://h:1521/s?x=a@b"),
    ],
)
def test_the_scheme_form_starts_at_a_user_and_a_slash(text: str, shown: str) -> None:
    assert MASKER.mask_text(text) == shown


# a statement is rendered from its hidden spans and masked again: hiding the login first would take ``key-db:`` with it
def test_a_statement_still_hides_what_the_name_after_a_login_hid() -> None:
    sql = "SELECT 1 /oracle://scott/tiger@key-db:1521:XE', ''password'=hunter2|'x'"

    assert "hunter2" not in (statement_text(MASKER, sql, Dialect.POSTGRESQL) or "")


def test_a_rendered_statement_hides_the_login() -> None:
    sql = f"SELECT 1 / {THIN}scott/tiger@h"

    assert "scott" not in (statement_text(MASKER, sql, Dialect.POSTGRESQL) or "")


def test_a_driver_error_hides_the_login() -> None:
    text = f"(oracledb.DatabaseError) ORA-01017 on {THIN}scott/tiger@h\n[SQL: SELECT 1]"

    assert mask_error(MASKER, text, Dialect.POSTGRESQL) == (
        f"(oracledb.DatabaseError) ORA-01017 on {THIN}{MASK}@h\n[SQL: SELECT ?]"
    )
