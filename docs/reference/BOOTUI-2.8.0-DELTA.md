# BootUI 2.8.0 static fixture delta
The static capture uses BootUI tag `v2.8.0` at commit `d4cfbe913ab59f86f3d3ba93aca61bae2c794a08`, released on 2026-12-14. The fixtures are generated with `scripts/capture_bootui.py --version 2.8.0` from the BootUI source tree.
## Captured fixture changes
| Fixture | BootUI 2.7.0 | BootUI 2.8.0 | Source or reason |
|---|---:|---:|---|
| Panels | 65 | 63 | Adds `oracle`. Removes `claude-code`, `copilot` and `github`. |
| Tools | 116 | 137 | 25 added and 4 removed, listed below. |
| Route contracts | 85 reads, 80 actions | 83 reads, 86 actions | From `BootUiApiContractCatalog.java`. |
| Properties | 222 | 240 | 41 added and 23 removed, listed below. |
| Rule identifiers | 717 | 723 | 6 added and none removed. `rule-ids-diff.json` records 0 documentation-only and 33 Java-only identifiers. |
| Test inventory | 1,499 classes, 13,731 methods | 1,556 classes, 13,901 methods | Captured from the tagged Java test sources. |
Differences in the type, description or default of a property present in both versions are not yet compared.
## Panels
- Added: `oracle`.
- Removed: `claude-code`, `copilot`, `github`.
## Tools
- Added, pentesting: `get_pentest_findings`, `get_pentest_personas`, `get_pentest_status`, `get_pentest_surface`, `get_pentest_targets`, `start_pentest_targets`, `stop_pentest_targets`, `clear_pentest_targets`, `pentest_abort`, `pentest_bola_scan`, `pentest_probe`, `pentest_retest`.
- Added, Oracle: `get_oracle_report`, `oracle_read`.
- Added, JVM and database tuning: `get_jvm_tuning_advisor`, `get_startup_check`, `get_database_connection_pool_sizing`.
- Added, Code Paths and resource profile: `compare_code_paths`, `pin_code_paths_baseline`, `clear_code_paths_baseline`, `get_resource_profile`, `start_resource_profile`, `stop_resource_profile`, `pin_resource_profile_baseline`, `clear_resource_profile_baseline`.
- Removed: `get_claude_code_sessions`, `get_copilot_sessions`, `get_github_dashboard`, `trigger_devtools_livereload`.
## Properties
- Added, advisors: `bootui.advisors.require-dismissal-note`.
- Added, Oracle: `bootui.oracle.max-indexes`, `max-locks`, `max-sessions`, `max-settings`, `max-statements`, `max-tables`, `max-tablespaces`, `max-waits`.
- Added, pentesting: `bootui.pentesting.accessible-ports`, `active`, `disposable-attested`, `max-requests`, `max-rps`, `persona-minting`, `personas-file`, `request-timeout`, `safety-tier`.
- Added, runtime journal sampling: `bootui.runtime-journal.sampling.enabled`, `per-route-floor-per-second`, `target-per-second`, `threshold-per-second`.
- Added, dependencies: `bootui.vulnerabilities.enabled`, `bootui.vulnerabilities.provider`, and the provider groups `dependency-track.*` (8 properties), `nexus-iq.*` (5) and `snyk.*` (4).
- Removed: the `bootui.claude-code.*` (7), `bootui.copilot.*` (7) and `bootui.github.*` (9) groups, with their panels.
## Rule identifiers
The added identifiers are `PT-A05-074`, `SEC-AI-001`, `SEC-AI-002`, `SEC-AI-003`, `SEC-AI-004` and `SEC-STATIC-002`.
The Java sources of the new pentest provers carry about a dozen `CWE-` weakness labels (for example `CWE-209`, `CWE-285`, `CWE-918`). They label verified findings and are not advisor rule identifiers; the capture script lists them as exclusions.
