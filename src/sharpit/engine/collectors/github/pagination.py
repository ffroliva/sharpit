"""JSON-free alert pagination state (port of BootUI ``GitHubAlertPagination``)."""

from __future__ import annotations

from collections.abc import Sequence


class PaginationError(Exception):
    """Safe, fixed-text pagination failure (BootUI ``IOException`` in ``GitHubAlertPagination``)."""


class AlertPagination:
    """Stub for red-first verification."""

    def __init__(self, api_base_uri: str, path: str, repository_id: int | None = None) -> None:
        self._api_base_uri = api_base_uri
        self._path = path
        self._repository_id = repository_id

    @property
    def count(self) -> int:
        return -1

    def accept_page(self, size: int, contents: str) -> None:
        return None

    def next_path(self, link_headers: Sequence[str]) -> str | None:
        return "invalid-stub-path"
