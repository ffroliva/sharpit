"""Request guard (port of BootUI ``LocalhostGuard``, ``ApiTokenAuthenticator``, ``PanelAccessFilter``).

Order: trusted source -> Host allow-list -> cross-site (every method, and the full origin on API paths: sharpit
deviations) -> token for untrusted sources on API paths -> panel access. Nothing here resolves names or opens sockets.
"""

from __future__ import annotations

import hmac
import ipaddress
import re
import secrets
import sys
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from functools import lru_cache
from pathlib import Path

from sharpit.engine.advisors.dismissals import owning_panel
from sharpit.engine.panels import disabled_reason, panel_for_api_path, read_only_reason
from sharpit.settings import PanelSettings, SharpitSettings

SESSION_COOKIE = "SHARPIT_SESSION"

MESSAGE_NON_LOOPBACK_SOURCE = (
    "sharpit is restricted to loopback requests. Set SHARPIT_ALLOW_NON_LOCALHOST=true to override, "
    "add a trusted source range to SHARPIT_TRUSTED_PROXIES, or (when running in a container) "
    "set SHARPIT_TRUST_CONTAINER_GATEWAY=AUTO to trust the auto-detected container gateway."
)
# sharpit deviation (Task P1): a loopback peer denied only because a forwarding header is present is told why
MESSAGE_FORWARDED_SOURCE = (
    "sharpit is restricted to loopback requests, and a request carrying a forwarding or client-address header "
    "(for example Forwarded, X-Forwarded-For, X-Real-IP or CF-Connecting-IP) never counts as loopback. Add the "
    "proxy's address to SHARPIT_TRUSTED_PROXIES, or set SHARPIT_ALLOW_NON_LOCALHOST=true and authenticate with the "
    "sharpit token."
)
MESSAGE_DISALLOWED_HOST = (
    "sharpit rejected an unrecognized Host header. Add it to SHARPIT_ALLOWED_HOSTS to allow this hostname."
)
MESSAGE_CROSS_SITE = "sharpit rejected a cross-site request."
AUTHENTICATION_REQUIRED_MESSAGE = "sharpit authentication required"
AUTHENTICATION_CHALLENGE = 'Bearer realm="sharpit"'
PANEL_ACCESS_DENIED = "sharpit panel access denied"

_BUILT_IN_ALLOWED_HOSTS = frozenset({"localhost", "127.0.0.1", "::1", "0:0:0:0:0:0:0:1"})
_SAFE_METHODS = frozenset({"GET", "HEAD", "OPTIONS"})
# sharpit deviation: a header a proxy, CDN or tunnel adds to carry the caller's address. Best-effort, not complete:
# the prefixes and the name pattern cover families, the set names the known platform headers.
_FORWARDED_PREFIXES = ("x-forwarded-", "cf-connecting-")
_FORWARDED_SUFFIXES = ("-ip", "-ipv4", "-ipv6", "-addr", "-address", "-for")  # a linear check before the pattern runs
_FORWARDED_NAME = re.compile(
    r"(?:client|real|remote|connecting|originating|forwarded).*-(?:ip|ipv[46]|addr|address|for)$"
)
_FORWARDED_HEADERS = frozenset(
    (
        "forwarded", "via", "x-real-ip", "true-client-ip", "x-client-ip", "client-ip", "x-cluster-client-ip",
        "fastly-client-ip", "fly-client-ip", "akamai-client-ip", "proxy-client-ip", "wl-proxy-client-ip",
        "x-envoy-external-address", "x-original-forwarded-for", "forwarded-for", "cf-pseudo-ipv4",
        "cloudfront-viewer-address", "x-azure-clientip", "x-azure-socketip", "x-appengine-user-ip",
        "x-vercel-forwarded-for", "x-vercel-proxied-for", "x-originating-ip", "x-remote-ip", "x-remote-addr",
        "x-nf-client-connection-ip", "x-sucuri-clientip",
    )
)  # fmt: skip


def has_forwarding_header(headers: Mapping[str, str]) -> bool:
    """True when any header name (lower case) says the request came through a layer that knows the caller's address."""
    return any(map(_is_forwarding_name, headers))


@lru_cache(maxsize=256)  # by name alone, which repeats on every request; a header value never comes here
def _is_forwarding_name(name: str) -> bool:
    return (
        name in _FORWARDED_HEADERS
        or name.startswith(_FORWARDED_PREFIXES)
        or (name.endswith(_FORWARDED_SUFFIXES) and _FORWARDED_NAME.search(name) is not None)
    )


# port of BootUiGlobalWritePolicy
_GLOBAL_WRITE_SUBJECTS = {"/dismissed-rules": "dismissed-rules", "/dismissed-findings": "dismissed-findings"}
_DISMISSALS = "/dismissed-rules/"
_BEARER = "bearer "
_JAVA_TRIM = "".join(chr(c) for c in range(0x21))  # Java String.trim() strips every char <= U+0020
# Java isBlank() whitespace, minus the Unicode spaces: a header is "absent" only when made of these (fail closed)
_BLANK = frozenset(chr(c) for c in (0x20, 0x09, 0x0A, 0x0B, 0x0C, 0x0D, 0x1C, 0x1D, 0x1E, 0x1F))
_NAME_CHARS = frozenset("abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789-._~")
_IPV6_CHARS = frozenset("0123456789abcdefABCDEF:.")
_NUMERIC_IP_CHARS = frozenset("0123456789abcdef:.")
_HEX = frozenset("0123456789abcdefABCDEF")
_CONTAINER_MARKERS = (Path("/.dockerenv"), Path("/run/.containerenv"))
_DEFAULT_ROUTE = "00000000"

_IpAddress = ipaddress.IPv4Address | ipaddress.IPv6Address
_IpNetwork = ipaddress.IPv4Network | ipaddress.IPv6Network


@dataclass(frozen=True)
class RequestFacts:
    method: str
    peer: str | None
    headers: Mapping[str, str]  # lower-case keys
    api_sub_path: str | None  # path after api_path; None for the shell and assets
    scheme: str = "http"  # the request's own scheme (ASGI ``scope["scheme"]``)
    probe: bool = False


@dataclass(frozen=True)
class Denial:
    status: int
    body: dict[str, str]
    headers: tuple[tuple[str, str], ...] = ()


# --- Authority and origin parsing (port of LocalhostGuard.extractRequestHost / extractOriginHost) --------------------


def extract_request_host(value: str | None) -> str | None:
    """Lower-cased host of an authority-form ``Host`` value, or None when absent, blank or malformed."""
    if value is None:
        return None
    candidate = value.strip(_JAVA_TRIM)
    return _parse_authority(candidate) if candidate else None


def extract_origin_host(value: str | None) -> str | None:
    """Lower-cased host of a serialized http(s) origin; None for the opaque ``null`` origin or anything else."""
    origin = _parse_origin(value)
    return None if origin is None else origin[1]


def _parse_authority(candidate: str) -> str | None:
    parts = _split_authority(candidate)
    return None if parts is None else parts[0]


def _split_authority(candidate: str) -> tuple[str, str] | None:
    """``(lower-cased host, port digits or "")`` of an authority, or None when malformed."""
    if candidate.startswith("["):
        close = candidate.find("]")
        if close < 0:
            return None
        host, port_suffix = candidate[1:close], candidate[close + 1 :]
        if not _is_ipv6_literal(host):
            return None
    else:
        colon = candidate.find(":")
        host, port_suffix = (candidate[:colon], candidate[colon:]) if colon >= 0 else (candidate, "")
        if not _is_registered_name(host):
            return None
    if port_suffix and (port_suffix[0] != ":" or not all("0" <= c <= "9" for c in port_suffix[1:])):
        return None
    return host.lower(), port_suffix[1:]


_DEFAULT_PORTS = {"http": 80, "https": 443}
_MAX_PORT = 65535
_MAX_PORT_DIGITS = len(str(_MAX_PORT))
_ORIGIN_DELIMITERS = frozenset("/?#@")


def _parse_port(digits: str) -> int | None:
    """The port of a non-empty run of ASCII digits; None above 65535. A run longer than five digits is refused before
    ``int()`` sees it, which raises past 4300 digits."""
    if len(digits) > _MAX_PORT_DIGITS:
        return None
    port = int(digits)
    return port if port <= _MAX_PORT else None


def _origin_tuple(scheme: str, authority: str) -> tuple[str, str, int] | None:
    """``(scheme, host, port)`` with the scheme's default port filled in; None when anything is unparseable."""
    parts = _split_authority(authority) if authority else None
    scheme = scheme.lower()
    if parts is None:
        return None
    host, digits = parts
    port = _parse_port(digits) if digits else _DEFAULT_PORTS.get(scheme)
    return None if port is None else (scheme, host, port)


def _request_origin(facts: RequestFacts) -> tuple[str, str, int] | None:
    host = facts.headers.get("host")
    return None if host is None else _origin_tuple(facts.scheme, host.strip(_JAVA_TRIM))


def _parse_origin(value: str | None) -> tuple[str, str, int] | None:
    """``(scheme, host, effective port)`` of a serialized http(s) origin, ``scheme://host[:port]``; else None.

    Strict as BootUI 2.6.0's ``extractOriginHost``: the value is not trimmed, and a path (a trailing slash included), a
    query, a fragment, userinfo, a control character, a trailing colon, a port above 65535 or any other scheme than
    ``http`` and ``https`` (case-insensitive) is refused, as is the opaque ``null`` origin. It does not use
    ``urllib.parse.urlsplit``, which silently removes tab and newline characters.
    """
    if value is None:
        return None
    scheme, sep, authority = value.partition("://")
    if not sep or scheme.lower() not in _DEFAULT_PORTS or not authority or authority.endswith(":"):
        return None
    if any(c in _ORIGIN_DELIMITERS or c < " " or c == "\x7f" for c in authority):
        return None
    return _origin_tuple(scheme, authority)


def _is_registered_name(host: str) -> bool:
    return bool(host) and all(c in _NAME_CHARS for c in host)


def _is_ipv6_literal(host: str) -> bool:
    address, sep, zone_id = host.partition("%")
    if not address or ":" not in address or not all(c in _IPV6_CHARS for c in address):
        return False
    return not sep or _is_registered_name(zone_id.replace("%", ""))


# --- Trusted source -------------------------------------------------------------------------------------------------


def _is_blank(value: str | None) -> bool:
    return value is None or all(c in _BLANK for c in value)


# the peer of almost every request to a local console, parsed once. A fixed table, not a cache: a proxy-aware server
# takes the peer from a request header, and no header value is kept
_LOOPBACK_LITERALS: Mapping[str, _IpAddress] = {text: ipaddress.ip_address(text) for text in ("127.0.0.1", "::1")}


def _parse_ip(value: str | None) -> _IpAddress | None:
    """Numeric IP literal only (never DNS); IPv4-mapped IPv6 unwraps to IPv4, as Java's InetAddress does."""
    if not value:
        return None
    if type(value) is str and (loopback := _LOOPBACK_LITERALS.get(value)) is not None:  # a server may send any type
        return loopback
    try:
        address = ipaddress.ip_address(value)  # no trimming: Java's getByName rejects padded input too
    except ValueError:
        return None
    if isinstance(address, ipaddress.IPv6Address) and address.ipv4_mapped is not None:
        return address.ipv4_mapped
    return address


@lru_cache(maxsize=64)
def _trusted_ranges(entries: tuple[str, ...]) -> tuple[_IpNetwork, ...]:
    """Port of ``CidrRange.parse``: an unparseable entry is skipped, so it can never widen access."""
    ranges: list[_IpNetwork] = []
    for entry in entries:
        address, slash, prefix = entry.strip().partition("/")
        address, prefix = address.strip(), prefix.strip()
        if address.startswith("[") and address.endswith("]") and len(address) > 2:
            address = address[1:-1]
        if not _is_numeric_ip_literal(address) or (slash and not (prefix.isascii() and prefix.isdigit())):
            continue
        try:
            network = ipaddress.ip_network(f"{address}/{prefix}" if slash else address, strict=False)
        except ValueError:
            continue
        ranges.append(network)
    return tuple(ranges)


def _is_numeric_ip_literal(value: str) -> bool:
    host = value.lower()
    return bool(host) and all(c in _NUMERIC_IP_CHARS for c in host) and (":" in host or "." in host)


def is_trusted_source(facts: RequestFacts, settings: SharpitSettings, gateway: str | None) -> bool:
    """Loopback or the detected container gateway with no forwarded header: the only callers that skip the token.

    sharpit deviation: any forwarding or client-address header voids trust, and a trusted-proxies range only admits
    the caller (it must still present the token), because the ASGI server may already have rewritten the peer.
    """
    if has_forwarding_header(facts.headers):
        return False
    address = _parse_ip(facts.peer)
    if address is None:
        return False
    mode = settings.trust_container_gateway.upper()
    return address.is_loopback or (mode in ("AUTO", "ON") and address == _parse_ip(gateway))


def _via_trusted_proxy(facts: RequestFacts, settings: SharpitSettings) -> bool:
    address = _parse_ip(facts.peer)
    return address is not None and any(address in n for n in _trusted_ranges(tuple(settings.trusted_proxies)))


# --- Token ----------------------------------------------------------------------------------------------------------


def remote_access_configured(settings: SharpitSettings) -> bool:
    return (
        settings.allow_non_localhost
        or bool(settings.trusted_proxies)
        or settings.trust_container_gateway.upper() != "OFF"
    )


def resolve_token(settings: SharpitSettings) -> tuple[str | None, bool]:
    """``(token, generated)``: the configured token, else a fresh 256-bit token when remote access is on."""
    configured = settings.authentication_token
    if configured and configured.strip():
        return configured, False
    if remote_access_configured(settings):
        return secrets.token_urlsafe(32), True
    return None, False


def _bearer(header: str | None) -> str | None:
    if header is None or len(header) <= len(_BEARER) or header[: len(_BEARER)].lower() != _BEARER:
        return None
    return header[len(_BEARER) :]


def _session_cookie(header: str | None) -> str | None:
    if not header:
        return None
    prefix = SESSION_COOKIE + "="
    for cookie in header.split(";"):
        candidate = cookie.strip()
        if candidate.startswith(prefix):
            return candidate[len(prefix) :]
    return None


def _matches(token: str, candidate: str | None) -> bool:
    return candidate is not None and hmac.compare_digest(token.encode(), candidate.encode())


def _authorized(facts: RequestFacts, token: str | None) -> bool:
    if not token:
        return False  # no server token: an untrusted source can never authenticate
    return _matches(token, _bearer(facts.headers.get("authorization"))) or _matches(
        token, _session_cookie(facts.headers.get("cookie"))
    )


# --- Decision -------------------------------------------------------------------------------------------------------


def _forbidden(message: str) -> Denial:
    return Denial(403, {"error": message})


def _panel_denied(panel: str, reason: str) -> Denial:
    return Denial(403, {"error": PANEL_ACCESS_DENIED, "panel": panel, "reason": reason})


_SAME_ORIGIN_SITES = frozenset({"same-origin", "none"})


def _is_cross_site(facts: RequestFacts, request_host: str | None) -> bool:
    """Port of ``LocalhostGuard.isCrossSiteWrite`` (BootUI 2.6.0) with sharpit's scope: ``Origin`` and
    ``Sec-Fetch-Site: cross-site`` are checked on every method, the ``Sec-Fetch-Site`` allow-list on writes only.

    sharpit deviations: the ``Sec-Fetch-Site`` allow-list is applied only to writes; on an API path a present ``Origin``
    must be the request's own origin, port included, whatever
    ``Sec-Fetch-Site`` says, so a page served from another local port cannot drive sharpit with a no-preflight
    "simple" request. A request whose own origin cannot be formed stays cross-site where that rule applies.
    """
    unsafe = facts.method not in _SAFE_METHODS
    fetch_site = facts.headers.get("sec-fetch-site")
    # ASCII only, so a Unicode look-alike of "same-origin" never passes
    asserted = fetch_site.lower() if fetch_site is not None and fetch_site.isascii() else None
    if fetch_site is not None and (
        fetch_site.casefold() == "cross-site" or (unsafe and asserted not in _SAME_ORIGIN_SITES)
    ):
        return True
    origin = facts.headers.get("origin")
    if origin is None:
        return False  # absent; a present but empty value is an origin that cannot be read, so it is cross-site
    parsed = _parse_origin(origin)
    if parsed is None or parsed[1] != request_host:
        return True
    if facts.api_sub_path is None and (asserted == "same-origin" or not unsafe):
        return False  # the browser's same-origin assertion survives a development proxy changing the upstream port
    expected = _request_origin(facts)
    return expected is None or parsed != expected


def _panel_access(method: str, sub_path: str, settings: SharpitSettings) -> Denial | None:
    unsafe = method not in _SAFE_METHODS
    if unsafe and settings.read_only:
        for prefix, subject in _GLOBAL_WRITE_SUBJECTS.items():
            if sub_path == prefix or sub_path.startswith(prefix + "/"):
                return _panel_denied(subject, read_only_reason(subject, True))
    if unsafe and sub_path.startswith(_DISMISSALS):
        return owning_panel_access(sub_path[len(_DISMISSALS) :], settings)
    panel = panel_for_api_path(sub_path)
    if panel is None:
        return None
    flags = settings.panels.get(panel.id, PanelSettings())
    if not flags.enabled:
        return _panel_denied(panel.id, disabled_reason(panel.id))
    if panel.action_capable and unsafe and (settings.read_only or flags.read_only):
        return _panel_denied(panel.id, read_only_reason(panel.id, settings.read_only))
    return None


def owning_panel_access(rule_id: str, settings: SharpitSettings, subject: str = "dismissed-rules") -> Denial | None:
    """Spec §8: dismissing a rule needs its advisor panel enabled and writable; an id with no owner reaches the
    route, which refuses it with a 400. The ``/dismissed-findings`` route calls it once it has parsed the body's
    ``ruleId`` (sharpit deviation: BootUI gates finding mutations with the global read-only only)."""
    owner = owning_panel(rule_id)
    if owner is None:
        return None
    flags = settings.panels.get(owner, PanelSettings())
    if not flags.enabled:
        return _panel_denied(subject, disabled_reason(owner))
    if flags.read_only:
        return _panel_denied(subject, read_only_reason(owner, False))
    return None


def decide_guard(
    facts: RequestFacts, settings: SharpitSettings, token: str | None, gateway: str | None
) -> Denial | None:
    """None when the request may proceed, else the response to send."""
    if facts.probe:
        return _forbidden("sharpit refused an internal probe request.")
    trusted = is_trusted_source(facts, settings, gateway)
    if not (trusted or settings.allow_non_localhost or _via_trusted_proxy(facts, settings)):
        forwarded = has_forwarding_header(facts.headers)
        return _forbidden(
            MESSAGE_FORWARDED_SOURCE if forwarded and not settings.trusted_proxies else MESSAGE_NON_LOOPBACK_SOURCE
        )
    host_header = facts.headers.get("host")
    request_host = extract_request_host(host_header)
    if not _is_blank(host_header):
        allowed = {h.strip(_JAVA_TRIM).lower() for h in settings.allowed_hosts}
        if request_host is None or (request_host not in _BUILT_IN_ALLOWED_HOSTS and request_host not in allowed):
            return _forbidden(MESSAGE_DISALLOWED_HOST)
    if _is_cross_site(facts, request_host):
        return _forbidden(MESSAGE_CROSS_SITE)
    if facts.api_sub_path is None:
        return None
    if not trusted and not _authorized(facts, token):
        return Denial(
            401,
            {"error": AUTHENTICATION_REQUIRED_MESSAGE},
            (("WWW-Authenticate", AUTHENTICATION_CHALLENGE), ("Cache-Control", "no-store")),
        )
    return _panel_access(facts.method, facts.api_sub_path, settings)


# --- Container gateway (port of ContainerGatewayDetector, route table only, no DNS) ---------------------------------


def _in_container() -> bool:
    if sys.platform != "linux":
        return False
    try:
        return any(marker.exists() for marker in _CONTAINER_MARKERS)
    except OSError:
        return False


def detect_container_gateway(
    route_file: Path = Path("/proc/net/route"), in_container: Callable[[], bool] = _in_container
) -> str | None:
    """Default-route IPv4 gateway from the route table, only inside a container; None anywhere else."""
    if not in_container():
        return None
    try:
        lines = route_file.read_text(encoding="ascii", errors="replace").splitlines()
    except OSError:
        return None
    for line in lines:
        columns = line.split()
        if len(columns) < 3:
            continue
        destination, gw = columns[1], columns[2]
        if destination.upper() != _DEFAULT_ROUTE or gw.upper() == _DEFAULT_ROUTE:
            continue
        if len(gw) == 8 and all(c in _HEX for c in gw):
            return str(ipaddress.IPv4Address(bytes.fromhex(gw)[::-1]))
    return None
