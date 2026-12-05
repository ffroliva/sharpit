"""Property tests for request-host and settings-mode parsing."""

from __future__ import annotations

from hypothesis import given, settings
from hypothesis import strategies as st

from sharpit.engine.guard import extract_request_host
from sharpit.settings import parse_mode

_EXAMPLES = 500
_MODE_INPUTS = st.one_of(st.none(), st.booleans(), st.text(), st.integers(), st.binary())


@settings(max_examples=_EXAMPLES, deadline=None)
@given(value=st.one_of(st.text(), st.none()))
def test_extract_request_host_never_raises(value: str | None) -> None:
    extract_request_host(value)


@settings(max_examples=_EXAMPLES, deadline=None)
@given(value=st.one_of(st.text(), st.none()))
def test_an_accepted_request_host_round_trips(value: str | None) -> None:
    """Accepted means the parser returns a non-None host."""
    host = extract_request_host(value)
    if host is not None:
        authority = f"[{host}]" if ":" in host else host
        assert extract_request_host(authority) == host


@settings(max_examples=_EXAMPLES, deadline=None)
@given(value=_MODE_INPUTS)
def test_parse_mode_never_raises(value: object) -> None:
    parse_mode(value)


@settings(max_examples=_EXAMPLES, deadline=None)
@given(value=_MODE_INPUTS)
def test_an_accepted_mode_round_trips(value: object) -> None:
    """Accepted means the parser returns one of its three mode strings."""
    mode = parse_mode(value)
    if mode is not None:
        assert parse_mode(mode) == mode
