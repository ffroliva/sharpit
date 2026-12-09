"""# derived: the token pass reads only the words that hold a hint, and its output is the pass over every word's.

``_mask_token`` returns a word with no hint unchanged, so the fast path visits each word a hint sits in, found from the
hint backwards and forwards, and hands a text dense with hints to the pass over every word.
"""

from __future__ import annotations

import importlib.util
import random
import sys
from pathlib import Path
from typing import Any

import pytest

from sharpit.engine import masking
from sharpit.engine.masking import MASK, Tracked

JWT = "eyJhbGciOiJIUzI1NiJ9.eyJzdWIiOiJyZXNldCJ9.c2lnbmF0dXJlLWJ5dGVz"
AWS_KEY = "AKIA" + "IOSFODNN7EXAMPLE"
GITHUB_TOKEN = "ghp_" + "a1b2c3d4e5f6g7h8i9j0k1l2m3n4o5p6q7r8"
STRIPE_KEY = "sk_live_" + "a1b2c3d4e5f6g7h8i9j0k1l2"
SECRETS = pytest.mark.parametrize("value", [JWT, AWS_KEY, GITHUB_TOKEN, STRIPE_KEY], ids=["jwt", "aws", "gh", "stripe"])


def _fast(text: str, track: bool = True) -> Tracked:
    tracked = Tracked(text, track)
    masking._mask_tokens(tracked)  # pyright: ignore[reportPrivateUsage]
    return tracked


def _every_word(text: str, track: bool = True) -> Tracked:
    tracked = Tracked(text, track)
    tracked.sub(masking._TEXT_TOKEN, masking._mask_token)  # pyright: ignore[reportPrivateUsage]
    return tracked


@pytest.mark.parametrize("lead", ["a:", "k=", "path/"])
def test_a_word_is_read_from_its_start_not_from_its_hint(lead: str):
    assert _fast(f"note {lead}{GITHUB_TOKEN} end").text == f"note {MASK} end"


@SECRETS
def test_each_hint_opens_the_word_it_sits_in(value: str):
    assert _fast(f"note {value} end").text == f"note {MASK} end"


@pytest.mark.parametrize("track", [True, False])
def test_a_word_past_the_hinted_words_cap_is_still_read(track: bool):
    text = "a=1 " * masking._HINTED_WORDS_MAX + GITHUB_TOKEN  # pyright: ignore[reportPrivateUsage]

    assert _fast(text, track).text == text.replace(GITHUB_TOKEN, MASK)


@pytest.mark.parametrize(
    "text",
    [
        f"x {GITHUB_TOKEN}　y",
        f"a=b{GITHUB_TOKEN}=c {JWT}",
        "-----BEGIN PRIVATE KEY----- x",
        f"({STRIPE_KEY}), /reset/{JWT}",
        "a=1 " * 15 + AWS_KEY,
        "",
        "=",
    ],
    ids=["unicode-space", "two-hints-one-word", "spaced-hint", "lead-trail", "under-cap", "empty", "bare-hint"],
)
@pytest.mark.parametrize("track", [True, False])
def test_the_fast_path_matches_the_pass_over_every_word(text: str, track: bool):
    fast, every = _fast(text, track), _every_word(text, track)

    assert fast.text == every.text
    assert fast.hidden() == every.hidden()


def test_a_statement_pays_one_call_per_word_with_a_hint(monkeypatch: pytest.MonkeyPatch):
    calls: list[str] = []
    real = masking._mask_token  # pyright: ignore[reportPrivateUsage]

    def spy(found: Any) -> str:
        calls.append(found[0])
        return real(found)

    monkeypatch.setattr(masking, "_mask_token", spy)

    _fast("SELECT users.id, users.name FROM users WHERE users.id = %(id_1)s AND users.status=%(s)s")

    assert calls == ["=", "users.status=%(s)s"]


def _per_word_reference(text: str, track: bool = True) -> Tracked:
    tracked = Tracked(text, track)
    edits = []
    for found in masking._TEXT_TOKEN.finditer(text):  # pyright: ignore[reportPrivateUsage]
        replacement = masking._mask_token(found)  # pyright: ignore[reportPrivateUsage]
        if replacement != found[0]:
            edits.append((found.start(), found.end(), replacement))
    tracked.apply(edits)
    return tracked


def test_fast_path_matches_old_pass_over_sql_corpus():
    import importlib.util
    import sys
    from pathlib import Path

    corpus_path = Path(__file__).parents[1] / "masking" / "sql_corpus.py"
    spec = importlib.util.spec_from_file_location("sql_corpus", corpus_path)
    assert spec is not None
    assert spec.loader is not None
    corpus = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = corpus
    spec.loader.exec_module(corpus)

    for dialect in (corpus.GENERIC, corpus.MYSQL, corpus.POSTGRESQL):
        for row in corpus.rows(11, 2_000, dialect):
            for track in (True, False):
                fast = _fast(row.text, track)
                reference = _per_word_reference(row.text, track)

                assert fast.text == reference.text
                assert fast.hidden() == reference.hidden()


def test_hint_free_tokens_are_unchanged() -> None:
    rng = random.Random(1107)
    alnum = "abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789"
    generated = [
        token
        for _ in range(500)
        if masking._SECRET_HINT.search(token := "".join(rng.choice(alnum) for _ in range(rng.randint(1, 60)))) is None  # pyright: ignore[reportPrivateUsage]
    ]
    generated.extend(
        [
            f"www.example.test/{''.join(rng.choice(alnum) for _ in range(30))}",
            f"{''.join(rng.choice(alnum) for _ in range(44))}",
            f"({''.join(rng.choice(alnum) for _ in range(28))}),",
            f"_{''.join(rng.choice(alnum) for _ in range(24))}-",
        ]
    )
    generated = [word for word in generated if masking._SECRET_HINT.search(word) is None]  # pyright: ignore[reportPrivateUsage]

    corpus_path = Path(__file__).parents[1] / "masking" / "sql_corpus.py"
    spec = importlib.util.spec_from_file_location("sql_corpus", corpus_path)
    assert spec is not None
    assert spec.loader is not None
    corpus = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = corpus
    spec.loader.exec_module(corpus)
    token_words = {
        word[0]
        for dialect in (corpus.GENERIC, corpus.MYSQL, corpus.POSTGRESQL)
        for row in corpus.rows(11, 2_000, dialect)
        for word in masking._TEXT_TOKEN.finditer(row.text)  # pyright: ignore[reportPrivateUsage]
        if masking._SECRET_HINT.search(word[0]) is None  # pyright: ignore[reportPrivateUsage]
    }

    for word in [*generated, *token_words]:
        found = masking._TEXT_TOKEN.match(word)  # pyright: ignore[reportPrivateUsage]
        assert found is not None
        assert masking._mask_token(found) == word  # pyright: ignore[reportPrivateUsage]
