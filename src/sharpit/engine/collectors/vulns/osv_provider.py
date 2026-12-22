"""OSV.dev vulnerability scanning provider adapter.

Port of the OSV.dev half of BootUI ``EngineOsvVulnerabilityScanner`` (``executeOsvScan``, ``fetchVulnerabilities``,
``validWithdrawal``, ``enrich``, and ``scanMessage``). Holds an ``OsvClient`` and performs no direct HTTP transport
imports.
"""

from __future__ import annotations

import re
from collections.abc import Callable, Sequence
from concurrent.futures import Future, ThreadPoolExecutor
from concurrent.futures import TimeoutError as FutureTimeoutError
from datetime import datetime
from typing import Any

from sharpit.engine.collectors.vulns.cvss import SEVERITIES
from sharpit.engine.collectors.vulns.deadline import SCAN_DEADLINE_EXCEEDED, ScanDeadline
from sharpit.engine.collectors.vulns.interpreter import Finding, interpret
from sharpit.engine.collectors.vulns.inventory import Package
from sharpit.engine.collectors.vulns.osv import OsvClient, OsvError, QueryResult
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
        packages = request.dependencies
        candidates = request.candidates
        deadline = request.deadline if request.deadline is not None else ScanDeadline(request.scan_timeout)
        try:
            query = self._client.querybatch(candidates, deadline)
        except OsvError as error:
            deps = [ScannedDependency(pkg, []) for pkg in packages]
            if deadline.check_expired() or str(error) == SCAN_DEADLINE_EXCEEDED:
                message = _scan_message(False, False, True, len(candidates), 0)
                return ScanOutcome.partial(message, 0, deps, {})
            return ScanOutcome.error(f"OSV scan failed: {error}", 0, deps)
        unique_ids = list(dict.fromkeys(vuln_id for ids in query.ids.values() for vuln_id in ids))
        max_advisories = max(1, request.max_advisories)
        docs, withdrawn, failed_fetches = self._fetch(sorted(unique_ids)[:max_advisories], deadline)
        dependencies, unresolved, raw_aliases = _enrich(packages, query, docs, withdrawn)
        distinct_count = len(dict.fromkeys(packages))
        limited = len(candidates) < distinct_count or len(unique_ids) > max_advisories
        expired = deadline.check_expired()
        partial = limited or query.truncated or bool(query.failed) or failed_fetches > 0 or unresolved > 0 or expired
        suffix = (
            f" {unresolved} finding associations could not be fully interpreted; query-derived findings were retained."
            if unresolved
            else ""
        )
        failed_packages = len(candidates) - len(query.complete)
        message, deadline_message = (
            _scan_message(limited, query.truncated, past, failed_packages, failed_fetches) + suffix
            for past in (expired, True)
        )
        status = "PARTIAL" if partial else "SCANNED"
        return ScanOutcome(status, message, len(query.complete), dependencies, raw_aliases, deadline_message)

    def _fetch(self, ids: list[str], deadline: ScanDeadline) -> tuple[dict[str, dict[str, Any]], set[str], int]:
        """Advisory details over a bounded pool (BootUI ``fetchVulnerabilities``): (docs, withdrawn ids, failures)."""
        if not ids:
            return {}, set(), 0
        if deadline.check_expired():
            return {}, set(), len(ids)
        limit = self._fetch_concurrency() if callable(self._fetch_concurrency) else self._fetch_concurrency
        pool = ThreadPoolExecutor(min(max(1, limit), len(ids)), thread_name_prefix="sharpit-osv")
        try:
            futures = [pool.submit(self._fetch_one, vuln_id, deadline) for vuln_id in ids]
            return _collect_fetch_results(ids, futures, deadline)
        finally:
            pool.shutdown(wait=False, cancel_futures=True)

    def _fetch_one(self, vuln_id: str, deadline: ScanDeadline) -> dict[str, Any] | None:
        try:
            return self._client.vuln(vuln_id, deadline)
        except Exception:  # BootUI counts any failed fetch task (its ExecutionException included) as one failure
            return None


def _collect_fetch_results(
    ids: list[str], futures: list[Future[dict[str, Any] | None]], deadline: ScanDeadline
) -> tuple[dict[str, dict[str, Any]], set[str], int]:
    docs: dict[str, dict[str, Any]] = {}
    withdrawn: set[str] = set()
    failed = 0
    for index, (vuln_id, future) in enumerate(zip(ids, futures, strict=True)):
        try:
            if future.done():
                doc = future.result()
            else:
                remaining = deadline.remaining()
                if remaining <= 0:
                    deadline.mark_expired()
                    failed += _cancel_pending(futures[index:])
                    break
                doc = future.result(timeout=remaining)
        except FutureTimeoutError:
            deadline.mark_expired()
            failed += _cancel_pending(futures[index:])
            break
        except Exception:
            doc = None
        failed += _record_document(vuln_id, doc, docs, withdrawn)
    return docs, withdrawn, failed


def _cancel_pending(futures: list[Future[dict[str, Any] | None]]) -> int:
    for future in futures:
        future.cancel()
    return len(futures)


def _record_document(
    vuln_id: str, doc: dict[str, Any] | None, docs: dict[str, dict[str, Any]], withdrawn: set[str]
) -> int:
    if doc is None or doc.get("id") != vuln_id:
        return 1
    _store_document(vuln_id, doc, docs, withdrawn)
    return 0


def _store_document(vuln_id: str, doc: dict[str, Any], docs: dict[str, dict[str, Any]], withdrawn: set[str]) -> None:
    if _is_withdrawn(doc) and _valid_withdrawal(doc):
        withdrawn.add(vuln_id)
        return
    docs[vuln_id] = doc


def _is_withdrawn(doc: dict[str, Any]) -> bool:
    value = doc.get("withdrawn")
    return isinstance(value, str) and bool(value.strip())


# Instant.parse's shape (ISO_INSTANT/ISO_OFFSET_DATE_TIME); fromisoformat alone also accepts spaces and basic forms
_INSTANT = re.compile(r"\d{4}-\d{2}-\d{2}T\d{2}:\d{2}(:\d{2}(\.\d{1,9})?)?([Zz]|[+-]\d{2}:\d{2})")


def _valid_withdrawal(doc: dict[str, Any]) -> bool:
    """BootUI ``validWithdrawal``: absent or null is valid; otherwise an ISO instant (with an offset) is required."""
    value = doc.get("withdrawn")
    if value is None:
        return True
    if not isinstance(value, str) or not _INSTANT.fullmatch(value):
        return False
    try:
        parsed = datetime.fromisoformat(value)
    except ValueError:
        if not value.endswith("z"):  # fromisoformat takes "Z" but not "z"; Instant.parse takes both
            return False
        try:
            parsed = datetime.fromisoformat(value[:-1] + "Z")
        except ValueError:
            return False
    return parsed.tzinfo is not None  # Instant.parse rejects a local date-time


def valid_withdrawal(doc: dict[str, Any]) -> bool:
    """Public alias for ``_valid_withdrawal``."""
    return _valid_withdrawal(doc)


def _rank(severity: str) -> int:
    return SEVERITIES.index(severity) if severity in SEVERITIES else len(SEVERITIES)


def _vulnerability_order(finding: Finding) -> tuple[bool, int, str, str]:
    return finding.dismissed, _rank(finding.severity), finding.id.lower(), finding.id


def _enrich(
    packages: Sequence[Package], query: QueryResult, docs: dict[str, dict[str, Any]], withdrawn: set[str]
) -> tuple[list[ScannedDependency], int, dict[str, frozenset[str]]]:
    dependencies: list[ScannedDependency] = []
    raw_aliases: dict[str, frozenset[str]] = {}
    unresolved = 0
    for pkg in packages:
        query_complete = pkg in query.complete
        detail_complete = query_complete
        findings: list[Finding] = []
        unassessed_ids: list[str] = []
        for vuln_id in dict.fromkeys(query.ids.get(pkg, [])):
            doc = docs.get(vuln_id)
            finding = interpret({**doc, "withdrawn": None}, pkg, vuln_id) if doc is not None else None
            if doc is not None and finding is not None:
                valid = _valid_withdrawal(doc)
                unresolved += int(finding.unresolved or not valid)
                detail_complete &= not finding.unresolved and valid
                findings.append(finding)
                raw_aliases.setdefault(finding.id, frozenset(finding.raw_aliases))
            elif vuln_id not in withdrawn:
                detail_complete = False
                unassessed_ids.append(vuln_id)
        findings.sort(key=_vulnerability_order)
        dependencies.append(ScannedDependency(pkg, findings, query_complete, detail_complete, tuple(unassessed_ids)))
    return dependencies, unresolved, raw_aliases


def _scan_message(
    limited: bool, truncated: bool, deadline_exceeded: bool, failed_packages: int, failed_fetches: int
) -> str:
    reasons: list[str] = []
    if limited:
        reasons.append("configured package or advisory limits were applied")
    if truncated:
        reasons.append("some advisories were paginated and not fully fetched")
    if deadline_exceeded:
        reasons.append("the scan deadline was reached")
    if failed_packages > 0:
        noun = "package query was" if failed_packages == 1 else "package queries were"
        reasons.append(f"{failed_packages} {noun} not completed")
    if failed_fetches > 0:
        reasons.append(f"{failed_fetches} advisory {'fetch' if failed_fetches == 1 else 'fetches'} failed")
    if not reasons:
        return "Scan completed against OSV.dev."
    return "Scan completed against OSV.dev, but " + "; ".join(reasons) + "."
