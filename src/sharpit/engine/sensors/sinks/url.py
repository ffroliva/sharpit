"""Outbound-URL sink parsing, normalization, and masking (L3.10 Part B, ported from BootUI RequestInputSinks.Url).

Raw and redacted hashes are per-process keyed (``os.urandom(32)``, blake2b) over the match text, which contains
decoded path and query values; hashes are kept in memory for confirmation only and never emitted.
"""

from __future__ import annotations

import re
import types
from collections.abc import Sequence
from dataclasses import dataclass
from typing import Any, cast
from urllib.parse import unquote, unquote_plus, urlsplit

from sharpit.engine.masking import Masker, is_secret_value
from sharpit.engine.sensors.sinks.sql import NAME_NOT_KEPT, display_name, intake_masker
from sharpit.engine.sqltext import MASK

Span = tuple[int, int, int]

SEPARATOR = "\x00"
MAX_FIRST_LINE = 8192

_UUID_RE = re.compile(r"[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}")
_METHOD_RE = re.compile(rb"[!#$%&'*+\-.^_`|~0-9A-Za-z]+")
_COMMON_METHODS = frozenset((b"GET", b"POST", b"PUT", b"DELETE", b"PATCH", b"HEAD", b"OPTIONS"))
_MATRIX_SEP = re.compile(r"([&;])")
_C0_AND_SPACE = "".join(chr(code) for code in range(33))
_CONN_META_CACHE: dict[type[object], tuple[bool, Any]] = {}
_CONN_META_CACHE_MAX = 256


def _looks_like_id(segment: str) -> bool:
    return segment.isdecimal() or _UUID_RE.fullmatch(segment) is not None


def normalize_path(path: str) -> str:
    """Replace decimal digit and UUID path segments with ``{id}`` (RestClientTraceGrouping.normalizePath)."""
    if not path or not path.strip():
        return "/"
    parts = [f"/{'{id}' if _looks_like_id(seg) else seg}" for seg in path.split("/") if seg]
    return "".join(parts) if parts else "/"


def _emit_redacted(
    text: str,
    from_idx: int,
    length: int,
    covered: bytearray,
    at: Sequence[str | None],
) -> str:
    out: list[str] = []
    pos = 0
    while pos < length:
        if not covered[pos]:
            start = pos
            while pos < length and not covered[pos]:
                pos += 1
            out.append(text[from_idx + start : from_idx + pos])
        else:
            label = at[pos] or NAME_NOT_KEPT
            out.extend(("{", label, "}"))
            while pos < length and covered[pos]:
                pos += 1
    return "".join(out)


def redact_span(
    text: str,
    from_idx: int,
    to_idx: int,
    spans: Sequence[Span],
    names: Sequence[str | None],
) -> str | None:
    """Redact matched spans inside ``[from_idx, to_idx)``, or return None if a span crosses either bound."""
    # ported: RequestInputSinks.redact (:134-166)
    length = to_idx - from_idx
    if length <= 0:
        return ""
    covered = bytearray(length)
    matched = False
    at: list[str | None] = []
    for idx, start, end in spans:
        if end <= from_idx or start >= to_idx:
            continue
        if start < from_idx or end > to_idx:
            return None
        if not matched:
            at = [None] * length
            matched = True
        rel_start = start - from_idx
        rel_end = end - from_idx
        covered[rel_start:rel_end] = b"\x01" * (rel_end - rel_start)
        if at[rel_start] is None:
            raw_label = names[idx] if 0 <= idx < len(names) else None
            at[rel_start] = NAME_NOT_KEPT if raw_label is None else raw_label
    if not matched:
        return text[from_idx:to_idx]
    return _emit_redacted(text, from_idx, length, covered, at)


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


def _mask_last_segment(seg: str, intake: Masker) -> str:
    if "?" not in seg:
        return _mask_segment(seg, intake)
    before_q, q_sep, after_q = seg.rpartition("?")
    if ";" in before_q and before_q.endswith("="):
        return _mask_segment(seg, intake)
    masked_path = _mask_segment(before_q, intake)
    masked_keys = "&".join(
        _mask_segment(k, intake) if ";" in k else _mask_query_key(k, intake) for k in after_q.split("&")
    )
    return masked_path + q_sep + masked_keys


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
    last_idx = len(segments) - 1
    for i, seg in enumerate(segments):
        segments[i] = _mask_last_segment(seg, intake) if i == last_idx else _mask_segment(seg, intake)
    return origin + "/".join(segments)


def _build_origin(scheme: str, host: str, port: int | None, *, drop_default_port: bool = False) -> str:
    clean_host = host.rpartition("@")[2] if "@" in host else host
    if ":" in clean_host and not clean_host.startswith("["):
        clean_host = f"[{clean_host}]"
    if port is not None and not (
        drop_default_port and ((scheme == "http" and port == 80) or (scheme == "https" and port == 443))
    ):
        return f"{scheme}://{clean_host}:{port}"
    return f"{scheme}://{clean_host}"


def _cache_conn_meta(cls: type[object]) -> tuple[bool, Any]:
    mro = type.__getattribute__(cls, "__mro__")
    is_https = any("HTTPS" in base.__name__ for base in mro)
    dict_descr: Any = None
    for base in mro:
        ns = type.__getattribute__(base, "__dict__")
        if "__dict__" in ns:
            candidate = ns["__dict__"]
            if type(candidate) is types.GetSetDescriptorType:
                dict_descr = candidate
            break
    if len(_CONN_META_CACHE) >= _CONN_META_CACHE_MAX:
        _CONN_META_CACHE.clear()
    meta = (is_https, dict_descr)
    _CONN_META_CACHE[cls] = meta
    return meta


def _conn_origin(conn: object) -> str | None:
    cls = type(conn)
    meta = _CONN_META_CACHE.get(cls)
    if meta is None:
        meta = _cache_conn_meta(cls)
    https, dict_descr = meta
    if dict_descr is None:
        return None
    try:
        fields = dict_descr.__get__(conn)
    except Exception:  # noqa: BLE001
        return None
    if type(fields) is not dict:
        return None
    raw_fields = cast("dict[str, object]", fields)
    tunnel_host = raw_fields.get("_tunnel_host")
    if type(tunnel_host) is str and tunnel_host:
        host = tunnel_host
        port_val = raw_fields.get("_tunnel_port")
    else:
        dns_host = raw_fields.get("_dns_host")
        raw_host = dns_host if type(dns_host) is str and dns_host else raw_fields.get("host")
        if type(raw_host) is not str or not raw_host:
            return None
        host = raw_host
        port_val = raw_fields.get("port")
    if SEPARATOR in host:
        return None
    port = port_val if type(port_val) is int and port_val > 0 else None
    if "@" in host or ":" in host:
        return _build_origin("https" if https else "http", host, port, drop_default_port=True)
    prefix = "https://" if https else "http://"
    if port is not None and port != (443 if https else 80):
        return f"{prefix}{host}:{port}"
    return f"{prefix}{host}"


def _decode_component(raw: str, *, query: bool = False) -> str:
    if "%" in raw or (query and "+" in raw):
        decoded = unquote_plus(raw, errors="replace") if query else unquote(raw, errors="replace")
        if SEPARATOR not in decoded:
            return decoded
        # A decoded NUL cannot share the component separator: fall back to raw (RequestInputSinks.java:320-326).
        return raw.replace(SEPARATOR, "\ufffd") if SEPARATOR in raw else raw
    return raw.replace(SEPARATOR, "\ufffd") if SEPARATOR in raw else raw


def _iter_query_pairs(raw_query: str) -> list[tuple[str, str]]:
    trimmed = raw_query.rstrip("&")
    if not trimmed:
        return []
    decode_query = "%" in trimmed or "+" in trimmed
    pairs: list[tuple[str, str]] = []
    for pair in trimmed.split("&"):
        key_raw, eq, val_raw = pair.partition("=")
        if decode_query:
            key = _decode_component(key_raw, query=True)
            val = _decode_component(val_raw, query=True) if eq else ""
        else:
            key = key_raw.replace(SEPARATOR, "\ufffd") if SEPARATOR in key_raw else key_raw
            val = (val_raw.replace(SEPARATOR, "\ufffd") if SEPARATOR in val_raw else val_raw) if eq else ""
        pairs.append((key, val))
    return pairs


def _match_text_from_parts(origin: str, raw_path: str, raw_query: str) -> str:
    decoded_path = raw_path if ("%" not in raw_path and SEPARATOR not in raw_path) else _decode_component(raw_path)
    trimmed_query = raw_query.rstrip("&") if raw_query.endswith("&") else raw_query
    if not trimmed_query:
        return f"{origin}{SEPARATOR}{decoded_path}"
    if (
        "%" not in trimmed_query
        and "+" not in trimmed_query
        and SEPARATOR not in trimmed_query
        and "&" not in trimmed_query
    ):
        suffix = trimmed_query if "=" in trimmed_query else f"{trimmed_query}="
        return f"{origin}{SEPARATOR}{decoded_path}{SEPARATOR}{suffix}"
    parts = [origin, decoded_path]
    for key, val in _iter_query_pairs(trimmed_query):
        parts.append(f"{key}={val}")
    return SEPARATOR.join(parts)


def _split_url_slow(raw_url: str) -> tuple[str, str, str] | None:
    try:
        parsed = urlsplit(raw_url)
        port = parsed.port
        hostname = parsed.hostname
    except ValueError:
        return None
    if not parsed.scheme:
        return None
    clean = raw_url.lstrip(_C0_AND_SPACE)
    if "\t" in clean or "\r" in clean or "\n" in clean:
        clean = clean.translate({9: None, 10: None, 13: None})
    colon = clean.find(":")
    if colon <= 0:
        return None
    raw_scheme = clean[:colon]
    ssp = clean[colon + 1 :]
    if not ssp.startswith("/"):
        return None
    if hostname is None:
        if parsed.scheme != "file" or parsed.netloc or not ssp.startswith("///"):
            return None
        origin = f"{raw_scheme}://"
    else:
        hostport = parsed.netloc.rpartition("@")[2]
        if hostport.startswith("["):
            bracket_end = hostport.find("]")
            raw_host = hostport[: bracket_end + 1] if bracket_end >= 0 else f"[{hostname}]"
        else:
            raw_host = hostport.partition(":")[0]
        origin = f"{raw_scheme}://{raw_host}:{port}" if port is not None else f"{raw_scheme}://{raw_host}"
    if SEPARATOR in origin:
        return None
    return origin, parsed.path, parsed.query


def _split_url(raw_url: str) -> tuple[str, str, str, bool] | None:
    truncated = len(raw_url) > MAX_FIRST_LINE
    bounded = raw_url[:MAX_FIRST_LINE] if truncated else raw_url
    if bounded.startswith("https://"):
        scheme_len = 8
    elif bounded.startswith("http://"):
        scheme_len = 7
    else:
        parts = _split_url_slow(bounded)
        return None if parts is None else (parts[0], parts[1], parts[2], truncated)
    n = len(bounded)
    slash = bounded.find("/", scheme_len)
    q = bounded.find("?", scheme_len)
    h = bounded.find("#", scheme_len)
    end = slash if slash >= 0 else n
    if 0 <= q < end:
        end = q
    if 0 <= h < end:
        end = h
    if end <= scheme_len:
        parts = _split_url_slow(bounded)
        return None if parts is None else (parts[0], parts[1], parts[2], truncated)
    netloc = bounded[scheme_len:end]
    if (
        "@" in netloc
        or ":" in netloc
        or "[" in netloc
        or "]" in netloc
        or "\t" in bounded
        or "\r" in bounded
        or "\n" in bounded
        or bounded[-1] <= " "
        or SEPARATOR in netloc
        or not bounded.isascii()
    ):
        parts = _split_url_slow(bounded)
        return None if parts is None else (parts[0], parts[1], parts[2], truncated)
    origin = bounded[:end]
    if h >= 0:
        bounded = bounded[:h]
        if q >= h:
            q = -1
    if q >= 0:
        return origin, bounded[end:q], bounded[q + 1 :], truncated
    return origin, bounded[end:], "", truncated


def url_match_text(raw_url: str) -> str | None:
    """Fast match-text extraction for ``urllib.Request`` using the same split rules as ``Url.of``."""
    parts = _split_url(raw_url)
    return None if parts is None else _match_text_from_parts(parts[0], parts[1], parts[2])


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


def _split_send(conn: object, data: object) -> tuple[str, str, str] | None:
    target_str = _parse_send_line(data)
    if target_str is None:
        return None
    if target_str[0] == "/":
        origin = _conn_origin(conn)
        if origin is None:
            return None
        if "#" in target_str:
            target_str = target_str.partition("#")[0]
        if "?" in target_str:
            raw_path, _, raw_query = target_str.partition("?")
            return origin, raw_path, raw_query
        return origin, target_str, ""
    if "://" in target_str:
        parts = _split_url(target_str)
        return None if parts is None else (parts[0], parts[1], parts[2])
    return None


def send_match_text(conn: object, data: object) -> str | None:
    """Match-text extraction for ``http.client.send`` sharing ``_parse_send_line`` with ``Url.from_request_line``."""
    target_str = _parse_send_line(data)
    if target_str is None:
        return None
    if target_str[0] != "/":
        return url_match_text(target_str) if "://" in target_str else None
    origin = _conn_origin(conn)
    if origin is None:
        return None
    if (
        "#" not in target_str
        and "%" not in target_str
        and "+" not in target_str
        and "&" not in target_str
        and SEPARATOR not in target_str
    ):
        if "?" not in target_str:
            return f"{origin}{SEPARATOR}{target_str}"
        raw_path, _, raw_query = target_str.partition("?")
        if not raw_query:
            return f"{origin}{SEPARATOR}{raw_path}"
        suffix = raw_query if "=" in raw_query else f"{raw_query}="
        return f"{origin}{SEPARATOR}{raw_path}{SEPARATOR}{suffix}"
    if "#" in target_str:
        target_str = target_str.partition("#")[0]
    if "?" in target_str:
        raw_path, _, raw_query = target_str.partition("?")
        return _match_text_from_parts(origin, raw_path, raw_query)
    return _match_text_from_parts(origin, target_str, "")


@dataclass(frozen=True, slots=True)
class Url:
    """A parsed outbound URL and its component boundaries inside ``text``."""

    text: str
    origin: str
    path_start: int
    path_end: int
    key_spans: tuple[tuple[int, int], ...]
    truncated: bool = False

    @classmethod
    def _from_parts(cls, origin: str, raw_path: str, raw_query: str, *, truncated: bool = False) -> Url:
        decoded_path = _decode_component(raw_path)
        path_start = len(origin) + 1
        path_end = path_start + len(decoded_path)
        pairs = _iter_query_pairs(raw_query)
        if not pairs:
            return cls(f"{origin}{SEPARATOR}{decoded_path}", origin, path_start, path_end, (), truncated)
        parts = [origin, decoded_path]
        key_spans: list[tuple[int, int]] = []
        pos = path_end
        for key, val in pairs:
            key_start = pos + 1
            key_end = key_start + len(key)
            key_spans.append((key_start, key_end))
            parts.append(f"{key}={val}")
            pos = key_end + 1 + len(val)
        return cls(SEPARATOR.join(parts), origin, path_start, path_end, tuple(key_spans), truncated)

    @classmethod
    def of(cls, raw_url: str) -> Url | None:
        """Parse a non-opaque URL string into a ``Url``, stripping userinfo and fragment."""
        parts = _split_url(raw_url)
        return None if parts is None else cls._from_parts(parts[0], parts[1], parts[2], truncated=parts[3])

    @classmethod
    def from_request_line(cls, conn: object, data: object) -> Url | None:
        """Parse an ``http.client.send`` connection and buffer without consuming bodies or calling properties."""
        parts = _split_send(conn, data)
        return None if parts is None else cls._from_parts(*parts)

    def target(
        self,
        spans: Sequence[Span],
        names: Sequence[str | None],
        masker: Masker | None = None,
    ) -> str | None:
        """Render the redacted and masked target, or None if truncated, matched in origin, or crossing a bound."""
        if self.truncated:
            return None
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
