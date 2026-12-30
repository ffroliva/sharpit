"""SECURITY.md, "API keys without a telling name", states which keys are shown. A change of the masker changes it."""

import random
import string

import pytest

from sharpit.engine.masking import Exposure, Masker

_random = random.Random(7)


def _key(prefix: str, length: int, alphabet: str = string.ascii_letters + string.digits) -> str:
    return prefix + "".join(_random.choice(alphabet) for _ in range(length))


BARE = _key("sk" + "-", 48)
AWS = _key("AK" + "IA", 16, string.ascii_uppercase + string.digits)
RECOGNIZED = {
    "anthropic": _key("sk-" + "ant-", 48),
    "openai project": _key("sk-" + "proj-", 48),
    "github": _key("gh" + "p_", 36),
    "slack": _key("xo" + "xb-", 36),
    "stripe": _key("sk_" + "live_", 24),
    "aws": AWS,
}


def _shown(text: str, key: str) -> bool:
    return key[-12:] in str(Masker(Exposure.MASKED, True).mask_text(text))


@pytest.mark.parametrize("vendor", RECOGNIZED)
def test_a_recognized_key_that_stands_alone_is_masked(vendor: str) -> None:
    assert not _shown(f"call failed for {RECOGNIZED[vendor]} today", RECOGNIZED[vendor])


@pytest.mark.parametrize("vendor", RECOGNIZED)
def test_a_recognized_key_joined_by_an_underscore_is_shown(vendor: str) -> None:
    assert _shown(f"call failed for prod_{RECOGNIZED[vendor]} today", RECOGNIZED[vendor])


@pytest.mark.parametrize("vendor", RECOGNIZED)
def test_a_recognized_key_joined_by_a_hyphen_is_shown_except_an_aws_id(vendor: str) -> None:
    assert _shown(f"call failed for prod-{RECOGNIZED[vendor]} today", RECOGNIZED[vendor]) is (vendor != "aws")


def test_a_bare_sk_key_is_shown_without_a_telling_name() -> None:
    assert _shown(f"call failed for {BARE} today", BARE)


@pytest.mark.parametrize("text", ["api_key={}", "Authorization: Bearer {}"])
def test_a_bare_sk_key_is_masked_after_a_telling_name(text: str) -> None:
    assert not _shown(text.format(BARE), BARE)


@pytest.mark.parametrize("name", ["OPENAI_API_KEY", "SERVICE_TOKEN", "SERVICE_SECRET"])
def test_a_setting_named_as_the_page_advises_is_masked(name: str) -> None:
    assert BARE[-12:] not in str(Masker(Exposure.MASKED, True).mask(name, BARE))
