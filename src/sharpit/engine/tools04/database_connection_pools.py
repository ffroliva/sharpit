"""The ``database-connection-pools`` panel's sizing read (BootUI ``McpToolCatalog`` row
``get_database_connection_pool_sizing``); ``get_database_connection_pools`` is a base tool in ``engine/tools.py``."""

from __future__ import annotations

from sharpit.engine.collectors.insights.service import insights_service
from sharpit.engine.tools import _NONE, Tool  # pyright: ignore[reportPrivateUsage]

TOOLS = (
    Tool(
        "get_database_connection_pool_sizing",
        "Return what the recorded checkouts say about the maximum size of each registered SQLAlchemy engine's "
        "connection pool. `status` is `INSUFFICIENT_EVIDENCE`, `NO_RESIZE_NEEDED` or `SHORTEN_HOLD_TIME_FIRST`; "
        "`observed` holds the recorded checkouts, connect errors, connections in use and share of hold time outside "
        "SQL. sharpit proposes no pool size: SQLAlchemy reports neither how long a checkout waited nor which pool a "
        "timeout came from, so `candidateMaximumPoolSize`, `simulated`, the wait times and each pool's number of "
        "timeouts are always null, and null means not known, never zero. This process only: every worker process has "
        "a pool of its own. Read `explanation`, `limitations` and `validationSteps` with the status; absence of "
        "contention is not proof that a pool is sized for production peak load. Under METADATA_ONLY exposure the "
        "recorded checkouts are withheld, so their counts are null and more traffic does not change that. Reading this "
        "tool opens no connection and never resizes a pool; check `DB-POOL-002` against the server's connection limit "
        "and obtain explicit user approval before changing configuration and restarting. While low-footprint mode "
        "holds the recording, lowFootprint names the paused captures.",
        _NONE,
        "database-connection-pools",
        False,
        lambda c, _a: insights_service(c.ctx).pool_sizing(),
    ),
)
COMMANDS = {"get_database_connection_pool_sizing": "db pool-sizing"}
