"""The raw ``sqlite3`` source (spec 0.3.0 §8.2-8.4): ``sqlite3.connect`` swapped for a tracing one while attached.

Only ``sqlite3.connect`` is patched, never ``sqlite3.dbapi2.connect``: SQLAlchemy opens SQLite through the latter, so it
stays on its own source and is never counted twice. The tracing runs in the caller's thread and adds a
``perf_counter_ns`` pair and one ``SqlEvent`` to each statement; ``set_trace_callback`` is never used (it expands the
bound values, which the masker cannot see).

A connection or cursor class of the application keeps its methods: the traced class stands behind it and before the
stdlib's (``_traced``). So its methods run as written, and what they send through ``super()`` is recorded once, as sent.

Limitation: a connection that app code opens from inside a SQLAlchemy pool or engine callback is left untraced here;
the SQLAlchemy source owns it.
"""

from __future__ import annotations

import gc
import logging
import sys
import threading
import time
import types
from abc import ABCMeta
from collections.abc import Callable, Container, Sequence
from typing import TYPE_CHECKING, Any, cast

from sharpit.engine.sources import dispatch  # the module, not its names: dispatch imports engine.sqla, which imports us
from sharpit.engine.sqltext import Dialect, DialectContext

if TYPE_CHECKING:
    import sqlite3
    import sqlite3.dbapi2 as dbapi2

    AVAILABLE = True
else:
    try:
        import sqlite3
        import sqlite3.dbapi2 as dbapi2

        AVAILABLE = True
    except ImportError:  # a Python built without _sqlite3: sharpit still imports, the source never attaches
        AVAILABLE = False
        # stand-ins so the classes below still define
        sqlite3 = types.SimpleNamespace(Connection=object, Cursor=object, connect=None)
        dbapi2 = types.SimpleNamespace(connect=None)

logger = logging.getLogger("sharpit")


class SQLiteDialectSource:
    def dialect_of(self, event: object, context: DialectContext) -> Dialect | None:
        """The sqlite source is direct proof; malformed or unrelated events carry none."""
        del context
        try:
            return Dialect.SQLITE if object.__getattribute__(event, "source") == "sqlite3" else None
        except Exception:
            return None


UNTRACED_CALLERS = ("coverage", "_pytest", "aiosqlite")
UNAVAILABLE = "sqlite3 is not available in this Python build"
EARLY_HOLDER = "an object that keeps sqlite3.connect"  # which one is not said: its name is of the application
EARLY_CONNECTIONS = "connections opened before capture started are not traced"
COUNT_FAILED = "connections opened before capture started could not be counted"
FACTORY_PASSED_THROUGH = (
    "a connection factory or cursor class that does not subclass sqlite3.Connection / sqlite3.Cursor, or that runs code"
    " of its own when it is subclassed, is not traced"
)
_OWNERS_NOT_EARLY = (*UNTRACED_CALLERS, "sqlalchemy")  # their connections are untraced by design or traced elsewhere
_POOL_MODULES = ("sqlalchemy.pool", "sqlalchemy.engine")  # a connection they open is SQLAlchemy's source
_CALLER_FRAMES = 32
_RESCAN_SECONDS = 60.0
_SKIPPED_MODULES = ("sqlite3", "sqlite3.dbapi2", "_sqlite3")
_CLOSED = "Cannot operate on a closed database."  # CPython 3.12 to 3.14; one still in ``__init__`` has another text

_lock = threading.Lock()
_holders: set[str] = set()
_real: Callable[..., sqlite3.Connection] | None = None  # the stdlib function while attached
_patched: Callable[..., sqlite3.Connection] | None = None
_preexisting = 0
_count_failed = False
_early: list[str] = []  # early aliases, found once per attach (limitations() runs on every SQL Trace GET)
_scanned_at: float | None = None  # monotonic time of the last heap and module scan
_scanned_references: tuple[int, ...] = ()  # what ``_references`` answered then
_left_out = False  # whether that scan found a connection it did not count: no exact holder uses it again then
_used_again = False  # whether the count in force is of such a scan, made for an earlier attach
_out_of_sight = False  # whether a gc.freeze() hid from that scan what was opened before it
_WALK = object()  # among the arguments of a walk, so that it does not take the tuple they come in for a find
_kept = False  # whether that scan found the function from before the patch in an object that is no module
_passed_through = False
# shortcut: one derived class per caller factory class, unbounded; factories are few per process
_derived: dict[type, type | None] = {}


def _event(
    cursor: TracedCursor,
    sql: str,
    parameters: object,
    many: bool,
    batch: int | None,
    started: int,
    error: BaseException | None,
) -> None:
    duration = time.perf_counter_ns() - started
    stdlib = super(TracedCursor, cursor)  # a class of the application may define ``connection`` or ``rowcount``
    dispatch.emit(
        dispatch.SqlEvent(
            "sqlite3",
            sql,
            parameters,
            many,
            batch,
            started,
            duration,
            stdlib.rowcount if error is None else -1,
            error,
            hex(id(stdlib.connection)),
            None,
            Dialect.SQLITE,
        )  # fmt: skip
    )


class TracedCursor(sqlite3.Cursor):
    """The three statement methods of a cursor. No ``__dict__``, as the stdlib's: a class of the application decides."""

    __slots__ = ()

    def execute(self, sql: str, parameters: Any = (), /) -> Any:
        started = time.perf_counter_ns()
        try:
            result = super().execute(sql, parameters)
        except BaseException as exc:
            _event(self, sql, parameters, False, None, started, exc)
            raise
        _event(self, sql, parameters, False, None, started, None)
        return result

    def executemany(self, sql: str, parameters: Any, /) -> Any:
        # a one-shot generator is consumed by the query: no size, and nothing worth passing to the masker
        sized = cast("Sequence[object] | None", parameters if isinstance(parameters, Sequence) else None)
        batch = len(sized) if sized is not None else None
        started = time.perf_counter_ns()
        try:
            result = super().executemany(sql, cast("Any", parameters))
        except BaseException as exc:
            _event(self, sql, sized, True, batch, started, exc)
            raise
        _event(self, sql, sized, True, batch, started, None)
        return result

    def executescript(self, sql_script: str, /) -> Any:
        started = time.perf_counter_ns()
        try:
            result = super().executescript(sql_script)
        except BaseException as exc:
            _event(self, sql_script, None, False, None, started, exc)
            raise
        _event(self, sql_script, None, False, None, started, None)
        return result


class TracedConnection(sqlite3.Connection):
    """Its statement methods make a traced cursor themselves, as the stdlib's make a plain one: neither calls the
    ``cursor`` of a class of the application."""

    __slots__ = ()

    def cursor(self, factory: Any = TracedCursor) -> Any:
        # a limitation flag, set once
        global _passed_through  # noqa: PLW0603
        if factory is not TracedCursor:
            factory = _traced(factory, TracedCursor) or factory
        made = cast("object", super().cursor(factory))
        if not isinstance(made, TracedCursor):
            _passed_through = True
        return made

    def execute(self, sql: str, parameters: Any = (), /) -> Any:
        return super().cursor(TracedCursor).execute(sql, parameters)

    def executemany(self, sql: str, parameters: Any, /) -> Any:
        return super().cursor(TracedCursor).executemany(sql, parameters)

    def executescript(self, sql_script: str, /) -> Any:
        return super().cursor(TracedCursor).executescript(sql_script)


def _traced(factory: Any, traced: type) -> type | None:
    """A class that is ``factory`` in front of ``traced``, one for each; None when ``factory`` cannot be traced.

    The methods of ``factory`` come first, and their ``super()`` reaches ``traced`` just before the stdlib's class.
    """
    stdlib = traced.__base__
    if not isinstance(factory, type) or stdlib is None or not issubclass(factory, stdlib):
        return None
    if factory is stdlib:
        return traced
    if issubclass(factory, traced):
        return factory
    if factory not in _derived:
        _derived[factory] = _derive(factory, traced)
    return _derived[factory]


def _derive(factory: type, traced: type) -> type | None:
    try:
        if _notices_a_subclass(factory):
            return None
        # its own names, as errors and logs show them
        named = {name: getattr(factory, name) for name in ("__module__", "__qualname__", "__doc__")}
        return type(factory.__name__, (factory, traced), {**named, "__slots__": ()})
    except Exception:  # noqa: BLE001 - never raised into the ``connect`` of the application
        return None


def _notices_a_subclass(factory: type) -> bool:
    """Whether a subclass runs code of the application, as a registry of its classes: none is made then."""
    meta = type(factory)
    return (
        meta.__new__ not in (type.__new__, ABCMeta.__new__)
        or meta.__init__ != type.__init__
        or meta.mro != type.mro
        or any("__init_subclass__" in vars(kind) for kind in factory.__mro__[:-1] if kind.__module__ != "typing")
    )


def _caller_untraced(depth: int) -> bool:
    """Whether ``sqlite3.connect`` was called by one of ``UNTRACED_CALLERS``, or from inside SQLAlchemy's pool or engine
    (a ``creator`` callable): decided once per connection, over at most ``_CALLER_FRAMES`` frames."""
    frame = sys._getframe(depth)  # pyright: ignore[reportPrivateUsage]
    direct = True
    for _ in range(_CALLER_FRAMES):
        name = frame.f_globals.get("__name__", "")
        if isinstance(name, str) and (
            (direct and name.partition(".")[0] in UNTRACED_CALLERS) or name.startswith(_POOL_MODULES)
        ):
            return True
        direct = False
        if frame.f_back is None:
            return False
        frame = frame.f_back
    return False


class _Real:
    """What a tracing function calls. A type of its own: the scan tells it from what the application kept."""

    __slots__ = ("connect",)

    def __init__(self, connect: Callable[..., sqlite3.Connection]) -> None:
        self.connect = connect


def _make_connect(real: _Real) -> Callable[..., sqlite3.Connection]:
    def connect(*args: Any, **kwargs: Any) -> sqlite3.Connection:
        global _passed_through  # noqa: PLW0603
        if not _holders or _caller_untraced(2):
            return real.connect(*args, **kwargs)
        positional = (
            len(args) > 5
        )  # connect(database, timeout, detect_types, isolation_level, check_same_thread, factory)
        factory = args[5] if positional else kwargs.get("factory", sqlite3.Connection)
        chosen = _traced(factory, TracedConnection)
        if chosen is None:
            _passed_through = True
            return real.connect(*args, **kwargs)
        if positional:
            args = (*args[:5], chosen, *args[6:])
        else:
            kwargs["factory"] = chosen
        return real.connect(*args, **kwargs)

    return connect


def _is_closed(connection: Any) -> bool:
    """Whether ``connection`` is proven to be closed; any thread may ask, and any other answer or error is no proof.

    shortcut: one of a class of the application is never said to be closed, for its attributes may run code of the
    application; look closer when such a class is reported without a cause.
    """
    if type(connection) is not sqlite3.Connection:
        return False
    try:
        _ = connection.total_changes  # never ``row_factory``: CPython 3.14 crashes on one still in ``__init__``
    except Exception as error:  # noqa: BLE001 - the text below is the only proof
        return str(error) == _CLOSED
    return False


def _count_preexisting() -> int:
    """Open connections that already exist, minus those owned by coverage, pytest, aiosqlite or SQLAlchemy."""
    global _left_out, _out_of_sight, _kept  # noqa: PLW0603
    connection, traced = sqlite3.Connection, TracedConnection
    # A connection refers to its class: this walk in C finds what a loop over gc.get_objects() finds, in a third of the
    # time. Never isinstance: the __class__ of a proxy would run its own code
    referrers = gc.get_referrers(*_untraced_classes(), *_originals(), _WALK)
    found = [obj for obj in referrers if issubclass(type(obj), connection)]
    if _any_keeps_connect([obj for obj in referrers if not issubclass(type(obj), connection)]):
        _kept = True  # never False here, as below
    # No walk sees what existed at a gc.freeze(). This tuple is as old as the class, so it is missing whenever a
    # connection can be; gc.get_freeze_count() is not 0 in every process of Python 3.12
    ancestors = connection.__mro__
    if not [obj for obj in referrers if obj is ancestors]:
        _out_of_sight = True
    untraced = [obj for obj in found if not issubclass(type(obj), traced)]  # one may hold such a class, as an attribute
    conns = [obj for obj in untraced if not _is_closed(obj)]
    # gc.get_referrers() with no arguments would still walk the whole heap
    owned = _owned_elsewhere(conns) if conns else set[int]()
    early = sum(id(conn) not in owned for conn in conns)
    if early < len(untraced):
        _left_out = True  # never False here: a scan that ends late must not speak for the next one
    return early


def _originals() -> tuple[object, object]:
    """``connect`` without the tracing: that of SQLAlchemy, and the one in ``sqlite3``, which a library may replace."""
    return dbapi2.connect, sqlite3.connect if _real is None else _real


def _any_keeps_connect(objs: list[object]) -> bool:
    """Whether one of ``objs`` holds a ``connect`` without the tracing for the application, as a ``functools.partial``
    or a class does.

    shortcut: one that only a variable of a running function holds is not found; no walk of the memory sees it.
    """
    originals = _originals()
    # a library that replaced ``connect`` before keeps the one it calls: what that opens came through the tracing
    parts = [part for real in originals for part in _parts(real)]
    rest = [obj for obj in objs if not _is_known_holder(obj) and not any(obj is part for part in parts)]
    # one call for all: each raises an audit event, and a process with an audit hook pays for every one
    return any(one is original for one in gc.get_referents(*rest) for original in originals)


def _is_known_holder(obj: object) -> bool:
    """Whether ``obj`` is of the source or of the walk, or the namespace of a module, which ``early_aliases`` names."""
    if type(obj) is tuple:
        return any(one is _WALK for one in cast("tuple[object, ...]", obj))
    if type(obj) is dict:
        namespace = cast("dict[object, object]", obj)
        name = namespace.get("__name__")
        return isinstance(name, str) and _namespace(sys.modules.get(name)) is namespace
    return type(obj) is _Real


def _parts(function: object) -> tuple[object, ...]:
    return function, getattr(function, "__dict__", None), *(getattr(function, "__closure__", None) or ())


def _owned_elsewhere(conns: list[object]) -> set[int]:
    """Ids of ``conns`` an owner holds directly or through an instance ``__dict__``; two heap walks for any count."""
    wanted = {id(conn) for conn in conns}
    holders = gc.get_referrers(*conns)  # one walk for all: a walk per connection cost heap x connections
    owned = {held for holder in holders for held in _owner_holds(holder, wanted)}
    dicts = [holder for holder in holders if issubclass(type(holder), dict)]  # maybe a __dict__: owner one level up
    if dicts:
        via_dict = {id(found): _referenced(found, wanted) for found in dicts}
        for owner in gc.get_referrers(*dicts):  # our own lists show up here too; their module is never an owner
            owned.update(*(via_dict[found] for found in _owner_holds(owner, via_dict.keys())))
    return owned


def _owner_holds(obj: object, ids: Container[int]) -> set[int]:
    """The ``ids`` that ``obj`` refers to when its type is an owner's; empty when it is not, or the lookup fails."""
    try:
        module = getattr(type(obj), "__module__", "") or ""
        return _referenced(obj, ids) if module.partition(".")[0] in _OWNERS_NOT_EARLY else set()
    except Exception:  # noqa: BLE001 - counting is best effort; one odd holder never fails the count
        return set()


def _referenced(obj: object, ids: Container[int]) -> set[int]:
    return {id(ref) for ref in gc.get_referents(obj) if id(ref) in ids}


def _untraced_classes() -> list[type[object]]:
    """``sqlite3.Connection`` and every subclass of it at any depth, a caller's factory class, but the source's own."""
    kinds: list[type[object]] = [sqlite3.Connection]
    for kind in kinds:  # grows as it is read
        kinds += [sub for sub in type.__subclasses__(kind) if not issubclass(sub, TracedConnection)]
    return kinds


def _references() -> tuple[int, ...]:
    """Changes when a connection the source does not trace, or a name bound to ``connect``, comes or goes: a connection
    refers to its class. No walk, so every attach can ask whether the last scan still holds.

    shortcut: a connection that comes while a name bound to its class goes is not noticed; scan at each attach when that
    is not enough. While a counted connection goes the count stays right. After ``_left_out`` one that was not counted
    can be opened again, or go while another comes: ``attach`` says who may use the scan again then.
    """
    return (*(sys.getrefcount(kind) for kind in _untraced_classes()), sys.getrefcount(dbapi2.connect))


def _scan() -> tuple[int, bool, list[str]]:
    """``(pre-existing connections, count failed, early aliases)``; both walks are best effort."""
    try:
        count, failed = _count_preexisting(), False
    except Exception:  # noqa: BLE001 - counting is best effort; attach never raises into the host
        count, failed = 0, True
    try:
        aliases = early_aliases()
    except Exception:  # noqa: BLE001
        aliases, failed = [], True
    return count, failed, aliases


def attach(holder: str = "api", *, exact: bool = True) -> bool:
    """Patch ``sqlite3.connect`` for ``holder``; True when this call did the patching (a second holder shares it).

    The last scan is used again for a minute while ``_references`` answers the same. ``exact`` is for a holder whose
    gate can pass on the count: it never takes a scan that left a connection out, and has a new one made when the holder
    before it did. Without it such a scan is used again too, for an application installed for each test of a suite would
    walk the whole memory each time.
    """
    global _real, _patched, _preexisting, _count_failed, _early
    global _scanned_at, _scanned_references, _left_out, _used_again, _out_of_sight, _kept
    if not AVAILABLE:
        return False
    with _lock:
        _holders.add(holder)
        patching = _real is None
        if patching:
            real = sqlite3.connect
            made = _make_connect(_Real(real))
            sqlite3.connect = made  # type: ignore[assignment]
            _real, _patched = real, made  # state only once the patch is in
        elif not (exact and _used_again):
            return False
        patched = _patched
        # Only now: what was opened before the patch is seen below, and what is opened after it is traced
        references = _references()
        recent = _scanned_at is not None and time.monotonic() - _scanned_at < _RESCAN_SECONDS
        if recent and references == _scanned_references and not (exact and _left_out):
            _used_again = _left_out
            return True
        _preexisting, _count_failed, _early = 0, True, []  # not known until the scan ends
        _scanned_at, _left_out, _used_again, _out_of_sight, _kept = None, False, False, False, False
    scanned = _scan()  # the heap walk runs outside the lock
    with _lock:
        if _patched is patched:  # else this holder already left, and another attach may be scanning
            _preexisting, _count_failed, _early = scanned
            _scanned_at, _scanned_references = time.monotonic(), references
    return patching


def detach(holder: str = "api") -> bool:
    """Drop ``holder``; restore the stdlib function when the last holder leaves and nobody else re-patched it."""
    global _real, _patched, _passed_through
    with _lock:
        _holders.discard(holder)
        if _holders or _real is None:
            return False
        restored = sqlite3.connect is _patched
        if restored:
            sqlite3.connect = _real  # type: ignore[assignment]
        else:
            logger.warning("sharpit left sqlite3.connect alone: another library replaced it after sharpit's patch")
        _real = _patched = None
        _passed_through = False
        return restored


def detach_all(*, keep_scan: bool = False) -> None:
    """Restore ``sqlite3.connect`` and forget holders; the next attach scans again unless ``keep_scan``."""
    global _scanned_at
    with _lock:
        _holders.clear()
    detach("")
    if not keep_scan:
        _scanned_at = None


def is_attached() -> bool:
    return _real is not None


def is_replaced() -> bool:
    """Another library put its own function in the place of the tracing one: what it opens may not be traced."""
    return _patched is not None and sqlite3.connect is not _patched


def is_scan_used_again() -> bool:
    """The count is of an earlier scan that left a connection out: one that is open now may be missing in it."""
    return _used_again


def is_scan_blind() -> bool:
    """A ``gc.freeze()`` hid the connections opened before it from the scan: the count may miss any of them."""
    return _out_of_sight


def preexisting_connections() -> int:
    return _preexisting


def early_holders() -> list[str]:
    """``EARLY_HOLDER`` when the last scan found an object, not a module, that keeps ``connect`` from before."""
    return [EARLY_HOLDER] if _kept else []


def _namespace(module: object) -> dict[str, object] | None:
    """The names of an entry of ``sys.modules``, never through its class: that of a lazy module would load it."""
    try:
        return object.__getattribute__(module, "__dict__")
    except AttributeError:  # an entry without one, as None
        return None


def early_aliases() -> list[str]:
    """``"<module>.<name>"`` for module globals bound to the original ``sqlite3.connect`` or ``dbapi2.connect``."""
    original, real = _originals()  # every global of every module is read: no call for each
    found: list[str] = []
    for name, module in tuple(sys.modules.items()):  # a snapshot: imports on other threads
        if name in _SKIPPED_MODULES or name == __name__ or name.startswith("sqlalchemy.") or name == "sqlalchemy":
            continue
        namespace = tuple((_namespace(module) or {}).items())
        found += [f"{name}.{attr}" for attr, value in namespace if value is real or value is original]
    return found


def limitations() -> list[str]:
    if not AVAILABLE:
        return [UNAVAILABLE]
    lines: list[str] = []
    if _real is not None and (_preexisting > 0 or _early or _kept):
        lines.append(EARLY_CONNECTIONS)
    if _real is not None and _count_failed:
        lines.append(COUNT_FAILED)
    if _passed_through:
        lines.append(FACTORY_PASSED_THROUGH)
    return lines
