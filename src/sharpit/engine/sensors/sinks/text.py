"""The text sinks: request values that reach a text Python evaluates or Jinja2 parses as a template.

A row names the parameters and never the text around them, which may hold a literal secret. Where a value stands in the
text is not known, so a row is shown only once a second request confirms that the text varies with the value.

Jinja2 is watched from the first request after its import: a template that the importing request parses is not checked,
and the ledger tells.
"""

from __future__ import annotations

import sys
from dataclasses import replace
from typing import TYPE_CHECKING, Any

from sharpit.engine.capture.frames import is_code_generator_frame
from sharpit.engine.sensors.sinks.checks import CheckGroup, GroupSpec, frame_name
from sharpit.engine.sensors.sinks.sql import display_name
from sharpit.engine.sensors.sinks.values import MAX_SCAN, MIN_LENGTH, Kind
from sharpit.engine.sensors.sinks.watch import Argument, Watch, WatchHub, hub

if TYPE_CHECKING:
    from types import FrameType

    from sharpit.engine.capture.correlation import RequestInfo
    from sharpit.engine.sensors.rows import HandOver
    from sharpit.engine.sensors.sinks.matcher import Row, SinkMatcher

_SLICE = 4 * (MAX_SCAN + 1)  # UTF-8 bytes that decode to more than MAX_SCAN characters: a cut text counts as partial
_CALLER = 5  # past the sensor's two frames and the hub's two; walking up instead costs about 1 us a frame

_JINJA = "jinja2.environment"
_EXPRESSION = "Environment.compile_expression"
_SOURCE = (Argument("source"),)


# Template(...) and a sandboxed environment end in from_string; compile_expression hands that a syntax tree, not text
TEMPLATES = GroupSpec(
    "templates",
    "templates given to Jinja2 as text",
    "template",
    (
        Watch(_JINJA, "Environment.from_string", str, _SOURCE, requests_only=True),
        Watch(_JINJA, _EXPRESSION, str, _SOURCE, requests_only=True),
    ),
)
WATCHED = tuple(watch.name for watch in TEMPLATES.watches)


def expression_text(args: tuple[Any, ...]) -> str | None:
    """The source of a ``compile`` audit event raised by ``eval``, ``exec`` or ``compile(text, "<string>", ...)``.

    Every import raises the event too, so the file name is tested first. A source the standard library wrote itself, as
    for a dataclass, is left out before it costs one of the request's checks.
    """
    source, filename = args
    if type(filename) is not str or filename != "<string>" or type(source) is not bytes:
        return None
    if is_code_generator_frame(sys._getframe(_CALLER).f_code.co_filename):  # pyright: ignore[reportPrivateUsage]
        return None
    return source[:_SLICE].decode("utf-8", "replace")


def check_text(matcher: SinkMatcher, kind: Kind, text: str, request: RequestInfo | None) -> tuple[Row, ...]:
    """Check an evaluated text against the request's values, and leave its rows without waiting for a lock.

    Both callers have left out another application's request and sharpit's own work.
    """
    # ported: RequestValues.textSinkUsed (:1300-1343)
    if request is None or len(text) < MIN_LENGTH or not matcher.enabled:
        return ()
    match = matcher.match_trusted(request, text, kind)
    if not match.names:
        return ()
    # ported: RequestValues.bridgeSensitiveName, widened by is_credential_name
    kept = [index for index, credential in enumerate(match.credentials) if not credential]
    names = tuple(match.names[index] for index in kept)
    if len(names) < len(match.names):
        matcher.not_reported()
    hashes = tuple(match.hashes[index] for index in kept) if match.hashes else ()
    match = replace(match, names=names, hashes=hashes, unreported=frozenset(names), redact_only=frozenset())
    target = None
    if match.redacted is not None:
        target = ", ".join(f"{{{display_name(name, matcher.masker)}}}" for name in names)
    rows = matcher.rows(kind, match, text, target, request)
    for row in rows:
        matcher.hand_over(dict(row))
    return rows


class TemplateSink(CheckGroup):
    """Jinja2's watched functions: their source is matched against the request's values, never recorded by itself."""

    def __init__(self, matcher: SinkMatcher, rows: HandOver, watch_hub: WatchHub = hub) -> None:
        super().__init__(TEMPLATES, matcher.context_id, rows, watch_hub.recheck, matcher.gaps)
        self._matcher = matcher

    def seen(
        self, watch: Watch, values: tuple[Any, ...], caller: FrameType | None, request: RequestInfo | None
    ) -> None:
        del caller
        check_text(self._matcher, "template", watch.read(*values), request)

    def unread(self, caller: FrameType | None) -> None:
        if caller is None or frame_name(caller) != f"{_JINJA}:{_EXPRESSION}":  # its text was read at its own call
            super().unread(caller)
