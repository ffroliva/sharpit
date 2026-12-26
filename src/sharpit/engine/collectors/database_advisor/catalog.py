"""The database advisor's facts (0.5.0 spec §5.8): each registered engine's catalog, its pool and its URL keys.

The catalog is read only through ``sqla.run_db_read(read_only=True)`` (F5b's verified path: PostgreSQL, MySQL/MariaDB,
SQLite; any other dialect is refused before a statement runs). The pool and URL facts come from the engine object, so
they need no connection: the pool class and its numbers, and the presence of an allow-listed URL query key. A URL value
is never read, and neither is ``url.password``.
"""

from __future__ import annotations

import logging
import time
from collections.abc import Callable, Sequence
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any, cast

from sharpit.engine import sqla
from sharpit.engine.advisors.rules import RuleDefinition
from sharpit.engine.daemon_executor import DaemonExecutor
from sharpit.engine.sqla.dialect_source import engine_dialect
from sharpit.engine.sqla.inspect import CatalogBounds, catalog, error_text

if TYPE_CHECKING:
    from sharpit.engine.context import SharpitContext
    from sharpit.engine.masking import Masker
    from sharpit.engine.singleflight import Flight

URL_KEYS = frozenset({"connect_timeout", "charset", "sslmode"})  # presence only, never a value
SCAN_BUDGET = 20.0
CATALOG_TIMEOUT = 5.0  # per statement, clamped to what is left of the scan budget
WALL_MARGIN = 1.0
BUDGET_RAN_OUT = "The scan budget ran out before this datasource was read."
LABELS = {"postgresql": "PostgreSQL", "mysql": "MySQL", "mariadb": "MariaDB", "sqlite": "SQLite"}
_clock = time.monotonic  # test seam: the scan budget's clock
_MISSING = object()


@dataclass(frozen=True)
class Pool:
    """A pool's effective numbers, read from the live object; ``None`` where the pool class has no such number."""

    kind: str
    max_size: int | None  # pool size plus overflow; None when unbounded or not a fixed-size pool
    unbounded: bool  # an overflow of -1: no maximum at all
    recycle: int | None  # seconds; -1 means connections are never retired for age
    pre_ping: bool | None
    timeout: float | None = 30.0  # seconds; None or infinity: callers wait for a connection without limit
    timeout_readable: bool = True
    has_timeout: bool = (
        True  # False for a pool class with no acquisition timeout at all (NullPool, StaticPool, SingletonThreadPool)
    )


@dataclass(frozen=True)
class Source:
    name: str
    dialect: str
    driver: str
    status: str  # AVAILABLE | PARTIAL | FAILED
    message: str | None
    catalog: dict[str, Any] = field(default_factory=dict[str, Any])
    pool: Pool | None = None
    url_keys: frozenset[str] = frozenset()
    echo: str | None = None
    hide_parameters: bool | None = None
    logger_level: int | None = None

    @property
    def tables(self) -> list[dict[str, Any]]:
        return self.catalog.get("tables", [])

    @property
    def server(self) -> dict[str, str]:
        return self.catalog.get("server", {})

    @property
    def server_version_info(self) -> tuple[int, ...] | None:
        raw = self.catalog.get("server_version_info")
        return cast("tuple[int, ...]", raw) if isinstance(raw, tuple) else None


Hit = tuple[str, str, str]  # (target, message, identity); the identity never holds a value
Outcome = list[Hit] | str  # the findings on one source, or why that source was not evaluated


class PartialHits(list[Hit]):
    """Findings of a rule that could not judge everything it looked at: a finding it does not list may still exist."""


class NoTargets(str):
    """Why a rule had nothing to judge on a source it read in full: a conclusive answer, unlike any other reason."""


class NotApplicable(str):
    """Why a rule has nothing to do with a source (another dialect or pool, no models): not evidence that is missing."""


def settled(hits: list[Hit], unknown: str | None) -> Outcome:
    """``hits``, partial when something stayed ``unknown``; the reason itself when there is no finding to show."""
    if unknown is None:
        return hits
    return PartialHits(hits) if hits else unknown


Table = dict[str, Any]


def where(source: Source, table: Table, suffix: str = "") -> str:
    return f"{source.name}/{table['name']}{suffix}"


def identity(source: Source, table: Table, *parts: str) -> str:
    return "|".join((f"ds={source.name}", f"table={table['name']}", *parts))


def pairs(source: Source, table: Table, groups: dict[Any, list[str]], noun: str, part: str) -> list[Hit]:
    import itertools

    hits: list[Hit] = []
    for names in groups.values():
        for a, b in itertools.combinations(sorted(names), 2):
            hits.append(
                (
                    where(source, table, f": {a}, {b}"),
                    f"Datasource `{source.name}`: table `{table['name']}` has {noun} `{a}` and `{b}` with the same "
                    "definition.",
                    identity(source, table, f"{part}={a}", f"{part}={b}"),
                )
            )
    return hits


@dataclass(frozen=True)
class Rule:
    definition: RuleDefinition
    check: Callable[[Source], Outcome]


def unreadable(source: Source) -> str | None:
    """Why a schema rule cannot look at ``source``, else None."""
    return None if source.status != "FAILED" else f"Datasource {source.name} could not be read."


def _echo_mode(raw: Any) -> str | None:
    if isinstance(raw, str) and raw.lower() == "debug":
        return "debug"
    if raw is True or (isinstance(raw, str) and raw.lower() == "info"):
        return "info"
    return None


def _effective_int(logger: Any) -> int | None:
    level: Any = logger.getEffectiveLevel()
    return level if isinstance(level, int) and not isinstance(level, bool) else None


def _logger_effective_level(name: str = "sqlalchemy.engine") -> int | None:
    """Effective level of ``name`` from registered loggers and ancestors; never calls ``getLogger``."""
    try:
        loggers = logging.Logger.manager.loggerDict
        parts = name.split(".")
        for end in range(len(parts), 0, -1):
            entry = loggers.get(".".join(parts[:end]))
            if isinstance(entry, logging.Logger):
                return _effective_int(entry)
        root: Any = getattr(logging.Logger.manager, "root", None)  # defensive: a replaced manager may lack a root
        return _effective_int(root) if root is not None else None
    except Exception:  # noqa: BLE001 - unreadable logger state stays unknown
        return None


def engine_facts(engine: Any) -> tuple[str, str, Pool | None, frozenset[str], str | None, bool | None, int | None]:
    """``(dialect, driver, pool, url keys, echo, hide_parameters, logger_level)`` from the engine; never connects."""
    sync = getattr(engine, "sync_engine", engine)
    dialect = getattr(sync, "dialect", None)
    url = getattr(sync, "url", None)
    query: Any = getattr(url, "query", None) or {}
    keys = frozenset(key for key in query if key in URL_KEYS)  # iterates the names only
    raw_hide = getattr(sync, "hide_parameters", None)
    hide_parameters = raw_hide if isinstance(raw_hide, bool) else None
    return (
        str(getattr(dialect, "name", "") or ""),
        str(getattr(dialect, "driver", "") or ""),
        _pool(getattr(sync, "pool", None)),
        keys,
        _echo_mode(getattr(sync, "echo", None)),
        hide_parameters,
        _logger_effective_level("sqlalchemy.engine"),
    )


def _pool(pool: Any) -> Pool | None:
    if pool is None:
        return None
    recycle = getattr(pool, "_recycle", None)
    pre_ping = getattr(pool, "_pre_ping", None)
    overflow = getattr(pool, "_max_overflow", None)
    size = getattr(pool, "size", None)
    max_size, unbounded = None, False
    try:
        if isinstance(overflow, int) and callable(size):
            unbounded = overflow < 0
            max_size = None if unbounded else int(cast("int", size())) + overflow
    except Exception:  # noqa: BLE001 - an unreadable number stays unknown
        max_size = None
    raw_timeout = getattr(pool, "_timeout", _MISSING)
    if not isinstance(raw_timeout, bool) and isinstance(raw_timeout, (int, float)) and raw_timeout >= 0:
        timeout, timeout_readable = float(raw_timeout), True
    else:
        timeout, timeout_readable = None, raw_timeout is None
    return Pool(
        type(pool).__name__,
        max_size,
        unbounded,
        recycle if isinstance(recycle, int) else None,
        pre_ping if isinstance(pre_ping, bool) else None,
        timeout,
        timeout_readable,
        raw_timeout is not _MISSING,
    )


def bounds_of(ctx: SharpitContext) -> CatalogBounds:
    s = ctx.settings
    return CatalogBounds(
        s.database_advisor_max_tables,
        s.database_advisor_max_columns,
        s.database_advisor_max_indexes_per_table,
        s.database_advisor_max_vendor_rows,
        SCAN_BUDGET,
    )


def _with_budget(bounds: CatalogBounds, budget: float) -> CatalogBounds:
    return CatalogBounds(bounds.tables, bounds.columns, bounds.indexes, bounds.vendor_rows, budget)


async def read_sources(ctx: SharpitContext, flight: Flight) -> list[Source]:
    """Every registered engine's facts, one engine after another, inside one cooperative scan budget."""
    registry = ctx.capture.engine_registry
    engines: Sequence[tuple[str, Any]] = registry.engines() if registry is not None else []
    bounds = bounds_of(ctx)
    start = _clock()
    sources: list[Source] = []
    for name, engine in engines:
        dialect, driver, pool, keys, echo, hide_parameters, logger_level = engine_facts(engine)
        remaining = SCAN_BUDGET - (_clock() - start)
        if remaining <= 0:
            sources.append(
                Source(
                    name,
                    dialect,
                    driver,
                    "FAILED",
                    BUDGET_RAN_OUT,
                    {},
                    pool,
                    keys,
                    echo,
                    hide_parameters,
                    logger_level,
                )
            )
            continue
        status, message, found = await _read(ctx, flight, engine, _with_budget(bounds, remaining))
        sources.append(
            Source(name, dialect, driver, status, message, found, pool, keys, echo, hide_parameters, logger_level)
        )
    return sources


def _catalog_and_vendor(conn: Any, bounds: CatalogBounds, masker: Masker) -> dict[str, Any]:
    """The catalog plus the vendor facts, in one read-only read."""
    from sharpit.engine.collectors.database_advisor.rules_vendor import read_vendor  # noqa: PLC0415 - imports this module

    return {**catalog(conn, bounds, masker), "vendor": read_vendor(conn, bounds, masker)}


async def _read(
    ctx: SharpitContext, flight: Flight, engine: Any, bounds: CatalogBounds
) -> tuple[str, str | None, dict[str, Any]]:
    executor = ctx.lazy("database-advisor.executor", lambda: DaemonExecutor(2, thread_name_prefix="sharpit-dbadv"))
    try:
        found = await sqla.run_db_read(
            engine,
            lambda conn: _catalog_and_vendor(conn, bounds, ctx.masker),
            min(CATALOG_TIMEOUT, bounds.budget),
            executor=executor,
            done=flight.worker(),
            wall_timeout=bounds.budget + WALL_MARGIN,
            read_only=True,
        )
    except sqla.ReadOnlyUnavailable as exc:
        return "FAILED", exc.reason, {}
    except TimeoutError:
        return "FAILED", BUDGET_RAN_OUT, {}
    except Exception as exc:  # noqa: BLE001 - a failed engine is reported for that engine; never raised
        return "FAILED", error_text(exc, ctx.masker, engine_dialect(engine)), {}
    partial = found["truncated"] or not found["complete"]
    return ("PARTIAL" if partial else "AVAILABLE"), None, found
