"""Pure query parsing and target-selection validation for GitHub dashboard routes (BootUI 2.6.0)."""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass

INVALID_REMOTE_MESSAGE = "GitHub remote must be origin or upstream"
INVALID_REFRESH_QUERY_MESSAGE = "GitHub refresh query is invalid"
INVALID_TARGET_IDENTITY_MESSAGE = "GitHub refresh target identity is invalid"


class GitHubSelectionError(ValueError):
    """Raised when a GitHub remote or refresh-target query is invalid."""


@dataclass(frozen=True)
class RefreshSelection:
    remote: str
    host: str | None
    repository: str | None


def validate_remote(remote: object) -> None:
    """Stub for red-first verification."""
    return None


def validate_expected_target(host: str | None, repository: str | None) -> None:
    """Stub for red-first verification."""
    return None


def parse_remote_selection(query_parameters: Mapping[str, Sequence[str | None] | None]) -> str:
    """Stub for red-first verification."""
    return "wrong"


def parse_refresh_selection(query_parameters: Mapping[str, Sequence[str | None] | None]) -> RefreshSelection:
    """Stub for red-first verification."""
    return RefreshSelection("wrong", None, None)
