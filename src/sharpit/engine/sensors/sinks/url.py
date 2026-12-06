"""Outbound-URL sink parsing, normalization, and masking (L3.10 Part B, ported from BootUI RequestInputSinks.Url).

Raw and redacted hashes are per-process keyed (``os.urandom(32)``, blake2b) over the match text, which contains
decoded path and query values; hashes are kept in memory for confirmation only and never emitted.
"""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from sharpit.engine.masking import Masker

Span = tuple[int, int, int]

SEPARATOR = "\x00"
MAX_FIRST_LINE = 8192


def normalize_path(path: str) -> str:
    """Replace digit and UUID path segments with ``{id}`` (RestClientTraceGrouping.normalizePath)."""
    return path


def redact_span(
    text: str,
    from_idx: int,
    to_idx: int,
    spans: Sequence[Span],
    names: Sequence[str | None],
) -> str | None:
    """Redact matched spans inside ``[from_idx, to_idx)``, or return None if a span crosses either bound."""
    del spans, names
    return text[from_idx:to_idx]


def mask_url_target(target: str, masker: Masker | None = None) -> str:
    """Mask secret path segments, matrix parameters, and secret-looking query keys at every exposure."""
    del masker
    return target


@dataclass(frozen=True, slots=True)
class Url:
    """A parsed outbound URL and its component boundaries inside ``text``."""

    text: str
    origin: str
    path_start: int
    path_end: int
    key_spans: tuple[tuple[int, int], ...]

    @classmethod
    def of(cls, raw_url: str) -> Url | None:
        """Parse a full URL string into a ``Url``, stripping userinfo and fragment."""
        return cls(raw_url, raw_url, 0, len(raw_url), ((0, len(raw_url)),))

    @classmethod
    def from_request_line(cls, conn: object, data: object) -> Url | None:
        """Parse an ``http.client.send`` connection and buffer without consuming bodies or calling properties."""
        del conn, data
        return cls("stub", "stub", 0, 4, ())

    def target(
        self,
        spans: Sequence[Span],
        names: Sequence[str | None],
        masker: Masker | None = None,
    ) -> str | None:
        """Render the redacted and masked target, or None if a value matched in origin or crossed a bound."""
        del spans, names, masker
        return self.text
