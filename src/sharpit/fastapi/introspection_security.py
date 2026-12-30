"""Security facts extracted from FastAPI and Starlette internals without invoking app code."""

from __future__ import annotations

import functools
import inspect
import re
from collections.abc import Callable, Iterable, Sequence
from types import MethodType
from typing import Any, cast
from urllib.parse import urlsplit

from starlette.middleware.authentication import AuthenticationMiddleware
from starlette.middleware.base import BaseHTTPMiddleware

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


def _cors_origins(value: object) -> str | None:
    origins = _strings(value)
    if origins is None:
        return None
    return "any_origin" if "*" in origins else ""


def _cors_credentials(value: object) -> str | None:
    if type(value) is not bool:
        return None
    return "credentials" if value else ""


def _cors_regex(value: object) -> str | None:
    broad = _broad_regex(value)
    if broad is None:
        return None
    return "broad_origin_regex" if broad else ""


_SECRET_FIELDS = {("starlette.datastructures", "Secret"): "_value", ("pydantic.types", "SecretStr"): "_secret_value"}


def _secret_text(value: object) -> object:
    """A Starlette ``Secret`` or pydantic ``SecretStr`` unwrapped from its instance dict (no ``str()`` runs)."""
    field = _SECRET_FIELDS.get((type(value).__module__, type(value).__qualname__))
    return attrs(value).get(field) if field is not None else value


def _session_https(value: object) -> str | None:
    if type(value) is not bool:
        return None
    return "https_only" if value else "https_only_false"


def _session_same_site(value: object) -> str | None:
    if type(value) is not str:
        return None
    return "same_site_none" if value.lower() == "none" else ""


def _session_secret(value: object) -> str | None:
    secret = _secret_text(value)
    if type(secret) is not str:
        return None
    return "short_secret" if len(secret) < 32 else ""  # noqa: PLR2004


_CORS_SPECS: tuple[tuple[str, Callable[[object], str | None], bool], ...] = (
    ("allow_origins", _cors_origins, False),
    ("allow_credentials", _cors_credentials, False),
    ("allow_origin_regex", _cors_regex, False),
)
_SESSION_SPECS: tuple[tuple[str, Callable[[object], str | None], bool], ...] = (
    ("https_only", _session_https, False),
    ("same_site", _session_same_site, False),
    ("secret_key", _session_secret, True),
)


def _collect_options(
    options: dict[str, object],
    has_args: bool,
    specs: tuple[tuple[str, Callable[[object], str | None], bool], ...],
) -> tuple[set[str], set[str]]:
    flags: set[str] = set()
    unreadable: set[str] = set()
    for key, reader, required in specs:
        if key not in options:
            if has_args or required:
                unreadable.add(key)
            continue
        flag = reader(options[key])
        if flag is None:
            unreadable.add(key)
        elif flag:
            flags.add(flag)
    return flags, unreadable


def _cors_flags(options: dict[str, object], has_args: bool) -> tuple[set[str], set[str]]:
    return _collect_options(options, has_args, _CORS_SPECS)


def _session_flags(options: dict[str, object], has_args: bool) -> tuple[set[str], set[str]]:
    return _collect_options(options, has_args, _SESSION_SPECS)


def _host_flags(options: dict[str, object], has_args: bool) -> tuple[set[str], set[str]]:
    if "allowed_hosts" not in options:
        return (set(), {"allowed_hosts"}) if has_args else ({"any_host"}, set())  # Starlette: None allows every host
    if options["allowed_hosts"] is None:
        return {"any_host"}, set()
    hosts = _strings(options["allowed_hosts"])
    if hosts is None:
        return set(), {"allowed_hosts"}
    return ({"any_host"} if "*" in hosts else set()), set()


def _proxy_flags(options: dict[str, object], has_args: bool) -> tuple[set[str], set[str]]:
    if "trusted_hosts" not in options:
        return (set(), {"trusted_hosts"}) if has_args else (set(), set())
    hosts = _strings(options["trusted_hosts"])
    if hosts is None:
        return set(), {"trusted_hosts"}
    return ({"trust_any_proxy"} if "*" in hosts else set()), set()


FLAG_READERS = {
    "CORSMiddleware": _cors_flags,
    "SessionMiddleware": _session_flags,
    "TrustedHostMiddleware": _host_flags,
    "ProxyHeadersMiddleware": _proxy_flags,
}

_MIDDLEWARE_OPTIONS = {
    "CORSMiddleware": ("allow_credentials", "allow_origin_regex", "allow_origins"),
    "SessionMiddleware": ("https_only", "same_site", "secret_key"),
    "TrustedHostMiddleware": ("allowed_hosts",),
    "ProxyHeadersMiddleware": ("trusted_hosts",),
}


def _entry_flags(
    name: str, values: dict[str, object], limitations: list[str], mount: str | None
) -> tuple[tuple[str, ...], tuple[str, ...]]:
    simple_name = name.rpartition(".")[2]
    reader = FLAG_READERS.get(simple_name)
    if reader is None:
        return (), ()
    args = values.get("args")
    options = values.get("kwargs")
    has_args = bool(args)
    if has_args:
        try:
            bound = inspect.signature(cast(Any, values["cls"])).bind_partial(
                None, *cast(tuple[object, ...], args), **cast(dict[str, object], options)
            )
            options = {key: value for key, value in bound.arguments.items() if key != "app"}
            has_args = False
        except (KeyError, TypeError, ValueError):
            options = None
    flags: set[str]
    unreadable: set[str]
    if type(options) is dict:
        flags, unreadable = reader(cast(dict[str, object], options), has_args)
    else:
        flags = set()
        unreadable = set(_MIDDLEWARE_OPTIONS[simple_name])
    if has_args:
        limitations.append(f"{simple_name} options passed positionally were not read.")
    elif unreadable:
        where = f" on the app mounted at {mount}" if mount is not None else ""
        limitations.append(f"{simple_name} options{where} could not be read.")
    return tuple(sorted(flags)), tuple(sorted(unreadable))


def middleware_instance_fact(middleware: object, limitations: list[str], mount: str) -> MiddlewareFacts | None:
    name = dotted(type(middleware))
    if name.rpartition(".")[2] not in FLAG_READERS:
        return None
    simple = name.rpartition(".")[2]
    options = attrs(middleware)
    expected = _MIDDLEWARE_OPTIONS.get(simple, ())
    if any(key not in options for key in expected):
        # the instance does not keep every constructor option (SessionMiddleware keeps a signer, Starlette 0.44's
        # CORSMiddleware no allow_credentials): has_args=True reads the kept ones and marks a missing one unreadable
        flags, unreadable = FLAG_READERS[simple](options, True)
        return MiddlewareFacts(name, tuple(sorted(flags)), mount, tuple(sorted(unreadable)))
    flags, unreadable = _entry_flags(name, {"kwargs": options}, limitations, mount)
    return MiddlewareFacts(name, flags, mount, unreadable)


def middleware_facts(app: object, limitations: list[str], mount: str | None = None) -> tuple[MiddlewareFacts, ...]:
    entries: Any = inspect.getattr_static(app, "user_middleware", None)
    listed: list[object] = (
        list(cast(list[object] | tuple[object, ...], entries)) if isinstance(entries, list | tuple) else []
    )
    found: list[MiddlewareFacts] = []
    for entry in listed:
        values = attrs(entry)
        cls = values.get("cls")
        if cls is None or str(attrs(cls).get("__module__", "")).startswith(OWN_MODULE_PREFIX):  # sharpit's own: hidden
            continue
        name = dotted(cls)
        flags, unreadable = _entry_flags(name, values, limitations, mount)
        found.append(MiddlewareFacts(name, flags, mount, unreadable))
    return tuple(found)


def _backend(entry: object) -> object | None:
    """``AuthenticationMiddleware``'s backend: the only option read, and only its type leaves."""
    kwargs: Any = getattr(entry, "kwargs", None)
    if isinstance(kwargs, dict) and "backend" in kwargs:
        return cast(object, kwargs["backend"])
    args: Any = getattr(entry, "args", None)
    return cast(object, args[0]) if isinstance(args, tuple | list) and args else None


def _dispatch_name(dispatch: object) -> str:
    """The name of a ``BaseHTTPMiddleware`` dispatch function (a callable object: of its class); it is not run."""
    while issubclass(type(dispatch), functools.partial):  # type(): a user ``__class__`` is never run
        dispatch = cast("functools.partial[object]", dispatch).func
    named: Any = dispatch if inspect.isroutine(dispatch) else type(dispatch)
    return str(named.__name__)


def _dispatch_names(entry: object) -> list[str]:
    """The name of the dispatch function a ``BaseHTTPMiddleware`` entry holds; empty when it holds none."""
    options: object = attrs(entry).get("kwargs")
    dispatch = cast("dict[str, object]", options).get("dispatch") if type(options) is dict else None
    return [] if dispatch is None else [_dispatch_name(dispatch)]


def stack_middleware(app: object) -> tuple[tuple[str, ...], tuple[str, ...], tuple[str, ...]]:
    """(middleware, auth backends) as dotted class names, outermost first, and the dispatch function names.

    Apart from the backend's and the dispatch function's names, no option value is read.
    """
    entries: Any = inspect.getattr_static(app, "user_middleware", None)
    names: list[str] = []
    backends: list[str] = []
    dispatches: list[str] = []
    listed: list[object] = list(cast(list[object], entries)) if isinstance(entries, list | tuple) else []
    for entry in listed:
        cls: Any = getattr(entry, "cls", None)
        if cls is None or str(getattr(cls, "__module__", "")).startswith(OWN_MODULE_PREFIX):  # sharpit's own: hidden
            continue
        names.append(dotted(cls))
        if cls is BaseHTTPMiddleware:
            dispatches += _dispatch_names(entry)
        if isinstance(cls, type) and issubclass(cls, AuthenticationMiddleware):
            backend = _backend(entry)
            if backend is not None:
                backends.append(dotted(type(backend)))
    return tuple(names), tuple(backends), tuple(dispatches)


def dependency_node(dependency: object) -> object:
    """The tree of a ``dependencies=[...]`` item with its scopes; FastAPI >= 0.167 also takes ``Annotated`` items."""
    from fastapi.dependencies.utils import get_parameterless_sub_dependant  # noqa: PLC0415 - FastAPI is optional

    return get_parameterless_sub_dependant(depends=dependency, path="")  # pyright: ignore[reportArgumentType]


def scheme_objects(node: object, depth: int, base: type, out: dict[int, object]) -> None:
    call: object = getattr(node, "call", None)  # FastAPI's slotted ``Dependant``, as ``_schemes_in`` reads it
    if issubclass(type(call), base):
        out.setdefault(id(call), call)
        return
    if depth < MAX_DEPTH:
        for sub in as_objects(getattr(node, "dependencies", None)):
            scheme_objects(sub, depth + 1, base, out)


def inherited_scheme_objects(dependencies: Iterable[object], base: type, out: dict[int, object]) -> None:
    """Collect security schemes from inherited ``dependencies=[...]`` items; malformed items are skipped."""
    for dependency in dependencies:
        try:
            node = dependency_node(dependency)
        except Exception:  # noqa: S112 - framework drift on one dependency item must not drop the others
            continue
        scheme_objects(node, 0, base, out)


def _identity(call: object) -> tuple[int, int]:
    if type(call) is MethodType:  # ``users.current`` is a new object on every access
        return id(call.__func__), id(call.__self__)
    return id(call), 0


def _matches_by_identity(value: object) -> bool:
    """Whether FastAPI's override lookup, a dict lookup, can match ``value`` only to itself."""
    kind = type(value)
    if kind is MethodType:  # a method compares equal to no other kind of callable
        return True
    return all(inspect.getattr_static(kind, name) is getattr(object, name) for name in ("__eq__", "__hash__"))


def overridden_calls(apps: Iterable[object]) -> frozenset[tuple[int, int]] | None:
    """Every callable one of ``apps`` replaces through ``dependency_overrides``; None when one cannot be read."""
    found: set[tuple[int, int]] = set()
    for app in apps:
        overrides = attrs(app).get("dependency_overrides")
        if overrides is None:
            continue
        if type(overrides) is not dict:
            return None
        keys = list(cast("dict[object, object]", overrides))
        if not all(map(_matches_by_identity, keys)):  # comparing it would run host code, so nothing is known
            return None
        found.update(map(_identity, keys))
    return frozenset(found)


def may_be_replaced(call: object, overridden: frozenset[tuple[int, int]] | None) -> bool:
    """Whether an override may run instead of ``call``; ``overridden`` is what ``overridden_calls`` returned."""
    if overridden is None:
        return True
    return bool(overridden) and (_identity(call) in overridden or not _matches_by_identity(call))


def _rejects_without_credentials(call: object) -> bool:
    """An ``auto_error=True`` scheme whose ``__call__`` is FastAPI's own; a replaced one may never reject."""
    from fastapi.security.base import SecurityBase  # noqa: PLC0415 - FastAPI is optional

    if not issubclass(type(call), SecurityBase) or inspect.getattr_static(call, "auto_error", None) is not True:
        return False
    method = inspect.getattr_static(type(call), "__call__", None)
    return str(getattr(method, "__module__", "")).startswith("fastapi.security.")


def _inherited_nodes(dependencies: Sequence[object]) -> list[tuple[object, int]]:
    nodes: list[tuple[object, int]] = []
    for dependency in dependencies:
        try:
            nodes.append((dependency_node(dependency), 0))
        except Exception:  # noqa: S112 - framework drift on one dependency item is unknown evidence
            continue
    return nodes


def authentication_auto_error(
    dependant: object,
    overridden: frozenset[tuple[int, int]] | None,
    inherited: Sequence[object] = (),
) -> bool | None:
    """Required authentication only when an existing FastAPI dependency node proves ``auto_error=True``."""
    if overridden is None:
        return None
    try:
        pending: list[tuple[object, int]] = _inherited_nodes(inherited)
        if dependant is not None:
            pending.append((dependant, 0))
        visited: set[int] = set()
        while pending and len(visited) < 10000:
            node, depth = pending.pop()
            if id(node) in visited:
                continue
            visited.add(id(node))
            call = getattr(node, "call", None)
            if call is not None and may_be_replaced(call, overridden):
                continue  # neither it nor what it declares is known to run
            if call is not None and _rejects_without_credentials(call):
                return True
            if depth < MAX_DEPTH:
                pending.extend((child, depth + 1) for child in as_objects(getattr(node, "dependencies", None)))
    except Exception:  # noqa: BLE001 - framework drift is unknown evidence and never fails a host request
        return None
    return None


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


def wrapped_middleware(app: object) -> tuple[tuple[object, ...], object]:
    """(types in a mounted middleware wrapper chain, the innermost app); only instance dictionaries are read."""
    names: list[object] = []
    current = app
    seen: set[int] = set()
    while id(current) not in seen:
        seen.add(id(current))
        inner = attrs(current).get("app")
        if inner is None:
            break
        names.append(current)
        current = inner
    return tuple(names), current
