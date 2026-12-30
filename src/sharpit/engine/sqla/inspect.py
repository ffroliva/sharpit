"""Engine introspection: live drivers and the per-context registry of engines."""

from __future__ import annotations

import gc
import importlib.metadata
import threading
import time
import weakref
from dataclasses import dataclass
from typing import Any, cast

from sharpit.engine import sqla as _sqla
from sharpit.engine.masking import Masker
from sharpit.engine.sqla.dialect_source import engine_dialect
from sharpit.engine.sqltext import Dialect, dialect_of_name
from sharpit.engine.sqltext import error_text as sql_error_text

_clock = time.monotonic  # test seam: the catalog budget's clock


@dataclass(frozen=True)
class CatalogBounds:
    """WAVE-A §4: 300 tables, 300 columns and 100 indexes per table, 500 vendor rows, a cooperative 20 s budget."""

    tables: int = 300
    columns: int = 300
    indexes: int = 100
    vendor_rows: int = 500
    budget: float = 20.0


# the server limits the pool rules compare with (BootUI ``ServerSettings``): names only, from an allow-list
_SERVER_SQL = {
    "postgresql": "SELECT name, setting FROM pg_settings WHERE name IN ('max_connections', "
    "'superuser_reserved_connections', 'reserved_connections', 'idle_session_timeout')",
    "mysql": "SHOW SESSION VARIABLES WHERE Variable_name IN ('wait_timeout', 'max_connections', 'sql_mode')",
    "mariadb": "SHOW SESSION VARIABLES WHERE Variable_name IN ('wait_timeout', 'max_connections', 'sql_mode')",
}


def error_text(exc: BaseException, masker: Masker, dialect: Dialect | None = None) -> str:
    """An error's first line only: SQLAlchemy appends the statement and its parameters on the lines after it."""
    resolved = Dialect.UNSUPPORTED if dialect is None else dialect
    lines = (sql_error_text(masker, exc, resolved, keep_frames=False) or "").strip().splitlines()
    return lines[0] if lines else type(exc).__name__


def _driver_candidates(dialect: Any, dbapi: Any) -> list[Any]:
    candidates: list[Any] = [dbapi]
    driver_attr = getattr(dbapi, "driver", None)
    if driver_attr is not None:
        candidates.append(driver_attr)
    dbapi_mod = getattr(dbapi, "dbapi_module", None)
    if dbapi_mod is not None:
        candidates.append(dbapi_mod)
    driver_name = getattr(dialect, "driver", None)
    if driver_name and hasattr(dbapi, driver_name):
        candidates.append(getattr(dbapi, driver_name))
    return candidates


def _pkg_version(packages: list[str]) -> str | None:
    for pkg in packages:
        try:
            ver = importlib.metadata.version(pkg)
            if ver and str(ver).strip():
                return str(ver).strip()
        except Exception:  # noqa: S110
            pass
    return None


def _driver_version(dialect: Any) -> str | None:
    dbapi = getattr(dialect, "dbapi", None)
    if dbapi is None:
        return None

    candidates = _driver_candidates(dialect, dbapi)

    # 1. The DBAPI module's __version__
    for cand in candidates:
        ver = getattr(cand, "__version__", None)
        if ver and str(ver).strip():
            return str(ver).strip()

    # 2. Installed distribution version via importlib.metadata for the driver's top-level package
    packages = [cand.__name__.split(".")[0] for cand in candidates if getattr(cand, "__name__", None)]
    driver_name = getattr(dialect, "driver", None)
    if driver_name and isinstance(driver_name, str):
        packages.append(driver_name)
    if (pkg_ver := _pkg_version(packages)) is not None:
        return pkg_ver

    # 3. For the stdlib sqlite3, sqlite3.sqlite_version
    for cand in candidates:
        ver = getattr(cand, "sqlite_version", None)
        if ver and str(ver).strip():
            return str(ver).strip()

    return None


def _server_version_info(dialect: Any) -> tuple[int, ...] | None:
    raw = getattr(dialect, "server_version_info", None)
    if not isinstance(raw, tuple):
        return None
    parts: list[int] = []
    for item in cast("tuple[object, ...]", raw):
        if isinstance(item, bool) or not isinstance(item, int):
            break
        parts.append(item)
    return tuple(parts) if parts else None


def catalog(conn: Any, bounds: CatalogBounds, masker: Masker) -> dict[str, Any]:
    """The physical schema behind ``conn`` as plain dicts, read within ``bounds`` (run it inside the read-only read).

    Tables past ``bounds.tables``, columns and indexes past their per-table bounds are not kept and set ``truncated``.
    The budget is cooperative: it is checked between tables, so one slow catalog call can overrun it.
    """
    start = _clock()
    dialect = conn.dialect.name
    dialect_enum = dialect_of_name(dialect) or Dialect.UNSUPPORTED
    diagnostics: list[dict[str, str]] = []
    inspector = _sqla.sqlalchemy_module().inspect(conn)  # type: ignore[union-attr]  # callers hold a SQLAlchemy conn
    names: list[str] = inspector.get_table_names()
    truncated, complete = len(names) > bounds.tables, True
    dialect_obj = getattr(conn, "dialect", None)
    driver = getattr(dialect_obj, "driver", None)
    if not driver or not str(driver).strip():
        complete = False
        diagnostics.append(_warning("The database driver name was unavailable; driver settings are not evaluated."))
    version = _driver_version(dialect_obj)
    if not version or not str(version).strip():
        complete = False
        diagnostics.append(_warning("The database driver version was unavailable."))
    try:
        engine = getattr(conn, "engine", None)
        sync = getattr(engine, "sync_engine", engine)
        url_val = getattr(sync, "url", None)
    except Exception:  # noqa: BLE001
        complete = False
        diagnostics.append(
            _warning("The database URL could not be read; driver settings configured in it are not evaluated.")
        )
    else:
        if url_val is None or not str(url_val).strip():
            complete = False
            diagnostics.append(
                _warning("The driver reported no database URL; driver settings configured in it are not evaluated.")
            )
    tables: list[dict[str, Any]] = []
    for name in names[: bounds.tables]:
        if _clock() - start > bounds.budget:
            complete = False
            diagnostics.append(_warning(f"The {bounds.budget:g}-second scan budget ran out after {len(tables)} of "
                                        f"{len(names)} tables; the rest were not read."))  # fmt: skip
            break
        try:
            table, cut = _table(conn, inspector, name, bounds)
        except Exception as exc:  # noqa: BLE001 - one unreadable table is a diagnostic; never a failed scan
            complete = False
            diagnostics.append(_warning(f"Table {name} could not be read: {error_text(exc, masker, dialect_enum)}"))
            continue
        tables.append(table)
        truncated |= cut
    return {
        "dialect": dialect,
        "server_version_info": _server_version_info(dialect_obj),
        "mariadb": getattr(dialect_obj, "is_mariadb", False) is True,  # a mysql+driver URL keeps the name "mysql"
        "tables": tables,
        "tableCount": len(names),
        "truncated": truncated,
        "complete": complete,
        "diagnostics": diagnostics,
        "server": _server(conn, dialect, bounds, diagnostics, masker),
    }


def _warning(message: str) -> dict[str, str]:
    return {"level": "WARNING", "message": message}


def _type_text(conn: Any, column_type: Any) -> str:
    try:
        return str(column_type.compile(dialect=conn.dialect)).upper()
    except Exception:  # noqa: BLE001 - a type the dialect cannot render is still named
        return type(column_type).__name__.upper()


def _texts(options: Any) -> dict[str, str]:
    """Reflected FK/index options as sorted text, so two definitions compare by value."""
    items = cast("dict[str, object]", options or {}).items()
    return {str(k): str(v) for k, v in sorted(items)}


def _table(conn: Any, inspector: Any, name: str, bounds: CatalogBounds) -> tuple[dict[str, Any], bool]:
    columns: list[dict[str, Any]] = inspector.get_columns(name)
    indexes: list[dict[str, Any]] = inspector.get_indexes(name)
    cut = len(columns) > bounds.columns or len(indexes) > bounds.indexes
    table: dict[str, Any] = {
        "schema": None,  # the connection's default schema only
        "name": name,
        "truncated": cut,  # a rule never claims an absence from this table's cut inventory
        "columns": [
            {
                "name": c["name"],
                "type": _type_text(conn, c["type"]),
                "nullable": bool(c.get("nullable", True)),
                "autoincrement": c.get("autoincrement") is True or bool(c.get("identity")),
            }
            for c in columns[: bounds.columns]
        ],
        "primaryKey": list((pk := inspector.get_pk_constraint(name)).get("constrained_columns") or []),
        "primaryKeyName": pk.get("name"),
        "foreignKeys": [
            {
                "name": fk.get("name"),
                "columns": list(fk["constrained_columns"]),
                "referredSchema": fk.get("referred_schema"),
                "referredTable": fk["referred_table"],
                "referredColumns": list(fk["referred_columns"]),
                "options": _texts(fk.get("options")),
            }
            for fk in inspector.get_foreign_keys(name)
        ],
        "indexes": [
            {
                "name": ix.get("name"),
                "columns": list(ix.get("column_names") or []),  # None marks an expression key part
                "unique": bool(ix.get("unique")),
                "column_sorting": _texts(ix.get("column_sorting")),
                "options": _texts(ix.get("dialect_options")),
            }
            for ix in indexes[: bounds.indexes]
        ],
    }
    return table, cut


def _server(
    conn: Any, dialect: str, bounds: CatalogBounds, diagnostics: list[dict[str, str]], masker: Masker
) -> dict[str, str]:
    sql = _SERVER_SQL.get(dialect)
    if sql is None:
        return {}
    try:
        if dialect == "postgresql":  # a failed statement must not abort the read's transaction
            with conn.begin_nested():
                rows = conn.exec_driver_sql(sql).fetchmany(bounds.vendor_rows)
        else:
            rows = conn.exec_driver_sql(sql).fetchmany(bounds.vendor_rows)
    except Exception as exc:  # noqa: BLE001 - the pool rules then skip with the reason
        dialect_enum = dialect_of_name(dialect) or Dialect.UNSUPPORTED
        diagnostics.append(_warning(f"Server settings could not be read: {error_text(exc, masker, dialect_enum)}"))
        return {}
    return {str(row[0]).lower(): str(row[1]) for row in rows}


def _engine_class() -> type | None:
    sa = _sqla.sqlalchemy_module()
    return sa.engine.Engine if sa is not None else None


def live_engine_drivers() -> set[str]:
    """Drivers of live SQLAlchemy Engine objects; inspect once without importing SQLAlchemy."""
    sa = _sqla.sqlalchemy_module()
    if sa is None:
        return set()
    engine_class = sa.engine.Engine
    drivers: set[str] = set()
    try:
        for obj in gc.get_objects():
            if type(obj) is engine_class:
                drivers.add(obj.dialect.driver)
    except Exception:  # noqa: BLE001 - best-effort evidence must not affect the host
        return drivers
    return drivers


def maximum_pool_size(pool: Any) -> int | None:
    """A queue pool's maximum size (its size plus its overflow), else ``None``: other pools and an unbounded overflow
    have none. Counters only: nothing borrows a connection."""
    sa = _sqla.sqlalchemy_module()
    if sa is None or not isinstance(pool, sa.pool.QueuePool) or pool._max_overflow < 0:  # noqa: SLF001
        return None
    return pool.size() + pool._max_overflow  # noqa: SLF001


def shared_connection_pool(pool: Any) -> str | None:
    """The class name of a pool that hands one connection to every checkout (``StaticPool``, ``SingletonThreadPool``:
    in-memory sqlite), else ``None``. A connection checked out inside another is then the same one."""
    sa = _sqla.sqlalchemy_module()
    if sa is None or not isinstance(pool, (sa.pool.StaticPool, sa.pool.SingletonThreadPool)):
        return None
    return type(pool).__name__


class EngineRegistry:
    """The engines one context knows about, held weakly, each with a display name that never carries credentials."""

    def __init__(self, masker: Masker) -> None:
        self._masker = masker
        self._names: weakref.WeakKeyDictionary[Any, str] = weakref.WeakKeyDictionary()
        self._bases: weakref.WeakKeyDictionary[Any, str] = weakref.WeakKeyDictionary()  # name before any "#n"
        self._lock = threading.RLock()
        self._snapshot: tuple[tuple[weakref.ReferenceType[Any], str], ...] = ()
        # write-once: an engine was registered here (engines are held weakly and may be collected)
        self.seen_any = False
        self._pool_names: weakref.WeakKeyDictionary[Any, str] = weakref.WeakKeyDictionary()  # pool -> engine name

    def add(self, engine: object) -> None:
        """Register a sync ``Engine`` or an ``AsyncEngine`` (its ``sync_engine``); anything else is ignored."""
        engine_class = _engine_class()
        sync: Any = getattr(engine, "sync_engine", engine)
        if engine_class is None or not isinstance(sync, engine_class):
            return
        with self._lock:
            if sync in self._names:
                return
            url = sync.url
            host = f"{url.host}:{url.port}" if url.host and url.port else url.host or ""
            name = f"{url.get_backend_name()}+{sync.dialect.driver}://{host}/{url.database or ''}"
            name = self._masker.mask_name(name)
            taken = set(self._names.values())
            unique, n = name, 1
            while unique in taken:
                n += 1
                unique = f"{name}#{n}"
            self._names[sync] = unique
            self._pool_names.setdefault(sync.pool, unique)  # ``dispose()`` can replace it before anybody asks
            self.seen_any = True
            self._bases[sync] = name
            self._snapshot = tuple((weakref.ref(key), value) for key, value in self._names.items())
        from sharpit.engine.sqla import leases as _leases

        _leases.observe(sync.pool)

    def holds(self, engine: object) -> bool:
        for ref, _ in self._snapshot:  # noqa: SIM110 - runs per transaction; ``any`` adds a generator
            if ref() is engine:
                return True
        return False

    def name_of_pool(self, pool: object) -> str | None:
        """The display name of the registered engine that owns ``pool`` (what the connection-pools panel shows).
        Called per checkout: a pool already matched is a dict hit; a miss scans the engines and learns a match."""
        if pool is None:
            return None
        known = self._pool_names.get(pool)
        if known is not None:
            return known
        for ref, name in self._snapshot:
            engine = ref()
            if engine is not None and engine.pool is pool:
                self._pool_names[pool] = (
                    name  # a disposed engine gets a new pool: that one misses once, the old one dies
                )
                return name
        return None

    def pool_size_of(self, name: str) -> int | None:
        """The maximum pool size of the registered engine displayed as ``name`` (``DataSourcePoolSizes.apply``)."""
        engine = next((e for n, e in self.engines() if n == name), None)
        return None if engine is None else maximum_pool_size(engine.pool)

    def shared_pool_of(self, name: str) -> str | None:
        """The pool class of the registered engine shown as ``name`` when it shares one connection."""
        engine = next((e for n, e in self.engines() if n == name), None)
        return None if engine is None else shared_connection_pool(engine.pool)

    def engines(self) -> list[tuple[str, Any]]:
        """``(display name, Engine)`` in registration order."""
        return [(name, engine) for ref, name in self._snapshot if (engine := ref()) is not None]

    def database_names(self) -> list[str]:
        """One display name per database: engines on the same masked URL (``name#2``...) count once, first name wins."""
        seen: set[str] = set()
        names: list[str] = []
        for name, engine in self.engines():
            base = self._bases.get(engine, name)
            if base not in seen:
                seen.add(base)
                names.append(name)
        return names

    def has_engines(self) -> bool:
        return any(ref() is not None for ref, _ in self._snapshot)

    def names(self) -> list[str]:
        return [name for name, _ in self.engines()]

    def family(self) -> Dialect | None:
        """The live engines' current dialects, with no lock: ``engine.dialect`` can change after ``add``."""
        families = {engine_dialect(engine) for _, engine in self.engines()}
        family = families.pop() if len(families) == 1 else None
        return None if family is Dialect.UNSUPPORTED else family
