"""Values of the Oracle panel: exact numbers, unknown kept apart from zero, and no credential in any text."""

from __future__ import annotations

import time
from decimal import Decimal
from typing import Any

import pytest

from sharpit.engine.collectors.oracle import values
from sharpit.engine.collectors.oracle.values import setting_value, text
from sharpit.engine.masking import MASK, Exposure, Masker

STRICT = Masker(Exposure.MASKED, True)
MASKERS = {
    "masked": STRICT,
    "full": Masker(Exposure.FULL, True),
    "masking off": Masker(Exposure.MASKED, False),
    "metadata only": Masker(Exposure.METADATA_ONLY, True),
}
PASSWORD = "".join(["ti", "ger", "42"])


@pytest.mark.parametrize(
    ("value", "expected"),
    [
        (18446744073709551615, "18446744073709551615"),
        (Decimal(18446744073709551615), "18446744073709551615"),
        (" 42 ", "42"),
        ("1E+3", "1000"),
        (0, "0"),
        (12.0, "12"),
        (float(2**53 - 1), str(2**53 - 1)),
        (float(2**53), None),
        (1.8446744073709552e19, None),
        (1.5, None),
        (float("nan"), None),
        (float("inf"), None),
        (Decimal("NaN"), None),
        (Decimal("1E+200"), "1" + "0" * 200),
        (Decimal("1E+201"), None),  # an exponent has no limit in Python, and its digits would fill the memory
        (-1, None),
        (True, None),
        ("", None),
        ("many", None),
        (None, None),
    ],
)
def test_a_counter_is_exact_or_unknown(value: object, expected: str | None) -> None:
    assert values.counter(value) == expected


# ported: OracleDtoTests.exactUnsignedSignaturesAndUnknownTimingsRemainDistinctFromObservedZero
def test_a_time_that_was_not_measured_is_not_a_measured_zero() -> None:
    assert values.micros_to_millis(0, timed=False) is None
    assert values.micros_to_millis(None, timed=True) is None
    assert values.micros_to_millis(0, timed=True) == 0.0
    assert values.micros_to_millis(Decimal(1500), timed=True) == 1.5


@pytest.mark.parametrize(
    ("top", "bottom", "expected"),
    [(100, 10, 10.0), (1, 3, 0.33), (5, 1000, 0.01), (0, 7, 0.0), (1, 0, None), (None, 1, None), (1, None, None)],
)
def test_a_ratio_rounds_half_up_and_never_divides_by_an_unknown(top: Any, bottom: Any, expected: float | None) -> None:
    assert values.ratio(top, bottom, 2) == expected


@pytest.mark.parametrize(
    ("function", "arguments", "expected"),
    [
        (values.limit_or_counter, (" unlimited ",), "UNLIMITED"),
        (values.limit_or_counter, ("300",), "300"),
        (values.limit_or_counter, ("DEFAULT",), None),
        (values.integer, (2**63 - 1,), 2**63 - 1),
        (values.integer, (2**63,), None),
        (values.number, ("12.5",), 12.5),
        (values.number, (-1,), None),
        (values.multiply_exact, (2**60, 8192), str(2**60 * 8192)),
        (values.multiply_exact, (None, 8192), None),
    ],
)
def test_numbers_are_exact_or_unknown(function: Any, arguments: tuple[Any, ...], expected: object) -> None:
    assert function(*arguments) == expected


@pytest.mark.parametrize("masker", MASKERS.values(), ids=MASKERS)
@pytest.mark.parametrize(
    ("template", "shown"),
    [
        ("scott/{}@host:1521/service", "******@host:1521/service"),
        ("scott/{}@//host/service", "******@//host/service"),
        ("scott/{}@orders_alias", "******@orders_alias"),
        ("proxy[scott]/{}@host/service", "******@host/service"),
        ('"Scott"/"my {}"@host/service', "******@host/service"),
        ("scott/a@b{}@host/service", "******@host/service"),
        ("job scott/{}@host/service done", "job ******@host/service done"),
        ("oracle+oracledb://scott:{}@host/?service_name=x", "oracle+oracledb://******@host/?service_name=x"),
        ("jdbc:oracle:thin:scott/{}@host:1521/x", "jdbc:oracle:thin:******@host:1521/x"),
        ("job scott/my {}@host", "job ******@host"),
        ("scott/a@b my {}@host/service", "******@host/service"),
        ("scott /my {}@host", "scott ******@host"),
        ('job "my scott"/{}@host', "job ******@host"),
        ('scott/"my {}@host', "******@host"),
        ("oracle://scott:my {}@host/x", "oracle://******@host/x"),
        ("a/{0}@one and b/{0}@two", "******@two"),
        ("host/service?x=1&wallet_password={}", "host/service?x=1&wallet_password=******"),
        ("wallet_password={}", "wallet_password=******"),
        ("wallet_password=ti;{}", "wallet_password=******"),
        ("password = {}", "password = ******"),
        ("PASSWORD: {}", "PASSWORD: ******"),
        ("passwd={}", "passwd=******"),
        ("pwd: {}", "pwd: ******"),
        ('password="my {}"', "password=******"),
        ("password='my ''{}'", "password=******"),
        ('password="my {}', "password=******"),
        ('scott/"{}@x"', "******"),
        ("ALTER USER a IDENTIFIED BY {}", "ALTER USER a IDENTIFIED BY ******"),
        ("identified /**/ by VALUES 'S:{}'", "identified /**/ by ******"),
        ('IDENTIFIED BY "a b" REPLACE {}', "IDENTIFIED BY ******"),
    ],
)
def test_a_login_is_hidden_under_every_exposure(masker: Masker, template: str, shown: str) -> None:
    assert text(template.format(PASSWORD), masker) == shown


@pytest.mark.parametrize("masker", MASKERS.values(), ids=MASKERS)
def test_a_login_in_url_parameters_is_hidden_under_every_exposure(masker: Masker) -> None:
    shown = str(text(f"host/service?user=scott&password={PASSWORD}", masker))
    assert PASSWORD not in shown
    assert "scott" not in shown


@pytest.mark.parametrize(
    "value",
    [
        "/usr/local/bin/python3.12",
        "python3@worker-1 (TNS V1-V3)",
        "oracle@db (J000)",
        "GET /orders/{id}",
        "ana@example.com",
        "@//host:1521/service",
        "ana@example.com wrote orders/list",
        "user=scott",
        "identified by_name",
        "Oracle Database 23ai Free Release 23.0.0.0.0",
        "SYS.V_$SESSION",
    ],
)
def test_a_text_without_a_login_is_shown_whole(value: str) -> None:
    assert text(value, STRICT) == value


@pytest.mark.parametrize(
    ("value", "shown"),
    [
        ("a\x00b\r\n\tc\x9b ", "a b c"),
        (" \x07 ", None),
        ("", None),
        (None, None),
        (42, "42"),
        ("x" * 400, "x" * 400),
        ("x" * 401, "x" * 399 + "…"),
    ],
)
def test_a_text_is_one_line_of_at_most_400_characters(value: object, shown: str | None) -> None:
    assert text(value, STRICT) == shown


@pytest.mark.parametrize("masker", MASKERS.values(), ids=MASKERS)
@pytest.mark.parametrize(
    ("template", "start"),
    [
        ("(PASSWORD = {})(HOST=db)", "(PASSWORD = ******"),
        ("password => 'my {}' x", "password ="),
        (r"{{\"password\":\"{}\"}}", r"{\"password\":"),
    ],
)
def test_a_password_is_hidden_whatever_follows_it(masker: Masker, template: str, start: str) -> None:
    shown = str(text(template.format(PASSWORD), masker))
    assert shown.startswith(start)
    assert PASSWORD not in shown


def test_the_cut_comes_after_the_masking() -> None:
    # cut first, the "@" is gone and the rest is no login any more
    assert PASSWORD not in str(text("x" * 380 + f" scott/{PASSWORD}" + "y" * 40 + "@host", MASKERS["full"]))


@pytest.mark.parametrize("name", ["masked", "metadata only"])
def test_a_text_passes_the_general_masker_too(name: str) -> None:
    assert text(f"job password={PASSWORD}", MASKERS[name]) == f"job password={MASK}"


def test_sharpits_own_token_is_never_shown() -> None:
    token = "".join(["own", "-", "token", "-", "1"])
    assert text(f"module {token}", Masker(Exposure.FULL, True, token)) == MASK


@pytest.mark.parametrize("value", ["/u01/app/oracle", "C:\\oracle", "user@db", "x" * 500 + "/etc"])
@pytest.mark.parametrize("mask_secrets", [True, False])
def test_a_setting_with_a_path_or_an_address_is_hidden(value: str, mask_secrets: bool) -> None:
    assert setting_value("db_name", value, Masker(Exposure.MASKED, mask_secrets), Exposure.MASKED) == MASK


@pytest.mark.parametrize(
    ("exposure", "name", "value", "shown"),
    [
        (Exposure.MASKED, "open_cursors", 300, "300"),
        (Exposure.MASKED, "session_cached_cursors", "50", "50"),
        (Exposure.MASKED, "wallet_password", "x", MASK),
        (Exposure.MASKED, "undo_tablespace", None, None),
        (Exposure.FULL, "diagnostic_dest", "/u01/app/oracle", "/u01/app/oracle"),
        (Exposure.FULL, "dest", f"scott/{PASSWORD}@db", "******@db"),
        (Exposure.FULL, "dest", f"scott/my {PASSWORD}@db", "******@db"),
        (Exposure.METADATA_ONLY, "open_cursors", 300, MASK),
        (Exposure.METADATA_ONLY, "undo_tablespace", None, None),
    ],
)
def test_a_setting_follows_the_exposure(exposure: Exposure, name: str, value: object, shown: str | None) -> None:
    assert setting_value(name, value, Masker(exposure, True), exposure) == shown


@pytest.mark.parametrize(
    ("exposure", "shown"), [(Exposure.MASKED, "billing"), (Exposure.FULL, "billing"), (Exposure.METADATA_ONLY, None)]
)
def test_an_optional_text_is_absent_with_metadata_only(exposure: Exposure, shown: str | None) -> None:
    assert values.optional_exposed("module", "billing", Masker(exposure, True), exposure) == shown


def test_a_required_text_says_with_metadata_only_that_it_is_there() -> None:
    masker = Masker(Exposure.METADATA_ONLY, True)
    assert values.exposed("oracle.schema", "APP", masker, Exposure.METADATA_ONLY) == MASK


@pytest.mark.parametrize(
    "unit",
    [
        "a/",
        "@",
        '"',
        'a/"',
        '" ',
        "a/b@",
        "?user=",
        "x://",
        "/ ",
        "jdbc:oracle:",
        'a/b "',
        "pwd=",
        " a/b@",
        'pwd="',
        "pwd='a",
        "pwd ",
        "pwd= ",
        "identified ",
        'a/"@',
    ],
    ids=lambda unit: repr(unit),
)
def test_hiding_a_login_takes_linear_time(unit: str) -> None:
    """512 KB of each start a pattern looks for. Time that grows with the square would be minutes, not seconds."""
    hostile = unit * (512 * 1024 // len(unit))
    started = time.perf_counter()
    text(hostile, MASKERS["full"])
    assert time.perf_counter() - started < 5
