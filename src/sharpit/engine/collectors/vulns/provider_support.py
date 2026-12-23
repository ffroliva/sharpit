"""Parts shared by the vulnerability providers (placeholder: the answers are wrong)."""

from __future__ import annotations

from collections.abc import Callable, Sequence
from dataclasses import dataclass

from sharpit.engine.collectors.vulns.deadline import ScanDeadline
from sharpit.engine.collectors.vulns.provider import VulnerabilityProvider
from sharpit.settings import SharpitSettings


@dataclass(frozen=True)
class ProviderSpec:
    id: str
    display_name: str
    aliases: tuple[str, ...] = ()
    factory: Callable[[SharpitSettings], VulnerabilityProvider] | None = None


def run_workers[T](calls: Sequence[Callable[[], T]], workers: int, deadline: ScanDeadline) -> list[T | None] | None:
    return None


def partial_message(name: str, reasons: Sequence[str]) -> str:
    return ""
