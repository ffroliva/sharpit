import time
from collections.abc import Callable
from typing import Any

import pytest

from sharpit.engine.masking import MASK, Exposure, Masker, is_secret_value, is_sensitive_key
from sharpit.engine.sqltext import Dialect, statement_text

M = Exposure.MASKED
FULL = Exposure.FULL
META = Exposure.METADATA_ONLY

JWT = "eyJhbGciOiJIUzI1NiJ9.eyJzdWIiOiIxMjM0NTY3ODkwIn0.dozjgNryP4J3jVmNHl0w5N_XgL0n3I9PlFUP0THsR8U"


# ---- SecretValueDetector -------------------------------------------------------------------------------------------
# ported: SecretValueDetectorTests.detectsUrlUserinfoCredentials / detectsUrlQueryParameterCredentials /
# detectsJwtTokens / detectsAwsAccessKeys / detectsPemPrivateKeys
@pytest.mark.parametrize(
    "value",
    [
        "jdbc:postgresql://alice:s3cret@db:5432/app",
        "https://user:pass@example.com/path",
        "jdbc:mysql://db/app?user=alice&password=s3cret",
        "https://api.example.com/v1?api_key=abcdef",
        "https://idp.example.com/cb?access_token=abc123",
        "https://idp.example.com/cb?refresh_token=abc123",
        "https://app.example.com/?client_secret=abc123",
        JWT,
        "AKIAIOSFODNN7EXAMPLE",
        "ASIAIOSFODNN7EXAMPLE",
        "-----BEGIN RSA PRIVATE KEY-----\nMIIE...\n-----END",
    ],
)
def test_secret_values_detected(value: str) -> None:
    assert is_secret_value(value)


# ported: SecretValueDetectorTests.ignoresBenignQueryParameters / ignoresBenignValues
@pytest.mark.parametrize(
    "value",
    [
        "https://example.com/?token_type=Bearer",
        "https://example.com/?section=secret-garden",
        "jdbc:postgresql://db:5432/app",
        "https://example.com/path?user=alice",
        "checkout-service",
        "8080",
        "",
        "   ",
    ],
)
def test_benign_values_not_detected(value: str) -> None:
    assert not is_secret_value(value)


# sharpit widening (Task P1): DSN userinfo with no password and connection-string credential segments
@pytest.mark.parametrize(
    "value",
    [
        "https://abc123def456@o1.ingest.sentry.io/1",
        "amqp://guestkey@broker:5672/vhost",
        "Server=db;Database=app;User Id=sa;Password=Pa55;",
        "Server=db;Uid=sa;Pwd=Pa55",
        "password=Pa55;Server=db",
        "DefaultEndpointsProtocol=https;AccountName=acct;AccountKey=abc==;EndpointSuffix=core.windows.net",
        "Endpoint=sb://ns.servicebus.windows.net/;SharedAccessKeyName=Root;SharedAccessKey=abc=",
        "Server=db; PASSWORD = Pa55",
    ],
)
def test_widened_secret_values_detected(value: str) -> None:
    assert is_secret_value(value)
    assert Masker(M, True).mask("APP_CONNECTION", value) == (MASK, True)


@pytest.mark.parametrize(
    "value", ["https://example.com/a@b", "user@example.com", "Server=db;Database=app;", "PasswordPolicy=strict"]
)
def test_widened_patterns_leave_benign_values(value: str) -> None:
    assert not is_secret_value(value)


VENDOR_PREFIXES = (
    "sk_live_",
    "sk_test_",
    "rk_live_",
    "pk_live_",
    "ghp_",
    "gho_",
    "ghs_",
    "ghu_",
    "github_pat_",
    "glpat-",
    "xoxb-",
    "xoxp-",
    "xoxa-",
    "AIza",
    "sk-ant-",
    "sk-proj-",
)


# sharpit widening (0.3.0 spec §9 A4): vendor token prefixes
@pytest.mark.parametrize(
    "value",
    [f"{prefix}0123456789abcdefABCDEF-_" for prefix in VENDOR_PREFIXES],
)
def test_vendor_prefix_is_secret(value: str) -> None:
    """A4: Vendor token prefixes in secret values."""
    assert is_secret_value(value)


@pytest.mark.parametrize(
    "value",
    [f"{prefix}{'a' * 15}" for prefix in VENDOR_PREFIXES],
)
def test_vendor_prefix_needs_16_token_chars(value: str) -> None:
    """A4: Vendor token prefix needs at least 16 token characters."""
    assert not is_secret_value(value)


@pytest.mark.parametrize("value", ["task_live_report", "mask-ant-farm"])
def test_prefix_inside_a_word_is_not_secret(value: str) -> None:
    """A4: Vendor token prefix inside a word is not secret."""
    assert not is_secret_value(value)


# ---- KeywordPatternMasker (no upstream oracle) ---------------------------------------------------------------------
# derived: KeywordPatternMasker (one case per DEFAULT_KEY_PATTERNS entry)
@pytest.mark.parametrize(
    "pattern",
    [
        "password", "passwd", "passphrase", "pwd", "secret", "token", "key", "credential", "credentials",
        "private", "apikey", "api-key", "client-secret", "client_secret", "auth", "authorization",
        "session-id", "session_id",
    ],
)  # fmt: skip
def test_default_key_patterns(pattern: str) -> None:
    assert is_sensitive_key(pattern)
    assert is_sensitive_key(f"my.app.{pattern.upper()}.value")  # case-insensitive substring


# derived: SensitiveNames.SENSITIVE_HEADER_NAMES of BootUI 2.8.0, the two names no keyword covers
ASSESSMENT_NAMES = [
    "X-BootUI-Assessment-Id",
    "X-BootUI-Pentest-Self",
    "x_bootui_assessment_id",
    "x_bootui_pentest_self",
]
RUN_VALUE = "run-41c9"


@pytest.mark.parametrize("name", ASSESSMENT_NAMES)
def test_an_assessment_header_is_masked(name: str) -> None:
    assert Masker(M, True).mask_header(name, [RUN_VALUE]) == ([MASK], True)


@pytest.mark.parametrize("name", ASSESSMENT_NAMES)
def test_an_assessment_name_hides_its_value_in_text(name: str) -> None:
    assert Masker(M, True).mask_text(f"{name}: {RUN_VALUE}") == f"{name}: {MASK}"


@pytest.mark.parametrize("name", ASSESSMENT_NAMES)
def test_an_assessment_name_hides_its_value_in_a_statement(name: str) -> None:
    assert Masker(M, True).mask_statement(f"{name}: {RUN_VALUE} x") == f"{name}: {MASK} x"


@pytest.mark.parametrize("name", ASSESSMENT_NAMES)
def test_an_assessment_name_hides_its_value_in_a_query(name: str) -> None:
    assert Masker(M, True).mask_query(f"{name}={RUN_VALUE}&page=2") == f"{name}={MASK}&page=2"


@pytest.mark.parametrize(
    "text", ['"{}": "run-41c9"', "{}=run-41c9&page=2", '{{\\"{}\\": \\"run-41c9\\"}}', "a\n{}:run-41c9"]
)
@pytest.mark.parametrize("name", ASSESSMENT_NAMES)
def test_an_assessment_name_hides_its_value_however_it_is_written(name: str, text: str) -> None:
    assert RUN_VALUE not in (Masker(M, True).mask_text(text.format(name)) or "")


# guard: as a key of the pair rules, the name would hide the scheme or a nested key and show the credential after it
@pytest.mark.parametrize("mask", [Masker(M, True).mask_text, Masker(M, True).mask_statement])
@pytest.mark.parametrize("name", ASSESSMENT_NAMES)
@pytest.mark.parametrize("text", ['"{}": Bearer hunter2', "{}:Token hunter2x9"])
def test_an_assessment_name_uncovers_no_credential(mask: Callable[[str], str | None], name: str, text: str) -> None:
    assert "hunter2" not in (mask(text.format(name)) or "")


@pytest.mark.parametrize("name", ASSESSMENT_NAMES)
def test_an_assessment_name_takes_no_key_from_the_next_line(name: str) -> None:
    assert "hunter2" not in (Masker(M, True).mask_text(f"{name}: a:PWD=\nhunter2") or "")


@pytest.mark.parametrize("name", ["assessment_id", "assessment-id", "pentest_self", "X-Attack-Id", "X-BootUI-Version"])
def test_an_ordinary_name_beside_the_assessment_names_is_shown(name: str) -> None:
    assert Masker(M, True).mask_header(name, [RUN_VALUE]) == ([RUN_VALUE], False)


# sharpit widening: the Nexus IQ user name may be the user code of a user token, which is half of a credential
NEXUS_IQ_USER_NAMES = [
    "SHARPIT_VULNERABILITIES_NEXUS_IQ_USERNAME",
    "sharpit_vulnerabilities_nexus_iq_username",
    "sharpit.vulnerabilities.nexus-iq.username",
    "sharpit-vulnerabilities-nexus-iq-username",
    "sharpitVulnerabilitiesNexusIqUsername",
    "bootui.vulnerabilities.nexus-iq.username",
    "BOOTUI_VULNERABILITIES_NEXUS_IQ_USERNAME",
    "vulnerabilities_nexus_iq_username",
    "vulnerabilitiesNexusIqUsername",
]
USER_CODE = "Kx41 c9,z"


@pytest.mark.parametrize("name", NEXUS_IQ_USER_NAMES)
def test_the_nexus_iq_user_name_is_masked(name: str) -> None:
    masker = Masker(M, True)
    assert masker.mask(name, USER_CODE) == (MASK, True)
    assert masker.mask_header(name, [USER_CODE]) == ([MASK], True)
    assert masker.mask_query(f"{name}=Kx41c9&page=2") == f"{name}={MASK}&page=2"


@pytest.mark.parametrize("name", NEXUS_IQ_USER_NAMES)
@pytest.mark.parametrize(
    "text",
    ["{}={}", "a\n{}: {}\nb", '{{"{}": "{}"}}', "{{'{}': '{}'}}", '{{\\"{}\\": \\"{}\\"}}', "env {} = {}", "{}:\n  {}"],
)
def test_the_nexus_iq_user_name_is_masked_in_text(text: str, name: str) -> None:
    for mask in (Masker(M, True).mask_text, Masker(M, True).mask_statement):
        shown = mask(text.format(name, USER_CODE)) or ""
        assert name in shown
        assert [part for part in ("Kx41", "c9", "z") if part in shown.replace(name, "")] == []


@pytest.mark.parametrize("name", NEXUS_IQ_USER_NAMES)
@pytest.mark.parametrize("text", ['"{}": Bearer hunter2', "{}:Token hunter2x9", "{}: a:PWD=\nhunter2"])
def test_the_nexus_iq_user_name_uncovers_no_credential(text: str, name: str) -> None:
    for mask in (Masker(M, True).mask_text, Masker(M, True).mask_statement):
        if "\n" not in text or mask.__name__ == "mask_text":
            assert "hunter2" not in (mask(text.format(name)) or "")


@pytest.mark.parametrize("name", NEXUS_IQ_USER_NAMES)
def test_the_nexus_iq_user_name_is_shown_when_nothing_is_masked(name: str) -> None:
    for masker in (Masker(FULL, True), Masker(M, False)):
        assert masker.mask(name, USER_CODE) == (USER_CODE, False)
        assert masker.mask_text(f"{name}={USER_CODE}") == f"{name}={USER_CODE}"


# guard: the rule is for this one name. A user name is otherwise shown, as in BootUI
@pytest.mark.parametrize(
    "name",
    [
        "DB_USERNAME",
        "USERNAME",
        "spring.datasource.username",
        "NEXUS_IQ_USERNAME",
        "NEXUS_USERNAME",
        "SHARPIT_VULNERABILITIES_USERNAME",
        "SHARPIT_VULNERABILITIES_NEXUS_IQ_BASE_URI",
        "SHARPIT_VULNERABILITIES_NEXUS_IQ_USERNAMES",
        "SHARPIT_VULNERABILITIES_NEXUS_IQ_USERNAME_HINT",
        "MY_SHARPIT_VULNERABILITIES_NEXUS_IQ_USERNAME",
        "other.vulnerabilities.nexus-iq.username",
    ],
)
def test_another_user_name_is_shown(name: str) -> None:
    masker = Masker(M, True)
    assert masker.mask(name, "reader") == ("reader", False)
    assert masker.mask_text(f"{name}=reader") == f"{name}=reader"
    assert masker.mask_statement(f"{name}: reader") == f"{name}: reader"


# derived: KeywordPatternMasker.isSecret (blank and non-matching branches)
@pytest.mark.parametrize("name", ["", "   ", "server.port", "spring.application.name"])
def test_non_sensitive_keys(name: str) -> None:
    assert not is_sensitive_key(name)


# sharpit widening (Task P1): ``pass`` as a whole name segment, so DB_PASS and PASS mask but bypass/compass do not
@pytest.mark.parametrize("name", ["PASS", "DB_PASS", "SMTP_PASS", "pass.word.file", "redis-pass", "APP_PASS_FILE"])
def test_pass_segment_is_sensitive(name: str) -> None:
    assert is_sensitive_key(name)


@pytest.mark.parametrize("name", ["CACHE_BYPASS", "COMPASS_HEADING", "PASSENGER_COUNT", "app.passthrough"])
def test_pass_inside_a_word_is_not_sensitive(name: str) -> None:
    assert not is_sensitive_key(name)


# sharpit widening (owner ruling 2026-11-08, F): ``pw`` is a whole name segment too, as ``pass`` is
@pytest.mark.parametrize("name", ["pw", "PW", "user_pw", "pw.hash", "smtp-pw"])
def test_pw_segment_is_sensitive(name: str) -> None:
    assert is_sensitive_key(name)


@pytest.mark.parametrize("name", ["PWM_DUTY", "app.pwr", "npw", "upward"])
def test_pw_inside_a_word_is_not_sensitive(name: str) -> None:
    assert not is_sensitive_key(name)


# sharpit widening (owner ruling 2026-11-08, F): each short name hides its value by the name rule, on text and SQL
@pytest.mark.parametrize("name", ["pw", "pwd", "passwd", "pass"])
@pytest.mark.parametrize("dialect", [Dialect.POSTGRESQL, Dialect.MYSQL_FAMILY, Dialect.SQLITE])
def test_a_short_password_name_hides_its_value(name: str, dialect: Dialect) -> None:
    masker = Masker(M, True)
    shown = statement_text(masker, f"SELECT * FROM t WHERE {name} = hunter2", dialect)
    assert shown is not None
    assert "hunter2" not in shown
    assert "hunter2" not in (masker.mask_text(f"login failed {name}=hunter2") or "")


def test_a_name_that_holds_pass_keeps_its_name() -> None:
    shown = statement_text(Masker(M, True), "SELECT * FROM t WHERE passenger = 'x'", Dialect.POSTGRESQL)
    assert shown == "SELECT * FROM t WHERE passenger = ?"


# derived: KeywordPatternMasker.shouldMask (name branch, value branch, neither, null value)
def test_should_mask_branches() -> None:
    m = Masker(M, True)
    assert m.mask("db.password", "plain") == (MASK, True)
    assert m.mask("db.url", "jdbc:postgresql://u:p@h/db") == (MASK, True)
    assert m.mask("server.port", "8080") == ("8080", False)
    assert m.mask("server.port", 8080) == (8080, False)
    assert m.mask("db.password", None) == (None, False)


# derived: KeywordPatternMasker.mask with mask_secrets=False
def test_mask_secrets_off_shows_values() -> None:
    assert Masker(M, False).mask("db.password", "plain") == ("plain", False)


def test_cache_key_prefix_masked_by_design() -> None:
    assert is_sensitive_key("cache.key-prefix")
    assert Masker(M, True).mask("cache.key-prefix", "app:") == (MASK, True)


class _Secret:
    def get_secret_value(self) -> str:
        return "hunter2"


def test_secretstr_always_masked() -> None:
    assert Masker(M, True).mask("harmless.name", _Secret()) == (MASK, True)
    assert Masker(M, False).mask("harmless.name", _Secret()) == (MASK, True)
    assert Masker(FULL, True).mask("harmless.name", _Secret())[1] is False


def test_metadata_only_hides_value() -> None:
    assert Masker(META, True).mask("server.port", "8080") == (None, False)
    assert Masker(META, True).mask("db.password", "x") == (None, False)


def test_own_token_never_shown() -> None:
    # sharpit's own token is masked by value whatever the mask setting or exposure (it would hand the console away)
    token = "tok-3f9a"
    for masker in (Masker(M, False, token), Masker(FULL, True, token), Masker(M, True, token)):
        assert masker.mask("SHARPIT_AUTHENTICATION_TOKEN", token) == (MASK, True)
        assert masker.mask("HARMLESS_COPY", token) == (MASK, True)
    assert Masker(META, True, token).mask("SHARPIT_AUTHENTICATION_TOKEN", token) == (None, False)
    assert Masker(M, False, token).mask("OTHER", "plain") == ("plain", False)


def test_own_token_masked_when_padded_or_embedded() -> None:
    # the configured token may carry whitespace; a copy of it can sit inside a URL or a padded value
    for configured in ("tok-3f9a", "  tok-3f9a\n"):
        for masker in (Masker(M, False, configured), Masker(FULL, True, configured)):
            assert masker.mask("PADDED", " tok-3f9a ") == (MASK, True)
            assert masker.mask("CALLBACK", "https://ci.example/hook?token=tok-3f9a&x=1") == (MASK, True)
            assert masker.mask("OTHER", "tok-3f9") == ("tok-3f9", False)
    assert Masker(M, False, "   ").mask("OTHER", "plain") == ("plain", False)  # a blank token masks nothing


def test_full_returns_raw() -> None:
    assert Masker(FULL, True).mask("db.password", "plain") == ("plain", False)


def test_non_string_value_untouched() -> None:
    value: Any = 8080
    assert Masker(M, True).mask("port", value) == (8080, False)


def test_empty_user_url_password_is_secret() -> None:
    # sharpit widening of SecretValueDetector: an empty user still carries a password (redis://:pw@host)
    assert is_secret_value("redis://:pw@host:6379/0")
    assert Masker(M, True).mask("APP_CACHE", "redis://:redispw@localhost:6379/0") == (MASK, True)


# ---- 0.2.0 text, path and header masking (spec §11) ---------------------------------------------------------------
@pytest.mark.parametrize(
    ("text", "expected"),
    [
        ("login failed password=hunter2 for bob", "login failed password=******"),
        ("db.password: hunter2", "db.password: ******"),
        ("Authorization: Bearer abc.def", "Authorization: ******"),
        ('{"token": "abc", "user": "bob"}', '{"token": "******"'),
        ("connect to postgres://u:p@h/db failed", "connect to postgres://******@h/db failed"),
        ("redis://:pw@cache:6379/0", "redis://******@cache:6379/0"),
        (f"user sent {JWT} twice", f"user sent {MASK} twice"),
        (f'token was "{JWT}".', f'token was "{MASK}".'),
        (
            f'127.0.0.1:5000 - "GET /reset/{JWT} HTTP/1.1" 200 OK',
            f'127.0.0.1:5000 - "GET /reset/{MASK} HTTP/1.1" 200 OK',
        ),
        (
            "(sqlite3.IntegrityError) UNIQUE failed\n[SQL: INSERT INTO u VALUES (?, ?)]\n[parameters: ('bob', 'x')]\n"
            "(Background on this error at: https://sqlalche.me/e/20/gkpj)",
            "(sqlite3.IntegrityError) UNIQUE failed\n[SQL: INSERT INTO u VALUES (?, ?)]\n[parameters: ******]\n"
            "(Background on this error at: https://sqlalche.me/e/20/gkpj)",
        ),
        ("[parameters: [('a', 1), ('b', 2)]]", "[parameters: ******]"),
        ("GET /owners/42 HTTP/1.1 200", "GET /owners/42 HTTP/1.1 200"),
        ("plain words only", "plain words only"),
        # Python dict reprs and non-string JSON values (review r0)
        ("{'password': 'hunter2', 'user': 'bob'}", "{'password': '******'"),
        ("kwargs={'api_key': 'sk-live-abcdef123456'}", "kwargs={'api_key': '******'"),
        ('{"password": 12345, "user": "bob"}', '{"password": "******"'),
        ("{'secret': None}", "{'secret': '******'"),
        ("secret: [1, 2]", "secret: ******"),
        ("[parameters: ('bob', 'secret')", "[parameters: ******]"),
        ("Cookie: session=abc123; theme=dark", "Cookie: ******"),
    ],
)
def test_mask_text_corpus(text: str, expected: str) -> None:
    assert Masker(M, True).mask_text(text) == expected


HEX_TOKEN = "0123456789abcdef" * 2
VENDOR_TOKEN = "sk-" + "abc123" * 4
OPAQUE_TOKEN = "AAAA" * 8
BASIC_CREDENTIALS = "dXNlcjpw" + "YXNzd29yZA=="


@pytest.mark.parametrize(
    ("scheme", "credential"),
    [
        ("Bearer", HEX_TOKEN),
        ("Bearer", VENDOR_TOKEN),
        ("Bearer", OPAQUE_TOKEN),
        ("Basic", BASIC_CREDENTIALS),
        ("Token", HEX_TOKEN),
    ],
    ids=["bearer-hex", "bearer-vendor", "bearer-opaque", "basic", "token"],
)
def test_mask_text_masks_any_auth_scheme_credential(scheme: str, credential: str) -> None:
    masked = Masker(M, True).mask_text(f"sent {scheme} {credential} upstream")
    assert masked == f"sent {scheme} {MASK} upstream"


def test_mask_text_auth_scheme_is_linear() -> None:
    assert Masker(M, True).mask_text("Bearer " * 20_000 + " " * 20_000)


def test_mask_text_scheme_word_inside_a_longer_word_is_kept() -> None:
    assert Masker(M, True).mask_text("MyToken value") == "MyToken value"


def test_mask_text_json_is_masked_from_the_first_sensitive_key() -> None:
    masked = Masker(M, True).mask_text('{"token": "abc", "nested": {"password": "p w"}, "n": 1}')
    assert masked == f'{{"token": "{MASK}"'


def test_mask_text_json_non_string_value_is_masked_from_the_first_sensitive_key() -> None:
    masked = Masker(M, True).mask_text('{"password": 12345, "pin_token": true, "api_keys": [1, 2], "n": null}')
    assert masked == f'{{"password": "{MASK}"'


def test_mask_text_parameters_kept_when_capture_on() -> None:
    masker = Masker(M, True, capture_parameters=True)
    assert masker.mask_text("[parameters: ('bob', 'x')]") == "[parameters: ('bob', 'x')]"
    assert masker.mask_text(f"[parameters: ('bob', '{JWT}')]") == f"[parameters: ('bob', '{MASK}')]"


def test_mask_text_parameters_dropped_even_when_mask_secrets_off() -> None:
    assert Masker(M, False).mask_text("[parameters: ('bob',)] password=x") == "[parameters: ******] password=x"


def test_mask_text_none() -> None:
    assert Masker(M, True).mask_text(None) is None


def test_mask_text_metadata_only_none() -> None:
    assert Masker(META, True).mask_text("hello password=x") is None


def test_mask_text_metadata_only_drops_parameters_even_when_capture_on() -> None:
    masker = Masker(META, True, capture_parameters=True)
    assert masker.capture_parameters is False
    assert masker.mask_text("[parameters: ('bob', 'x')]") is None


def test_mask_text_full_unchanged() -> None:
    text = f"password=hunter2 {JWT} [parameters: ('bob',)] postgres://u:p@h/db"
    assert Masker(FULL, True).mask_text(text) == text


def test_mask_text_masks_own_token() -> None:
    token = "tok-3f9a"
    for masker in (Masker(M, True, token), Masker(M, False, token), Masker(FULL, True, token)):
        assert masker.mask_text(f"GET /sharpit?x={token}&y=1 sent tok-3f9a") == f"GET /sharpit?x={MASK}&y=1 sent {MASK}"


def test_mask_path_jwt_segment() -> None:
    masker = Masker(M, True)
    assert masker.mask_path(f"/reset/{JWT}/confirm") == f"/reset/{MASK}/confirm"
    assert masker.mask_path("/owners/42/pets") == "/owners/42/pets"
    assert masker.mask_path("/") == "/"
    assert Masker(FULL, True).mask_path(f"/reset/{JWT}") == f"/reset/{JWT}"
    assert Masker(M, True, "tok-3f9a").mask_path("/hook/tok-3f9a") == f"/hook/{MASK}"


def test_mask_header_by_name_and_value() -> None:
    masker = Masker(M, True)
    for name in ("Authorization", "proxy-authorization", "Cookie", "Set-Cookie", "X-API-Key", "x-csrf-token"):
        assert masker.mask_header(name, ["v1", "v2"]) == ([MASK, MASK], True), name
    assert masker.mask_header("x-forwarded-for", [JWT, "1.2.3.4"]) == ([MASK, "1.2.3.4"], True)
    assert masker.mask_header("accept", ["text/html"]) == (["text/html"], False)
    assert Masker(META, True).mask_header("accept", ["text/html"]) == ([], False)
    assert Masker(FULL, True).mask_header("cookie", ["a=b"]) == (["a=b"], False)
    assert Masker(FULL, True, "tok-3f9a").mask_header("authorization", ["Bearer tok-3f9a"]) == ([MASK], True)


def test_vendor_regex_skipped_without_a_prefix(monkeypatch: pytest.MonkeyPatch) -> None:
    from sharpit.engine import masking

    searched: list[str] = []

    class Spy:
        def search(self, value: str) -> None:
            searched.append(value)

    monkeypatch.setattr(masking, "_VENDOR_TOKEN", Spy())
    assert not is_secret_value("an ordinary word")
    assert searched == []


# derived: release council probe p2_mask.py: HTTP auth schemes are case-insensitive, the rule was not
@pytest.mark.parametrize(
    "text",
    [
        "bearer abc123def",
        "BEARER abc123def",
        "bEaReR abc",
        f"basic {BASIC_CREDENTIALS}",
        f"BASIC {BASIC_CREDENTIALS}",
    ],
)
def test_mask_text_scheme_credential_survives_in_no_case(text: str) -> None:
    assert Masker(M, True).mask_text(text) == f"{text.split()[0]} {MASK}"


@pytest.mark.parametrize("scheme", ["bearer", "basic", "digest", "token", "Token", "BEARER"])
@pytest.mark.parametrize("key", ["Authorization", "authorization", "Proxy-Authorization"])
def test_mask_text_authorization_value_masks_whole(key: str, scheme: str) -> None:
    masked = Masker(M, True).mask_text(f"{key}: {scheme} expired")
    assert masked == f"{key}: {MASK}"


def test_mask_text_authorization_inside_a_quoted_command_keeps_no_credential() -> None:
    masked = Masker(M, True).mask_text("curl -H 'Authorization: bearer abc'")
    assert masked == f"curl -H 'Authorization: {MASK}"


@pytest.mark.parametrize(
    "credential",
    ["abc123def", "abc123", "0123456789abcdef", "a+b/c==", "AbCdEfGhIj", "abcdefghijklmnopqrstuvwxyz", HEX_TOKEN],
)
@pytest.mark.parametrize("scheme", ["Token", "token", "TOKEN"])
def test_mask_text_token_scheme_masks_a_credential_shape(scheme: str, credential: str) -> None:
    masked = Masker(M, True).mask_text(f"sent {scheme} {credential} upstream")
    assert masked == f"sent {scheme} {MASK} upstream"


@pytest.mark.parametrize(
    "text",
    [
        "Token expired",
        "token expired.",
        "Token is invalid",
        "the Token, then",
        "SELECT * FROM Token WHERE id = ?",
        "SELECT * FROM token JOIN users",
        "UPDATE Token SET used",
        "Token ?",
    ],
)
def test_mask_text_token_keeps_ordinary_words(text: str) -> None:
    assert Masker(M, True).mask_text(text) == text


def test_mask_text_word_after_token_does_not_hide_the_next_credential() -> None:
    assert Masker(M, True).mask_text("Token Token abc123def") == f"Token Token {MASK}"


def test_mask_text_token_between_runs_of_spaces_stays_linear() -> None:
    assert Masker(M, True).mask_text("token" + " " * 200_000 + "expired") == "token" + " " * 200_000 + "expired"


# derived: review of this fix: the suite caught ``token = '...'``, an operator taken for the credential
@pytest.mark.parametrize("text", ["WHERE token >= 5", "Token -> next", "sent token ... upstream"])
def test_mask_text_token_keeps_an_operator(text: str) -> None:
    assert Masker(M, True).mask_text(text) == text


# derived: release council probe p8_uncapped.py: ``\S+`` took the word ``token`` for the credential
@pytest.mark.parametrize(
    ("text", "expected"),
    [
        ("Invalid bearer token abc123def", f"Invalid bearer token {MASK}"),
        ("rejected Bearer Token s3cr3tvalue", f"rejected Bearer Token {MASK}"),
        ("rejected BEARER TOKEN s3cr3tvalue", f"rejected BEARER TOKEN {MASK}"),
        ("sent basic token abc123def", f"sent basic token {MASK}"),
    ],
)
def test_mask_text_credential_after_bearer_token_is_masked(text: str, expected: str) -> None:
    assert Masker(M, True).mask_text(text) == expected


# derived: review of the fix above: the key's value stopped at ``Token``, so the credential followed the mask
@pytest.mark.parametrize("scheme", ["Bearer Token", "bearer token", "Basic Token", "Digest Token"])
def test_mask_text_authorization_value_with_a_token_word_masks_whole(scheme: str) -> None:
    assert Masker(M, True).mask_text(f"Authorization: {scheme} abc123def") == f"Authorization: {MASK}"


# decided: round 4: telling English from a credential after a scheme was the leak, so the next word is masked
@pytest.mark.parametrize(
    ("text", "expected"),
    [
        ("Bearer qsecretvalue", f"Bearer {MASK}"),
        ("basic auth failed for hunter2x", f"basic {MASK} failed for hunter2x"),
        ("Basic auth failed", f"Basic {MASK} failed"),
        ("bearer expired", f"bearer {MASK}"),
        ("Bearer expired.", f"Bearer {MASK}"),
        ("bearer token expired", f"bearer token {MASK}"),
        ("Bearer Token expired", f"Bearer Token {MASK}"),
        ("SELECT basic FROM t", f"SELECT basic {MASK} t"),
        ("SELECT bearer FROM t", f"SELECT bearer {MASK} t"),
    ],
)
def test_mask_text_scheme_masks_the_next_word(text: str, expected: str) -> None:
    assert Masker(M, True).mask_text(text) == expected


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        ("BEARER expired", f"BEARER {MASK}"),
        ("BASIC expired", f"BASIC {MASK}"),
        ("bEaReR expired", f"bEaReR {MASK}"),
        ("Authorization: Bearer expired", f"Authorization: {MASK}"),
        ("Authorization: Basic expired", f"Authorization: {MASK}"),
        (f"Basic {BASIC_CREDENTIALS}", f"Basic {MASK}"),
        ("bearer abc123def", f"bearer {MASK}"),
    ],
)
def test_mask_text_scheme_guard_leaves_no_credential(text: str, expected: str) -> None:
    assert Masker(M, True).mask_text(text) == expected


# derived: release council probe p2_redos.py: a quadratic regex holds the GIL, so the host freezes on one masked line.
# ReDoS is a wall-clock defect: each size takes seconds on the quadratic pattern, within the 60 s test timeout
@pytest.mark.parametrize(
    "text",
    [
        pytest.param("token " + '"' * 16_000 + "1", id="token-quotes"),
        pytest.param(")" * 16_000 + "a", id="token-edges-suffix"),
        pytest.param(".)" * 8_000 + "a", id="token-edges-mixed"),
        pytest.param("eyJ" * 66_000, id="jwt-prefix-run"),
        pytest.param("=" + "BEGIN" * 40_000, id="pem-prefix-run"),
        pytest.param("k=[ " * 16_000, id="pair-unclosed-bracket"),
        pytest.param("k=( " * 16_000, id="pair-unclosed-paren"),
        pytest.param('"k":[ ' * 11_000, id="quoted-pair-unclosed-bracket"),
        pytest.param('"k":( ' * 11_000, id="quoted-pair-unclosed-paren"),
    ],
)
def test_mask_text_stays_fast_on_a_pathological_input(text: str) -> None:
    started = time.process_time()
    Masker(M, True).mask_text(text)
    assert time.process_time() - started < 1


# derived: the same audit: the fix must not lose a credential the shipped patterns found
@pytest.mark.parametrize(
    "text",
    [
        pytest.param(f"x-{JWT}", id="jwt-glued-to-a-word"),
        pytest.param(f"(jwt_{JWT})", id="jwt-glued-in-parens"),
        pytest.param(f"eyJshort{JWT}", id="jwt-after-a-failed-start"),
    ],
)
def test_mask_text_masks_a_jwt_glued_to_a_word(text: str) -> None:
    assert JWT not in (Masker(M, True).mask_text(text) or "")


@pytest.mark.parametrize(
    "value",
    ["A BEGIN RSA PRIVATE KEY", "XBEGIN PRIVATE KEY", "BEGIN BEGIN PRIVATE KEY", "a BEGIN x BEGIN EC PRIVATE KEY"],
)
def test_pem_marker_is_found_anywhere_in_its_run(value: str) -> None:
    assert is_secret_value(value)


def test_pem_marker_needs_begin_in_the_same_run() -> None:
    assert not is_secret_value("BEGIN x PRIVATE KEY")


LONG_LINE = "ordinary words " * 400


# derived: the same audit: on a long line an opener with no closer must read exactly as on a short one
@pytest.mark.parametrize(
    ("text", "expected"),
    [
        ("password=[a, b] note=[ (open", f"password={MASK}"),
        ('{"password": ["a", "b"], "note": [1', f'{{"password": "{MASK}"'),
        ("note=[ password=hunter2", f"note=[ password={MASK}"),
        ("token=(a b) secret=(hunter2", f"token={MASK}"),
        ('{"note":["password":"hunter2"', f'{{"note":["password":"{MASK}"'),
    ],
)
def test_mask_text_unclosed_opener_reads_the_same_on_a_long_line(text: str, expected: str) -> None:
    masker = Masker(M, True)
    assert masker.mask_text(text) == expected
    assert masker.mask_text(LONG_LINE + text) == LONG_LINE + expected


# derived: release council fix round 3: the same first-closer shape as ``[SQL: ...]``: a sensitive value ended at the
# first closer, so what followed a nested bracket or a closer inside a string was shown
@pytest.mark.parametrize(
    ("text", "expected"),
    [
        ("password=[a[1], hunter2]", f"password={MASK}"),
        ("password=[[1, 2], [3, hunter2]]", f"password={MASK}"),
        ("password=(f(x), hunter2)", f"password={MASK}"),
        ("password=[a[1], hunter2", f"password={MASK}"),
        ('{"tokens": [["a"], ["hunter2"]]}', f'{{"tokens": "{MASK}"'),
        ('{"tokens": ["a", {"x": [1]}, "hunter2"]}', f'{{"tokens": "{MASK}"'),
        ('{"tokens": ["a]", "hunter2"]}', f'{{"tokens": "{MASK}"'),
        ("{'token': (('a',), 'hunter2')}", f"{{'token': '{MASK}'"),
    ],
)
def test_mask_text_sensitive_value_runs_to_the_end_of_its_line(text: str, expected: str) -> None:
    masker = Masker(M, True)
    assert masker.mask_text(text) == expected
    assert masker.mask_text(LONG_LINE + text) == LONG_LINE + expected


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        ('{"password": ["a"], "roles": ["x"]}', f'{{"password": "{MASK}"'),
        ("note=[a[1], b] password=hunter2", f"note=[a[1], b] password={MASK}"),
        ("password=[a[1]]\nnote=[b]", f"password={MASK}\nnote=[b]"),
    ],
)
def test_mask_text_value_leaves_what_its_line_does_not_hold(text: str, expected: str) -> None:
    assert Masker(M, True).mask_text(text) == expected


@pytest.mark.parametrize("text", ["password=[[] " * 12_000, "password=[a] " * 12_000, "k=[[] " * 12_000])
def test_mask_text_value_scan_stays_fast(text: str) -> None:
    started = time.process_time()
    Masker(M, True).mask_text(text)
    assert time.process_time() - started < 1


# derived: delete-the-control on the line bound: an open value stops at its line, the next line stays
def test_mask_text_open_bracket_value_stops_at_its_line() -> None:
    assert Masker(M, True).mask_text("password=[a[1], hunter2\nnote=[b]") == f"password={MASK}\nnote=[b]"


# ---- UriMasking.maskPath (request paths) ---------------------------------------------------------------------------
# ported: UriMaskingTests.masksPathMatrixParametersThroughMaskPath
def test_mask_request_path_masks_a_sensitive_matrix_parameter() -> None:
    masker = Masker(M, True)
    assert masker.mask_request_path("/orders;token=abc/42") == f"/orders;token={MASK}/42"
    assert masker.mask_request_path("/orders/42") == "/orders/42"
    assert Masker(FULL, True).mask_request_path("/orders;token=abc") == "/orders;token=abc"


# ported: UriMaskingTests.masksSensitiveMatrixParametersInThePath
def test_mask_request_path_masks_a_matrix_parameter_with_other_segments_after_it() -> None:
    assert Masker(M, True).mask_request_path("/orders;token=pathsecret/42") == f"/orders;token={MASK}/42"


# ported: UriMaskingTests.masksSensitiveMatrixParametersEvenUnderMetadataOnlyExposure
def test_mask_request_path_masks_a_sensitive_matrix_parameter_under_metadata_only() -> None:
    assert Masker(META, True).mask_request_path("/orders;token=pathsecret") == f"/orders;token={MASK}"


# ported: UriMaskingTests.masksMatrixValuesUnderMetadataOnlyEvenWhenMaskSecretsIsOff
def test_mask_request_path_masks_under_metadata_only_even_when_mask_secrets_is_off() -> None:
    assert Masker(META, False).mask_request_path("/orders;token=secret") == f"/orders;token={MASK}"


# ported: UriMaskingTests.keepsMatrixValuesVisibleUnderMaskedExposureWhenMaskSecretsIsOff
def test_mask_request_path_keeps_matrix_values_when_mask_secrets_is_off() -> None:
    assert Masker(M, False).mask_request_path("/orders;token=secret") == "/orders;token=secret"


# ported: UriMaskingTests.neverMasksAPathSegmentThatSharesASensitiveParameterName
def test_mask_request_path_never_masks_a_segment_named_like_a_sensitive_parameter() -> None:
    assert Masker(M, True).mask_request_path("/api/token/refresh;v=1") == "/api/token/refresh;v=1"


# ported: UriMaskingTests.masksAParameterValueCarryingANestedEncodedCredentialUrl
def test_mask_request_path_masks_a_secret_shaped_value_under_any_name() -> None:
    path = "/go;next=https%3A%2F%2Falice%3Apw%40host%2Fcb;v=1"
    assert Masker(M, True).mask_request_path(path) == f"/go;next={MASK};v=1"


def test_mask_request_path_masks_a_bare_sensitive_parameter_and_an_encoded_name() -> None:
    masker = Masker(M, True)
    assert masker.mask_request_path("/x;token;v=1") == f"/x;{MASK};v=1"
    assert masker.mask_request_path("/x;%70assword=hunter2") == f"/x;%70assword={MASK}"


def test_mask_request_path_keeps_the_path_segment_rules_of_mask_path() -> None:
    assert Masker(M, True).mask_request_path(f"/reset/{JWT}/c;token=abc") == f"/reset/{MASK}/c;token={MASK}"
    assert Masker(M, True, "tok-3f9a").mask_request_path("/hook/tok-3f9a;v=1") == f"/hook/{MASK}"


@pytest.mark.parametrize(
    "secret", [JWT, "AKIA" + "ABCDEFGHIJKLMNOP", "ghp" + "_" + "a" * 20, "x;password=y", "BEGIN PRIVATE KEY"]
)
def test_a_secret_in_any_segment_is_masked_and_the_others_stay(secret: str) -> None:
    # the whole path is searched for a hint first: a hint in one segment must still have every segment read
    for path in (f"/{secret}/a/b", f"/a/{secret}/b", f"/a/b/{secret}"):
        assert Masker(M, True).mask_path(path) == path.replace(secret, MASK)


def test_a_path_of_a_str_subclass_is_recorded_as_plain_str() -> None:
    class FrameworkPath(str):
        __slots__ = ()

    assert type(Masker(M, True).mask_path(FrameworkPath("/a/b"))) is str


def test_mask_path_leaves_text_with_semicolons_alone() -> None:
    # scan.py and sensors/files.py pass text and file patterns through mask_path
    assert Masker(META, True).mask_path("Set cookie a=b; token=c") == "Set cookie a=b; token=c"


@pytest.mark.parametrize("mask_secrets", [True, False])
def test_mask_request_path_masks_every_matrix_value_under_metadata_only(mask_secrets: bool) -> None:
    # sharpit deviation: BootUI masks by name or credential shape there; names and segments stay visible
    masker = Masker(META, mask_secrets)
    assert masker.mask_request_path("/items;v=1;format=json/2;sort") == f"/items;v={MASK};format={MASK}/2;{MASK}"
    assert masker.mask_request_path("/items/42") == "/items/42"
    assert masker.mask_request_path("/a;;v=1;") == f"/a;;v={MASK};"


@pytest.mark.parametrize("name", ["jsessionid", "JSESSIONID", "phpsessid", "session", "sessionid", "sid"])
def test_mask_request_path_masks_a_session_id_matrix_parameter_like_traces_and_journal(name: str) -> None:
    from sharpit.engine.capture import journal, traces

    path = f"/orders;{name}=abc123/42"
    expected = f"/orders;{name}={MASK}/42"
    masker = Masker(M, True)
    assert masker.mask_request_path(path) == expected
    assert masker.mask_path_every_matrix(path) == expected
    assert traces._path(masker, "http.target", path) == expected
    assert journal._mask(path, "path", masker) == expected


def test_mask_request_path_keeps_an_ordinary_matrix_parameter_visible() -> None:
    assert Masker(M, True).mask_request_path("/orders;page=2/42") == "/orders;page=2/42"


def test_matrix_every_keeps_ampersand_tail_hidden() -> None:
    masker = Masker(M, True)
    assert masker.mask_path_every_matrix("/a;x=1&y=2/b") == f"/a;x={MASK}/b"
    assert masker.mask_path_every_matrix("/a;x=1&") == f"/a;x={MASK}"


def test_matrix_every_masks_empty_parameter() -> None:
    masker = Masker(M, True)
    assert masker.mask_path_every_matrix("/a;;b/") == f"/a;{MASK};{MASK}/"
    assert masker.mask_path_every_matrix("/a;x=1;") == f"/a;x={MASK};{MASK}"


def test_masked_twin_enforces_masked_with_secrets_and_keeps_token_and_key() -> None:
    token = "tok_console_" + "twin123"
    key = b"identity-key-bytes"
    already = Masker(M, True, token=token, identity_key=key)
    already_twin = already.masked_twin()
    assert already_twin is not already
    assert already_twin.holds_never_shown(token) is True
    assert already_twin.identity_key == key

    for source in (
        Masker(FULL, False, token=token, identity_key=key),
        Masker(META, False, token=token, identity_key=key),
        Masker(M, False, token=token, identity_key=key),
    ):
        twin = source.masked_twin()
        assert twin is not source
        assert twin.mask("password", "hunter2") == (MASK, True)
        assert twin.holds_never_shown(token) is True
        assert twin.identity_key == key


def test_masked_twin_returns_fresh_twin_without_capture_parameters() -> None:
    token = "tok_console_" + "twin456"
    key = b"identity-key-bytes"
    app_masker = Masker(M, True, token=token, capture_parameters=True, identity_key=key)
    twin = app_masker.masked_twin()
    assert twin is not app_masker
    assert twin.capture_parameters is False
    assert twin.holds_never_shown(token) is True
    assert twin.identity_key == key
    assert twin.mask_text("[parameters: secret]") == f"[parameters: {MASK}]"


# a path segment written ``name=value``: the name rule hides the value, as it does after a ``;``
NAMED_SEGMENT = "AKIA" + "Q7W3E8R2T5Y9U1P4" + "_password"


@pytest.mark.parametrize(
    "name",
    [
        NAMED_SEGMENT,
        "svc_password",
        "%70assword",
        "svcPassword",
        "svc_passWord",
        "svc_password%20",
        "svc_passwd",
        "DB_PWD",
        "passphrase",
        "client.secret",
        "x-token",
        "credential",
        "aws_credentials",
        "api-key",
        "apiKey",
        "x_apikey",
        "access_key",
        "private.key",
        "secret-key",
    ],
)
def test_a_named_path_segment_hides_its_value(name: str) -> None:
    assert Masker(M, True).mask_request_path(f"/proxy/{name}=hunter2/x") == f"/proxy/{name}={MASK}/x"


@pytest.mark.parametrize("name", [NAMED_SEGMENT, "svc_password"])
def test_a_trace_path_hides_the_value_of_a_named_segment(name: str) -> None:
    assert Masker(M, True).mask_path_every_matrix(f"/proxy/{name}=hunter2;v=1") == f"/proxy/{name}={MASK};v={MASK}"


def test_a_trace_path_without_a_matrix_parameter_hides_the_value_of_a_named_segment() -> None:
    assert Masker(M, True).mask_path_every_matrix("/proxy/svc_password=hunter2") == f"/proxy/svc_password={MASK}"


PATH_MASKS = [Masker.mask_request_path, Masker.mask_path_every_matrix]


@pytest.mark.parametrize("mask", PATH_MASKS)
def test_a_named_path_segment_with_a_secret_shaped_value_is_hidden(mask: Callable[[Masker, str], str]) -> None:
    assert mask(Masker(M, True), "/db=jdbc:oracle:thin:%2Ftiger@h/x") == f"/db={MASK}/x"


@pytest.mark.parametrize("mask", PATH_MASKS)
@pytest.mark.parametrize(
    ("path", "shown"),
    [
        ("/svc_password=hunter2&x=1/y", f"/svc_password={MASK}&x=1/y"),
        ("/x=1&svc_password=hunter2/y", f"/x=1&svc_password={MASK}/y"),
        ("/svc_password=hunter2?x=1", f"/svc_password={MASK}"),
        ("/svc_password=hunter2#x", f"/svc_password={MASK}"),
    ],
)
def test_a_named_path_segment_hides_its_value_beside_other_parameters(
    mask: Callable[[Masker, str], str], path: str, shown: str
) -> None:
    assert mask(Masker(M, True), path) == shown


@pytest.mark.parametrize("mask_secrets", [True, False])
def test_metadata_only_hides_the_value_of_a_named_path_segment(mask_secrets: bool) -> None:
    masker = Masker(Exposure.METADATA_ONLY, mask_secrets)

    assert masker.mask_request_path("/proxy/svc_password=hunter2") == f"/proxy/svc_password={MASK}"


@pytest.mark.parametrize("mask", PATH_MASKS)
@pytest.mark.parametrize(
    "path",
    [
        "/a/page=2/x",
        "/users/password",
        "/reset/password/x",
        "/x/YWJj==",
        "/by/author=bob",
        "/plain/monkey=1",
        "/lake/partition_key=5",
        "/lake/key=5",
        "/lake/token_count=5",
        "/lake/mypassword=5",
    ],
)
def test_an_ordinary_path_segment_is_shown(mask: Callable[[Masker, str], str], path: str) -> None:
    assert mask(Masker(M, True), path) == path


def test_an_ordinary_named_segment_with_a_matrix_parameter_is_shown() -> None:
    assert Masker(M, True).mask_request_path("/a=b;v=1") == "/a=b;v=1"


@pytest.mark.parametrize("mask", PATH_MASKS)
@pytest.mark.parametrize("path", ["/s/api_key={n:int}/x", "/s/{kind}_password=now"])
def test_a_route_template_keeps_its_named_segment(mask: Callable[[Masker, str], str], path: str) -> None:
    assert mask(Masker(M, True), path) == path


def test_a_secret_beside_a_parameter_of_a_route_template_is_hidden() -> None:
    token = "gh" + "p_" + "aB3dE5fG7hJ9kL2mN4"

    assert Masker(M, True).mask_request_path(f"/s/{token}={{n}}") == f"/s/{MASK}"


@pytest.mark.parametrize("masker", [Masker(FULL, True), Masker(M, False)])
def test_a_named_path_segment_is_shown_when_nothing_is_masked(masker: Masker) -> None:
    assert masker.mask_request_path("/proxy/svc_password=hunter2") == "/proxy/svc_password=hunter2"


@pytest.mark.parametrize("masker", [Masker(FULL, True), Masker(M, False)])
def test_a_trace_path_shows_a_named_segment_when_nothing_is_masked(masker: Masker) -> None:
    assert masker.mask_path_every_matrix("/proxy/svc_password=hunter2") == "/proxy/svc_password=hunter2"


def test_never_shown_values_are_hidden_without_changing_other_text() -> None:
    secret = "made-up-token-0123456789"
    longer = secret + "-extra"
    plain = Masker(M, True)
    with_extra = Masker(M, True, never_shown=(secret, longer))
    with_extra.identity_key = b"k" * 32

    assert with_extra.holds_never_shown(f"header {secret}") is True
    assert with_extra.mask_text(f"header {longer} and {secret}") == f"header {MASK} and {MASK}"
    assert with_extra.mask("plain", f"x-{secret}-y") == (MASK, True)
    assert with_extra.mask_path(f"/items/{secret}/detail") == f"/items/{MASK}/detail"
    assert with_extra.masked_twin().mask_text(f"header {secret}") == f"header {MASK}"
    assert with_extra.mask_text("plain text user=alice id=42") == plain.mask_text("plain text user=alice id=42")
    assert Masker(FULL, False, never_shown=(secret,)).mask_text(f"header {secret}") == f"header {MASK}"
