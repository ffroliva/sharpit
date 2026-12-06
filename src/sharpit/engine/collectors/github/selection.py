"""Pure query parsing and target-selection validation for GitHub dashboard routes (BootUI 2.6.0)."""

from __future__ import annotations

import re
from collections.abc import Mapping, Sequence
from dataclasses import dataclass

INVALID_REMOTE_MESSAGE = "GitHub remote must be origin or upstream"
INVALID_REFRESH_QUERY_MESSAGE = "GitHub refresh query is invalid"
INVALID_TARGET_IDENTITY_MESSAGE = "GitHub refresh target identity is invalid"

_ALLOWED_REFRESH_PARAMS = frozenset({"remote", "expectedHost", "expectedRepository"})
_EXPECTED_HOST = re.compile(r"[A-Za-z0-9.-]{1,253}", re.ASCII)
_EXPECTED_REPOSITORY = re.compile(r"[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+", re.ASCII)


class GitHubSelectionError(ValueError):
    """Raised when a GitHub remote or refresh-target query is invalid."""


@dataclass(frozen=True)
class RefreshSelection:
    remote: str
    host: str | None
    repository: str | None


def validate_remote(remote: object) -> None:
    if remote not in ("origin", "upstream"):
        raise GitHubSelectionError(INVALID_REMOTE_MESSAGE)


def validate_expected_target(host: str | None, repository: str | None) -> None:
    if host is None and repository is None:
        return
    if (
        host is None
        or repository is None
        or _EXPECTED_HOST.fullmatch(host) is None
        or _EXPECTED_REPOSITORY.fullmatch(repository) is None
    ):
        raise GitHubSelectionError(INVALID_TARGET_IDENTITY_MESSAGE)


def parse_remote_selection(query_parameters: Mapping[str, Sequence[str | None] | None]) -> str:
    for name in query_parameters:
        if name.lower() == "remote" and name != "remote":
            raise GitHubSelectionError(INVALID_REMOTE_MESSAGE)
    if "remote" not in query_parameters:
        return "origin"
    values = query_parameters["remote"]
    if values is None or len(values) != 1:
        raise GitHubSelectionError(INVALID_REMOTE_MESSAGE)
    remote = values[0]
    validate_remote(remote)
    return "upstream" if remote == "upstream" else "origin"


def _optional_single(query_parameters: Mapping[str, Sequence[str | None] | None], name: str) -> str | None:
    if name not in query_parameters:
        return None
    values = query_parameters[name]
    if values is None or len(values) != 1:
        raise GitHubSelectionError(INVALID_TARGET_IDENTITY_MESSAGE)
    value = values[0]
    if not isinstance(value, str) or not value.strip():
        raise GitHubSelectionError(INVALID_TARGET_IDENTITY_MESSAGE)
    return value


def parse_refresh_selection(query_parameters: Mapping[str, Sequence[str | None] | None]) -> RefreshSelection:
    remote = parse_remote_selection(query_parameters)
    for name in query_parameters:
        if name not in _ALLOWED_REFRESH_PARAMS:
            raise GitHubSelectionError(INVALID_REFRESH_QUERY_MESSAGE)
    host = _optional_single(query_parameters, "expectedHost")
    repository = _optional_single(query_parameters, "expectedRepository")
    validate_expected_target(host, repository)
    return RefreshSelection(remote, host, repository)
