"""Vulnerability scanning provider port and neutral request/outcome records.

Port of BootUI ``VulnerabilityProvider``, ``VulnerabilityScanRequest``, and ``VulnerabilityScanOutcome``.

Implementations perform network work only inside ``scan(request)``. Passive inventory reads inspect only
``display_name`` and ``enabled``, keeping report rendering strictly network-free.
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from collections.abc import Set as AbstractSet
from dataclasses import dataclass
from typing import Protocol

from sharpit.engine.collectors.vulns.deadline import ScanDeadline
from sharpit.engine.collectors.vulns.interpreter import Finding
from sharpit.engine.collectors.vulns.inventory import Package

DEFAULT_REQUEST_TIMEOUT = 10.0
DEFAULT_SCAN_TIMEOUT = 60.0
DEFAULT_SCANNER = "OSV.dev"


@dataclass
class ScannedDependency:
    """One inventory package enriched with provider findings and assessment status."""

    package: Package
    findings: list[Finding]
    query_complete: bool = False
    detail_complete: bool = False
    unassessed_ids: tuple[str, ...] = ()


@dataclass(frozen=True)
class ScanRequest:
    """Neutral input supplied to ``VulnerabilityProvider.scan``."""

    dependencies: Sequence[Package]
    candidates: Sequence[Package]
    request_timeout: float = DEFAULT_REQUEST_TIMEOUT
    scan_timeout: float = DEFAULT_SCAN_TIMEOUT
    max_packages: int = 500
    max_advisories: int = 200
    deadline: ScanDeadline | None = None

    def __post_init__(self) -> None:
        object.__setattr__(self, "dependencies", tuple(self.dependencies))
        object.__setattr__(self, "candidates", tuple(self.candidates))
        if self.request_timeout <= 0:
            object.__setattr__(self, "request_timeout", DEFAULT_REQUEST_TIMEOUT)
        if self.scan_timeout <= 0:
            object.__setattr__(self, "scan_timeout", DEFAULT_SCAN_TIMEOUT)
        object.__setattr__(self, "max_packages", max(1, self.max_packages))
        object.__setattr__(self, "max_advisories", max(1, self.max_advisories))


@dataclass(frozen=True)
class ScanOutcome:
    """Neutral outcome returned by ``VulnerabilityProvider.scan`` before shared service post-processing."""

    status: str
    message: str
    packages_scanned: int
    dependencies: Sequence[ScannedDependency]
    raw_aliases: Mapping[str, AbstractSet[str]] | None = None
    # ``message`` as it reads if the scan deadline passes after ``scan`` returns (during EPSS enrichment)
    deadline_message: str | None = None

    def __post_init__(self) -> None:
        status = self.status.strip() if self.status else ""
        object.__setattr__(self, "status", status or "ERROR")
        object.__setattr__(self, "message", self.message.strip() if self.message else "")
        object.__setattr__(self, "packages_scanned", max(0, self.packages_scanned))
        object.__setattr__(self, "dependencies", tuple(self.dependencies))
        if self.raw_aliases is not None:
            copied: dict[str, frozenset[str]] = {
                key: frozenset(values) for key, values in self.raw_aliases.items() if key and key.strip()
            }
            object.__setattr__(self, "raw_aliases", copied)

    @classmethod
    def scanned(
        cls,
        message: str,
        packages_scanned: int,
        dependencies: Sequence[ScannedDependency],
        raw_aliases: Mapping[str, AbstractSet[str]] | None = None,
    ) -> ScanOutcome:
        return cls("SCANNED", message, packages_scanned, dependencies, raw_aliases)

    @classmethod
    def partial(
        cls,
        message: str,
        packages_scanned: int,
        dependencies: Sequence[ScannedDependency],
        raw_aliases: Mapping[str, AbstractSet[str]] | None = None,
    ) -> ScanOutcome:
        return cls("PARTIAL", message, packages_scanned, dependencies, raw_aliases)

    @classmethod
    def error(
        cls,
        message: str,
        packages_scanned: int,
        dependencies: Sequence[ScannedDependency],
    ) -> ScanOutcome:
        return cls("ERROR", message, packages_scanned, dependencies, {})


class VulnerabilityProvider(Protocol):
    """Pluggable dependency vulnerability scanning provider."""

    @property
    def id(self) -> str: ...

    @property
    def display_name(self) -> str: ...

    @property
    def enabled(self) -> bool: ...

    @property
    def disabled_message(self) -> str: ...

    @property
    def public_network_default(self) -> bool: ...

    def scan(self, request: ScanRequest) -> ScanOutcome: ...
