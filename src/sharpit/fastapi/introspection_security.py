"""Security facts extracted from FastAPI and Starlette internals without invoking app code."""

from __future__ import annotations

import inspect
import re
from typing import Any, cast
from urllib.parse import urlsplit

from sharpit.engine.spi import MiddlewareFacts, SchemeUrl

from .introspection_common import MAX_DEPTH, OWN_MODULE_PREFIX, as_objects, attrs, dotted

_LOOPBACK = frozenset({"localhost", "127.0.0.1", "::1"})
_PROBE_ORIGINS = ("https://attacker.invalid", "http://evil.example.net")
_FLOW_FIELDS = ("authorizationUrl", "tokenUrl", "refreshUrl")


def _strings(value: object) -> tuple[str, ...] | None:
    """Exact ``str``/``list``/``tuple``/``set``/``frozenset`` of exact ``str`` only; unknown shapes return ``None``."""
    if type(value) is str:
        return tuple(part.strip() for part in value.split(","))
    if type(value) in (list, tuple, set, frozenset):
        items = tuple(cast("Any", value))
        if any(type(item) is not str for item in items):
            return None
        return cast("tuple[str, ...]", items)
    return None


def _broad_regex(pattern: object) -> bool | None:
    if pattern is None:
        return False
    if type(pattern) is not str:
        return None
    try:
        compiled = re.compile(pattern)
    except re.error:
        return None
    return any(compiled.fullmatch(origin) is not None for origin in _PROBE_ORIGINS)


def _bool_option(options: dict[str, object], key: str) -> bool | None:
    if key not in options:
        return False
    value = options[key]
    return value if type(value) is bool else None


def _cors_flags(options: dict[str, object]) -> set[str] | None:
    flags: set[str] = set()
    if "allow_origins" in options:
        origins = _strings(options["allow_origins"])
        if origins is None:
            return None
        if "*" in origins:
            flags.add("any_origin")
    credentials = _bool_option(options, "allow_credentials")
    if credentials is None:
        return None
    if credentials:
        flags.add("credentials")
    if "allow_origin_regex" in options:
        broad = _broad_regex(options["allow_origin_regex"])
        if broad is None:
            return None
        if broad:
            flags.add("broad_origin_regex")
    return flags


_SECRET_FIELDS = {("starlette.datastructures", "Secret"): "_value", ("pydantic.types", "SecretStr"): "_secret_value"}


def _secret_text(value: object) -> object:
    """A Starlette ``Secret`` or pydantic ``SecretStr`` unwrapped from its instance dict (no ``str()`` runs)."""
    field = _SECRET_FIELDS.get((type(value).__module__, type(value).__qualname__))
    return attrs(value).get(field) if field is not None else value


def _session_flags(options: dict[str, object]) -> set[str] | None:
    flags: set[str] = set()
    if "https_only" in options:
        https_only = options["https_only"]
        if type(https_only) is not bool:
            return None
        flags.add("https_only" if https_only else "https_only_false")
    if "same_site" in options:
        same_site = options["same_site"]
        if type(same_site) is not str:
            return None
        if same_site.lower() == "none":
            flags.add("same_site_none")
    if "secret_key" not in options:
        return None
    secret = _secret_text(options["secret_key"])
    if type(secret) is not str:
        return None
    if len(secret) < 32:  # noqa: PLR2004 - the length is the fact; never the value
        flags.add("short_secret")
    return flags


def _host_flags(options: dict[str, object]) -> set[str] | None:
    if "allowed_hosts" not in options or options["allowed_hosts"] is None:
        return {"any_host"}  # Starlette: None allows every host
    hosts = _strings(options["allowed_hosts"])
    if hosts is None:
        return None
    return {"any_host"} if "*" in hosts else set()


def _proxy_flags(options: dict[str, object]) -> set[str] | None:
    if "trusted_hosts" not in options:
        return set()
    hosts = _strings(options["trusted_hosts"])
    if hosts is None:
        return None
    return {"trust_any_proxy"} if "*" in hosts else set()


FLAG_READERS = {
    "CORSMiddleware": _cors_flags,
    "SessionMiddleware": _session_flags,
    "TrustedHostMiddleware": _host_flags,
    "ProxyHeadersMiddleware": _proxy_flags,
}


def _option_flags(name: str, options: dict[str, object]) -> tuple[str, ...] | None:
    reader = FLAG_READERS.get(name.rpartition(".")[2])
    if reader is None:
        return ()
    flags = reader(options)
    return tuple(sorted(flags)) if flags is not None else None


def _entry_flags(
    name: str, values: dict[str, object], limitations: list[str], mount: str | None
) -> tuple[str, ...] | None:
    simple_name = name.rpartition(".")[2]
    known = simple_name in FLAG_READERS
    if values.get("args"):
        limitations.append(f"{simple_name} options passed positionally were not read.")
        return None if known else ()
    if not known:
        return ()
    options = values.get("kwargs")
    flags = _option_flags(name, cast(dict[str, object], options)) if type(options) is dict else None
    if flags is None:
        where = f" on the app mounted at {mount}" if mount is not None else ""
        limitations.append(f"{simple_name} options{where} could not be read.")
    return flags


def middleware_facts(app: object, limitations: list[str], mount: str | None = None) -> tuple[MiddlewareFacts, ...]:
    entries: Any = inspect.getattr_static(app, "user_middleware", None)
    listed: list[object] = list(cast(list[object], entries)) if type(entries) is list else []
    found: list[MiddlewareFacts] = []
    for entry in listed:
        values = attrs(entry)
        cls = values.get("cls")
        if cls is None or str(attrs(cls).get("__module__", "")).startswith(OWN_MODULE_PREFIX):  # sharpit's own: hidden
            continue
        name = dotted(cls)
        found.append(MiddlewareFacts(name, _entry_flags(name, values, limitations, mount), mount))
    return tuple(found)


def scheme_objects(node: object, depth: int, base: type, out: dict[int, object]) -> None:
    call: object = getattr(node, "call", None)  # FastAPI's slotted ``Dependant``, as ``_schemes_in`` reads it
    if issubclass(type(call), base):
        out.setdefault(id(call), call)
        return
    if depth < MAX_DEPTH:
        for sub in as_objects(getattr(node, "dependencies", None)):
            scheme_objects(sub, depth + 1, base, out)


def _insecure_url(value: object) -> bool:
    if type(value) is not str:
        return False
    try:
        parts = urlsplit(value)
        host = (parts.hostname or "").lower()
    except ValueError:
        return False
    return parts.scheme.lower() == "http" and bool(host) and host not in _LOOPBACK and not host.endswith(".localhost")


def scheme_urls(scheme: object) -> list[SchemeUrl]:
    name = dotted(type(scheme))
    model = attrs(attrs(scheme).get("model"))
    found: list[SchemeUrl] = []
    if "openIdConnectUrl" in model:
        found.append(SchemeUrl(name, "openIdConnectUrl", _insecure_url(model["openIdConnectUrl"])))
    for flow in attrs(model.get("flows")).values():
        flow_values = attrs(flow)
        found.extend(SchemeUrl(name, f, _insecure_url(flow_values[f])) for f in _FLOW_FIELDS if f in flow_values)
    return found
