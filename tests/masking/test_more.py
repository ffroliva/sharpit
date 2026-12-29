"""``masking.more``, the last step of an output: it hides a key glued to a name and a private key, and it only hides."""

from __future__ import annotations

import gzip
import importlib.util
import json
import random
import re
import sys
from pathlib import Path

import pytest
from tests.masking import sql_corpus

from sharpit.engine.masking import _VENDOR_PREFIXES, MASK, Exposure, Masker, more

ROOT = Path(__file__).resolve().parents[2]
_spec = importlib.util.spec_from_file_location("_more_gate", ROOT / "scripts" / "dev" / "masking_gate.py")
assert _spec
assert _spec.loader
gate = importlib.util.module_from_spec(_spec)
sys.modules[_spec.name] = gate
_spec.loader.exec_module(gate)

SECRET = "a1B2" * 6
UPPER = "Q7" * 8
KEYS = {
    **{prefix: prefix + SECRET for prefix in _VENDOR_PREFIXES},
    "aws": "AK" + "IA" + UPPER,
    "aws-session": "AS" + "IA" + UPPER,
}
LABEL = "PRIVATE" + " KEY"
BODY = "MIIEvQIBADANBgkqhkiG9w0BAQEFAASC"

# ---- a key glued to a name ----
JOINS = ("worker {}_0", "worker-{}", "job_{}", "{}_0", "{}-1", "worker-{}_0", "job__{}__a")
GLUED = ("worker{}", "WORKER{}", "pool2{}", "worker%20{}", "worker-{}0", "{}7", "worker_{}Q", "pool2{}Q_0")


@pytest.mark.parametrize("key", KEYS)
def test_a_key_in_a_name_is_hidden_whatever_stands_next_to_it(key: str) -> None:
    secret = UPPER if key.startswith("aws") else SECRET
    assert [form for form in (*JOINS, *GLUED) if secret in more(form.format(KEYS[key]))] == []


def test_the_word_a_key_is_glued_to_stays() -> None:
    assert more(f"worker-{KEYS['aws']}_0") == f"worker-{MASK}_0"
    assert more(f"worker{KEYS['aws']}_0") == f"worker{MASK}_0"
    assert more(f"worker%20{KEYS['ghp_']}") == f"worker%20{MASK}"
    assert more(f"pool_{KEYS['ghp_']}_0 done") == f"pool_{MASK} done"


def test_a_key_without_a_digit_is_hidden_after_a_small_letter() -> None:
    assert more(f"pool{'sk_'}live_{'aBcD' * 6}") == f"pool{MASK}"
    assert more(f"pool{'AK'}IA{'QRST' * 4}") == f"pool{MASK}"


def test_two_keys_in_one_word_are_hidden() -> None:
    assert more(f"job7{KEYS['aws']}{KEYS['ghp_']} pool_{KEYS['glpat-']}") == f"job7{MASK} pool_{MASK}"


LOWER = "abcdefgh" * 3
INSIDE = {
    "aws after a word": (f"task_test_upload_{KEYS['aws']}", f"task_test_upload_{MASK}"),
    "aws glued to a word": (f"task_test_upload{KEYS['aws-session']}_0", f"task_test_upload{MASK}_0"),
    "aws without a digit": (f"task_test_upload_{'AK'}IA{'QRST' * 4}", f"task_test_upload_{MASK}"),
    "aws after two words": (f"task_test_task_test_{KEYS['aws']}", f"task_test_task_test_{MASK}"),
    "vendor after a word": (f"task_test_upload_{'gh'}p_{LOWER}", f"task_test_upload_{MASK}"),
    "vendor after an aws word": (f"X{'AK'}IA{'QRST' * 4}sk_{'live'}_{'aBcD' * 6}", f"X{MASK}"),
    "both": (f"task_test_a_{KEYS['aws']}_b_{'gh'}p_{LOWER}", f"task_test_a_{MASK}_b_{MASK}"),
}


@pytest.mark.parametrize(("text", "shown"), INSIDE.values(), ids=list(INSIDE))
def test_a_key_behind_a_word_that_ends_like_a_prefix_is_hidden(text: str, shown: str) -> None:
    assert more(text) == shown


@pytest.mark.parametrize("prefix", _VENDOR_PREFIXES)
def test_a_shorter_run_than_a_key_is_shown(prefix: str) -> None:
    assert more(f"n_{prefix}{SECRET[:16]}") == f"n_{MASK}"
    assert more(f"n_{prefix}{SECRET[:15]}") == f"n_{prefix}{SECRET[:15]}"


ORDINARY = (
    "task_test_suite_for_payments",
    "task-proj-nightly-cleanup-1",
    "task-proj-nightly-cleanup-20261228T101500Z",
    "task-proj-3f2b8c1e7d4a4c559b1e0a6f5d2c9e11",
    "task_" + "test_PaymentServiceV2Integration",
    "temperature_highs_by_region_celsius",
    "temperature_highs_by_region_2024_v2",
    "outweighs_the_heaviest_of_them_all",
    "worker-" + "AK" + "IA_0",
    "worker" + "AK" + "IA" + UPPER[:15],
    "worker" + "ak" + "ia" + UPPER,
    "worker-ghp_short",
    "gra" + "ghp" + "-" + SECRET,
    "CZECHOSLOV" + "AK" + "IAREPUBLICOFCENTRALEUROPE",
    "task_test_CZECHOSLOV" + "AK" + "IAREPUBLICOFCENTRALEUROPE",
    "task_test_upload_" + "AK" + "IA" + UPPER[:15],
    "task_test_task_test_suite_for_payments",
    "3f2b8c1e-7d4a-4c55-9b1e-0a6f5d2c9e11",
    "MainThread",
    "ThreadPoolExecutor-0_1",
)


@pytest.mark.parametrize("key", KEYS)
def test_what_a_rule_that_hides_numbers_left_of_a_key_is_hidden(key: str) -> None:
    left = re.sub("[0-9]+", MASK, KEYS[key])
    assert more(f"worker-{left}") == f"worker-{MASK}"
    assert more(f"worker{left}") == f"worker{MASK}"


@pytest.mark.parametrize("name", ORDINARY)
def test_an_ordinary_name_is_shown(name: str) -> None:
    assert more(name) == name


# ---- a private key ----
@pytest.mark.parametrize(
    ("text", "shown"),
    [
        (f"worker BEGIN {LABEL}{BODY}", f"worker {MASK}"),
        (f"-----BEGIN RSA {LABEL}-----{BODY}-----END RSA {LABEL}----- left", f"-----{MASK}"),
        (f"-----BEGIN {LABEL}-----\\n{BODY}\\n-----END {LABEL}-----", f"-----{MASK}"),
        (f"a\n-----BEGIN EC {LABEL}-----\n{BODY}\n{BODY}==\n-----END EC {LABEL}-----\n", f"a\n-----{MASK}"),
        (f"nightly BEGIN\n{LABEL}{BODY}", f"nightly {MASK}"),
        (f"nightly BEGIN\t{LABEL}{BODY}", f"nightly {MASK}"),
        (f"nightly BEGIN PRIVATE\r\nKEY{BODY}", f"nightly {MASK}"),
        # the release has hidden the start of the marker
        (f"job {MASK} {LABEL}{BODY}", f"job {MASK}"),
        (f"job {MASK} RSA {LABEL}-----{BODY}", f"job {MASK}"),
        (f"? {LABEL}-----{BODY}", f"? {MASK}"),
        # the release has hidden the line of the marker, and only the end of the key tells what the lines are
        (f"token={MASK}\n{BODY}\n{BODY}==\n-----END {LABEL}-----\n", f"token={MASK}{MASK}"),
    ],
)
def test_a_private_key_is_hidden_from_its_marker_to_the_end_of_the_text(text: str, shown: str) -> None:
    assert more(text) == shown


@pytest.mark.parametrize("text", [f"the {LABEL} is missing", f"BEGIN x {LABEL} {BODY}", f"END {LABEL}", "BEGIN;"])
def test_a_text_with_no_marker_is_shown(text: str) -> None:
    assert more(text) == text


def test_a_marker_after_words_that_are_none_is_found() -> None:
    assert more(f"the {LABEL} is BEGIN {LABEL}{BODY}") == f"the {LABEL} is {MASK}"


# ---- what holds for every text ----
_PIECES = (
    *KEYS.values(),
    *_VENDOR_PREFIXES,
    *("task_test_upload_", "task_test_", "XAKIA" + "QRST" * 4, LOWER),
    *("AK" + "IA", "AS" + "IA", UPPER, SECRET, "suite_for_payments", "by_region_celsius", "x7Qp" * 4),
    *("BEGIN", "END", "RSA", "PRIVATE", "KEY", LABEL, "BEGIN " + LABEL, f"-----END {LABEL}-----", BODY, "-----"),
    *("Bearer", "token", "password", "Cookie", "worker", "Task", "a", "Z", "7", "{n}", "?", MASK, "*", "é"),
    *(re.sub("[0-9]+", MASK, key) for key in KEYS.values()),  # what a rule that hides numbers leaves of a key,
)
_JOINTS = ("", "", " ", "_", "-", "\n", "\t", "\r\n", "=", ": ", "/", ".", "  ")


def _generated(count: int) -> list[str]:
    rng = random.Random(1328)
    return ["".join(rng.choice(_PIECES) + rng.choice(_JOINTS) for _ in range(rng.randint(1, 7))) for _ in range(count)]


def _corpora() -> list[str]:
    with gzip.open(Path(__file__).parent / "server_corpus" / "rows.jsonl.gz", "rt", encoding="utf-8") as lines:
        servers = [json.loads(line)["text"] for line in lines]
    statements = [str(row) for row in sql_corpus.rows(29, 2000)]
    return [*(row["t"] for row in gate.corpus(29, 1500)), *servers, *statements]


def _is_the_text_with_parts_hidden(text: str, shown: str) -> bool:
    first, *rest = re.split(r"[*]{6,}", shown)  # a mark can stand next to a star of the text
    if not rest:
        return text == shown
    *inner, last = rest
    at = len(first)
    for part in inner:  # each at its first place: a pattern of them all takes minutes to find that a text is none
        if (found := text.find(part, at)) < 0:
            return False
        at = found + len(part)
    return text.startswith(first) and text.endswith(last) and at + len(last) <= len(text)


@pytest.mark.parametrize("texts", [_generated(20_000), _corpora()], ids=["generated", "corpora"])
def test_it_only_hides_and_once_is_enough(texts: list[str]) -> None:
    masker = Masker(Exposure.MASKED, True)
    texts = list(dict.fromkeys(texts))  # the corpora repeat most of their rows: each text once
    texts = list(dict.fromkeys([*texts, *(masker.mask_text(text) or "" for text in texts)]))  # what an output passes
    shown = [more(text) for text in texts]
    changed = [(a, b) for a, b in zip(texts, shown, strict=True) if a != b]  # one that is shown as it is hides nothing
    assert [a for a, b in changed if not _is_the_text_with_parts_hidden(a, b)] == []
    assert [text for text in shown if more(text) != text] == []
    assert len(changed) > 100  # the texts reach the rule
