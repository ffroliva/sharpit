"""Per-scan violation retention and paging (port of BootUI ``AdvisorScanState``, ``AdvisorViolationCollector`` and
``AdvisorViolationException``). Only the latest scan is kept; reading never scans."""

from __future__ import annotations

import re
import secrets
from collections.abc import Collection, Mapping, Sequence
from dataclasses import dataclass, replace
from typing import Any

from sharpit.engine.advisors.changes import (
    Coverage,
    FindingKey,
    RuleFindings,
    ScanIndex,
    compare,
    not_compared,
)
from sharpit.engine.paging import paged

DEFAULT_PAGE_LIMIT = 100
MAX_PAGE_LIMIT = 1000
_INTEGER = re.compile(r"-?\d+", re.ASCII)


class AdvisorViolationError(Exception):
    """BootUI ``AdvisorViolationException``: the web layer renders ``status {"error": message}``."""

    def __init__(self, status: int, message: str) -> None:
        super().__init__(message)
        self.status = status
        self.message = message


def parse_integer(raw: str | None, name: str) -> int | None:
    """An optional REST paging parameter (``AdvisorViolationException.parseInteger``); range checks are ``page``'s."""
    if raw is None:
        return None
    word = name if name in ("offset", "limit") else "parameter"
    value = int(raw) if _INTEGER.fullmatch(raw) else None
    if value is None or not -(2**31) <= value < 2**31:
        raise AdvisorViolationError(400, f"Advisor violation {word} must be a valid 32-bit integer.")
    return value


@dataclass(frozen=True)
class Tracking:
    """What a scan needs to be compared with the one before: its coverage, and each rule's finding keys in order."""

    coverage: Coverage
    keys: Mapping[str, Sequence[FindingKey]]


def _check_bounds(offset: int | None, limit: int | None) -> None:
    if offset is not None and offset < 0:
        raise AdvisorViolationError(400, "Advisor violation offset must not be negative.")
    if limit is not None and limit <= 0:
        raise AdvisorViolationError(400, "Advisor violation limit must be positive.")


class ViolationRetention:
    def __init__(self, max_retained: int) -> None:
        if max_retained <= 0:
            raise ValueError("Advisor violation retention limit must be positive.")
        self.max_retained = max_retained
        self._scan: ScanIndex | None = None  # replaced whole, so a reader always sees one consistent scan
        self._baseline: ScanIndex | None = None  # the scan the next one is compared with

    def store(
        self,
        results: Mapping[str, Sequence[str]],
        fingerprints: Mapping[str, Sequence[str]] | None = None,
        *,
        skipped: Collection[str] = (),
        tracking: Tracking | None = None,
    ) -> str:
        """Index every rule's violation strings (in order, up to ``max_retained`` across rules) as the new scan.

        ``fingerprints`` (sharpit-only, 0.3.0 spec §14) maps a rule id to one fingerprint per violation, in the same
        order; pages of a scan stored with it carry a parallel ``fingerprints`` list. Rules in ``skipped`` that were
        not evaluated in this scan keep their retained findings from the previous scan (unknown is not a fix).
        A scan stored with ``tracking`` is compared with the last one that concluded a rule (``changes``)."""
        rules: dict[str, RuleFindings] = {}
        total = retained = 0
        for rule_id, violations in results.items():
            if not violations:
                continue  # BootUI record() skips a rule with no violations
            kept = tuple(violations[: self.max_retained - retained])
            rules[rule_id] = RuleFindings(
                len(violations),
                kept,
                None if fingerprints is None else tuple(fingerprints.get(rule_id, ()))[: len(kept)],
                () if tracking is None else tuple(tracking.keys.get(rule_id, ()))[: len(kept)],
            )
            total += len(violations)
            retained += len(kept)
        if self._scan is not None and skipped:
            total, retained = self._carry_skipped(self._scan, rules, results, skipped, total, retained)
        coverage = None if tracking is None else tracking.coverage
        scan = ScanIndex(secrets.token_hex(8), total, retained, rules, coverage)
        self._scan = scan if coverage is None else self._compared(scan, coverage, evaluated=bool(results))
        return scan.scan_id

    def _compared(self, scan: ScanIndex, coverage: Coverage, *, evaluated: bool) -> ScanIndex:
        """``scan`` with its changes since the baseline. A scan that is not informative never replaces a baseline
        that is, so the next complete scan is compared with real evidence."""
        baseline = self._baseline
        if not evaluated:
            return scan if baseline is None else replace(scan, changes=not_compared(baseline.scan_id, coverage))
        if baseline is not None:
            changes, rules = compare(baseline, scan)
            scan = replace(scan, changes=changes, rules=rules)
        if coverage.informative or not (baseline and baseline.coverage and baseline.coverage.informative):
            self._baseline = scan
        return scan

    def _carry_skipped(
        self,
        previous: ScanIndex,
        rules: dict[str, RuleFindings],
        results: Mapping[str, Sequence[str]],
        skipped: Collection[str],
        total: int,
        retained: int,
    ) -> tuple[int, int]:
        """Copy the previous scan's findings of skipped, unevaluated rules into ``rules``; the new totals."""
        for rule_id, found in previous.rules.items():
            if rule_id in skipped and rule_id not in results:
                kept = found.texts[: self.max_retained - retained]
                size = len(kept)
                fingerprints = None if found.fingerprints is None else found.fingerprints[:size]
                rules[rule_id] = RuleFindings(found.count, kept, fingerprints, found.keys[:size], carried=True)
                total += found.count
                retained += size
        return total, retained

    @property
    def changes(self) -> dict[str, Any] | None:
        """``AdvisorChangesDto`` of the latest scan; ``None`` when there is no earlier scan to compare it with."""
        return None if self._scan is None else self._scan.changes

    def details(self) -> dict[str, Any]:
        """``AdvisorViolationDetailsDto`` of the latest scan, ``unknown()`` before the first one."""
        scan = self._scan
        if scan is None:
            return {"scanId": None, "total": 0, "retained": 0, "retentionLimit": 0, "truncated": False}
        return {
            "scanId": scan.scan_id,
            "total": scan.total,
            "retained": scan.retained,
            "retentionLimit": self.max_retained,
            "truncated": scan.retained < scan.total,
        }

    def page(
        self, scan_id: str | None, rule_id: str | None, offset: int | None, limit: int | None, max_results: int
    ) -> dict[str, Any]:
        """``AdvisorRuleViolationsDto``; ``limit`` defaults to 100 and is capped at ``min(1000, max_results)``."""
        if not rule_id or not rule_id.strip():
            raise AdvisorViolationError(400, "Advisor rule ID must not be blank.")
        if not scan_id or not scan_id.strip():
            raise AdvisorViolationError(400, "Advisor scan ID must not be blank.")
        _check_bounds(offset, limit)
        scan = self._scan
        if scan is None:
            raise AdvisorViolationError(
                409, "No completed advisor scan is available. Reread the cached report before requesting details."
            )
        if scan.scan_id != scan_id:
            raise AdvisorViolationError(
                409, "Advisor scan has been replaced. Reread the cached report before requesting details."
            )
        rule = scan.rules.get(rule_id)
        if rule is None:
            raise AdvisorViolationError(404, "Advisor rule has no findings in the current scan.")
        kept = rule.texts
        page_limit = min(DEFAULT_PAGE_LIMIT if limit is None else limit, MAX_PAGE_LIMIT, max(max_results, 1))
        window, page = paged(range(len(kept)), None, offset, page_limit, lambda _i: ())
        dto: dict[str, Any] = {
            "scanId": scan.scan_id,
            "ruleId": rule_id,
            "violationCount": rule.count,
            "retainedCount": len(kept),
            "truncated": rule.truncated,
            "violations": [kept[i] for i in window],
        }
        if rule.fingerprints is not None:
            dto["fingerprints"] = [rule.fingerprints[i] for i in window]
        dto["page"] = page
        if scan.coverage is not None:
            markers = [rule.markers[i] for i in window] if rule.markers else []
            dto["changes"] = markers if any(markers) else []
        return dto
