"""Outbound-URL sink parsing, normalization, and masking (L3.10 Part B, ported from BootUI RequestInputSinks.Url).

Raw and redacted hashes are per-process keyed (``os.urandom(32)``, blake2b) over the match text, which contains
decoded path and query values; hashes are kept in memory for confirmation only and never emitted.
"""

from __future__ import annotations

import re
from collections.abc import Sequence
from dataclasses import dataclass
from typing import TYPE_CHECKING
from urllib.parse import unquote, unquote_plus, urlsplit

from sharpit.engine.masking import Masker, is_secret_value
from sharpit.engine.sensors.sinks.sql import display_name, intake_masker
from sharpit.engine.sqltext import MASK

if TYPE_CHECKING:
    pass

Span = tuple[int, int, int]

SEPARATOR = "\x00"
MAX_FIRST_LINE = 8192

_UUID_RE = re.compile(r"[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}")
_METHOD_RE = re.compile(rb"[!#$%&'*+\-.^_`|~0-9A-Za-z]+")
_COMMON_METHODS = frozenset((b"GET", b"POST", b"PUT", b"DELETE", b"PATCH", b"HEAD", b"OPTIONS"))
_MATRIX_SEP = re.compile(r"([&;])")
_HTTPS_CACHE: dict[type[object], bool] = {}
_HTTPS_CACHE_MAX = 256


def _looks_like_id(segment: str) -> bool:
    return (segment.isascii() and segment.isdigit()) or _UUID_RE.fullmatch(segment) is not None


def normalize_path(path: str) -> str:
    """Replace digit and UUID path segments with ``{id}`` (RestClientTraceGrouping.normalizePath)."""
    if not path or not path.strip():
        return "/"
    parts = [f"/{'{id}' if _looks_like_id(seg) else seg}" for seg in path.split("/") if seg]
    return "".join(parts) if parts else "/"


def redact_span(
    text: str,
    from_idx: int,
    to_idx: int,
    spans: Sequence[Span],
    names: Sequence[str | None],
) -> str | None:
    """Redact matched spans inside ``[from_idx, to_idx)``, or return None if a span crosses either bound."""
    inside: list[Span] = []
    for idx, start, end in spans:
        if end <= from_idx or start >= to_idx:
            continue
        if start < from_idx or end > to_idx:
            return None
        inside.append((idx, start, end))
    if not inside:
        return text[from_idx:to_idx]
    out: list[str] = []
    cursor = from_idx
    for idx, start, end in sorted(inside, key=lambda span: (span[1], -span[2])):
        if end <= cursor:
            continue
        if start >= cursor:
            raw_label = names[idx] if 0 <= idx < len(names) else None
            label = "param" if raw_label is None else raw_label
            out.extend((text[cursor:start], "{", label, "}"))
        cursor = end
    out.append(text[cursor:to_idx])
    return "".join(out)


def _mask_matrix_part(part: str) -> str:
    name, sep, _value = part.partition("=")
    return f"{name}={MASK}" if sep else MASK


def _mask_segment(segment: str, intake: Masker) -> str:
    if not segment:
        return segment
    if intake.holds_never_shown(segment) or is_secret_value(segment):
        return MASK
    if ";" not in segment:
        return segment
    head, sep, rest = segment.partition(";")
    if intake.holds_never_shown(head) or is_secret_value(head):
        head = MASK
    parts = _MATRIX_SEP.split(rest)
    masked_rest = "".join(part if part in ("", "&", ";") else _mask_matrix_part(part) for part in parts)
    return head + sep + masked_rest


def _mask_query_key(key: str, intake: Masker) -> str:
    return MASK if (intake.holds_never_shown(key) or is_secret_value(key)) else key


def mask_url_target(target: str, masker: Masker | None = None) -> str:
    """Mask secret path segments, matrix parameters, and secret-looking query keys at every exposure."""
    if not target or target.startswith("("):
        return target
    intake = intake_masker(masker)
    scheme_end = target.find("://")
    if scheme_end < 0:
        return MASK if intake.holds_never_shown(target) else target
    auth_start = scheme_end + 3
    slash_at = target.find("/", auth_start)
    if slash_at < 0:
        return MASK if intake.holds_never_shown(target) else target
    origin = target[:slash_at]
    if intake.holds_never_shown(origin):
        origin = f"{target[:auth_start]}{MASK}"
    rest = target[slash_at:]
    segments = rest.split("/")
    for i, seg in enumerate(segments):
        if "?" in seg and i == len(segments) - 1:
            before_q, q_sep, after_q = seg.partition("?")
            masked_path = _mask_segment(before_q, intake)
            masked_keys = "&".join(_mask_query_key(k, intake) for k in after_q.split("&"))
            segments[i] = masked_path + q_sep + masked_keys
        else:
            segments[i] = _mask_segment(seg, intake)
    return origin + "/".join(segments)


def _build_origin(scheme: str, host: str, port: int | None) -> str:
    low_scheme = scheme if scheme in ("http", "https") else scheme.lower()
    clean_host = host.rpartition("@")[2] if "@" in host else host
    if not clean_host.islower():
        clean_host = clean_host.lower()
    if ":" in clean_host and not clean_host.startswith("["):
        clean_host = f"[{clean_host}]"
    if port is not None and not ((low_scheme == "http" and port == 80) or (low_scheme == "https" and port == 443)):
        return f"{low_scheme}://{clean_host}:{port}"
    return f"{low_scheme}://{clean_host}"


def _is_https_class(cls: type[object]) -> bool:
    cached = _HTTPS_CACHE.get(cls)
    if cached is not None:
        return cached
    result = any("HTTPS" in base.__name__ for base in cls.__mro__)
    if len(_HTTPS_CACHE) >= _HTTPS_CACHE_MAX:
        _HTTPS_CACHE.clear()
    _HTTPS_CACHE[cls] = result
    return result


def _conn_origin(conn: object) -> str | None:
    try:
        fields = vars(conn)
    except TypeError:
        return None
    tunnel_host = fields.get("_tunnel_host")
    if isinstance(tunnel_host, str) and tunnel_host:
        host = tunnel_host
        port_val = fields.get("_tunnel_port")
    else:
        dns_host = fields.get("_dns_host")
        raw_host = dns_host if isinstance(dns_host, str) and dns_host else fields.get("host")
        if not isinstance(raw_host, str) or not raw_host:
            return None
        host = raw_host
        port_val = fields.get("port")
    cls = type(conn)
    https = _HTTPS_CACHE.get(cls)
    if https is None:
        https = _is_https_class(cls)
    if "@" in host or ":" in host or not host.isascii():
        port = port_val if type(port_val) is int and port_val > 0 else None
        return _build_origin("https" if https else "http", host, port)
    host_l = host.lower()
    scheme = "https" if https else "http"
    if type(port_val) is int and port_val > 0 and port_val != (443 if https else 80):
        return f"{scheme}://{host_l}:{port_val}"
    return f"{scheme}://{host_l}"


def _decode_path(raw_path: str) -> str:
    if not raw_path:
        return "/"
    decoded = unquote(raw_path, errors="replace") if "%" in raw_path else raw_path
    if SEPARATOR in decoded:
        decoded = decoded.replace(SEPARATOR, "\ufffd")
    return decoded or "/"


def _fast_match_text(origin: str, raw_path: str, raw_query: str) -> str:
    decoded_path = _decode_path(raw_path)
    if not raw_query:
        return f"{origin}{SEPARATOR}{decoded_path}"
    if (
        "%" not in raw_query
        and "+" not in raw_query
        and SEPARATOR not in raw_query
        and "&" not in raw_query
        and "=" in raw_query
    ):
        return f"{origin}{SEPARATOR}{decoded_path}{SEPARATOR}{raw_query}"
    parts = [origin, decoded_path]
    decode_query = "%" in raw_query or "+" in raw_query
    for pair in raw_query.split("&"):
        key_raw, eq, val_raw = pair.partition("=")
        if decode_query:
            key = unquote_plus(key_raw, errors="replace")
            val = unquote_plus(val_raw, errors="replace") if eq else ""
        else:
            key = key_raw
            val = val_raw if eq else ""
        if SEPARATOR in key:
            key = key.replace(SEPARATOR, "\ufffd")
        if SEPARATOR in val:
            val = val.replace(SEPARATOR, "\ufffd")
        parts.append(f"{key}={val}")
    return SEPARATOR.join(parts)


def _url_match_text_slow(raw_url: str) -> str | None:
    try:
        parsed = urlsplit(raw_url)
        port = parsed.port
        hostname = parsed.hostname
    except ValueError:
        return None
    scheme = parsed.scheme.lower()
    if scheme not in ("http", "https") or not hostname:
        return None
    return _fast_match_text(_build_origin(scheme, hostname, port), parsed.path, parsed.query)


def url_match_text(raw_url: str) -> str | None:
    """Fast match-text extraction for ``urllib.Request`` without allocating a ``Url`` on misses."""
    if raw_url.startswith("https://"):
        scheme_len = 8
    elif raw_url.startswith("http://"):
        scheme_len = 7
    else:
        return _url_match_text_slow(raw_url)
    slash_at = raw_url.find("/", scheme_len)
    if (
        slash_at <= scheme_len
        or "#" in raw_url
        or "%" in raw_url
        or "+" in raw_url
        or "&" in raw_url
        or SEPARATOR in raw_url
    ):
        return _url_match_text_slow(raw_url)
    netloc = raw_url[scheme_len:slash_at]
    if "@" in netloc or ":" in netloc or "[" in netloc or not netloc.islower() or not raw_url.isprintable():
        return _url_match_text_slow(raw_url)
    origin = raw_url[:slash_at]
    rest = raw_url[slash_at:]
    if "?" not in rest:
        return f"{origin}{SEPARATOR}{rest}"
    raw_path, _, raw_query = rest.partition("?")
    if not raw_query:
        return f"{origin}{SEPARATOR}{raw_path}"
    suffix = raw_query if "=" in raw_query else f"{raw_query}="
    return f"{origin}{SEPARATOR}{raw_path}{SEPARATOR}{suffix}"


def _parse_send_line(data: object) -> str | None:
    """Validate and decode the request target from ``http.client.send`` within 8 KiB, never touching bodies."""
    if type(data) is not bytes and type(data) is not bytearray:
        return None
    crlf = data.find(b"\r\n", 0, MAX_FIRST_LINE)
    if crlf < 12 or not (48 <= data[crlf - 1] <= 57) or not data.endswith(b" HTTP/1.", 0, crlf - 1):
        return None
    sp1 = data.find(b" ", 0, crlf)
    sp2 = crlf - 9
    if sp1 <= 0 or sp1 >= sp2 - 1 or data.find(b" ", sp1 + 1, sp2) != -1:
        return None
    method_bytes = data[:sp1] if type(data) is bytes else bytes(data[:sp1])
    if method_bytes not in _COMMON_METHODS and (
        method_bytes == b"CONNECT" or _METHOD_RE.fullmatch(method_bytes) is None
    ):
        return None
    target_str = data[sp1 + 1 : sp2].decode("utf-8", "replace")
    return None if target_str == "*" else target_str


def _origin_target_text(conn: object, target_str: str) -> str | None:
    origin = _conn_origin(conn)
    if origin is None:
        return None
    if "#" in target_str:
        target_str = target_str.partition("#")[0]
    if "?" not in target_str:
        return f"{origin}{SEPARATOR}{_decode_path(target_str)}"
    if "%" not in target_str and "+" not in target_str and SEPARATOR not in target_str:
        raw_path, _, raw_query = target_str.partition("?")
        if not raw_query:
            return f"{origin}{SEPARATOR}{raw_path or '/'}"
        if "&" not in raw_query and "=" in raw_query:
            return f"{origin}{SEPARATOR}{raw_path or '/'}{SEPARATOR}{raw_query}"
    raw_path, _, raw_query = target_str.partition("?")
    return _fast_match_text(origin, raw_path, raw_query)


def _send_match_text_slow(conn: object, data: object) -> str | None:
    target_str = _parse_send_line(data)
    if target_str is None:
        return None
    if target_str[0] == "/":
        return _origin_target_text(conn, target_str)
    if target_str[:8].lower().startswith(("http://", "https://")):
        return url_match_text(target_str)
    return None


def send_match_text(conn: object, data: object) -> str | None:
    """Fast match-text extraction for ``http.client.send`` without allocating a ``Url`` on misses."""
    if type(data) is not bytes:
        return _send_match_text_slow(conn, data)
    crlf = data.find(b"\r\n", 0, MAX_FIRST_LINE)
    if crlf < 12 or not (48 <= data[crlf - 1] <= 57) or not data.endswith(b" HTTP/1.", 0, crlf - 1):
        return None
    sp1 = data.find(b" ", 0, crlf)
    sp2 = crlf - 9
    if sp1 <= 0 or sp1 >= sp2 - 1 or data[:sp1] not in _COMMON_METHODS:
        return _send_match_text_slow(conn, data)
    if data[sp1 + 1] != 47:
        return _send_match_text_slow(conn, data)
    target = data[sp1 + 1 : sp2].decode("utf-8", "replace")
    if " " in target or "#" in target or "%" in target or "+" in target or "&" in target or SEPARATOR in target:
        return _send_match_text_slow(conn, data)
    origin = _conn_origin(conn)
    if origin is None:
        return None
    if "?" not in target:
        return f"{origin}{SEPARATOR}{target}"
    raw_path, _, raw_query = target.partition("?")
    if not raw_query:
        return f"{origin}{SEPARATOR}{raw_path}"
    suffix = raw_query if "=" in raw_query else f"{raw_query}="
    return f"{origin}{SEPARATOR}{raw_path}{SEPARATOR}{suffix}"


@dataclass(frozen=True, slots=True)
class Url:
    """A parsed outbound URL and its component boundaries inside ``text``."""

    text: str
    origin: str
    path_start: int
    path_end: int
    key_spans: tuple[tuple[int, int], ...]

    @classmethod
    def _from_parts(cls, origin: str, raw_path: str, raw_query: str) -> Url:
        decoded_path = _decode_path(raw_path)
        path_start = len(origin) + 1
        path_end = path_start + len(decoded_path)
        if not raw_query:
            return cls(f"{origin}{SEPARATOR}{decoded_path}", origin, path_start, path_end, ())
        parts = [origin, decoded_path]
        key_spans: list[tuple[int, int]] = []
        pos = path_end
        decode_query = "%" in raw_query or "+" in raw_query
        for pair in raw_query.split("&"):
            key_raw, eq, val_raw = pair.partition("=")
            if decode_query:
                key = unquote_plus(key_raw, errors="replace")
                val = unquote_plus(val_raw, errors="replace") if eq else ""
            else:
                key = key_raw
                val = val_raw if eq else ""
            if SEPARATOR in key:
                key = key.replace(SEPARATOR, "\ufffd")
            if SEPARATOR in val:
                val = val.replace(SEPARATOR, "\ufffd")
            key_start = pos + 1
            key_end = key_start + len(key)
            key_spans.append((key_start, key_end))
            parts.append(f"{key}={val}")
            pos = key_end + 1 + len(val)
        return cls(SEPARATOR.join(parts), origin, path_start, path_end, tuple(key_spans))

    @classmethod
    def of(cls, raw_url: str) -> Url | None:
        """Parse a full URL string into a ``Url``, stripping userinfo and fragment."""
        try:
            parsed = urlsplit(raw_url)
            port = parsed.port
            hostname = parsed.hostname
        except ValueError:
            return None
        scheme = parsed.scheme.lower()
        if scheme not in ("http", "https") or not hostname:
            return None
        origin = _build_origin(scheme, hostname, port)
        return cls._from_parts(origin, parsed.path, parsed.query)

    @classmethod
    def from_request_line(cls, conn: object, data: object) -> Url | None:
        """Parse an ``http.client.send`` connection and buffer without consuming bodies or calling properties."""
        target_str = _parse_send_line(data)
        if target_str is None:
            return None
        if target_str.startswith("/"):
            origin = _conn_origin(conn)
            if origin is None:
                return None
            without_frag = target_str.partition("#")[0]
            raw_path, _, raw_query = without_frag.partition("?")
            return cls._from_parts(origin, raw_path, raw_query)
        if target_str[:8].lower().startswith(("http://", "https://")):
            return cls.of(target_str)
        return None

    def target(
        self,
        spans: Sequence[Span],
        names: Sequence[str | None],
        masker: Masker | None = None,
    ) -> str | None:
        """Render the redacted and masked target, or None if a value matched in origin or crossed a bound."""
        intake = intake_masker(masker)
        if intake.holds_never_shown(self.origin):
            return None
        formatted = [display_name(name, intake) for name in names]
        host = redact_span(self.text, 0, len(self.origin), spans, formatted)
        path = redact_span(self.text, self.path_start, self.path_end, spans, formatted)
        if host is None or path is None or host != self.origin:
            return None
        normalized = normalize_path(path)
        masked_path = "/".join(_mask_segment(seg, intake) if seg else "" for seg in normalized.split("/"))
        if not masked_path:
            masked_path = "/"
        out: list[str] = [self.origin, masked_path]
        for idx, (key_start, key_end) in enumerate(self.key_spans):
            key = redact_span(self.text, key_start, key_end, spans, formatted)
            if key is None:
                return None
            out.append("?" if idx == 0 else "&")
            out.append(_mask_query_key(key, intake))
        rendered = "".join(out)
        return None if intake.holds_never_shown(rendered) else rendered
