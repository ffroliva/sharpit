# BootUI 2.7.0 static fixture delta

The static capture uses BootUI tag `v2.7.0` at commit `6cd83afda435fc70a769301601b992badd781175`, released on 2026-12-08. The fixtures are generated with `scripts/capture_bootui.py --version 2.7.0` from the BootUI source tree.

## Captured fixture changes

| Fixture | BootUI 2.6.0 | BootUI 2.7.0 | Source or reason |
|---|---:|---:|---|
| Panels | 65 | 65 | `BootUiPanels.java`; the `vulnerabilities` panel is retitled from `Vulnerabilities` to `Dependencies`. Its id and API prefix are unchanged. |
| Tools | 116 | 116 | `bootui-cli/src/main/resources/bootui-tools.json`; names, input schemas and action flags are unchanged. Six descriptions change. |
| Route contracts | 85 reads, 78 actions, 269 starter mappings | 85 reads, 80 actions, 271 starter mappings | `BootUiApiContractCatalog.java` adds `POST /vulnerabilities/triage` and `DELETE /vulnerabilities/triage`, both mapped by `VulnerabilitiesController`. |
| Properties | 219 | 222 | `BootUiProperties.java` and generated configuration metadata; adds three properties listed below. No existing type, description or default value changes; only the captured source line numbers move. |
| Rule identifiers | 692 | 717 | 25 identifiers are added and none is removed. `rule-ids-diff.json` records 0 documentation-only and 32 Java-only identifiers. |
| Test inventory | 1,206 classes, 12,210 methods | 1,499 classes, 13,731 methods | Captured from the tagged Java test sources. |

The new properties are `bootui.rest-api.naming.extra-action-words`, `bootui.rest-api.naming.ignored-words` and `bootui.vulnerabilities.vex-file`. The naming settings adjust the action vocabulary of the REST API advisor; the VEX setting names the CycloneDX file that holds vulnerability triage decisions, with the default `bootui-vex.cdx.json` resolved against the working directory.

## Rule identifiers

The added identifiers are:

- REST API: `RAPI-MAP-014`, `RAPI-PAGE-005`, `RAPI-VALID-008`
- Pentesting: `PT-A02-009`, `PT-A04-001`
- Security: `SEC-PROXY-001`, `SEC-WS-001`, `SEC-RXF-AUTH-004`, `SEC-RXF-AUTH-005`, `SEC-RXF-AUTHZ-006`, `SEC-RXF-PROXY-001`, `SEC-RXF-SESSION-002`, `SEC-RXF-SESSION-003`, `SEC-RXF-SESSION-004`
- Database and Hibernate: `DB-POOL-006`, `DB-POOL-007`, `DB-SERVER-009`, `HIB-CONFIG-022`, `HIB-MAP-028`
- Architecture, memory, Spring and Quarkus: `ARCH-CODE-020`, `ARCH-SPRING-033`, `MEM-GC-010`, `SPRING-PERF-012`, `QA-PERF-006`, `QS-OIDC-007`

The documentation now marks `PT-A01-001`, `PT-A02-004`, `PT-A02-006`, `PT-A05-042`, `PT-A05-049`, `PT-A07-003`, `PT-A07-005`, `PT-A07-006`, `PT-A07-007` and `QA-DB-002` as retired. The REST API advisor also reserves 15 retired identifiers in `RestApiRuleRegistry.RETIRED_RULE_IDS`; this list is read from the source at v2.7.0 because the capture does not mark them as retired.

The captured rule titles come from documentation tables and are not compared as calibration evidence. The fixtures record rule identifiers, not rule logic, so a changed severity or condition of an existing rule does not appear in this delta.

## Specification files

| BootUI source file | v2.6.0 to v2.7.0 change | Sharpit disposition |
|---|---|---|
| `bootui-cli/src/main/resources/bootui-tools.json` | Descriptions change for `get_rest_api_report`, `rest_api_scan`, `get_security_report`, `security_scan`, `get_vulnerabilities_report` and `vulnerabilities_scan`. `rest_api_scan`, `get_vulnerabilities_report` and `vulnerabilities_scan` also change their summary, and `get_vulnerabilities_report` changes its `queryHelp`. | Six `partial` rows in `tests/parity/tools_status.json`. |
| `bootui-conformance/src/main/resources/io/github/jdubois/bootui/conformance/expected-panels-*.json` | The `vulnerabilities` panel title becomes `Dependencies`. | Recorded as `missing` in `docs/reference/matrix-updates/0.12.0-contract.tsv`. |
| `bootui-conformance/src/main/java/io/github/jdubois/bootui/conformance/BootUiApiContractCatalog.java` | Adds the two triage actions. | Recorded as `missing` in the same file. |
| `skills/bootui/SKILL.md`; `plugins/bootui/skills/bootui/SKILL.md` | Adds Quarkus 4 setup, the REST API exposure inventory, and local licence evidence and VEX triage guidance for the Dependencies advisor. | Not ported: `skills/sharpit/SKILL.md` is unchanged. |
| `plugins/bootui/plugin.json` | The version changes from `2.6.0` to `2.7.0`. | Version metadata only. |
| `plugins/bootui/mcp.json`; `plugins/bootui/.claude-plugin/plugin.json`; `.github/actions/bootui/default-policy.json`; `examples/ci/bootui-policy.json`; `additional-spring-configuration-metadata.json` | No diff. | No change required. |

## Response fields

The route capture does not record response keys. These additions are read from the DTO sources in `bootui-engine` at v2.7.0:

| DTO | Added field |
|---|---|
| `DependencyDto` | `license` (`DependencyLicensesDto`: `entries` of `value`, `spdxId`, `category`, `source`; and `incomplete`) |
| `DependencyVulnerabilityDto` | `cvssVersion`, `triage` (`VulnerabilityTriageDto`: `state`, `vexState`, `justification`) |
| `RestApiReport` | `exposure` (`RestApiExposureDto`, with `RestApiExposureEndpointDto` entries) |

`VulnerabilitiesController` reads a JSON request body for the two triage actions: `key`, `state` and an optional `justification` for `POST`, and `key` for `DELETE`. Both answer `204`.

## Status changes

The tools, properties and routes parity tests now use the 2.7.0 fixtures, and ported test citations may name a test of the 2.7.0 inventory. BootUI 2.7.0 mirrors Quarkus test classes under a `quarkus4` package; `tests/test_ported_citations.py` ignores a mirror whose `quarkus` class is listed, so those simple names stay unambiguous. No parity assertion or pinned count changes.

- `tests/parity/tools_status.json` gains the six description rows.
- `tests/parity/properties_status.json` classifies the three new properties as `missing`.
- `tests/parity/routes_status.json` changes only its fixture reference: it lists `GET` routes, and the new routes are actions.
- `docs/reference/matrix-updates/0.12.0-contract.tsv`, summarized in `docs/reference/PARITY.md`, classifies the two actions, the panel title, the response fields, each added rule identifier and the retired identifiers.

The capture and the parity tests implement none of these changes.
