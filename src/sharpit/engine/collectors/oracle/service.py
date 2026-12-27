"""The ``oracle`` panel's report."""

from __future__ import annotations

import time

from sharpit.engine.collectors.oracle.common import empty_data_source, insight_report
from sharpit.engine.collectors.oracle.dto import InsightReport
from sharpit.engine.collectors.oracle.limits import RowLimits  # noqa: F401
from sharpit.engine.context import SharpitContext
from sharpit.engine.dbread import READ_BUDGET, STATEMENT_TIMEOUT  # noqa: F401

POOL_FULL = "stub"
POOL_WAIT = 0.0
_clock = time.monotonic


def oracle_report(ctx: SharpitContext) -> InsightReport:
    ctx.lazy("oracle", dict)
    return insight_report("STUB", "stub", data_sources=[empty_data_source("stub", "stub")])


async def read_oracle(ctx: SharpitContext) -> InsightReport:
    return oracle_report(ctx)
