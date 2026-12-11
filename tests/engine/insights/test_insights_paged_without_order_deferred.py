"""``paged-without-order`` is not evaluated in 0.11.0: no capture-time verdict is recorded, so the check reads as an
observation sharpit has not implemented, never as evaluated and clean."""

from __future__ import annotations

from typing import Any

import pytest

from sharpit.engine.capture.correlation import RequestInfo
from sharpit.engine.capture.exchanges import http_event
from sharpit.engine.capture.journal import RuntimeJournal
from sharpit.engine.collectors.insights.service import NOT_IMPLEMENTED, InsightsService
from sharpit.engine.masking import Exposure, Masker

KIND = "paged-without-order"
PAGE = "select o1_0.id,o1_0.name from owner o1_0 limit ? offset ?"


@pytest.mark.parametrize("exposure", [Exposure.MASKED, Exposure.METADATA_ONLY])
def test_paged_without_order_reads_as_not_implemented_while_its_verdict_is_not_captured(exposure: Exposure) -> None:
    journal = RuntimeJournal(sources=("http", "sql"), masker=Masker(exposure, True))
    for number in (1, 2):
        request_id = f"r{number}"
        journal.offer(
            {"source": "sql", "sql": PAGE, "requestId": request_id, "provenance": "EXECUTION", "failed": False,
             "rowLimits": "paged"}
        )  # fmt: skip
        info = RequestInfo(request_id, "ctx", "GET", "/api/owners", None, 0, 30_000_000)
        journal.offer(http_event(info, [], 1_000_000, 200, "/api/owners"))

    report: Any = InsightsService(journal).report()

    check = next(c for c in report["checks"] if c["kind"] == KIND)
    assert [o for o in report["observations"] if o["kind"] == KIND] == []
    assert check == {
        "kind": KIND, "title": "Paged without ORDER BY", "status": "NOT_APPLICABLE", "eligibleRequests": 0,
        "findings": 0, "reason": NOT_IMPLEMENTED,
    }  # fmt: skip
