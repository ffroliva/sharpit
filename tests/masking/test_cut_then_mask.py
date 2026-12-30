"""A text cut inside a secret shows none of it: the start or the end of a key looks like no key, so no masker hides it.

The shapes are the generator's of ``scripts/dev/masking_gate.py``; the cut is moved through every position of each.
"""

from __future__ import annotations

import importlib.util
import logging
import secrets
import sys
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from sharpit.engine.advisors.report import sanitize_limitations
from sharpit.engine.capture import exceptions, logtail
from sharpit.engine.capture.exceptions import ExceptionStore
from sharpit.engine.capture.logtail import LogTailBuffer, SharpitLogHandler
from sharpit.engine.collectors import alembic
from sharpit.engine.masking import MASK, Exposure, Masker

_spec = importlib.util.spec_from_file_location(
    "_cut_masking_gate", Path(__file__).resolve().parents[2] / "scripts" / "dev" / "masking_gate.py"
)
assert _spec is not None
assert _spec.loader is not None
gate: Any = importlib.util.module_from_spec(_spec)
sys.modules[_spec.name] = gate  # its dataclasses look their module up
_spec.loader.exec_module(gate)

MASKED = Masker(Exposure.MASKED, True)
CONTEXT: Any = SimpleNamespace(masker=MASKED)
SHAPES: list[str] = [
    *(shape() for shape in gate._Generator(secrets.randbits(32)).shapes()),
    "sk-" + secrets.token_hex(22),  # shown whole here: a later step that knows the prefix must still find it
]
KEY = "ghp_" + secrets.token_hex(18)
HEAD = "failed for "


@pytest.mark.parametrize("shape", range(len(SHAPES)))
def test_the_kept_tail_of_a_migration_error_starts_with_a_whole_word(shape: int) -> None:
    word = (MASKED.mask_text(HEAD + SHAPES[shape]) or "").removeprefix(HEAD)
    partial: list[int] = []
    for cut in range(1, len(word)):
        size = alembic.MAX_ERROR_BYTES - 1 - len(word) + cut  # the last bytes are the word from ``cut``, a blank, this
        rest = ("ok " * size)[: size - 1] + "k"
        text = f"{HEAD}{SHAPES[shape]} {rest}"
        kept = alembic._capped(CONTEXT, text)  # pyright: ignore[reportPrivateUsage]
        dropped = (MASKED.mask_text(text) or "").removesuffix(kept)
        if not kept or dropped[-1:].strip():  # what was cut off ends inside a word
            partial.append(cut)

    assert partial == []


def test_a_migration_error_of_exactly_the_cap_keeps_its_first_word() -> None:
    text = "first " + "k" * (alembic.MAX_ERROR_BYTES - len("first "))

    assert alembic._capped(CONTEXT, text) == text  # pyright: ignore[reportPrivateUsage]


def _shrinking(limit: int, cut: int) -> str:
    """A text whose first ``limit`` characters end ``cut`` characters into ``KEY`` and are short once masked."""
    before = f"https://u:{'a' * (limit - cut - len('https://u:@h '))}@h "
    return f"{before}{KEY} and more"


def _shown(limit: int, show: Any) -> list[int]:
    """The cuts inside ``KEY`` after which ``show`` gives eight characters of it or more."""
    return [cut for cut in range(8, len(KEY)) if KEY[:8] in show(_shrinking(limit, cut))]


def _handler() -> SharpitLogHandler:
    return SharpitLogHandler(MASKED, LogTailBuffer(10, 1 << 20), application=lambda: None)


def _log_line(text: str) -> str:
    line = _handler().line(logging.LogRecord("app", logging.WARNING, __file__, 1, text, None, None))
    assert line is not None
    assert line["message"].startswith(f"https://{MASK}@h"), "the text is not shown: the check proves nothing"
    return line["message"]


def test_a_key_cut_before_a_log_line_is_masked_is_not_shown() -> None:
    assert _shown(4 * logtail.MAX_MESSAGE, _log_line) == []


@pytest.mark.parametrize("args", [None, ("x",)], ids=["whole-text", "cached-template"])
def test_a_key_cut_before_a_log_template_is_masked_is_not_shown(args: tuple[str] | None) -> None:
    handler = _handler()

    def template(text: str) -> str:
        record = logging.LogRecord("app", logging.WARNING, __file__, 1, text, args, None)
        shown = handler._journal_event(record)["template"]  # pyright: ignore[reportPrivateUsage]
        assert isinstance(shown, str)
        assert shown.startswith(f"https://{MASK}@h"), "the text is not shown: the check proves nothing"
        return shown

    assert _shown(logtail.MAX_TEMPLATE + logtail.TEMPLATE_MARGIN, template) == []


def test_a_key_cut_before_an_exception_message_is_masked_is_not_shown() -> None:
    def message(text: str) -> str:
        store = ExceptionStore(10, 10, 10, MASKED, application=lambda: None)
        store.record(RuntimeError(), "log", None, "main", message_override=text, message_override_always=True)
        shown = store.report()["groups"][0]["message"]
        assert shown.startswith(f"https://{MASK}@h"), "the text is not shown: the check proves nothing"
        return shown

    assert _shown(4 * exceptions.MAX_MESSAGE, message) == []


def test_a_key_cut_before_an_advisor_limitation_is_masked_is_not_shown() -> None:
    limit = len(sanitize_limitations(["x" * 10_000])[0])
    shown: list[int] = []
    for cut in range(8, len(KEY)):
        (kept,) = sanitize_limitations([f"{'x' * (limit - cut - 1)} {KEY} and more"])
        if KEY[:8] in (MASKED.mask_text(kept) or ""):
            shown.append(cut)

    assert shown == []


def test_an_advisor_limitation_keeps_the_start_of_an_ordinary_word_longer_than_the_cap() -> None:
    (kept,) = sanitize_limitations(["not read: " + "y" * 400])

    assert kept == "not read: " + "y" * 230


@pytest.mark.parametrize("before", ["", "not read: "])
def test_an_advisor_limitation_masks_a_cut_secret_longer_than_the_cap(before: str) -> None:
    part = secrets.token_urlsafe(150)
    jwt = f"eyJ{part}.eyJ{part}.{part}"

    assert sanitize_limitations([f"{before}{jwt} and more"]) == [before + MASK]


def test_an_advisor_limitation_keeps_a_word_that_ends_at_the_cap() -> None:
    assert sanitize_limitations(["not read " + "y" * 231 + " and more"]) == ["not read " + "y" * 231]


def test_a_long_text_without_a_blank_is_not_dropped_for_its_cut() -> None:
    shown = _log_line("https://u:p@h " + "x" * (5 * logtail.MAX_MESSAGE))

    assert len(shown) == logtail.MAX_MESSAGE


CUT_NOTE = "[text not shown: cut inside a value that may be secret]"


def test_a_log_line_emptied_by_a_cut_word_shows_the_fixed_note() -> None:
    tail = ",".join(str(i) for i in range(2000))
    text = f"postgresql://u:{'a' * 12_000}@db/app?ids={tail}"
    line = _handler().line(logging.LogRecord("app", logging.WARNING, __file__, 1, text, None, None))
    assert line is not None
    assert line["message"] == CUT_NOTE
    assert line["messageOmitted"] is False


def test_a_log_line_with_only_leading_space_before_a_cut_word_shows_the_fixed_note() -> None:
    tail = ",".join(str(i) for i in range(2000))
    text = f"   postgresql://u:{'a' * 12_000}@db/app?ids={tail}"
    line = _handler().line(logging.LogRecord("app", logging.WARNING, __file__, 1, text, None, None))
    assert line is not None
    assert line["message"] == CUT_NOTE


def test_a_message_override_emptied_by_a_cut_word_shows_the_fixed_note() -> None:
    tail = ",".join(str(i) for i in range(1000))
    text = f"postgresql://u:{'a' * 6_000}@db/app?ids={tail}"
    store = ExceptionStore(10, 10, 10, MASKED, application=lambda: None)
    store.record(RuntimeError(), "log", None, "main", message_override=text, message_override_always=True)
    assert store.report()["groups"][0]["message"] == CUT_NOTE


@pytest.mark.parametrize("args", [None, ("x",)], ids=["whole-text", "cached-template"])
def test_a_log_template_emptied_by_a_cut_word_shows_the_fixed_note(args: tuple[str] | None) -> None:
    tail = ",".join(str(i) for i in range(500))
    text = f"postgresql://u:{'a' * 4_000}@db/app?ids={tail}"
    record = logging.LogRecord("app", logging.WARNING, __file__, 1, text, args, None)
    shown = _handler()._journal_event(record)["template"]  # pyright: ignore[reportPrivateUsage]
    assert shown == CUT_NOTE


def test_a_cut_key_longer_than_512_characters_shows_none_of_it() -> None:
    # A JWT cut at 1,000 chars (before its second dot) is not recognized by Masker, so without_cut_word must drop it.
    part = secrets.token_urlsafe(450)
    long_jwt = f"eyJ{part}.eyJ{part}.{part}"
    limit = 4 * logtail.MAX_MESSAGE

    # No space before the long cut key: fixed note, zero characters of the key.
    prefix = f"postgresql://u:{'a' * (limit - 1000 - len('postgresql://u:@db/'))}@db/"
    no_space = f"{prefix}{long_jwt}"
    line = _handler().line(logging.LogRecord("app", logging.WARNING, __file__, 1, no_space, None, None))
    assert line is not None
    assert line["message"] == CUT_NOTE
    assert part[:8] not in line["message"]

    # Space before the long cut key: keeps only the text before it, zero characters of the key.
    spaced_prefix = f"https://u:{'a' * (limit - 1000 - len('https://u:@h '))}@h "
    spaced = _log_line(f"{spaced_prefix}{long_jwt}")
    assert spaced == f"https://{MASK}@h "
    assert part[:8] not in spaced
