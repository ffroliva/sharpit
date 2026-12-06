# BootUI 2.6.0 static fixture delta

The static capture uses BootUI tag `v2.6.0` at commit `6efc78d31c08baae0fca7d33b00d464e9970bed6`, released on 2026-11-27. The fixtures are generated with `scripts/capture_bootui.py --version 2.6.0` from the BootUI source tree.

## Captured fixture changes

| Fixture | BootUI 2.5.0 | BootUI 2.6.0 | Source or reason |
|---|---:|---:|---|
| Panels | 65 | 65 | `BootUiPanels.java`; the panel catalogue is unchanged. |
| Tools | 116 | 116 | `bootui-cli/src/main/resources/bootui-tools.json`; names, input schemas and action flags are unchanged. Several descriptions changed; the remaining sharpit gaps are recorded in `tests/parity/tools_status.json`. |
| Route contracts | 85 reads, 78 actions, 269 starter mappings | 85 reads, 78 actions, 269 starter mappings | `BootUiApiContractCatalog.java`; route counts are unchanged. The GitHub report contract adds `repositoryContext` as an object. This response-key addition is read from `BootUiApiContractCatalog.java` at v2.6.0 because the route capture does not record response keys; `tests/parity/routes_status.json` keeps `GET /sharpit/api/github` as `partial` against the 2.3.0 golden. |
| Properties | 212 | 219 | `BootUiProperties.java` and generated configuration metadata; adds seven activity persistence and memory scan properties listed below. Four existing descriptions also change: `bootui.activity.persistence.instance-id` is now described as a legacy Live Activity partition key, alongside changes to `bootui.activity.persistence.table-name`, `bootui.github.max-api-calls`, and `bootui.github.max-security-alerts`. |
| Rule identifiers | 688 | 692 | The captured union adds `HIB-FETCH-010`, `HIB-QUERY-010`, `SEC-AUTHZ-006`, and `SPRING-WIRING-012`; no identifiers are removed. `rule-ids-diff.json` records 0 documentation-only and 32 Java-only identifiers. |
| Test inventory | 1,144 classes, 11,204 methods | 1,206 classes, 12,210 methods | Captured from the tagged Java test sources. |

The new properties are `bootui.activity.persistence.application-id`, `bootui.activity.persistence.hot-max-entries`, `bootui.activity.persistence.max-pending-bytes`, `bootui.activity.persistence.max-pending-entries`, `bootui.activity.persistence.namespace-id`, `bootui.activity.persistence.reader-archive-cross-namespace`, and `bootui.memory.include-histogram`. The persistence settings relate to durable activity history; the histogram setting controls JVM memory scanning.

The `GET /github` report gains the `repositoryContext` object, which carries the selected remote and sanitized origin/upstream repository identities. This addition is read from `BootUiApiContractCatalog.java` at v2.6.0 because the route capture does not record response keys. Wave 1 implements `repositoryContext` in `src/sharpit/engine/collectors/github/dashboard.py`; `tests/parity/routes_status.json` continues to record `GET /sharpit/api/github` as `partial` against the 2.3.0 golden because the test workspace is a git checkout (`unavailableReason` is `null`) and the 2.3.0 golden predates `repositoryContext`. `POST /github/refresh` remains the action route. The captured route inventory and starter mapping count do not change.

## JSON specifications

| BootUI source file | v2.5.0 to v2.6.0 change | Sharpit disposition |
|---|---|---|
| `bootui-cli/src/main/resources/bootui-tools.json` | 116 tools; names, input schemas and action flags are unchanged. Descriptions change for `get_live_activity` (including `queryHelp`), `memory_scan`, and `get_spring_data_repositories`. The latter tool's summary changes as well. | `get_live_activity` retains sharpit's wording until Task 3.13 of the 0.11.0 plan (`docs/superpowers/plans/2026-12-05-sharpit-0.11.0/PLAN.md`) adds durable history. The `memory_scan` and `get_spring_data_repositories` rows have status `missing`; each reason classifies the tool as not applicable in `tests/parity/tools_status.json`. |
| `.github/actions/bootui/default-policy.json`; `examples/ci/bootui-policy.json` | Both retain `schemaVersion: 1`; no diff. | No change required. |
| `plugins/bootui/plugin.json` | The version changes from `2.5.0` to `2.6.0`; other fields are unchanged. | Version metadata only. |
| `plugins/bootui/mcp.json`; `plugins/bootui/.claude-plugin/plugin.json` | No diff. | No change required. |
| `bootui-conformance/src/main/resources/io/github/jdubois/bootui/conformance/expected-panels-*.json`; `bootui-spring-boot-starter/src/main/resources/META-INF/additional-spring-configuration-metadata.json` | No diff. | No change required. |
| `bootui-conformance/src/main/java/io/github/jdubois/bootui/conformance/BootUiApiContractCatalog.java` | The GitHub report response contract adds `repositoryContext: OBJECT`. | Implemented in `src/sharpit/engine/collectors/github/dashboard.py`; `tests/parity/routes_status.json` retains `partial` against the 2.3.0 golden. |

The JSON comparison confirms the planned changes with one additional detail: `get_spring_data_repositories` changes both its summary and description. No names, schemas, action flags, policy schemas, MCP configuration, plugin integration metadata, panel lists, or additional Spring configuration metadata change.

## Status changes

The tools, properties and routes parity tests now use the 2.6.0 fixtures. Seven new property rows are classified as missing in `tests/parity/properties_status.json`; their `reason` fields identify the task that will address or classify each gap. Six activity persistence rows are tracked by Task 3.13; the JVM-only memory histogram property is classified as n-a by Task 2.13 of the 0.11.0 plan (`docs/superpowers/plans/2026-12-05-sharpit-0.11.0/PLAN.md`). Three tool-description rows are recorded in `tests/parity/tools_status.json`: `get_live_activity` remains partial until Task 3.13, while `memory_scan` and `get_spring_data_repositories` have status `missing`; each reason classifies the tool as not applicable under Task 0.1 of the 0.11.0 plan (`docs/superpowers/plans/2026-12-05-sharpit-0.11.0/PLAN.md`).

The existing fixture inventory test remains pinned to its explicit version set because its version-specific count assertions do not cover the 2.6.0 inventory.

## Wave 1 status

Wave 1 implements the BootUI 2.6.0 safety, GitHub, and vulnerability assessment changes below; deviations and `n-a` items are recorded in `docs/reference/matrix-updates/0.11.0-*.tsv` and summarized in `docs/reference/PARITY.md`.

| Row | Area | Status | Sharpit implementation |
|---|---|---|---|
| S1 | Serialized origin and cross-site guard | partial | `src/sharpit/engine/guard.py` (`_parse_origin`, `extract_origin_host`, `_is_cross_site`) enforces strict serialized `http`/`https` origins and the `Sec-Fetch-Site` allow-list on unsafe methods; sharpit keeps its every-method `Origin` and `Sec-Fetch-Site: cross-site` scope, requires full origin on API paths regardless of `Sec-Fetch-Site`, and marks `rawHostAvailable` `n-a` (`0.11.0-guard.tsv`). |
| S4 | Proxy-rewritten client address stays untrusted | matched | `src/sharpit/engine/guard.py` (`is_trusted_source`) denies trust whenever any forwarding or client-address header is present, pinned by `tests/fastapi/test_install.py::test_xff_spoof_through_uvicorn_proxy_headers` and `tests/fastapi/test_client_address_headers.py`. |
| S11 | Value-free inactivity log | partial | `src/sharpit/engine/activation.py` (`ActivationStatus.inactivity`, `inactivity_message`) and `src/sharpit/fastapi/install.py` (`_log_inactivity`, `_existing_handle`) log fixed inactivity texts and levels without configured values; adapted for `SHARPIT_*` names, reloading dev-server wording, and warning counts while inactive (`0.11.0-activation.tsv`). |
| Detector | GitHub remote detector and credential host hardening | partial | `src/sharpit/engine/collectors/github/detector.py` (256 KiB config / 8 KiB metadata / 64-level walk bounds, query/fragment rejection, percent-decoding, two-segment validation, `Remotes`) and `src/sharpit/engine/collectors/github/token.py` (`_has_control_chars`); unsafe `gitdir:`/`commondir` pointer stop, URI grammar, and control-character adaptations recorded in `0.11.0-github.tsv`. |
| S8 | Refresh bound to consented target identity | matched | `src/sharpit/engine/collectors/github/selection.py` (`parse_refresh_selection`, `validate_expected_target`) and `src/sharpit/engine/collectors/github/dashboard.py` (`GitHubDashboard.refresh`) validate paired `expectedHost`/`expectedRepository` and return an uncached `ERROR` report without calling the client or reading credentials when the detected repository differs. |
| S10 | GitHub `remote=origin\|upstream` selection and caches | matched | `src/sharpit/engine/collectors/github/detector.py` (`detect_remotes`), `selection.py`, `dashboard.py`, and `src/sharpit/fastapi/routes/github.py` support `remote=origin\|upstream` with independent per-target caches while keeping MCP (`get_github_dashboard`), CLI (`sharpit github`), and Overview/Scorecard on `origin`. |
| C1 | `GitHubRepositoryContextDto` (`repositoryContext`) | matched | `src/sharpit/engine/collectors/github/dashboard.py` (`_context`, `_remote_dto`, `_with_context`) emits `repositoryContext` last on every report without userinfo or mutating cached reports. |
| C2 | GitHub selection and refresh 400 validation | partial | `src/sharpit/engine/collectors/github/selection.py` and `src/sharpit/fastapi/routes/github.py` validate query-string parameters ahead of detection and I/O with BootUI's three exact messages in sharpit's `{"error": msg}` 400 body (`0.11.0-github.tsv`). |
| C3 | GitHub alert pagination and totals | matched | `src/sharpit/engine/collectors/github/pagination.py` (`AlertPagination`, `PaginationError`) and `src/sharpit/engine/collectors/github/client.py` (`_AlertSection`, `_repository_id`) implement numbered/cursor traversal, SHA-256 page digests, canonical repository-id aliases, baseline call budget reservation, cross-page Dependabot alert detail capping, and `UNAVAILABLE` lower bounds; 30 s deadline and link-parser adaptations in `0.11.0-github.tsv`. |
| G1 | Per-target GitHub cache matches `fullName` and `apiBaseUrl` | matched | `src/sharpit/engine/collectors/github/dashboard.py` (`_matches_cached_repository`) matches both `fullName` and `apiBaseUrl`. |
| G4 | GitHub response decoding and per-section invalid JSON | matched | `src/sharpit/engine/collectors/github/client.py` (`_parse`, `_parse_number`, `_parse_object`, `_Response.success`, `send`, `_copilot`) decodes UTF-8 with replacement, rejects blank/non-container/trailing-token/NaN/Infinity/over-limit JSON per section, preserves header scopes on rate-limit `ERROR`, marks optional section failures `PARTIAL`, and preserves HTTP 204 `NO_DATA` for Copilot. |
| C4 | Vulnerabilities: unassessed advisory candidates | partial | `src/sharpit/engine/collectors/vulns/assessment.py`, `service.py`, `src/sharpit/engine/tools.py`, and `ui/src/views/Vulnerabilities.svelte` match `DependencyAssessmentDto` and `"Not assessed"` UI state; `get_vulnerabilities_report` `advisories` summary, `METADATA_ONLY` candidate-ID suppression, and `vulnerabilities_scan` returning full `DependenciesReport` are adapted in `0.11.0-vulns.tsv`. |

