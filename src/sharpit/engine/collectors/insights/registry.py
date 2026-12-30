"""Runtime Insights kind registry: BootUI's observations in report order (``RuntimeInsightsService.java:441-468``).

Each kind's id, title, tier and sources live in its own module under ``kinds/``, so a kind lane edits only that module
and flips its ``IMPLEMENTED`` flag; nothing here changes when a kind lands.
"""

from __future__ import annotations

from collections.abc import Callable, Sequence
from dataclasses import dataclass
from importlib import import_module
from types import ModuleType
from typing import TYPE_CHECKING, cast

if TYPE_CHECKING:
    from sharpit.engine.collectors.insights.finding import Evaluation
    from sharpit.engine.collectors.insights.snapshot import Snapshot

# BootUI CorrelationTier, strongest first (E/web/CorrelationTier.java)
TIERS = ("REQUEST_ID", "PROPAGATED", "TRACE_ID", "SERVING_THREAD", "TIME_WINDOW")

_ORDER = (
    "route_time_breakdown", "route_latency_outliers", "exception_hotspots", "errors_behind_2xx",
    "repeated_selects", "connections_per_request", "pool_demand",
    "safe_method_dml", "proxy_bypass", "anonymous_data_reach", "anonymous_success_on_restricted_route",
    "split_transaction_writes", "unbatched_write_loop", "transactional_listener_skipped", "after_commit_writes",
    "orm_auto_flush", "large_persistence_context", "slow_flush", "connection_reacquisition",
    "readonly_candidate_transaction", "paged_without_order", "large_result_set", "transaction_across_remote_call",
    "lazy_sql_after_handler",
    "event_loop_blocking", "gc_inflated_latency", "heap_growth_after_gc", "ai_usage_by_route",
    "framework_warnings_by_route", "work_after_response", "changed_code_not_executed",
)  # fmt: skip


@dataclass(frozen=True)
class KindSpec:
    kind: str
    title: str
    minimum_tier: str
    reads: frozenset[str]
    optional_reads: frozenset[str]
    module: ModuleType

    @property
    def evaluate(self) -> Callable[[Snapshot], Evaluation] | None:
        """The kind module's ``evaluate(snapshot) -> Evaluation``, or ``None`` while the kind is not implemented."""
        return getattr(self.module, "evaluate", None) if self.implemented else None

    @property
    def not_applicable(self) -> Callable[[Snapshot], str | None] | None:
        """BootUI ``Observation.notApplicable``: why the kind cannot run on this snapshot, else ``None``."""
        return getattr(self.module, "not_applicable", None) if self.implemented else None

    @property
    def not_applicable_reason(self) -> str | None:
        """A kind that can never apply to this framework: its fixed reason, checked before any source."""
        return None if self.implemented else getattr(self.module, "NOT_APPLICABLE_REASON", None)

    @property
    def reads_when_dropped(self) -> frozenset[str]:
        """BootUI ``Observation.optionalReads(snapshot)``: sources that count as read once they lost an event."""
        return getattr(self.module, "READS_WHEN_DROPPED", frozenset())

    @property
    def constant_texts(self) -> frozenset[str]:
        """The texts that the module spells out itself, its advice among them. None holds anything of the host."""
        found: list[object] = []
        for name, value in vars(self.module).items():
            if not name.isupper():
                continue
            if isinstance(value, dict):
                found += cast("dict[object, object]", value).values()
            elif isinstance(value, (list, tuple)):
                found += cast("Sequence[object]", value)
            else:
                found.append(value)
        return frozenset(text for text in found if isinstance(text, str))

    @property
    def uses_requests(self) -> bool:
        """BootUI ``unitKinds()`` non-empty: hidden requests leave the kind nothing to examine."""
        return bool(getattr(self.module, "USES_REQUESTS", True))

    @property
    def implemented(self) -> bool:
        """Read from the kind module at call time: a flip or a monkeypatch is seen everywhere."""
        return bool(self.module.IMPLEMENTED)


def _spec(name: str) -> KindSpec:
    module = import_module(f"{__package__}.kinds.{name}")
    return KindSpec(module.KIND, module.TITLE, module.MINIMUM_TIER, module.READS, module.OPTIONAL_READS, module)


KINDS: tuple[KindSpec, ...] = tuple(_spec(name) for name in _ORDER)
