"""Property tests of the guard's trust-boundary parsers: no input reaches an exception, and an accepted value is stable.

# derived: BootUI has no property tests; the properties come from the contract that a serialized http(s) origin is
# exactly ``scheme://host[:port]``, not from the parser under test.

The profile (``tests/conftest.py``) is derandomized: every run tries the same examples.
"""

from __future__ import annotations

import string

from hypothesis import example, given
from hypothesis import strategies as st

from sharpit.engine.guard import _parse_origin  # pyright: ignore[reportPrivateUsage]

_SCHEMES = st.sampled_from(["http", "https", "HTTP", "HtTpS", "ftp", "ws", ""])
_NAME = st.text(alphabet=string.ascii_letters + string.digits + "-._~", max_size=12)
_IPV6 = st.text(alphabet="0123456789abcdefABCDEF:.%", max_size=14).map(lambda text: f"[{text}]")
_PORT = st.one_of(st.just(""), st.text(alphabet=string.digits, max_size=7))
_NEAR_ORIGIN = st.builds(
    lambda scheme, host, colon, port, tail: f"{scheme}://{host}{colon}{port}{tail}",
    _SCHEMES,
    st.one_of(_NAME, _IPV6),
    st.sampled_from(["", ":"]),
    _PORT,
    st.sampled_from(["", "", "", "/", "/x", "?q", "#f", " ", "\t", "@h"]),
)
_ANY_ORIGIN = st.one_of(st.none(), st.text(max_size=40), _NEAR_ORIGIN)


@given(_ANY_ORIGIN)
@example("http://localhost:" + "9" * 5000)
@example("https://[::1]:" + "0" * 5000)
@example("http://" + "a" * 5000 + ":80")
def test_parse_origin_never_raises(value: str | None) -> None:
    result = _parse_origin(value)

    assert result is None or len(result) == 3


@given(_NEAR_ORIGIN)
@example("HTTPS://LocalHost")
@example("http://[::1]:80")
@example("http://localhost:65535")
def test_an_accepted_origin_reserialized_parses_to_the_same_tuple(value: str) -> None:
    parsed = _parse_origin(value)
    if parsed is None:
        return
    scheme, host, port = parsed
    authority = f"[{host}]" if ":" in host else host

    assert _parse_origin(f"{scheme}://{authority}:{port}") == parsed
