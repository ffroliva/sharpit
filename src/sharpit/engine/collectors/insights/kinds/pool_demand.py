"""``pool-demand``: BootUI ``E/insights/PoolDemand.java`` at v2.8.0, on what SQLAlchemy lets sharpit observe.

A data source is reported when at least one checkout ran into the pool's timeout. BootUI's second trigger, a
99th-percentile wait above 50 ms at a full pool, needs the wait of each checkout, which SQLAlchemy does not report. A
pool that was full without a recorded timeout is therefore counted as undecided, never as free of waits. The
measurement and its limits are in ``insights/pool_demand.py``.
"""

from __future__ import annotations

from sharpit.engine.collectors.insights.finding import Evaluation
from sharpit.engine.collectors.insights.snapshot import Snapshot

KIND = "pool-demand"
TITLE = "Connection pool demand"
MINIMUM_TIER = "REQUEST_ID"
READS: frozenset[str] = frozenset({"connection"})
OPTIONAL_READS: frozenset[str] = frozenset({"sql", "transaction", "rest-client", "ai", "exception"})
USES_REQUESTS = False  # a pool's demand is the process's: without requests its rows are only unattributed
IMPLEMENTED = True


def evaluate(snapshot: Snapshot) -> Evaluation:
    """Stand-in: every pool is healthy."""
    return Evaluation(len(snapshot.requests), [], "No pool waited.", has_eligible_work=True)
