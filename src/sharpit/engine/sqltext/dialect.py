"""Which SQL dialect a database name means. A present but unknown name is ``UNSUPPORTED`` and ends the search."""

from __future__ import annotations

from collections import deque
from collections.abc import Callable, Container, Sequence
from dataclasses import dataclass
from enum import Enum
from types import MappingProxyType
from typing import TYPE_CHECKING, Protocol, cast

from sharpit.engine.sqltext.constants import MASK

if TYPE_CHECKING:
    from sharpit.engine.masking import Masker


class Dialect(Enum):
    __hash__ = object.__hash__

    POSTGRESQL = "postgresql"
    MYSQL_FAMILY = "mysql_family"
    SQLITE = "sqlite"
    UNSUPPORTED = "unsupported"


_NAMES = MappingProxyType(
    {
        "postgresql": Dialect.POSTGRESQL,
        "mysql": Dialect.MYSQL_FAMILY,
        "mariadb": Dialect.MYSQL_FAMILY,
        "sqlite": Dialect.SQLITE,
    }
)
_DRIVERS = {
    "psycopg": Dialect.POSTGRESQL,
    "psycopg2": Dialect.POSTGRESQL,
    "asyncpg": Dialect.POSTGRESQL,
    "pg8000": Dialect.POSTGRESQL,
    "sqlalchemy.dialects.postgresql.asyncpg": Dialect.POSTGRESQL,
    "pymysql": Dialect.MYSQL_FAMILY,
    "MySQLdb": Dialect.MYSQL_FAMILY,
    "mysql": Dialect.MYSQL_FAMILY,
    "mariadb": Dialect.MYSQL_FAMILY,
    "asyncmy": Dialect.MYSQL_FAMILY,
    "aiomysql": Dialect.MYSQL_FAMILY,
    "sqlite3": Dialect.SQLITE,
}
_DBAPI_NAMES = frozenset(
    {
        "Warning",
        "Error",
        "InterfaceError",
        "DatabaseError",
        "DataError",
        "OperationalError",
        "IntegrityError",
        "InternalError",
        "ProgrammingError",
        "NotSupportedError",
    }
)
_CHAIN_LIMIT = 32
_LEAF_LIMIT = 32
_REACH_LIMIT = 256  # the exceptions report shows 8 causes; links past this are not looked at
# BaseException's own descriptors: a subclass property of the same name never runs, so it cannot raise or hide a link
_CAUSE = BaseException.__dict__["__cause__"]
_CONTEXT = BaseException.__dict__["__context__"]
_SUPPRESS_CONTEXT = BaseException.__dict__["__suppress_context__"]
_INSTANCE_DICT = BaseException.__dict__["__dict__"]


def dialect_of_name(name: str | None) -> Dialect | None:
    """``None`` for no name at all; ``UNSUPPORTED`` for any other name the table does not know."""
    return None if name is None else _NAMES.get(name, Dialect.UNSUPPORTED)


class DialectSource(Protocol):
    def dialect_of(self, event: object, context: DialectContext) -> Dialect | None: ...


@dataclass(frozen=True)
class DialectContext:
    application: Callable[[], Dialect | None]


@dataclass(frozen=True)
class ChainReading:
    families: frozenset[Dialect]
    stopped: bool = False
    exhausted: bool = False
    visited: int = 0


def exception_leaves(exc: BaseException) -> list[BaseException]:
    """Bounded exception-group leaves, read without invoking subclass properties."""
    pending = [exc]
    leaves: list[BaseException] = []
    seen: set[int] = set()
    while pending:
        if len(seen) >= _LEAF_LIMIT:
            return []
        current = pending.pop()
        if id(current) in seen:
            continue
        seen.add(id(current))
        if issubclass(type(current), BaseExceptionGroup):
            group = cast("BaseExceptionGroup[BaseException]", current)
            children = cast(
                "tuple[BaseException, ...]",
                BaseExceptionGroup.__dict__["exceptions"].__get__(group, type(group)),
            )
            pending.extend(reversed(children[: _LEAF_LIMIT - len(seen)]))
            if len(children) > _LEAF_LIMIT - len(seen):
                return []
        else:
            leaves.append(current)
    return leaves


def _class_value(cls: type, name: str) -> object:
    """``type``'s own descriptor, so no metaclass code runs. A missing value raises, and ``resolve`` hides on that."""
    return type.__dict__[name].__get__(cls)


def _driver_family(exc: BaseException) -> Dialect | None:
    module = _class_value(type(exc), "__module__")
    return _module_family(module) if type(module) is str else None


def _module_family(module: str) -> Dialect | None:
    for package, family in _DRIVERS.items():
        if module == package or module.startswith(package + "."):
            return family
    return None


def _is_dbapi_error(exc: BaseException) -> bool:
    classes = cast("tuple[type, ...]", _class_value(type(exc), "__mro__"))
    return any(_class_value(cls, "__name__") in _DBAPI_NAMES for cls in classes)


def _is_sqlalchemy_wrapper(exc: BaseException) -> bool:
    module = _class_value(type(exc), "__module__")
    return type(module) is str and (module == "sqlalchemy.exc" or module.startswith("sqlalchemy.exc."))


def _is_sqlalchemy_internal(exc: BaseException) -> bool:
    module = _class_value(type(exc), "__module__")
    return type(module) is str and module.startswith(("sqlalchemy.dialects.", "sqlalchemy.connectors."))


def _queue_group_children(current: BaseException, pending: list[BaseException], visited: int) -> ChainReading | None:
    if not issubclass(type(current), BaseExceptionGroup):
        return None
    group = cast("BaseExceptionGroup[BaseException]", current)
    try:
        children = cast(
            "tuple[BaseException, ...]",
            BaseExceptionGroup.__dict__["exceptions"].__get__(group, type(group)),
        )
    except BaseException:  # NOSONAR - a hostile group subclass can raise anything: stop, fail closed
        return ChainReading(frozenset(), stopped=True, visited=visited)
    available = _CHAIN_LIMIT - visited
    if len(children) > available:
        return ChainReading(frozenset(), exhausted=True, visited=visited)
    pending.extend(reversed(children))
    return None


def _queue_exception_links(current: BaseException, pending: list[BaseException]) -> bool:
    """``False`` when a link cannot be read. SQLAlchemy keeps ``orig`` in the instance dictionary."""
    try:
        cause = _CAUSE.__get__(current)
        context = _CONTEXT.__get__(current)
        suppressed = _SUPPRESS_CONTEXT.__get__(current)
        fields = cast("dict[str, object]", _INSTANCE_DICT.__get__(current))
    except BaseException:  # NOSONAR - a host exception's links can raise anything: stop, fail closed
        return False
    if type(fields) is not dict:
        return False  # a dict subclass's methods could run, so its ``orig`` cannot be read
    original = fields.get("orig")
    if original is not None and not issubclass(type(original), BaseException):
        return False  # a link that is not an exception cannot be read as one, whatever it claims to be
    if issubclass(type(cause), BaseException):
        pending.append(cast("BaseException", cause))
    elif not suppressed and issubclass(type(context), BaseException):
        pending.append(cast("BaseException", context))
    if issubclass(type(original), BaseException):
        pending.append(cast("BaseException", original))
    return True


def is_driver_class(path: str, by_name: bool = True) -> bool:
    """Whether a class named in an error text is a driver's: its package is one, or its name is a DB-API one."""
    return (by_name and path.rpartition(".")[2] in _DBAPI_NAMES) or _module_family(path) is not None


def _original(exc: BaseException) -> object:
    fields = _INSTANCE_DICT.__get__(exc)
    return cast("dict[str, object]", fields).get("orig") if type(fields) is dict else None


def _wrapped_host_error(exc: BaseException) -> BaseException | None:
    """The error of the host a ``StatementError`` wraps: its text can hold a bound value. SQLAlchemy gives an error of
    the driver a ``DBAPIError``, so its verdict stands over a host class that has the name of a DB-API one."""
    original = _original(exc)
    if not issubclass(type(original), BaseException) or _driver_family(cast("BaseException", original)) is not None:
        return None
    classes = cast("tuple[type, ...]", _class_value(type(exc), "__mro__"))
    names = {_class_value(cls, "__name__") for cls in classes if _class_value(cls, "__module__") == "sqlalchemy.exc"}
    return cast("BaseException", original) if "StatementError" in names and "DBAPIError" not in names else None


def _reachable(starts: list[BaseException], stops: Container[int] = ()) -> dict[int, BaseException]:
    """Every exception linked to ``starts``, through a suppressed context too: ``raise e.orig from None`` keeps its
    wrapper there."""
    found: dict[int, BaseException] = {}
    pending: deque[object] = deque(starts)
    while pending and len(found) < _REACH_LIMIT:
        current = pending.popleft()
        if issubclass(type(current), BaseException) and id(current) not in found and id(current) not in stops:
            exc = found[id(current)] = cast("BaseException", current)
            pending += (_CAUSE.__get__(exc), _CONTEXT.__get__(exc), _original(exc))
            if issubclass(type(exc), BaseExceptionGroup):
                pending += BaseExceptionGroup.__dict__["exceptions"].__get__(exc, type(exc))
    return found


def _class_path(exc: BaseException) -> str:
    return f"{_class_value(type(exc), '__module__')}.{_class_value(type(exc), '__name__')}"


def host_error_text(masker: Masker, exc: BaseException, recorded: BaseException) -> str | None:
    """The class names alone for a host error SQLAlchemy wrapped, with its wrapper or without, and for what that error
    links to; ``None`` for any other error and with capture on. ``exc`` is linked to ``recorded``: a cause has no link
    back to its wrapper."""
    if masker.capture_parameters:
        return None
    try:
        if (host := _wrapped_host_error(exc)) is not None:
            return masker.mask_text(f"{_class_path(exc)}: ({_class_path(host)})")
        hosts = {at: h for at, e in _reachable([recorded]).items() if (h := _wrapped_host_error(e)) is not None}
        inside = hosts and id(exc) in _reachable(list(hosts.values()), hosts)
        return masker.mask_text(f"({_class_path(exc)})") if inside else None
    except Exception:  # links that cannot be read: hidden
        return MASK


def is_database_exception(exc: BaseException) -> bool:
    reading = read_chain(exc)
    return bool(reading.families or reading.stopped or reading.exhausted)


def read_chain(exc: BaseException) -> ChainReading:
    """Never raises: a chain whose classes cannot be read stops, so every caller fails closed."""
    try:
        return _walk_chain(exc)
    except BaseException:  # NOSONAR - never raises into the host: a stopped chain fails closed
        return ChainReading(frozenset(), stopped=True)


def _walk_chain(exc: BaseException) -> ChainReading:
    pending = [exc]
    seen: set[int] = set()
    families: set[Dialect] = set()
    visited = 0
    while pending and visited < _CHAIN_LIMIT:
        current = pending.pop()
        if id(current) in seen:
            continue
        seen.add(id(current))
        visited += 1
        family = _driver_family(current)
        if family is not None:
            families.add(family)
            if len(families) > 1:
                return ChainReading(frozenset(families), visited=visited)
        elif _is_dbapi_error(current) and not _is_sqlalchemy_wrapper(current) and not _is_sqlalchemy_internal(current):
            return ChainReading(frozenset(families), stopped=True, visited=visited)
        group_result = _queue_group_children(current, pending, visited)
        if group_result is not None:
            return ChainReading(frozenset(families), group_result.stopped, group_result.exhausted, visited)
        if not _queue_exception_links(current, pending):
            return ChainReading(frozenset(families), stopped=True, visited=visited)
        pending = [item for item in pending if id(item) not in seen]
    return ChainReading(frozenset(families), exhausted=bool(pending), visited=visited)


def resolve(event: object, sources: Sequence[DialectSource], context: DialectContext) -> Dialect:
    try:
        proof: set[Dialect] = set()
        for source in sources:
            found = source.dialect_of(event, context)
            if found is Dialect.UNSUPPORTED:
                return Dialect.UNSUPPORTED
            if found is not None:
                proof.add(found)
        if len(proof) > 1:
            return Dialect.UNSUPPORTED
        application = context.application()
        if proof:
            family = next(iter(proof))
            return family if application in (None, family) else Dialect.UNSUPPORTED
        return application if application is not None else Dialect.UNSUPPORTED
    except BaseException:  # NOSONAR - sources read host objects: UNSUPPORTED hides it all
        return Dialect.UNSUPPORTED
