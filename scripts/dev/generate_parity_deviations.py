#!/usr/bin/env python3
"""Generate the parity deviations tables in docs/reference/PARITY.md from the matrix fragments."""

from __future__ import annotations

import argparse
import re
from pathlib import Path
from typing import NamedTuple

ROOT = Path(__file__).resolve().parents[2]
MATRIX_UPDATES = ROOT / "docs" / "reference" / "matrix-updates"
PARITY_MD = ROOT / "docs" / "reference" / "PARITY.md"

FRAGMENTS_0_7_0: list[tuple[str, str]] = [
    ("A1", "a1-counters.tsv"),
    ("A3", "a3-sec-static.tsv"),
    ("A4", "a4-db-advisor.tsv"),
    ("A5a", "a5a-journal.tsv"),
    ("A6", "a6-ui-readonly.tsv"),
    ("A7", "a7-exchange-recording.tsv"),
    ("B1", "b1-sql-kinds.tsv"),
    ("C", "cli-t2.tsv"),
    ("C", "cli-t3.tsv"),
    ("C", "cli-t4.tsv"),
    ("C", "cli-t5.tsv"),
    ("C", "cli-t6.tsv"),
    ("C", "cli-t7.tsv"),
    ("C", "cli-t8.tsv"),
    ("E1", "e1-65.tsv"),
    ("E2", "e2-66.tsv"),
    ("G1", "g1-playbooks.tsv"),
    ("G2", "g2-prompts.tsv"),
    ("W0", "w0-pin-24.tsv"),
]

FRAGMENTS_0_8_0: list[tuple[str, str]] = [
    ("A1", "0.8.0-a1.tsv"),
    ("A2", "0.8.0-a2.tsv"),
    ("A3", "0.8.0-a3.tsv"),
    ("A4a", "0.8.0-a4a.tsv"),
    ("A5", "0.8.0-a5.tsv"),
    ("A6", "0.8.0-a6.tsv"),
    ("A7", "0.8.0-a7.tsv"),
    ("A8", "0.8.0-a8.tsv"),
    ("A9", "0.8.0-a9.tsv"),
    ("A10", "0.8.0-a10.tsv"),
    ("A11", "0.8.0-a11.tsv"),
    ("A12", "0.8.0-a12.tsv"),
    ("A13", "0.8.0-a13.tsv"),
    ("F1", "0.8.0-f1.tsv"),
    ("T1", "0.8.0-t1.tsv"),
    ("W0b", "0.8.0-w0b.tsv"),
    ("SHIPFIX", "0.8.0-shipfix.tsv"),
]

FRAGMENTS_0_9_0: list[tuple[str, str]] = [
    ("M1", "0.9.0-m1.tsv"),
    ("M2", "0.9.0-m2.tsv"),
    ("R0", "0.9.0-r0.tsv"),
    ("S3/S4", "0.9.0-s34.tsv"),
]
FRAGMENTS_0_10_0 = [
    ("#300", "0.10.0-routes-300.tsv"),
    ("#305", "0.10.0-305.tsv"),
    ("exchanges-principal", "0.10.0-exchanges-principal.tsv"),
    ("not-exercised", "0.10.0-not-exercised.tsv"),
    ("gate-completeness", "0.10.0-gate-completeness.tsv"),
    ("anonymous-access", "0.10.0-anonymous-access.tsv"),
    ("baseline-owner", "0.10.0-baseline-owner.tsv"),
]
FRAGMENTS_0_11_0 = [
    ("guard", "0.11.0-guard.tsv"),
    ("activation", "0.11.0-activation.tsv"),
    ("vulns", "0.11.0-vulns.tsv"),
    ("rules", "0.11.0-rules.tsv"),
    ("insights", "0.11.0-insights.tsv"),
    ("config", "0.11.0-config.tsv"),
    ("contract", "0.11.0-contract.tsv"),
    ("routes", "0.11.0-routes.tsv"),
    ("masking", "0.11.0-masking.tsv"),
    ("security-sinks", "0.11.0-security-sinks.tsv"),
    ("activity-feed", "0.11.0-activity-feed.tsv"),
    ("sarif", "0.11.0-sarif.tsv"),
    ("ui", "0.11.0-ui.tsv"),
]
FRAGMENTS_0_12_0 = [
    ("contract", "0.12.0-contract.tsv"),
    ("agents", "agent-specialists.tsv"),
    ("pentest", "0.12.0-pentest.tsv"),
    ("rest-api", "0.12.0-rest-api.tsv"),
    ("exposure", "0.12.0-exposure.tsv"),
    ("dependencies", "0.12.0-dependencies.tsv"),
    ("licences", "0.12.0-licences.tsv"),
    ("database", "0.12.0-database.tsv"),
    ("websocket", "0.12.0-websocket.tsv"),
    ("vex", "0.12.0-vex.tsv"),
    ("ui", "0.12.0-ui.tsv"),
    ("orm-rules", "0.12.0-orm-rules.tsv"),
    ("release", "0.12.0-release.tsv"),
]

FRAGMENTS_0_13_0 = [
    ("contract", "0.13.0-contract.tsv"),
    ("l8a", "0.13.0-l8a.tsv"),
    ("rules", "0.13.0-rules.tsv"),
    ("removals", "0.13.0-removals.tsv"),
    ("triage", "0.13.0-triage.tsv"),
    ("vuln-provider", "0.13.0-vuln-provider.tsv"),
    ("framework-overview", "0.13.0-framework-overview.tsv"),
    ("insights-window", "0.13.0-insights-window.tsv"),
    ("insights-kinds", "0.13.0-insights-kinds.tsv"),
    ("insights-listing", "0.13.0-insights-listing.tsv"),
    ("advisor-changes", "0.13.0-advisor-changes.tsv"),
    ("advisor-copy-for-ai", "0.13.0-advisor-copy-for-ai.tsv"),
    ("large-result-set", "0.13.0-large-result-set.tsv"),
    ("connections", "0.13.0-connections.tsv"),
    ("pool-demand", "0.13.0-pool-demand.tsv"),
    ("python-fields", "0.13.0-python-fields.tsv"),
    ("rest-api", "0.13.0-rest-api.tsv"),
    ("clear-recording", "0.13.0-clear-recording.tsv"),
    ("offset", "0.13.0-offset.tsv"),
    ("sql-reserve", "0.13.0-sql-reserve.tsv"),
    ("sensor-foundation", "0.13.0-sensor-foundation.tsv"),
    ("insights-rest", "0.13.0-insights-rest.tsv"),
    ("journal-reserve", "0.13.0-journal-reserve.tsv"),
    ("request-values", "0.13.0-request-values.tsv"),
    ("sampling", "0.13.0-sampling.tsv"),
    ("text-sinks", "0.13.0-text-sinks.tsv"),
    ("declared-routes", "0.13.0-declared-routes.tsv"),
    ("ai-routes", "0.13.0-ai-routes.tsv"),
    ("providers", "0.13.0-providers.tsv"),
    ("oracle-jdbc", "0.13.0-oracle-jdbc.tsv"),
    ("outbound-urls", "0.13.0-outbound-urls.tsv"),
    ("outbound-http", "0.13.0-outbound-http.tsv"),
    ("security-checks", "0.13.0-security-checks.tsv"),
    ("runtime-wording", "0.13.0-runtime-wording.tsv"),
    ("weak-digest-source", "0.13.0-weak-digest-source.tsv"),
    ("pool-sizing", "0.13.0-pool-sizing.tsv"),
    ("ci-reports", "0.13.0-ci-reports.tsv"),
    ("not-exercised", "0.13.0-not-exercised.tsv"),
    ("oracle", "0.13.0-oracle.tsv"),
    ("orm-session", "0.13.0-orm-session.tsv"),
    ("orm-insights", "0.13.0-orm-insights.tsv"),
    ("work-after-response", "0.13.0-work-after-response.tsv"),
    ("secret-output", "0.13.0-secret-output.tsv"),
    ("runtime-gate", "0.13.0-runtime-gate.tsv"),
    ("runtime-gate-session", "0.13.0-runtime-gate-session.tsv"),
    ("event-loop-blocking", "0.13.0-event-loop-blocking.tsv"),
    ("gc-inflated-latency", "0.13.0-gc-inflated-latency.tsv"),
    ("thread-names", "0.13.0-thread-names.tsv"),
    ("transaction-across-remote-call", "0.13.0-transaction-across-remote-call.tsv"),
    ("insights-ui", "0.13.0-insights-ui.tsv"),
    ("resource-profile", "0.13.0-resource-profile.tsv"),
]
SECTION_HEADING_0_7_0 = "## 0.7.0 against BootUI 2.4.0: deviations"
SECTION_HEADING_0_8_0 = "## 0.8.0 against BootUI 2.5.0: deviations"
SECTION_HEADING_0_9_0 = "## 0.9.0 against BootUI 2.5.0: deviations"
SECTION_HEADING_0_10_0 = "## 0.10.0 against BootUI 2.5.0: deviations"
SECTION_HEADING_0_11_0 = "## 0.11.0 against BootUI 2.6.0: deviations"
SECTION_HEADING_0_12_0 = "## 0.12.0 against BootUI 2.7.0: deviations"
SECTION_HEADING_0_13_0 = "## 0.13.0 against BootUI 2.8.0: deviations"
_RELEASES = {
    "0.7.0": (SECTION_HEADING_0_7_0, FRAGMENTS_0_7_0),
    "0.8.0": (SECTION_HEADING_0_8_0, FRAGMENTS_0_8_0),
    "0.9.0": (SECTION_HEADING_0_9_0, FRAGMENTS_0_9_0),
    "0.10.0": (SECTION_HEADING_0_10_0, FRAGMENTS_0_10_0),
    "0.11.0": (SECTION_HEADING_0_11_0, FRAGMENTS_0_11_0),
    "0.12.0": (SECTION_HEADING_0_12_0, FRAGMENTS_0_12_0),
    "0.13.0": (SECTION_HEADING_0_13_0, FRAGMENTS_0_13_0),
}


class DeviationRow(NamedTuple):
    lane: str
    key: str
    status: str
    reason: str


def collect_deviations(
    matrix_dir: Path = MATRIX_UPDATES,
    fragments: list[tuple[str, str]] = FRAGMENTS_0_7_0,
) -> list[DeviationRow]:
    rows: list[DeviationRow] = []
    for lane, filename in fragments:
        filepath = matrix_dir / filename
        if not filepath.is_file():
            continue
        text = filepath.read_text(encoding="utf-8")
        for line in text.splitlines():
            line = line.strip()
            if not line:
                continue
            parts = line.split("\t")
            if len(parts) >= 2:
                key = parts[0]
                status = parts[1]
                reason = parts[2] if len(parts) > 2 else ""
                if status != "matched":
                    rows.append(DeviationRow(lane=lane, key=key, status=status, reason=reason))
    return rows


def generate_table(rows: list[DeviationRow]) -> str:
    lines = [
        "| Lane | Key | Status | Reason |",
        "|---|---|---|---|",
    ]
    for r in rows:
        escaped_reason = r.reason.replace("|", "\\|")
        lines.append(f"| {r.lane} | {r.key} | {r.status} | {escaped_reason} |")
    return "\n".join(lines)


def generate_section(
    rows: list[DeviationRow] | None = None,
    heading: str | None = None,
    release: str = "0.7.0",
) -> str:
    if heading is None:
        heading = _RELEASES[release][0]
    if rows is None:
        rows = collect_deviations(fragments=_RELEASES[release][1])
    table = generate_table(rows)
    return (
        f"{heading}\n\n"
        f"Every deviation, partial implementation, adapted behavior, gap, or not-applicable item recorded across\n"
        f"the {release} lane fragments in `docs/reference/matrix-updates/` ({len(rows)} entries):\n\n"
        f"{table}\n"
    )


def update_parity_md(
    parity_path: Path = PARITY_MD,
    rows_0_7_0: list[DeviationRow] | None = None,
    rows_0_8_0: list[DeviationRow] | None = None,
    rows_0_9_0: list[DeviationRow] | None = None,
    rows_0_10_0: list[DeviationRow] | None = None,
    rows_0_11_0: list[DeviationRow] | None = None,
) -> str:
    rows = {
        "0.7.0": rows_0_7_0,
        "0.8.0": rows_0_8_0,
        "0.9.0": rows_0_9_0,
        "0.10.0": rows_0_10_0,
        "0.11.0": rows_0_11_0,
    }
    sections = "\n".join(generate_section(rows.get(release), release=release) for release in _RELEASES)
    content = parity_path.read_text(encoding="utf-8")
    prefix = content.partition(SECTION_HEADING_0_7_0)[0].rstrip()
    new_content = f"{prefix}\n\n{sections}"
    parity_path.write_text(new_content, encoding="utf-8", newline="\n")
    return new_content


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--check", action="store_true", help="Check if PARITY.md matches fragments")
    parser.add_argument("--write", action="store_true", help="Update PARITY.md with generated sections")
    args = parser.parse_args()

    if args.write:
        update_parity_md()
        print(f"Updated {PARITY_MD.relative_to(ROOT)} with the generated deviation sections.")
        return 0

    expected = {release: generate_section(release=release) for release in _RELEASES}
    if args.check:
        content = PARITY_MD.read_text(encoding="utf-8")
        sections = re.split(r"(?m)(?=^## \d+\.\d+\.\d+ against BootUI )", content)[1:]
        for index, (release, section) in enumerate(expected.items()):
            if index >= len(sections) or sections[index].strip() != section.strip():
                print(f"FAIL: {PARITY_MD.name} {release} deviation section does not match the generated section")
                return 1
        if len(sections) > len(expected):
            heading = sections[len(expected)].splitlines()[0]
            print(f"FAIL: {PARITY_MD.name} has an unexpected deviation section ({heading})")
            return 1

        print(f"PASS: {PARITY_MD.name} matches the generated deviation sections")
        return 0

    print("\n".join(expected.values()), end="")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
