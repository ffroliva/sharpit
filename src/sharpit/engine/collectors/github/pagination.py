"""JSON-free alert pagination state (port of BootUI ``GitHubAlertPagination``)."""

from __future__ import annotations

import hashlib
import re
import urllib.parse
from collections.abc import Sequence
from enum import Enum

_LINK = re.compile(r'\s*<([^<>\s]+)>\s*;\s*rel="(next|prev|first|last)"\s*', re.ASCII)
_INITIAL = "page=1"
_PAGE_NUMBER = re.compile(r"[1-9]\d{0,9}", re.ASCII)
_BAD_PERCENT = re.compile(r"%(?![\dA-Fa-f]{2})", re.ASCII)
_INT_MAX = 2**31 - 1
_MAX_PAGE_SIZE = 100
_ALLOWED_PARAMS = frozenset({"state", "per_page", "page", "after", "before"})
_SELECTOR_NAMES = ("page", "after", "before")
_DISALLOWED_TARGET_CHARS = frozenset('"<>\\^`{|}')
_INVALID_MESSAGE = "GitHub returned invalid or unsupported alert pagination."
_REPEATED_PAGE_MESSAGE = "GitHub alert pagination repeated a response page."
_REPEATED_CURSOR_MESSAGE = "GitHub alert pagination repeated a page or cursor."
_COUNT_OVERFLOW_MESSAGE = "GitHub alert count exceeds the supported range."


class PaginationError(Exception):
    """Safe, fixed-text pagination failure (BootUI ``IOException`` in ``GitHubAlertPagination``)."""


class _Mode(Enum):
    NUMBERED = "numbered"
    CURSOR = "cursor"


def _invalid() -> PaginationError:
    return PaginationError(_INVALID_MESSAGE)


def _port(uri: urllib.parse.SplitResult) -> int:
    port = uri.port
    if port is not None:
        return port
    return 443 if uri.scheme.lower() == "https" else 80


def _is_iso_control(ch: str) -> bool:
    code = ord(ch)
    return code <= 0x1F or 0x7F <= code <= 0x9F


def _has_disallowed_target_char(target: str) -> bool:
    if "#" in target:
        return True
    return any(
        ord(ch) <= 0x20 or 0x7F <= ord(ch) <= 0x9F or ch.isspace() or ch in _DISALLOWED_TARGET_CHARS for ch in target
    )


def _is_java_blank(value: str) -> bool:
    return not value or all(ch.isspace() and ch not in "\u00a0\u2007\u202f" for ch in value)


def _decode_component(raw: str) -> str:
    if _BAD_PERCENT.search(raw) is not None:
        raise _invalid()
    return urllib.parse.unquote_plus(raw, encoding="utf-8", errors="replace")


def _encode_cursor(value: str) -> str:
    return urllib.parse.quote_plus(value, safe="*").replace("~", "%7E")


def _page_number(value: str) -> int:
    if _PAGE_NUMBER.fullmatch(value) is None:
        raise _invalid()
    number = int(value)
    if number > _INT_MAX:
        raise _invalid()
    return number


def _is_invalid_param_value(value: str) -> bool:
    return _is_java_blank(value) or "\ufffd" in value or any(_is_iso_control(ch) for ch in value)


def _parse_query_parameters(query: str) -> dict[str, str]:
    if not query:
        raise _invalid()
    parameters: dict[str, str] = {}
    for parameter in query.split("&"):
        name_raw, sep, value_raw = parameter.partition("=")
        if not sep or not name_raw:
            raise _invalid()
        name = _decode_component(name_raw)
        value = _decode_component(value_raw)
        if name not in _ALLOWED_PARAMS or _is_invalid_param_value(value) or name in parameters:
            raise _invalid()
        parameters[name] = value
    return parameters


def _extract_selector(parameters: dict[str, str], allow_initial_page: bool) -> str:
    if parameters.get("state", "open") != "open" or parameters.get("per_page", "100") != "100":
        raise _invalid()
    selector: str | None = None
    for name in _SELECTOR_NAMES:
        if name not in parameters:
            continue
        if selector is not None:
            raise _invalid()
        value = parameters[name]
        selector = f"page={_page_number(value)}" if name == "page" else f"{name}={_encode_cursor(value)}"
    if selector is None:
        if not allow_initial_page:
            raise _invalid()
        return _INITIAL
    return selector


class AlertPagination:
    """Traversal state for one repository alert endpoint; never follows a server-supplied URI directly."""

    def __init__(self, api_base_uri: str, path: str, repository_id: int | None = None) -> None:
        self._path = path.split("?", 1)[0]
        self._endpoint_url = urllib.parse.urljoin(api_base_uri, self._path)
        self._endpoint = urllib.parse.urlsplit(self._endpoint_url)
        self._canonical_path: str | None = None
        if repository_id is not None and not isinstance(repository_id, bool) and repository_id > 0:
            parts = self._path.rsplit("/", 2)
            if len(parts) == 3:
                canonical_url = urllib.parse.urljoin(
                    api_base_uri, f"repositories/{repository_id}/{parts[1]}/{parts[2]}"
                )
                self._canonical_path = urllib.parse.urlsplit(canonical_url).path
        self._visited: set[str] = {_INITIAL}
        self._page_digests: set[str] = set()
        self._current = _INITIAL
        self._mode: _Mode | None = None
        self._page = 1
        self._last_page: int | None = None
        self._last_cursor: str | None = None
        self._count = 0

    @property
    def count(self) -> int:
        return self._count

    def accept_page(self, size: int, contents: str) -> None:
        """Record one validated page digest and accumulate its alert count."""
        if size < 0 or size > _MAX_PAGE_SIZE:
            raise _invalid()
        fingerprint = hashlib.sha256(contents.encode("utf-8", "replace")).hexdigest()
        if fingerprint in self._page_digests:
            raise PaginationError(_REPEATED_PAGE_MESSAGE)
        self._page_digests.add(fingerprint)
        if self._count > _INT_MAX - size:
            raise PaginationError(_COUNT_OVERFLOW_MESSAGE)
        self._count += size

    def next_path(self, link_headers: Sequence[str]) -> str | None:
        """Return a reconstructed API-relative path, or ``None`` when traversal is complete."""
        relations = self._parse_relations(link_headers)
        last = relations.get("last")
        if last is not None:
            self._apply_last(last)
        nxt = relations.get("next")
        if nxt is None and self._last_page is not None and self._page < self._last_page:
            nxt = f"page={self._page + 1}"
        if nxt is None:
            if self._last_cursor is not None and self._last_cursor != self._current:
                raise _invalid()
            return None
        self._advance_next(nxt)
        if nxt in self._visited:
            raise PaginationError(_REPEATED_CURSOR_MESSAGE)
        self._visited.add(nxt)
        self._current = nxt
        return f"{self._path}?state=open&per_page=100&{nxt}"

    def _parse_relations(self, link_headers: Sequence[str]) -> dict[str, str]:
        relations: dict[str, str] = {}
        for header in link_headers:
            for part in header.split(","):
                match = _LINK.fullmatch(part)
                if match is None:
                    raise _invalid()
                relation = match.group(2)
                selector = self._selector(match.group(1), relation in ("first", "prev"))
                if relation in relations:
                    raise _invalid()
                relations[relation] = selector
        return relations

    def _apply_last(self, last: str) -> None:
        if last.startswith("page="):
            self._require_mode(_Mode.NUMBERED)
            hint = _page_number(last[5:])
            if hint < self._page or (self._last_page is not None and hint < self._last_page):
                raise _invalid()
            self._last_page = hint
        elif last.startswith("after="):
            self._require_mode(_Mode.CURSOR)
            if (self._last_cursor is not None and self._last_cursor != last) or (
                last in self._visited and self._current != last
            ):
                raise _invalid()
            self._last_cursor = last
        else:
            raise _invalid()

    def _advance_next(self, nxt: str) -> None:
        if nxt.startswith("page="):
            self._require_mode(_Mode.NUMBERED)
            next_page = _page_number(nxt[5:])
            if (
                self._page == _INT_MAX
                or next_page != self._page + 1
                or (self._last_page is not None and next_page > self._last_page)
            ):
                raise _invalid()
            self._page = next_page
        elif nxt.startswith("after="):
            self._require_mode(_Mode.CURSOR)
            if self._current == self._last_cursor:
                raise _invalid()
        else:
            raise _invalid()

    def _require_mode(self, requested: _Mode) -> None:
        if self._mode is not None and self._mode != requested:
            raise _invalid()
        self._mode = requested

    def _selector(self, target: str, allow_initial_page: bool) -> str:
        try:
            uri = self._validate_target_uri(target)
            parameters = _parse_query_parameters(uri.query)
            return _extract_selector(parameters, allow_initial_page)
        except ValueError:
            raise _invalid() from None

    def _validate_target_uri(self, target: str) -> urllib.parse.SplitResult:
        if _has_disallowed_target_char(target):
            raise _invalid()
        try:
            raw = (
                f"{self._endpoint_url}{target}"
                if target.startswith("?")
                else urllib.parse.urljoin(self._endpoint_url, target)
            )
            uri = urllib.parse.urlsplit(raw)
            target_port = _port(uri)
            endpoint_port = _port(self._endpoint)
        except ValueError:
            raise _invalid() from None
        if "@" in uri.netloc or not self._same_origin_and_path(uri, target_port, endpoint_port):
            raise _invalid()
        return uri

    def _same_origin_and_path(self, uri: urllib.parse.SplitResult, target_port: int, endpoint_port: int) -> bool:
        ep = self._endpoint
        if uri.scheme.lower() != ep.scheme.lower():
            return False
        if uri.hostname is None or ep.hostname is None or uri.hostname.lower() != ep.hostname.lower():
            return False
        if target_port != endpoint_port:
            return False
        if uri.path == ep.path:
            return True
        return self._canonical_path is not None and uri.path == self._canonical_path
