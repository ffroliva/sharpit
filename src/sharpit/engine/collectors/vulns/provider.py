"""Vulnerability scanning provider port, neutral request/outcome records, and the disabled provider.

Port of BootUI ``VulnerabilityProvider``, ``VulnerabilityScanRequest``, ``VulnerabilityScanOutcome``, and
``VulnerabilityProviders``.

Implementations perform network work only inside ``scan(request)``. Passive inventory reads inspect only
``display_name`` and ``enabled``, keeping report rendering strictly network-free.
"""

from __future__ import annotations

import re
from collections.abc import Mapping, Sequence
from collections.abc import Set as AbstractSet
from dataclasses import dataclass
from typing import Protocol

from sharpit.engine.collectors.vulns.deadline import DEFAULT_REQUEST_TIMEOUT, ScanDeadline
from sharpit.engine.collectors.vulns.interpreter import Finding
from sharpit.engine.collectors.vulns.inventory import Package
from sharpit.engine.masking import Masker

DEFAULT_SCAN_TIMEOUT = 60.0
DEFAULT_SCANNER = "OSV.dev"
OSV_ID = "osv"
_CONTROL = re.compile(r"[\x00-\x1f\x7f-\x9f]")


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
    unreadable: int = 0  # installed distributions without a readable name or version, in neither list

    def __post_init__(self) -> None:
        object.__setattr__(self, "dependencies", tuple(self.dependencies))
        object.__setattr__(self, "candidates", tuple(self.candidates))
        if self.request_timeout <= 0:
            object.__setattr__(self, "request_timeout", DEFAULT_REQUEST_TIMEOUT)
        if self.scan_timeout <= 0:
            object.__setattr__(self, "scan_timeout", DEFAULT_SCAN_TIMEOUT)
        object.__setattr__(self, "max_packages", max(1, self.max_packages))
        object.__setattr__(self, "max_advisories", max(1, self.max_advisories))

    def active_deadline(self) -> ScanDeadline:
        """The deadline of the scan, or a new one for a provider that is called on its own."""
        return self.deadline if self.deadline is not None else ScanDeadline(self.scan_timeout)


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
    limitations: tuple[str, ...] = ()  # what the provider itself cannot confirm, for the evidence of the report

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


@dataclass(frozen=True)
class DisabledProvider:
    """A provider that never scans: one whose configuration is missing or invalid, or an unknown id."""

    id: str
    display_name: str
    disabled_message: str
    enabled: bool = False
    public_network_default: bool = False

    def scan(self, request: ScanRequest) -> ScanOutcome:
        deps = [ScannedDependency(package, []) for package in request.dependencies]
        return ScanOutcome.error(self.disabled_message, 0, deps)


def unknown_provider(configured: str, masker: Masker, supported: str) -> DisabledProvider:
    """BootUI ``unknown``; the configured value is masked before it is cut, since a cut credential escapes the mask."""
    named = ""
    if masker.mask_text("") is not None:  # None: METADATA_ONLY shows no value
        # the twin masks under FULL too: a key pasted into the wrong setting is not a value to expose
        shown = masker.masked_twin().mask_text(_CONTROL.sub("", configured).strip()) or ""
        named = f" '{shown[:64]}...'" if len(shown) > 64 else f" '{shown}'"
    return DisabledProvider(
        "unknown",
        "Unconfigured scanner",
        f"Unknown SHARPIT_VULNERABILITIES_PROVIDER{named}. Supported providers: {supported}.",
    )
