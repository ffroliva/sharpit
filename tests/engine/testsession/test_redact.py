"""The function that takes declared made-up secrets out of everything a test session writes or sends (issue 488)."""

from __future__ import annotations

import json
import time
from urllib.parse import quote, quote_plus

import pytest

from sharpit.engine.masking import MASK
from sharpit.engine.testsession.redact import Redactor

VALUE = "zQ7Kw/x9 Lm4+T&v2-bN8<cR5"
redact = Redactor([VALUE])


@pytest.mark.parametrize(
    ("text", "shown"),
    [
        (f"a {VALUE} b", f"a {MASK} b"),
        (f"a|{VALUE[:8]}|b", f"a|{MASK}|b"),
        (f"a|{VALUE[-12:]}|{VALUE[3:14]}", f"a|{MASK}|{MASK}"),
        (f"a {VALUE[:7]} b", f"a {VALUE[:7]} b"),  # shorter than the measure
        (f"{VALUE[:9]}{VALUE[:9]}", MASK),
        (VALUE.lower(), MASK),  # a header name is reported in lower case, a method in upper case
        (quote(VALUE, safe=""), MASK),
        (quote_plus(VALUE), MASK),
        ("".join(f"%{ord(char):02x}" for char in VALUE), MASK),
        (f"100%25 {quote(VALUE)[:14]}!", f"100%25 {MASK}!"),
        (json.dumps({"k": VALUE}), f'{{"k": "{MASK}"}}'),
        (repr([VALUE]), f"['{MASK}']"),
        (VALUE.replace("/", "\\/").replace("&", "\\u0026").replace("<", "\\x3c"), MASK),
        (json.dumps(VALUE.replace("<", "\\u003C")), f'"{MASK}"'),
    ],
)
def test_the_value_and_eight_characters_of_it_are_replaced_in_each_written_form(text: str, shown: str) -> None:
    assert redact(text) == shown


def test_a_value_that_looks_percent_encoded_is_replaced_as_written() -> None:
    assert Redactor(["ab%41cd%42ef"])("x ab%41cd%42ef x") == f"x {MASK} x"


def test_every_string_of_a_nested_structure_is_replaced_and_equal_masked_keys_stay_apart() -> None:
    nested = {VALUE: [{"n": (1, VALUE, None)}], VALUE[:9]: True, "plain": 2.5}
    assert redact(nested) == {MASK: [{"n": (1, MASK, None)}], f"{MASK}*": True, "plain": 2.5}


def test_text_sharpit_writes_itself_stays_and_the_whole_value_still_goes() -> None:
    value = "x-test-runtime-gate-y"
    keep = Redactor([value], "test-runtime:sharpit.exception coverageComplete")
    assert keep({"test-runtime:sharpit.exception:0f": value}) == {"test-runtime:sharpit.exception:0f": MASK}
    assert keep("coverageComplete") == "coverageComplete"
    assert keep("x-test-r") == MASK


@pytest.mark.parametrize(
    "piece",
    ["plain text ", VALUE[:7] + "|", VALUE, "%", "\\", "%7a", "\\\\\\\\u00", quote(VALUE, safe="")],
    ids=["text", "near", "value", "percent", "backslash", "escapes", "open-escape", "encoded"],
)
def test_the_search_is_linear_on_512_kilobytes(piece: str) -> None:
    """Four times the text costs about four times the time; a quadratic search costs sixteen."""

    def seconds(size: int) -> float:
        text = (piece * (size // len(piece) + 1))[:size]
        best = 60.0
        for _ in range(3):
            start = time.perf_counter()
            redact(text)
            best = min(best, time.perf_counter() - start)
        return best

    assert seconds(512 * 1024) < 10 * max(seconds(128 * 1024), 0.005)
