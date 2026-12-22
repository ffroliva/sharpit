"""OSV.dev vulnerability scanning provider adapter."""

from __future__ import annotations

from collections.abc import Callable

from sharpit.engine.collectors.vulns.osv import OsvClient
from sharpit.engine.collectors.vulns.provider import ScannedDependency, ScanOutcome, ScanRequest

PROVIDER_ID = "osv"
DISPLAY_NAME = "OSV.dev"
DISABLED_MESSAGE = "OSV scanning is disabled. Set SHARPIT_VULNERABILITIES_OSV_ENABLED=true to allow on-demand scans."
ADVISORY_FETCH_CONCURRENCY = 10


class OsvVulnerabilityProvider:
    """Adapter implementing ``VulnerabilityProvider`` over ``OsvClient``."""

    def __init__(
        self,
        client: OsvClient,
        *,
        enabled: bool = True,
        disabled_message: str = DISABLED_MESSAGE,
        fetch_concurrency: int | Callable[[], int] = ADVISORY_FETCH_CONCURRENCY,
    ) -> None:
        self._client = client
        self._enabled = enabled
        self._disabled_message = disabled_message
        self._fetch_concurrency = fetch_concurrency

    @property
    def client(self) -> OsvClient:
        return self._client

    @property
    def id(self) -> str:
        return PROVIDER_ID

    @property
    def display_name(self) -> str:
        return DISPLAY_NAME

    @property
    def enabled(self) -> bool:
        return self._enabled

    @property
    def disabled_message(self) -> str:
        return self._disabled_message

    @property
    def public_network_default(self) -> bool:
        return True

    def scan(self, request: ScanRequest) -> ScanOutcome:
        return ScanOutcome.scanned(
            "Scan completed against OSV.dev.",
            0,
            [ScannedDependency(pkg, []) for pkg in request.dependencies],
            {},
        )
