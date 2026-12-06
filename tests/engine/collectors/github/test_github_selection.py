"""Unit tests for pure GitHub remote and refresh-target query selection parsing (BootUI 2.6.0)."""

from __future__ import annotations

import pytest

from sharpit.engine.collectors.github.selection import (
    INVALID_REFRESH_QUERY_MESSAGE,
    INVALID_REMOTE_MESSAGE,
    INVALID_TARGET_IDENTITY_MESSAGE,
    GitHubSelectionError,
    RefreshSelection,
    parse_refresh_selection,
    parse_remote_selection,
    validate_expected_target,
    validate_remote,
)

CANARY = "ghp_CANARY_VALUE_DO_NOT_ECHO"


def test_raw_query_defaults_only_when_absent_and_rejects_empty_duplicate_or_case_alias_selections() -> None:
    # ported: GitHubDashboardServiceTests.rawQueryDefaultsOnlyWhenAbsentAndRejectsEmptyDuplicateOrCaseAliasSelections
    assert parse_remote_selection({}) == "origin"
    assert parse_remote_selection({"remote": ["upstream"]}) == "upstream"
    assert parse_remote_selection({"expectedHost": ["github.com"], "foo": ["1"]}) == "origin"

    invalid_queries: list[dict[str, list[str | None] | None]] = [
        {"remote": [""]},
        {"remote": [" "]},
        {"remote": ["Origin"]},
        {"remote": ["origin", "upstream"]},
        {"remote": ["upstream", "upstream"]},
        {"Remote": ["origin"]},
        {"remote": ["origin"], "REMOTE": ["upstream"]},
        {"remote": [None]},
        {"remote": None},
        {"remote": []},
        {"remote": ["other"]},
        {"remote": ["https://github.com/other/repo"]},
        {"remote": [CANARY]},
    ]
    for query in invalid_queries:
        with pytest.raises(GitHubSelectionError, match=f"^{INVALID_REMOTE_MESSAGE}$") as exc_info:
            parse_remote_selection(query)
        assert isinstance(exc_info.value, ValueError)
        assert CANARY not in str(exc_info.value)


def test_validate_remote_accepts_only_origin_and_upstream() -> None:
    validate_remote("origin")
    validate_remote("upstream")
    for bad in ("", " ", "Origin", "other", None, CANARY):
        with pytest.raises(GitHubSelectionError, match=f"^{INVALID_REMOTE_MESSAGE}$"):
            validate_remote(bad)


def test_refresh_query_requires_an_exact_paired_target_identity() -> None:
    # ported: GitHubDashboardServiceTests.refreshQueryRequiresAnExactPairedTargetIdentity
    assert parse_refresh_selection(
        {
            "remote": ["upstream"],
            "expectedHost": ["ghe.example.com"],
            "expectedRepository": ["team/service"],
        }
    ) == RefreshSelection("upstream", "ghe.example.com", "team/service")
    assert parse_refresh_selection({}) == RefreshSelection("origin", None, None)

    precedence_cases: list[tuple[dict[str, list[str | None] | None], str]] = [
        ({"Remote": ["origin"], "foo": ["1"]}, INVALID_REMOTE_MESSAGE),
        ({"remote": ["bad"], "foo": ["1"]}, INVALID_REMOTE_MESSAGE),
        ({"foo": ["1"]}, INVALID_REFRESH_QUERY_MESSAGE),
        ({"foo": [CANARY]}, INVALID_REFRESH_QUERY_MESSAGE),
        ({"ExpectedHost": ["github.com"], "expectedRepository": ["team/service"]}, INVALID_REFRESH_QUERY_MESSAGE),
        (
            {"expectedHost": ["github.com"], "expectedRepository": ["team/service"], "extra": ["x"]},
            INVALID_REFRESH_QUERY_MESSAGE,
        ),
        ({"expectedHost": ["github.com"]}, INVALID_TARGET_IDENTITY_MESSAGE),
        ({"expectedRepository": ["team/service"]}, INVALID_TARGET_IDENTITY_MESSAGE),
        ({"expectedHost": [""], "expectedRepository": ["team/service"]}, INVALID_TARGET_IDENTITY_MESSAGE),
        ({"expectedHost": [" "], "expectedRepository": ["team/service"]}, INVALID_TARGET_IDENTITY_MESSAGE),
        ({"expectedHost": [None], "expectedRepository": ["team/service"]}, INVALID_TARGET_IDENTITY_MESSAGE),
        (
            {"expectedHost": ["github.com", "github.com"], "expectedRepository": ["team/service"]},
            INVALID_TARGET_IDENTITY_MESSAGE,
        ),
        ({"expectedHost": ["github.com"], "expectedRepository": ["service"]}, INVALID_TARGET_IDENTITY_MESSAGE),
        ({"expectedHost": ["github.com"], "expectedRepository": ["a/b/c"]}, INVALID_TARGET_IDENTITY_MESSAGE),
        ({"expectedHost": ["a" * 254], "expectedRepository": ["team/service"]}, INVALID_TARGET_IDENTITY_MESSAGE),
        ({"expectedHost": ["github.com\n"], "expectedRepository": ["team/service"]}, INVALID_TARGET_IDENTITY_MESSAGE),
        ({"expectedHost": ["github.com"], "expectedRepository": ["team/service\n"]}, INVALID_TARGET_IDENTITY_MESSAGE),
        ({"expectedHost": ["github.com"], "expectedRepository": ["team/serv ice"]}, INVALID_TARGET_IDENTITY_MESSAGE),
        ({"expectedHost": [CANARY], "expectedRepository": ["team/service"]}, INVALID_TARGET_IDENTITY_MESSAGE),
    ]
    for query, expected_message in precedence_cases:
        with pytest.raises(GitHubSelectionError, match=f"^{expected_message}$") as exc_info:
            parse_refresh_selection(query)
        assert CANARY not in str(exc_info.value)


def test_validate_expected_target_and_large_query_linear_rejection() -> None:
    validate_expected_target(None, None)
    validate_expected_target("github.com", "team/service")
    validate_expected_target("a" * 253, "a_b.1/c-d.2")
    with pytest.raises(GitHubSelectionError, match=f"^{INVALID_TARGET_IDENTITY_MESSAGE}$"):
        validate_expected_target("github.com", "team/" + ("a" * 1_000_000) + "!")

    large_query = {f"k{i}": ["v"] for i in range(10_000)}
    with pytest.raises(GitHubSelectionError, match=f"^{INVALID_REFRESH_QUERY_MESSAGE}$"):
        parse_refresh_selection(large_query)
