"""Parts shared by the vulnerability providers: a provider's table row, its worker threads and its closing message."""

from __future__ import annotations

from collections.abc import Callable, Sequence
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass

from sharpit.engine.collectors.vulns.deadline import ScanDeadline
from sharpit.engine.collectors.vulns.provider import VulnerabilityProvider
from sharpit.settings import SharpitSettings


@dataclass(frozen=True)
class ProviderSpec:
    """One provider that ``SHARPIT_VULNERABILITIES_PROVIDER`` can name; ``id`` and ``aliases`` are lower case."""

    id: str
    display_name: str
    aliases: tuple[str, ...] = ()
    factory: Callable[[SharpitSettings], VulnerabilityProvider] | None = None  # None: not available in this version


def run_workers[T](calls: Sequence[Callable[[], T]], workers: int, deadline: ScanDeadline) -> list[T | None]:
    """The results in call order; None for a call that failed or had not started when the deadline passed.

    Every thread has ended on return, so none keeps a credential or a connection after the scan. A call must therefore
    bound its own waiting by ``deadline``.
    """
    if not calls:
        return []

    def run(call: Callable[[], T]) -> T | None:
        if deadline.check_expired():
            return None
        try:
            return call()
        except Exception:  # BootUI counts any failed fetch task (its ExecutionException included) as one failure
            return None

    with ThreadPoolExecutor(min(max(1, workers), len(calls)), thread_name_prefix="sharpit-vulns") as pool:
        return list(pool.map(run, calls))


def partial_message(name: str, reasons: Sequence[str]) -> str:
    """BootUI ``buildMessage``, the same in each provider."""
    completed = f"Scan completed against {name}"
    return f"{completed}, but {'; '.join(reasons)}." if reasons else f"{completed}."
