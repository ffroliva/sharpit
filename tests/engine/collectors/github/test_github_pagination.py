"""Unit tests for ``sharpit.engine.collectors.github.pagination`` (port of BootUI ``GitHubAlertPaginationTests``)."""

from __future__ import annotations

import pytest

from sharpit.engine.collectors.github.pagination import AlertPagination, PaginationError

PATH = "repos/owner/project/dependabot/alerts"
ENDPOINT = f"https://ghe.example/api/v3/{PATH}"
BASE = "https://ghe.example/api/v3/"
INVALID_MESSAGE = "GitHub returned invalid or unsupported alert pagination."


def _pagination(repository_id: int | None = None) -> AlertPagination:
    return AlertPagination(BASE, f"{PATH}?state=open&per_page=100", repository_id)


def test_traverses_every_numbered_page_instead_of_extrapolating_from_last() -> None:
    # ported: GitHubAlertPaginationTests.traversesEveryNumberedPageInsteadOfExtrapolatingFromLast
    pagination = _pagination()
    pagination.accept_page(40, "first")
    assert pagination.next_path([f'<{ENDPOINT}?page=3>; rel="last"']) == f"{PATH}?state=open&per_page=100&page=2"
    pagination.accept_page(60, "second")
    assert pagination.next_path([]) == f"{PATH}?state=open&per_page=100&page=3"
    pagination.accept_page(51, "third")
    assert pagination.next_path([]) is None
    assert pagination.count == 151


def test_canonicalizes_cursors_and_rejects_cycles_without_leaking_them() -> None:
    # ported: GitHubAlertPaginationTests.canonicalizesCursorsAndRejectsCyclesWithoutLeakingThem
    pagination = _pagination()
    assert (
        pagination.next_path(['<?after=private%2Fcursor%3D>; rel="next"'])
        == f"{PATH}?state=open&per_page=100&after=private%2Fcursor%3D"
    )
    with pytest.raises(PaginationError) as exc_info:
        pagination.next_path(['<?after=private%2fcursor%3d>; rel="next"'])
    assert "repeated" in str(exc_info.value)
    assert "private" not in str(exc_info.value)


def test_accepts_separate_link_headers_and_previous_cursor_on_the_terminal_page() -> None:
    # ported: GitHubAlertPaginationTests.acceptsSeparateLinkHeadersAndPreviousCursorOnTheTerminalPage
    pagination = _pagination()
    next_link = pagination.next_path(['<?after=cursor>; rel="next"', '<?before=previous>; rel="prev"'])
    assert next_link is not None
    assert next_link.endswith("&after=cursor")
    assert pagination.next_path(['<?before=cursor>; rel="prev"']) is None


def test_rejects_repeated_payload_without_counting_it_twice() -> None:
    # ported: GitHubAlertPaginationTests.rejectsRepeatedPayloadWithoutCountingItTwice
    pagination = _pagination()
    pagination.accept_page(100, "same page")
    with pytest.raises(PaginationError) as exc_info:
        pagination.accept_page(100, "same page")
    assert "repeated" in str(exc_info.value)
    assert pagination.count == 100


@pytest.mark.parametrize("variant", ["public-numbered", "public-cursor", "enterprise-numbered", "enterprise-cursor"])
def test_canonical_aliases_require_the_metadata_id_and_keep_the_trusted_named_endpoint(variant: str) -> None:
    # ported: GitHubAlertPaginationTests.canonicalAliasesRequireTheMetadataIdAndKeepTheTrustedNamedEndpoint
    base = "https://ghe.example/api/v3/" if variant.startswith("enterprise") else "https://api.github.com/"
    selector = "after=opaque" if variant.endswith("cursor") else "page=2"
    for suffix in ("dependabot/alerts", "code-scanning/alerts", "secret-scanning/alerts"):
        named_path = f"repos/owner/project/{suffix}"
        pagination = AlertPagination(base, f"{named_path}?state=open&per_page=100", 1300192)
        target = f"{base}repositories/1300192/{suffix}?state=open&per_page=100&{selector}"
        assert (
            pagination.next_path([f'<{target}>; rel="next"', f'<{target}>; rel="last"'])
            == f"{named_path}?state=open&per_page=100&{selector}"
        )
        assert pagination.next_path([]) is None


@pytest.mark.parametrize(
    "target",
    [
        "https://ghe.example/api/v3/repositories/1300193/dependabot/alerts?page=2",
        "https://ghe.example/api/v3/repositories/not-numeric/dependabot/alerts?page=2",
        "https://ghe.example/api/v3/repositories/1300192/code-scanning/alerts?page=2",
        "https://ghe.example/repositories/1300192/dependabot/alerts?page=2",
        "https://foreign.example/api/v3/repositories/1300192/dependabot/alerts?page=2",
    ],
)
def test_canonical_aliases_cannot_change_identity_endpoint_or_origin(target: str) -> None:
    # ported: GitHubAlertPaginationTests.canonicalAliasesCannotChangeIdentityEndpointOrOrigin
    pagination = _pagination(1300192)
    with pytest.raises(PaginationError) as exc_info:
        pagination.next_path([f'<{target}>; rel="next"'])
    assert str(exc_info.value) == INVALID_MESSAGE


def test_an_unresolved_metadata_id_cannot_be_inferred_from_the_first_canonical_link() -> None:
    # ported: GitHubAlertPaginationTests.anUnresolvedMetadataIdCannotBeInferredFromTheFirstCanonicalLink
    for repo_id in (None, 0, -1):
        pagination = _pagination(repo_id)
        with pytest.raises(PaginationError):
            pagination.next_path(
                ['<https://ghe.example/api/v3/repositories/1300192/dependabot/alerts?page=2>; rel="next"']
            )


# ported: GitHubAlertPaginationTests.validatesImplicitInitialFirstAndPreviousReferencesWithoutRequiringAForwardSelector
def test_validates_implicit_initial_first_and_previous_references_without_requiring_a_forward_selector() -> None:
    pagination = _pagination()
    next_link = pagination.next_path(
        [
            '<?state=open&per_page=100>; rel="first"',
            '<?state=open&per_page=100>; rel="prev"',
            '<?page=2>; rel="next"',
        ]
    )
    assert next_link is not None
    assert next_link.endswith("&page=2")
    assert (
        pagination.next_path(['<?state=open&per_page=100>; rel="first"', '<?state=open&per_page=100>; rel="prev"'])
        is None
    )


def test_numbered_next_only_cannot_switch_to_cursor_traversal() -> None:
    # ported: GitHubAlertPaginationTests.numberedNextOnlyCannotSwitchToCursorTraversal
    pagination = _pagination()
    next_link = pagination.next_path(['<?page=2>; rel="next"'])
    assert next_link is not None
    assert next_link.endswith("&page=2")
    with pytest.raises(PaginationError):
        pagination.next_path(['<?after=opaque>; rel="next"'])


@pytest.mark.parametrize(
    "header",
    [
        '<?page=2>; rel="next", <?page=1>; rel="last"',
        '<?page=2>; rel="next", <?after=opaque>; rel="last"',
        '<?after=opaque>; rel="next", <?page=2>; rel="last"',
    ],
)
def test_contradictory_first_page_hints_cannot_authorize_another_request(header: str) -> None:
    # ported: GitHubAlertPaginationTests.contradictoryFirstPageHintsCannotAuthorizeAnotherRequest
    pagination = _pagination()
    links = [header]
    with pytest.raises(PaginationError):
        pagination.next_path(links)


@pytest.mark.parametrize("variant", ["decreasing-last", "next-beyond-last", "last-behind-current"])
def test_numbered_hints_stay_consistent_with_current_and_previously_advertised_pages(variant: str) -> None:
    # ported: GitHubAlertPaginationTests.numberedHintsStayConsistentWithCurrentAndPreviouslyAdvertisedPages
    pagination = _pagination()
    initial = {
        "decreasing-last": '<?page=2>; rel="next", <?page=3>; rel="last"',
        "next-beyond-last": '<?page=2>; rel="next", <?page=2>; rel="last"',
        "last-behind-current": '<?page=2>; rel="next"',
    }[variant]
    next_link = pagination.next_path([initial])
    assert next_link is not None
    assert next_link.endswith("&page=2")
    contradictory = {
        "decreasing-last": '<?page=3>; rel="next", <?page=2>; rel="last"',
        "next-beyond-last": '<?page=3>; rel="next"',
        "last-behind-current": '<?page=1>; rel="last"',
    }[variant]
    links = [contradictory]
    with pytest.raises(PaginationError):
        pagination.next_path(links)


@pytest.mark.parametrize(
    "header",
    [
        '<http://ghe.example/api/v3/repos/owner/project/dependabot/alerts?page=2>; rel="next"',
        '<https://ghe.example:8443/api/v3/repos/owner/project/dependabot/alerts?page=2>; rel="next"',
        '<https://elsewhere.example/api/v3/repos/owner/project/dependabot/alerts?page=2>; rel="next"',
        '<https://user@ghe.example/api/v3/repos/owner/project/dependabot/alerts?page=2>; rel="next"',
        '<https://ghe.example/api/v3/repos/other/project/dependabot/alerts?page=2>; rel="next"',
        '<https://ghe.example/api/v3/repos/owner/project/code-scanning/alerts?page=2>; rel="next"',
        '<https://ghe.example/repos/owner/project/dependabot/alerts?page=2>; rel="next"',
        '<?page=2#private>; rel="next"',
        '<?page=2&state=closed>; rel="next"',
        '<?page=2&per_page=1>; rel="next"',
        '<?page=2&sort=created>; rel="next"',
        '<?page=2&page=3>; rel="next"',
        '<?page=2&after=private>; rel="next"',
        '<?before=private>; rel="next"',
        '<?page=1>; rel="next"',
        '<?page=3>; rel="next"',
        '<?state=open&per_page=100>; rel="next"',
        '<?state=open&per_page=100>; rel="last"',
        '<?state=closed&per_page=100>; rel="first"',
        '<https://foreign.example/api/v3/repos/owner/project/dependabot/alerts?state=open&per_page=100>; rel="prev"',
        '<?page=0>; rel="last"',
        '<?page=2147483648>; rel="last"',
        '<?page=999999999999999999999999999999>; rel="next"',
        '<?after=%zz>; rel="next"',
        '<?after=%FF>; rel="next"',
        '<?after=private%0A>; rel="next"',
        '<?after=>; rel="next"',
        '<http://[invalid?page=2>; rel="last"',
        '<?page=2>; rel="next", <?page=3>; rel="next"',
        "private malformed header",
        "",
        '<?page=2>; rel="unsupported"',
    ],
)
def test_rejects_malformed_unsafe_or_unsupported_links_with_safe_errors(header: str) -> None:
    # ported: GitHubAlertPaginationTests.rejectsMalformedUnsafeOrUnsupportedLinksWithSafeErrors
    pagination = _pagination()
    links = [header]
    with pytest.raises(PaginationError) as exc_info:
        pagination.next_path(links)
    assert str(exc_info.value) == INVALID_MESSAGE


def test_cannot_complete_an_unsupported_last_cursor_without_a_next_link() -> None:
    # ported: GitHubAlertPaginationTests.cannotCompleteAnUnsupportedLastCursorWithoutANextLink
    pagination = _pagination()
    links = ['<?after=private>; rel="last"']
    with pytest.raises(PaginationError):
        pagination.next_path(links)


@pytest.mark.parametrize(
    "header",
    [
        '\u00a0<?page=2>; rel="next"',
        '<?page=2>;\u00a0rel="next"',
        '<?page=\u0663>; rel="next"',
        '<?after=%2>; rel="next"',
        '<?page=2#>; rel="next"',
        '<\x00?page=2>; rel="next"',
        '<\x01?page=2>; rel="next"',
        '<?after=a|b>; rel="next"',
        '<\x7f?page=2>; rel="next"',
        '<?after=\x9f>; rel="next"',
        '<?after=a"b>; rel="next"',
        '<?after=a\\b>; rel="next"',
        '<?after=a^b>; rel="next"',
        '<?after=a`b>; rel="next"',
        '<?after=a{b>; rel="next"',
        '<?after=a}b>; rel="next"',
        '<?after=a\u00a0b>; rel="next"',
        '<https://evil\\@ghe.example/api/v3/repos/owner/project/dependabot/alerts?page=2>; rel="next"',
        '<https://@ghe.example/api/v3/repos/owner/project/dependabot/alerts?page=2>; rel="next"',
        '<https://a@b@ghe.example/api/v3/repos/owner/project/dependabot/alerts?page=2>; rel="next"',
        '<https://ghe.example:abc/api/v3/repos/owner/project/dependabot/alerts?page=2>; rel="next"',
        '<https://ghe.example:99999/api/v3/repos/owner/project/dependabot/alerts?page=2>; rel="next"',
        '<?page=2%0A>; rel="next"',
        '<?page=2>; rel="next"\ntrailing',
    ],
)
def test_link_parser_python_leniency(header: str) -> None:
    pagination = _pagination()
    links = [header]
    with pytest.raises(PaginationError) as exc_info:
        pagination.next_path(links)
    assert str(exc_info.value) == INVALID_MESSAGE


def test_cursor_reencoding_matches_java_url_encoder() -> None:
    pagination = _pagination()
    assert (
        pagination.next_path(['<?after=a~b*c+d%2Fe>; rel="next"'])
        == f"{PATH}?state=open&per_page=100&after=a%7Eb*c+d%2Fe"
    )


def test_rejects_count_overflow_and_invalid_page_sizes() -> None:
    pagination = _pagination()
    for bad in (-1, 101):
        with pytest.raises(PaginationError) as exc_info:
            pagination.accept_page(bad, f"bad-{bad}")
        assert str(exc_info.value) == INVALID_MESSAGE
    pagination._count = 2**31 - 10  # type: ignore[attr-defined]  # pyright: ignore[reportPrivateUsage]
    with pytest.raises(PaginationError) as exc_info:
        pagination.accept_page(11, "overflow")
    assert str(exc_info.value) == "GitHub alert count exceeds the supported range."
    assert pagination.count == 2**31 - 10
