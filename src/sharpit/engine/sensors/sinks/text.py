"""The text sinks: request values that reach a text Python evaluates.

A row names the parameters and never the text around them, which may hold a literal secret. Where a value stands in the
text is not known, so a row is shown only once a second request confirms that the text varies with the value.
"""

from __future__ import annotations

import re
import sys
from dataclasses import replace
from typing import TYPE_CHECKING, Any

from sharpit.engine.capture.frames import is_code_generator_frame
from sharpit.engine.sensors.sinks.sql import display_name
from sharpit.engine.sensors.sinks.values import MAX_SCAN, Kind

if TYPE_CHECKING:
    from sharpit.engine.capture.correlation import RequestInfo
    from sharpit.engine.sensors.sinks.matcher import Row, SinkMatcher

_SLICE = 4 * (MAX_SCAN + 1)  # UTF-8 bytes that decode to more than MAX_SCAN characters: a cut text counts as partial
_CALLER = 5  # past the sensor's two frames and the hub's two; walking up instead costs about 1 us a frame
# ported: RequestValues.bridgeSensitiveName, widened to a word inside a longer name; ``keyword`` and ``author`` are not
_CREDENTIAL = re.compile(
    r"(?i:passw(?:or)?d|passphrase|pwd|secret|token|credentials?|api[-_]?key|authorization|cookie|session[-_]?id)"
    r"(?![a-z])"
)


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


def check_text(matcher: SinkMatcher, kind: Kind, text: str, request: RequestInfo) -> tuple[Row, ...]:
    """Check an evaluated text against the request's values, and leave its rows without waiting for a lock."""
    # ported: RequestValues.textSinkUsed (:1300-1343)
    match = matcher.check(text, kind, request)
    if match is None or not match.names:
        return ()
    kept = [index for index, name in enumerate(match.names) if _CREDENTIAL.search(name) is None]
    names = tuple(match.names[index] for index in kept)
    hashes = tuple(match.hashes[index] for index in kept) if match.hashes else ()
    match = replace(match, names=names, hashes=hashes, unreported=frozenset(names))
    target = None
    if match.redacted is not None:
        target = ", ".join(f"{{{display_name(name, matcher.masker)}}}" for name in names)
    rows = matcher.rows(kind, match, text, target, request)
    for row in rows:
        matcher.hand_over(dict(row))
    return rows
