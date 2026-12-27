"""Stable, explicit baseline file format for pytest gate findings."""

from __future__ import annotations

import json
import os
import stat
from collections.abc import Collection, Mapping, Sequence
from dataclasses import dataclass, replace
from pathlib import Path
from typing import Any, cast

from sharpit.engine.advisors.findings import Finding
from sharpit.engine.masking import Masker
from sharpit.engine.testsession import gates
from sharpit.engine.testsession.facts import TestFacts
from sharpit.engine.testsession.facts import owner_of as owner_of
from sharpit.engine.testsession.files import write_text
from sharpit.engine.testsession.outcome import deciding
from sharpit.engine.testsession.report import clean_text
from sharpit.engine.testsession.sink import report_masker

SCHEMA = "sharpit-baseline/1"
MAX_BYTES = 1024 * 1024  # both limits are BootUI's (CiBaseline)
MAX_ENTRIES = 10_000
_TOO_LARGE = "baseline must be at most 1 MiB"
_TOO_MANY = f"baseline holds more than {MAX_ENTRIES:,} entries"
TEST_RUNTIME_PREFIX = "test-runtime:"


@dataclass(frozen=True)
class Entry:
    fingerprint: str
    rule_id: str
    target: str
    message: str
    observed: int | None
    owner: str | None = None


@dataclass(frozen=True)
class Baseline:
    entries: dict[str, Entry]
    raw: bytes


@dataclass(frozen=True)
class Comparison:
    findings: tuple[Finding, ...]
    fixed: tuple[Entry, ...] | None
    fixed_reason: str | None
    carried: tuple[Entry, ...] = ()
    inconclusive: tuple[tuple[Entry, str], ...] = ()


def _row_owner(row: dict[str, Any], fingerprint: str) -> str | None:
    owner = row.get("owner")
    if owner is not None and not isinstance(owner, str):
        raise ValueError("baseline owner must be a string or null")
    return owner if fingerprint.startswith(TEST_RUNTIME_PREFIX) else None


def _read_bytes(path: Path) -> bytes:
    """The bytes of a regular file, at most ``MAX_BYTES``, counted while reading: a file can grow after a ``stat``."""
    if path.is_symlink():
        raise ValueError("refusing a symbolic link as baseline")
    # O_NONBLOCK: opening a named pipe never waits for a writer. Windows has neither flag, nor named pipes in a folder.
    flags = os.O_RDONLY | getattr(os, "O_BINARY", 0) | getattr(os, "O_NONBLOCK", 0) | getattr(os, "O_NOFOLLOW", 0)
    descriptor = os.open(path, flags)
    try:
        if not stat.S_ISREG(os.fstat(descriptor).st_mode):
            raise ValueError("baseline must be a regular file")
        with os.fdopen(descriptor, "rb", closefd=False) as stream:
            raw = stream.read(MAX_BYTES + 1)
    finally:
        os.close(descriptor)
    if len(raw) > MAX_BYTES:
        raise ValueError(_TOO_LARGE)
    if not raw:
        raise ValueError("baseline must not be empty")
    return raw


class _RepeatedKey(ValueError):
    pass


def _unique(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    """An object whose keys are distinct: Python keeps the last of two, which would hide the first from a reviewer."""
    found = dict(pairs)
    if len(found) != len(pairs):
        raise _RepeatedKey("baseline has a repeated key")
    return found


def _not_a_number(constant: str) -> Any:
    raise ValueError(constant)


def _entry(raw_row: Any) -> Entry:
    if not isinstance(raw_row, dict):
        raise ValueError("baseline finding has invalid fields")
    row = cast(dict[str, Any], raw_row)
    if not all(isinstance(row.get(key), str) for key in ("fingerprint", "ruleId", "target", "message")):
        raise ValueError("baseline finding has invalid fields")
    observed = row.get("observed")
    if observed is not None and (not isinstance(observed, int) or isinstance(observed, bool)):
        raise ValueError("baseline observed must be an integer or null")
    fingerprint = row["fingerprint"]
    owner = _row_owner(row, fingerprint)
    return Entry(fingerprint, row["ruleId"], row["target"], row["message"], observed, owner)


def read(path: Path) -> Baseline:
    """Read and validate one stable baseline document (BootUI ``CiBaseline.read``)."""
    raw = _read_bytes(path)
    try:
        # decoded first: from bytes, json also takes UTF-16, UTF-32, a byte order mark and lone surrogates
        payload: Any = json.loads(raw.decode("utf-8"), object_pairs_hook=_unique, parse_constant=_not_a_number)
    except _RepeatedKey:
        raise
    except (ValueError, RecursionError) as exc:  # JSONDecodeError and UnicodeDecodeError are ValueErrors
        raise ValueError("baseline is not valid UTF-8 JSON") from exc
    if not isinstance(payload, dict):
        raise ValueError("baseline must be an object")
    document = cast(dict[str, Any], payload)
    if document.get("schema") != SCHEMA:
        raise ValueError(f"baseline schema must be {SCHEMA}")
    raw_rows = document.get("findings")
    if not isinstance(raw_rows, list):
        raise ValueError("baseline findings must be a list")
    rows = cast(list[Any], raw_rows)
    if len(rows) > MAX_ENTRIES:
        raise ValueError(_TOO_MANY)
    entries: dict[str, Entry] = {}
    for raw_row in rows:
        entry = _entry(raw_row)
        if entry.fingerprint in entries:
            raise ValueError("duplicate fingerprint in baseline")  # no value: a file can hold a secret
        entries[entry.fingerprint] = entry
    return Baseline(entries, raw)


_UNPROVED = {
    "no_owner": "recorded without its owner",
    "incomplete": "the run's evidence is incomplete",
    "not_run": "its test did not run",
    "not_completed": "its test did not complete",
    "new_of_rule": "its test has a new finding of the same rule",
    "moved_secret": "the same declared secret reached that stream in another test",
    "still_shown": "its test still shows it outside the gate",
}


def _shown(facts: TestFacts) -> list[Finding]:
    return gates.unrelaxed_findings(facts)


def _gate_off(rule_id: str, budget: gates.Budget | None) -> bool:
    if budget is None:  # no budget recorded: assume the gate could have hidden it
        return True
    return {
        gates.MAX_QUERIES: budget.max_queries is None,
        gates.N_PLUS_ONE: budget.allow_n_plus_one,
        gates.SWALLOWED: budget.allow_swallowed,
        gates.UNBOUNDED_READ: budget.allow_unbounded_read,
    }.get(rule_id, False)


def _still_shown(entry: Entry, facts: TestFacts) -> bool:
    gate_off = _gate_off(entry.rule_id, facts.budget)
    pairs = facts.unrelaxed if facts.unrelaxed is not None else [(f.fingerprint, f.observed) for f in _shown(facts)]
    return any(
        fingerprint == entry.fingerprint
        and (gate_off or observed is None or entry.observed is None or observed >= entry.observed)
        for fingerprint, observed in pairs
    )


def unproved(
    entry: Entry,
    by_owner: Mapping[str | None, Sequence[TestFacts]],
    incomplete: Collection[str],
    new_of_rule: Collection[tuple[str | None, str]],
    *,
    new_secret_outputs: Collection[tuple[str, str]] = (),
    declared_secrets: Collection[str] | None = None,
) -> str | None:
    """Why an unseen entry is not proven fixed, or None when it is (advisor entries keep the current rule).

    ``by_owner`` holds the run's tests by owner digest and ``new_of_rule`` the (owner, rule) pairs of its new findings.
    """
    if not entry.fingerprint.startswith(TEST_RUNTIME_PREFIX):
        return None
    if entry.owner is None:
        return _UNPROVED["no_owner"]
    if entry.rule_id in incomplete or (
        entry.rule_id == gates.SECRET_OUTPUT
        and declared_secrets is not None
        and gates.secret_label(entry.message) not in declared_secrets
    ):
        return _UNPROVED["incomplete"]
    mine = by_owner.get(entry.owner, ())
    if not mine:
        return _UNPROVED["not_run"]
    if any(t.completed is not True for t in deciding(mine)):
        return _UNPROVED["not_completed"]
    if (entry.owner, entry.rule_id) in new_of_rule:
        return _UNPROVED["new_of_rule"]
    if (
        entry.rule_id == gates.SECRET_OUTPUT
        and (label := gates.secret_label(entry.message)) is not None
        and (label, entry.target) in new_secret_outputs
    ):
        return _UNPROVED["moved_secret"]
    if any(_still_shown(entry, t) for t in mine):
        return _UNPROVED["still_shown"]
    return None


def compare(
    findings: Sequence[Finding],
    baseline: Baseline | None,
    *,
    partial: bool,
    ran: Collection[str] | None = None,
    in_part: Collection[str] = (),
    tests: Sequence[TestFacts],
    incomplete: Collection[str],
    declared_secrets: Collection[str] | None = None,
) -> Comparison:
    """Annotate current findings and report baseline entries no longer seen."""
    if baseline is None:
        return Comparison(tuple(findings), None, None)
    entries = baseline.entries
    seen: set[str] = set()
    compared: list[Finding] = []
    for finding in findings:
        if finding.advisor.lower() in {"vulnerability", "vulns"} or finding.rule_id.startswith("VULN-"):
            compared.append(finding)
            continue
        entry = entries.get(finding.fingerprint)
        seen.add(finding.fingerprint)
        existing = entry is not None and not (
            finding.observed is not None and entry.observed is not None and finding.observed > entry.observed
        )
        compared.append(replace(finding, baseline_state="existing" if existing else "new"))
    unseen = [entry for fingerprint, entry in entries.items() if fingerprint not in seen]
    carried = tuple(e for e in unseen if ran is not None and e.fingerprint.split(":", 1)[0] not in ran)
    if partial:
        return Comparison(tuple(compared), None, "partial run", carried)
    by_owner: dict[str | None, list[TestFacts]] = {}
    owner_by_fp: dict[str, str] = {}
    for test in tests:  # digest each node once: per entry it was quadratic on a large suite
        owner = test.owner or owner_of(test.key.node_id)
        by_owner.setdefault(owner, []).append(test)
        if test.owner is not None:
            for dto in test.findings:
                owner_by_fp[dto["fingerprint"]] = test.owner
    new_of_rule = {
        (owner_by_fp.get(f.fingerprint) or owner_of(f.test_node_id), f.rule_id)
        for f in compared
        if f.baseline_state == "new"
    }
    new_secret_outputs = {
        (label, f.target)
        for f in compared
        if f.rule_id == gates.SECRET_OUTPUT
        and f.baseline_state == "new"
        and (label := gates.secret_label(f.message)) is not None
    }
    reasons = {
        e.fingerprint: reason
        for e in unseen
        if (
            reason := unproved(
                e,
                by_owner,
                incomplete,
                new_of_rule,
                new_secret_outputs=new_secret_outputs,
                declared_secrets=declared_secrets,
            )
        )
    }
    inconclusive = tuple(
        (e, reasons[e.fingerprint]) for e in sorted(unseen, key=lambda e: e.fingerprint) if e.fingerprint in reasons
    )
    kept = tuple(e for e, _ in inconclusive)
    if carried:  # an advisor that did not read the whole app cannot say an entry is gone: neither fixed nor dropped
        names = {e.fingerprint.split(":", 1)[0] for e in carried}
        why = [
            f"{text}: {', '.join(sorted(group))}"
            for text, group in (
                ("advisor did not run", names - set(in_part)),
                ("advisor assessed part of the app", names & set(in_part)),
            )
            if group
        ]
        return Comparison(tuple(compared), None, "; ".join(why), carried + kept, inconclusive)
    fixed = tuple(e for e in unseen if not e.rule_id.startswith("VULN-") and e.fingerprint not in reasons)
    return Comparison(tuple(compared), fixed, None, kept, inconclusive)


def write(
    path: Path,
    findings: Sequence[Finding],
    keep: Sequence[Entry] = (),
    *,
    masker: Masker | None = None,
    owners: Mapping[str, str] | None = None,
) -> None:
    """Write stable, sorted baseline bytes. Targets and messages are masked here, node ids included."""
    rows: dict[str, dict[str, Any]] = {
        e.fingerprint: {
            "fingerprint": e.fingerprint,
            "target": e.target,
            "ruleId": e.rule_id,
            "message": e.message,
            "observed": e.observed,
            "owner": e.owner,
        }
        for e in keep
    }
    known_owners = owners or {}
    for finding in findings:
        if finding.dismissed or finding.advisor.lower() in {"vulnerability", "vulns"}:
            continue
        if finding.rule_id.startswith("VULN-"):
            continue
        rows[finding.fingerprint] = {
            "fingerprint": finding.fingerprint,
            "target": finding.target,
            "ruleId": finding.rule_id,
            "message": finding.message,
            "observed": finding.observed,
            "owner": known_owners.get(finding.fingerprint) or owner_of(finding.test_node_id),
        }
    if len(rows) > MAX_ENTRIES:
        raise ValueError(_TOO_MANY)
    # a gate finding's target and message can hold its node id, which carries parametrize text
    active = masker or report_masker()
    for row in rows.values():
        row["target"] = active.mask_text(row["target"]) or ""
        row["message"] = active.mask_text(row["message"]) or ""
    payload = {"schema": SCHEMA, "findings": [rows[key] for key in sorted(rows)]}
    text = clean_text(json.dumps(payload, indent=2, ensure_ascii=False) + "\n")  # same cleaning as the report
    if len(text.encode("utf-8")) > MAX_BYTES:  # it could not be read back
        raise ValueError(_TOO_LARGE)
    write_text(path, text)
