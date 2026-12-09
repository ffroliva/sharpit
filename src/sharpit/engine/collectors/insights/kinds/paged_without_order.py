"""``paged-without-order``: BootUI ``E/insights/PagedWithoutOrder.java:37-54``."""

KIND = "paged-without-order"
TITLE = "Paged without ORDER BY"
MINIMUM_TIER = "REQUEST_ID"
READS: frozenset[str] = frozenset({"sql"})
OPTIONAL_READS: frozenset[str] = frozenset()
IMPLEMENTED = False

from collections.abc import Sequence  # noqa: E402

from sharpit.engine.collectors.insights.finding import Evaluation  # noqa: E402
from sharpit.engine.collectors.insights.requests import Request  # noqa: E402


def evaluate_requests(requests: Sequence[Request]) -> Evaluation:
    return Evaluation(0)
