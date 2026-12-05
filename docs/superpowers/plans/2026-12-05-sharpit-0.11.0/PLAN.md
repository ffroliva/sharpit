# sharpit 0.11.0 Implementation Plan (master)

> Tasks are implemented one at a time, test first. Steps use checkbox (`- [ ]`) syntax. Every lane that this plan
> marks *gate* runs `/sharpit:predict`, `/sharpit:scenario` and `/sharpit:llm-council --tier high`
> before its first code change. `/sharpit:check` runs before every commit.

**Goal:** sharpit 0.11.0 aligns with BootUI 2.6.0 and closes every open issue, with the dependency, workflow and
release security tooling hardened.

**Architecture:** The reference moves from `v2.5.0` to `v2.6.0` once the 2.6.0 fixtures are captured (Wave 0). Safety
and contract changes follow in Wave 1, rule and small parity changes in Wave 2, the open issues and the larger
deferred features in Wave 3, and release preparation in Wave 4. Each lane keeps the safety model, the architecture
rules and `sharpit-report/1` (additive changes only) intact; a change that could weaken one goes through its gate and
the maintainer's decision, with the `AGENTS.md` change in the same pull request.

**Tech Stack:** Python >=3.12, Starlette/FastAPI, Flask (optional), SQLAlchemy 2 (optional), pytest + xdist,
Hypothesis, ruff, pyright, zizmor, Svelte 5 + TypeScript (`ui/`), uv.

**Spec:** BootUI `v2.6.0` (commit `6efc78d31c08baae0fca7d33b00d464e9970bed6`, 2026-11-27), read in a BootUI clone with
`git show v2.6.0:<path>`. The record of what 2.6.0 changed is `docs/reference/BOOTUI-2.6.0-DELTA.md` (Task 0.1). The
verified per-row evidence is in this folder: [lane-github.md](lane-github.md) (GitHub panel and vulnerability scan),
[lane-rules.md](lane-rules.md) (advisor rules), [lane-insights.md](lane-insights.md) (Runtime Insights, Live Activity,
overrides, CLI/MCP, UI). Each lane note lists BootUI line anchors, exact strings, test names to port and sharpit
function signatures; a task below that says "see lane note §X" takes those as its step detail. BootUI `main` after
`v2.6.0` is not a reference.

## Where 0.11.0 starts (verified on `origin/main` b5283506)

- 0.10.0 is released (2026-11-29, tag `v0.10.0`). The 0.11.0 milestone holds #349, #348, #347, #302, #299, #253. Open
  without a milestone: #359, #343, #342, #335, #330, #328, #325, #320, #301.
- BootUI 2.6.0 row S9 (host-bound GitHub credentials) already shipped in 0.10.0 (#354). the earlier delta draft recorded it
  as open because it was read from a stale checkout; every other row has been re-verified in the lane notes.
- Corrections to the earlier delta draft that change the work: C3 is MISS (the alert total is still extrapolated from
  `rel="last"`); G2 is IN on the server (the change is UI-only); A14 is not IN (test files inside the app package are
  scanned); A7 is a false-positive bug in `DB-SCHEMA-003`; four 2.6.0 rule ids exist (688 to 692), none hostable as a
  port; `after-commit-writes`, `split-transaction-writes` and `event-loop-blocking` are stubs; Live Activity is not
  journal-fed. See the lane notes for the evidence.
- Repository state: no open pull requests, no open Dependabot alerts, six open code-scanning alerts (all Scorecard:
  BranchProtection, CodeReview, Maintained, Fuzzing, SecurityPolicy, CIIBestPractices). CodeQL default setup runs the
  `default` query suite. Private vulnerability reporting is enabled while `SECURITY.md` still says "once enabled".
  `FILES_SENSOR_BUDGET` was moved from 6.0 to 7.0 µs on 2026-11-30 and has a performance audit owed.
- Sonar baseline is 5 (`sonar-baseline.txt`); the CI target is 3 to 5 minutes.

## Global Constraints

From `AGENTS.md`; every task's requirements include these.

- Python `>=3.12`; runtime dependencies exactly `starlette` and `packaging`. `fastapi`, `pydantic-settings` and `flask`
  are optional and imported only inside their gatekeeper.
- Every contract DTO key is emitted (nulls included), camelCase, no envelope, epoch ms. Error bodies and reason strings
  are verbatim from BootUI with `BootUI` to `sharpit`.
- **Reads have no side effects.** **Actions follow BootUI**: an action exists exactly where BootUI 2.6.0 has the same
  action, after the gates BootUI applies. An action with no BootUI counterpart needs `/sharpit:predict` and
  `/sharpit:llm-council --tier high`.
- Safety model 1 to 6 never regresses; a lane touching activation, the guard chain, masking or introspection runs
  `/sharpit:known-issues` first. A masking change runs a base-against-branch masking corpus diff; one masking lane
  holds the corpus base at a time.
- Architecture rules (`tests/engine/test_import_boundary.py`): engine is framework-free; dependencies point inward; one
  module per collector; one gatekeeper per optional or network library. Change a rule only in that test and `AGENTS.md`
  in one pull request.
- Overhead budgets are never raised and never deselected. Ratchets only go down: no module over 1000 lines, ruff C901
  counts per file in `tests/complexity_baseline.json`, open code-scan issues never above `sonar-baseline.txt`.
- A code-scan suppression is the exception: the refactor comes first, the reason names why it was rejected, and the pull
  request lists it.
- Tests: a failing test is seen red for the assertion that names the defect (`uv run python scripts/dev/red_check.py
  <node ids>`), never a crash; one condition per assert; every ported test cites `# ported: Class.method`; every
  adaptation is a deviation row in `docs/reference/matrix-updates/0.11.0-<lane>.tsv`. Every pytest run passes `-n`.
- Commits: conventional prefix, `git commit -s`, explicit `git add` paths, no AI attribution. Never stage `glama.json`
  or `server.json`. Never push to or merge `main`, force-push, tag or publish; `/sharpit:release` stops for the
  maintainer.
- Coverage stays at or above 90%. Long commands run in the background.

## Review Focus

Inputs and conditions the BootUI 2.6.0 text implies that no single task's tests would otherwise exercise, most likely
first. Each has its test in the named task.

1. A request with a present but empty `Origin` header, through every adapter that decides cross-site
   (`fastapi/adapter.py`, `engine/console/console.py`; `fastapi/request_id_header.py` reads header names only and
   never decides cross-site): refused as cross-site, never read as absent. Task 1.2.
2. A browser navigation from another local origin (`Sec-Fetch-Site: same-site`, GET, no `Origin`) still loads the
   shell; the same metadata on a write is refused. Task 1.2.
3. A GitHub refresh whose repository changed after consent (host or full name differs), or that carries only one of
   `expectedHost` and `expectedRepository`: 400 or `ERROR`, no network call, cache untouched. Task 1.8.
4. An alert response that is a non-array, blank, or a truncated page chain: total `null` and `PARTIAL`, never 0. Task 1.7.
5. An inactivity log line never contains a configured value (an invalid `SHARPIT_ENABLED`, a profile name) at any
   level. Task 1.4.

## Decisions the plan takes by default

Each default is the fail-closed choice and is recorded in the pull request that applies it; the maintainer can reverse
it. A default marked *gate* is revisited by that lane's predict and council steps.

| # | Decision | Default |
|---|---|---|
| D1 | Durable history exists in sharpit | Yes, in Wave 3, default off, one sharpit-owned SQLite file in `state_dir`; no `SHARED` host-database mode and no network `DEDICATED` mode; a console read opens the file read-only (`?mode=ro`), never creates it and never triggers a flush, pinned by a `no_side_effects` test (gate) |
| D2 | Durable retention and bounds | BootUI defaults: 7 days, 500 entries, 32 MiB, 5 s flush |
| D3 | Durable identity | namespace explicit else `local-` + sha256(user@host); application is the `appsource` package name; run is `uuid4().hex` (32 hex); instance random per interpreter |
| D4 | Journal-fed Live Activity before any durable work | Yes; it also fixes the ignored `route`, `run` and `requestId` filters |
| D5 | `event-loop-blocking` native synchronous HTTP | Stays `n-a` until a `rest-client` journal source exists (Task 3.9) |
| D6 | Log-capture gaps proof model | Deferred |
| D7 | S1 scope for safe methods | Keep sharpit's every-method scope for `Origin` and `cross-site`; apply the `Sec-Fetch-Site` allow-list (`same-origin`, `none`) to unsafe methods only, so a same-site navigation still loads the shell. Keep the API-path full-origin match with no `same-origin` exemption (gate) |
| D8 | OWASP Dependency-Check | Not adopted: it has no analyzer for `uv.lock`. Coverage comes from `pip-audit` on an exported requirement set, `npm audit`, the CodeQL `extended` suite and a self-scan mapped to OWASP Top 10 categories (spike in Task 0.4) |
| D9 | Sharpit-original rules for `HIB-FETCH-001/010` and `SPRING-WIRING-012` analogues | Matrix rows `n-a`; an original rule (SQLAlchemy `lazy="joined"` on a collection; an APScheduler job on a scheduler that never started) is built in Wave 3 only after its predict step (gate) |
| D10 | GitHub Svelte view (G3) | Built in Wave 3, after the server lane, so consent, polling and cached-error behaviour are tested end to end |

## Wave 0: foundation

### Task 0.1: Capture BootUI 2.6.0, move the pin, record the JSON-spec evaluation

**Files:**
- Modify: `scripts/capture_bootui.py:1102` (`_CAPTURE_VERSIONS`), `AGENTS.md` (the pin sentence in *Workflow*)
- Create: `tests/fixtures/bootui/2.6.0/{rule-ids,rule-ids-diff,meta,panels,properties,routes,tools}.json`,
  `docs/reference/BOOTUI-2.6.0-DELTA.md`
- Modify: `tests/parity/test_tools_parity.py:15`, `tests/parity/test_properties_parity.py:17`,
  `tests/parity/test_routes_parity.py:31`, `tests/parity/*_status.json`

**Interfaces:**
- Produces: the 2.6.0 fixture set beside the existing `bootui-tests.json`; parity tests pinned to 2.6.0; the delta
  document every Wave 1 to 3 matrix row cites.

- [ ] **Step 1:** Add `"2.6.0": ("v2.6.0", "6efc78d31c08baae0fca7d33b00d464e9970bed6", "2026-11-27")` to
  `_CAPTURE_VERSIONS`.
- [ ] **Step 2:** In the background run `BOOTUI_GIT=<BootUI clone> uv run python scripts/capture_bootui.py --version 2.6.0`
  (about 4 minutes; it compiles the tagged sources). Expected evidence: tools 116 and 116; panels 65 and 65; rule ids
  688 to 692 with exactly `HIB-FETCH-010`, `HIB-QUERY-010`, `SEC-AUTHZ-006`, `SPRING-WIRING-012` added and none removed;
  the GitHub report route gains `repositoryContext`.
- [ ] **Step 3:** Point the three parity pins above at `2.6.0`. `tests/test_bootui_fixtures.py` keeps
  `VERSIONS = ("2.3.0", "2.4.0")`: its assertions hard-code per-version counts (209 properties). Run
  `uv run pytest -q -n auto tests/parity tests/test_bootui_fixtures.py tests/test_ported_citations.py` in the
  background. Each red row is either closed by a later task or recorded with status and reason in the matching
  `tests/parity/*_status.json` (statuses only `matched|partial|missing`; the ratchet accepts no regression).
- [ ] **Step 4:** Write `docs/reference/BOOTUI-2.6.0-DELTA.md` in the form of `BOOTUI-2.5.0-DELTA.md`, with a JSON-spec
  table: `bootui-tools.json` (116 tools, names, schemas and action flags unchanged; descriptions changed for
  `get_live_activity` plus its `queryHelp`, `memory_scan`, `get_spring_data_repositories`: sharpit keeps its own
  `get_live_activity` text until the durable lane lands, the other two are `n-a`); `default-policy.json` and
  `examples/ci/bootui-policy.json` (schemaVersion 1, unchanged); `plugins/bootui/plugin.json` (version only),
  `mcp.json` and `.claude-plugin/plugin.json` (unchanged); `expected-panels-*.json` and
  `additional-spring-configuration-metadata.json` (unchanged); routes; properties; rule ids.
- [ ] **Step 5:** Replace `v2.5.0 for 0.8.0` in the `AGENTS.md` pin sentence with `v2.5.0 for 0.8.0 to 0.10.0;
  v2.6.0 for 0.11.0`. Run `uv run ruff check`, `uv run ruff format --check`, `uv run pytest -q -n auto tests/parity`.
  Expected: green.
- [ ] **Step 6:** Commit `chore: capture the BootUI 2.6.0 fixtures and pin 0.11.0 to v2.6.0`.

### Task 0.2: Dependabot configuration and the standing merge protocol

**Files:**
- Modify: `.github/dependabot.yml`, `docs/development/ci.md` (section *Dependency updates*)
- Test: `tests/docs/test_procurement_docs.py` (extend `test_dependabot_covers_uv_pip_actions_and_ui_npm`, which
  already parses `.github/dependabot.yml` without PyYAML and checks the four ecosystems)

- [ ] **Step 1:** Extend the existing test with the parser it already uses: every ecosystem is `weekly`, `uv` and
  `github-actions` carry a `groups` entry for minor and patch updates, and every ecosystem carries
  `cooldown.default-days >= 3` (one condition per assert). Run
  `uv run python scripts/dev/red_check.py tests/docs/test_procurement_docs.py::test_dependabot_covers_uv_pip_actions_and_ui_npm`.
  Expected red: the `groups` and `cooldown` assertions.
- [ ] **Step 2:** Add the `groups` and `cooldown` keys (security updates bypass a cooldown). Run the test: green.
- [ ] **Step 3:** Document the standing protocol in `docs/development/ci.md`: at the start of every wave list open
  Dependabot pull requests (`gh pr list --author "app/dependabot"`), then land them one at a time (main protection is
  strict and auto-merge is off): merge `origin/main` into the branch, push, wait for CI, merge. Per-bump fixes done up
  front: a SonarSource scan-action bump also bumps the cache key `sonar-${{ runner.os }}-vX.Y.Z` in `ci.yml`
  (`test_the_sonar_scanner_cache_is_keyed_and_pinned`); an npm bump rebuilds `src/sharpit/ui/static`
  (`cd ui && npm ci --ignore-scripts && npm run build`); a maintainer commit on a Dependabot branch is signed off, and a
  failed DCO check is fixed by a signed remediation commit, never a force-push. When every Dependabot pull request
  fails the same shards, check `main` first.
- [ ] **Step 4:** Commit `chore: group Dependabot updates, add a cooldown and document the merge protocol`.

### Task 0.3: Workflow security: online zizmor pass and SARIF

**Files:**
- Create: `.github/workflows/security-audit.yml` (shared with Task 0.4)
- Modify: `.github/workflows/ci.yml:287` (lint job), `tests/test_ci_layout.py`

**Interfaces:**
- Produces: workflow `security-audit.yml` with jobs `zizmor` (this task) and `dependencies` (Task 0.4); a single zizmor
  version string shared with `ci.yml`.

- [ ] **Step 1:** Run `uvx zizmor@1.32.0 --offline --min-severity low .github/workflows` and triage every finding: fix it,
  or add an inline `# zizmor: ignore[<rule>]` with the reason on the same line.
- [ ] **Step 2:** Test `test_zizmor_runs_online_on_a_schedule_and_uploads_sarif`: the file has `schedule` and
  `workflow_dispatch` triggers, top-level `permissions: {}`, the job grants only `contents: read` and
  `security-events: write`, every `uses:` is pinned to a 40-hex SHA with a version comment, and the zizmor version
  string equals the one in `ci.yml`. Red: the file does not exist (assert on `Path.exists()` first).
- [ ] **Step 3:** Write the job: `uvx zizmor@<pin> --format sarif .github/workflows > zizmor.sarif` with
  `GH_TOKEN: ${{ github.token }}` for the online audits, upload with the SHA-pinned `codeql-action/upload-sarif`
  already used in `scorecard.yml`. Raise the lint job to `--min-severity low` if Step 1 left no unresolved finding.
- [ ] **Step 4:** Run `uvx --from actionlint-py==1.7.12.25 actionlint`, `uv run pytest -q -n auto tests/test_ci_layout.py`.
  Commit `ci: audit workflows online with zizmor on a schedule`.

### Task 0.4: Dependency audit and the OWASP tooling decision

**Files:**
- Modify: `.github/workflows/security-audit.yml`, `tests/test_ci_layout.py`
- Create: `docs/decisions/004-dependency-audit-tooling.md` (add its line to `docs/decisions/README.md`)

- [ ] **Step 1 (decision record):** Record D8 in the decision file (decision, rationale, consequences), citing the
  OWASP Dependency-Check analyzer list for the missing `uv.lock` analyzer. A `/sharpit:spike` runs only if that
  documentation does not settle it.
- [ ] **Step 2:** Test `test_dependency_audit_covers_the_python_and_npm_locks`: the `dependencies` job runs on a
  schedule and on pull requests that touch `uv.lock`, `ui/package-lock.json` or `website/requirements.txt`; it runs
  `uv export --frozen --all-extras --all-groups --no-emit-project` into `pip-audit` (pinned, no dependency
  resolution) and `npm audit --audit-level=high` in `ui/`. Red: the job is absent.
- [ ] **Step 3:** Add the job; run it once and fix or document each advisory (an advisory with no fix gets an
  `--ignore-vuln` with an expiry comment, listed in the pull request).
- [ ] **Step 4:** Commit `ci: audit the Python and npm lock files for known vulnerabilities`.

### Task 0.5: Lint security hygiene (ruff `S` and suppression honesty)

**Files:**
- Modify: `pyproject.toml` (`[tool.ruff.lint]` select and per-file-ignores)

- [ ] **Step 1:** `uv run ruff check --select S --ignore-noqa --statistics` to inventory suppressions. For each blanket
  `S` ignore (`tests/**`, `scripts/**`, `examples/**`) keep it: the code is test, sample or development-script code
  and never ships. Under `src/` no blanket `S` ignore is added.
- [ ] **Step 2:** Add `PGH` and `RUF100` to `select`. Red evidence: `uv run ruff check` lists each blanket `noqa`,
  `type: ignore` or unused `noqa`; fix every one (no new global ignore).
- [ ] **Step 3:** `uv run ruff check`, `uv run ruff format --check`, `uv run pyright`. Commit
  `chore: flag blanket and unused suppressions and narrow the security-rule ignores`.

### Task 0.6: Release provenance (SBOM and attestations)

**Files:**
- Modify: `.github/workflows/release.yml`, `tests/test_ci_layout.py`

- [ ] **Step 1:** Test `test_release_publishes_an_sbom_and_keeps_attestations_on`: the publish job generates a CycloneDX
  document, attaches it to the GitHub release, keeps `id-token: write` at job level only, and does not set
  `attestations: false` on the PyPI publish step. Red: no SBOM step.
- [ ] **Step 2:** Add the SBOM step (CycloneDX from the locked environment) and the release asset; confirm the pinned
  `pypa/gh-action-pypi-publish` version generates attestations by default under trusted publishing.
- [ ] **Step 3:** Commit `ci: attach a CycloneDX SBOM to each release`. The workflow runs only at a release tag, which
  stays with the maintainer.

### Task 0.7: Fuzzing evidence, `SECURITY.md` and repository settings

**Files:**
- Create: `tests/fuzz/test_trust_boundary_fuzz.py`
- Modify: `SECURITY.md`

- [ ] **Step 1:** Add Hypothesis property tests for `extract_request_host` and `parse_mode` (never raises; an accepted
  value round-trips). Task 1.1 Step 5 adds the `_parse_origin` property (an accepted origin re-serializes to a value
  that parses to the same tuple) and Task 1.7 the `Link` parser property (it never returns the `Link` URL itself; the
  next path is rebuilt) to the same file.
- [ ] **Step 2:** Rewrite the `SECURITY.md` *Reporting a Vulnerability* section: private vulnerability reporting is
  enabled, so the button is the channel; drop "once enabled" and the placeholder-issue path; state the acknowledgement
  window (default 7 days, for the maintainer to confirm).
- [ ] **Step 3:** After merge, read the Scorecard alert states and record them; claim no alert closed before the next
  Scorecard run.
- [ ] **Step 4 (maintainer settings, listed in the pull request, not changed by code):** CodeQL query suite `extended`
  (`gh api -X PATCH repos/ffroliva/sharpit/code-scanning/default-setup -f query_suite=extended`), secret-scanning
  non-provider patterns and validity checks on, a required-review policy decision for a single-maintainer repository,
  and the OpenSSF Best Practices badge.

## Wave 1: BootUI 2.6.0 safety and contract (gate for S1, S11, S8, S10)

### Task 1.1: S1 strict serialized-origin parser

**Files:**
- Modify: `src/sharpit/engine/guard.py` (`_parse_origin`, `extract_origin_host`)
- Test: `tests/engine/test_guard.py`

**Interfaces:**
- Produces: `_parse_origin(value: str | None) -> tuple[str, str, int] | None`, `(scheme, host, effective port)` for a
  strict serialized http(s) origin, else `None`; `extract_origin_host(value) -> str | None` is its host. Consumed by
  Task 1.2.

- [ ] **Step 1:** Extend `test_parses_origin_headers` so `https://localhost:8080/` and `http://[::1]:8080/api` expect
  `None` (`# ported: LocalhostGuardTests.parsesOriginHeadersThroughTheSameAuthorityParser`). Add
  `test_serialized_origin_rejects` for: `""`, `" "`, `"null"`, `"localhost:8080"`, `"http://localhost:8080/"`,
  `"http://localhost:8080?x"`, `"http://localhost:8080#f"`, `"http://user@localhost:8080"`, `"ftp://localhost:8080"`,
  `"http://localhost:999999"`, `"http://localhost:"`, `"http://local\thost:8080"`, all through `extract_origin_host`
  (an existing symbol, so the red is the assertion). Add accepted rows: `http://localhost:8080` to `localhost`,
  `HTTPS://LocalHost` to `localhost`, `http://[::1]:80` to `::1`.
- [ ] **Step 2:** `uv run python scripts/dev/red_check.py tests/engine/test_guard.py::test_parses_origin_headers
  tests/engine/test_guard.py::test_serialized_origin_rejects`. Expected red: the trailing-slash, path, no-scheme,
  `ftp:`, out-of-range port and trailing-colon rows return a host today. The query, fragment, userinfo and tab rows
  already return `None` (`guard.py:144-161`); they pin current behaviour and go in a separate parametrized test that
  is not passed to `red_check.py`.
- [ ] **Step 3:** Implement `_parse_origin` without `urllib.parse.urlsplit` (it silently removes tab and newline
  characters): scheme `http` or `https` (case-insensitive) then `://`; the remainder has no `/`, `?`, `#`, `@` or
  control character, no trailing `:`, port at most 65535, authority through the existing `_split_authority`; no
  trimming (BootUI builds a `URI` from the raw value). `extract_origin_host` returns its host.
- [ ] **Step 4:** Run the two tests and `uv run pytest -q -n auto tests/engine/test_guard.py`. Fix the two ported
  tests whose expectation 2.6.0 changed: `test_parses_origin_headers` (Step 1) and
  `test_allows_same_origin_with_trailing_slash_origin`, which now expects the cross-site denial (cite
  `# ported: LocalhostGuardTests.rejectsNonSerializedOriginWithTrailingSlash`). Tasks 1.1 and 1.2 ship in one pull
  request, one commit each.
- [ ] **Step 5:** Add the Hypothesis property for `_parse_origin` to `tests/fuzz/test_trust_boundary_fuzz.py` (created by Task 0.7; created here if Task 1.1 lands first). Commit
  `fix: accept only a serialized http(s) origin in the cross-site check`.

### Task 1.2: S1 cross-site decision

**Files:**
- Modify: `src/sharpit/engine/guard.py` (`_is_cross_site`), `SECURITY.md` (guard section), `docs/reference/matrix-updates/0.11.0-guard.tsv`
- Test: `tests/engine/test_guard.py`, the adapter tests that already send an `Origin` header
  (`grep -rln -i "origin" tests/fastapi tests/engine/test_console_contract.py tests/engine/test_console_streams.py`)

**Interfaces:**
- Consumes: `_parse_origin` from Task 1.1.
- Produces: `_is_cross_site(facts: RequestFacts, request_host: str | None) -> bool` with the D7 semantics.

- [ ] **Step 1:** Add these tests (names and assertions):
  - `test_a_blank_origin_is_present_and_cross_site`: `""`, `" "`, `" \t "` with GET to `localhost:8000` equal `CROSS`
    (`# ported: LocalhostGuardTests.browserMetadataNeverMakesMalformedOrForeignOriginsAcceptable`); replace the second
    assertion of `test_odd_blank_origin_is_cross_site`.
  - `test_same_site_and_unknown_fetch_metadata_refuse_a_write`: POST, no `Origin`, `Sec-Fetch-Site` in `same-site`,
    `cross-site`, `""`, `unexpected` equal `CROSS`; `none` and `same-origin` equal `None`
    (`# ported: LocalhostGuardTests.rejectsSameSiteWritesAndUnknownFetchMetadataWithoutAnOrigin`).
  - `test_origin_only_write_must_match_scheme_and_effective_port`: Host `localhost:8080`, Origin
    `http://localhost:5173` equals `CROSS`; Origin `https://localhost:8080` with request scheme `http` equals `CROSS`;
    Host `localhost:80`, Origin `http://localhost` equals `None`; request scheme `https`, Host `localhost`, Origin
    `https://localhost:443` equals `None` (`# ported: LocalhostGuardTests.originOnlyWritesMustMatchSchemeAndEffectivePort`).
  - `test_the_same_origin_assertion_survives_a_proxy_port`: POST, Host `localhost:8080`, Origin
    `http://localhost:5173`, `Sec-Fetch-Site: same-origin`, no API path equals `None`
    (`# ported: LocalhostGuardTests.allowsViteProxyStateChangingRequestAcrossPorts`, adapted).
  - `test_an_api_path_still_requires_the_full_origin_when_same_origin_is_asserted`: the same facts with an API path
    equal `CROSS` (the sharpit deviation, documented in the matrix).
  - `test_a_same_site_navigation_get_is_still_served`: GET, `Sec-Fetch-Site: same-site`, no `Origin` equals `None`
    (D7 default); `test_cross_site_get_rejected` stays.
  - Adapter level: an `Origin:` header with an empty value is refused with the cross-site body in the FastAPI adapter
    (`adapter.py:84-88`) and the engine console path (`console.py:82-92`); both keep empty header values.
- [ ] **Step 2:** `uv run python scripts/dev/red_check.py <the new node ids>`. Expected red: each test fails on its
  `CROSS` or `None` assertion (blank origins and `same-site` return `None` today).
- [ ] **Step 3:** Rewrite `_is_cross_site`: (1) if `Sec-Fetch-Site` is present and the method is unsafe, it must be
  `same-origin` or `none` (case-insensitive), else cross-site; on a safe method keep the existing `cross-site` test;
  (2) an absent `Origin` is not cross-site, a present one (blank included) that `_parse_origin` rejects, or whose host
  differs from `request_host`, is; (3) with `Sec-Fetch-Site: same-origin` on a non-API path the check ends; (4)
  otherwise `(scheme, host, port)` must equal the request's own origin when the method is unsafe or the path is an API
  path. A request whose own origin cannot be formed (no `Host`) stays cross-site whenever step 4 applies.
- [ ] **Step 4:** Run `uv run pytest -q -n 4 tests/engine/test_guard.py tests/fastapi
  tests/engine/test_console_contract.py tests/engine/test_console_streams.py -k "guard or origin or cross"`. Update `SECURITY.md` and the guard row of the contract note. Matrix rows:
  `guard.cross-site.sec-fetch-site adapted` (every-method `Origin` scope kept), `guard.raw-host n-a`
  (BootUI `rawHostAvailable` guards Spring forwarded-host metadata; sharpit reads only `Host`).
- [ ] **Step 5:** Commit `fix: refuse same-site and malformed browser metadata on a write (BootUI 2.6.0)`.

### Task 1.3: S4 a proxy-rewritten client address stays untrusted (test only)

**Files:** none (already covered)

- [ ] **Step 1:** The behaviour is pinned by `tests/fastapi/test_install.py::test_xff_spoof_through_uvicorn_proxy_headers`
  (`ProxyHeadersMiddleware(trusted_hosts="*")`, a remote peer rewritten to `127.0.0.1` from `X-Forwarded-For`, denied
  with `MESSAGE_FORWARDED_SOURCE`) and `tests/fastapi/test_client_address_headers.py`. Prove it bites: delete the
  forwarding-header check in a scratch copy and see that test fail. The S4 matrix row (Task 2.13) cites the test; no
  new test is added.

### Task 1.4: S11 value-free inactivity log

**Files:**
- Modify: `src/sharpit/engine/activation.py` (`ActivationStatus`, `decide`), `src/sharpit/fastapi/install.py:323-331`
- Test: `tests/fastapi/test_install.py:67,488,498`, `tests/engine/test_activation.py`

**Interfaces:**
- Produces: `ActivationStatus.inactivity: Literal["auto", "off", "disabled-profile", "invalid"] | None = None` (not in
  `to_dto`, so the contract is unchanged); `inactivity_message(status: ActivationStatus) -> tuple[int, str] | None` in
  `engine/activation.py` returning the logging level and a fixed text.

- [ ] **Step 1:** Tests, two cases because `decide` returns on an invalid mode before it reads profiles
  (`activation.py:46-48`): `test_inactivity_log_carries_no_invalid_enabled_value` sets
  `SHARPIT_ENABLED=secret-token-xyz`, installs, and asserts no record at any level contains `secret-token-xyz`;
  `test_inactivity_log_carries_no_profile_name` leaves the mode AUTO, makes a profile named `secret-profile` active
  through the profile variables while it is listed in `SHARPIT_DISABLED_PROFILES`, and asserts no record contains
  `secret-profile`; `test_inactivity_levels` asserts AUTO inactive logs INFO, `OFF` and a disabled
  profile log DEBUG, an invalid value logs WARNING, each with a fixed text (`# ported:
  BootUiShellGuardAutoConfigurationTests`, exact method names read from the 2.6.0 tests). sharpit keeps its
  existing escalation to WARNING when sharpit was requested (`_requested`) yet ended inactive, because uvicorn drops
  INFO from unconfigured loggers; record it as a deviation. The inactive path also stops logging `activation.warnings`
  verbatim (it logs their count).
- [ ] **Step 2:** `uv run python scripts/dev/red_check.py` the new ids; expected red: the raw reason is in the record.
- [ ] **Step 3:** Implement: `decide` sets `inactivity`; `install.py` logs `inactivity_message(...)` instead of
  `activation.reason`. The warnings loop (`install.py:322-323`) runs before the inactive branch and echoes the raw
  `SHARPIT_ENABLED` value (`settings.py:276-277`): move it into the active branch, and on the inactive branch log only
  the count of warnings. The repeated-install warning (`install.py:197-204`) also interpolates
  `existing.activation.reason`: it uses the fixed text instead, pinned by `test_repeated_install_log_carries_no_configured_value`.
  Update the three existing assertions to the fixed texts.
- [ ] **Step 4:** Commit `fix: log inactivity with fixed texts and no configured value (BootUI 2.6.0)`.

### Task 1.5 to 1.8: GitHub panel (gate for S8 and S10)

The tasks, test names, signatures and the order come from [lane-github.md](lane-github.md); the order is fixed by their
dependencies.

- **Task 1.5 detector hardening and `Remotes`** (lane note *Detector hardening* and S10): bounded reads, exactly two
  valid path segments, query or fragment rejected, `Remotes` with `origin` and `upstream`. Red: `https://github.com/team/service/extra`
  parses as `team/service` today. Files: `engine/collectors/github/detector.py`.
- **Task 1.6 response decoding (G4):** invalid JSON, empty body, 204 Copilot response. Files: `github/client.py`, `github/mapping.py`.
- **Task 1.7 alert pagination (C3):** `github/pagination.py` ports `GitHubAlertPagination` (next and cursor links,
  link-safety rules, budget reservation, Dependabot detail cap across pages); a `next` or `last` link with a duplicate
  query parameter name (`?page=2&page=3`) is rejected as BootUI's `GitHubAlertPagination.selector` does, tested for
  both; an unavailable, malformed, blank or non-array response gives a `null` total and `PARTIAL`. The three tests that assert the old behaviour
  (`test_github_last_page_uses_known_host`, `test_github_odd_last_page_links_keep_the_first_page_count`,
  `test_github_non_json_number_constants_report_error`) are rewritten to the 2.6.0 expectations. Adds the `Link`
  parser property to the fuzz file.
- **Task 1.8 service, routes and contract (S8, S10, C1, C2, G1):** per-target caches keyed by remote, full name and
  API base URL; `repositoryContext` (`selectedRemote`, `origin`, `upstream`, `upstreamUnavailableReason`) emitted last,
  with nulls; `GET` and `POST /github/refresh` accept `remote=origin|upstream`, refresh also `expectedHost` and
  `expectedRepository` (both or neither); the three 400 bodies verbatim (`GitHub remote must be origin or upstream`,
  `GitHub refresh query is invalid`, `GitHub refresh target identity is invalid`) in sharpit's `{"error": msg}` shape
  with one deviation row; a repository that changed after consent returns the `ERROR` report with the message `The
  configured GitHub repository changed after page permission was granted.` and makes no network call. MCP, CLI and the
  Scorecard stay on `origin`. `test_github_golden_shape_23` is rewritten for the new key. Review Focus items 3 and 4.

A task that adds a module (`github/pagination.py`, `github/selection.py`, and `vulns/assessment.py` in Task 1.9)
first commits the module with its signature and a wrong return value, so the red is the assertion and never an
`ImportError` at collection; or it goes red through an existing entry point (service, client, route).

Each of the four ends with `uv run pytest -q -n 4 tests/engine/collectors/github tests/fastapi -k github`, a
matrix fragment `docs/reference/matrix-updates/0.11.0-github.tsv`, and a commit `feat: <subject> (BootUI 2.6.0)`.

### Task 1.9: Vulnerabilities: unassessed advisory candidates (C4)

Detail, tests and the MCP decision are in [lane-github.md](lane-github.md) §C4. Disjoint from Tasks 1.5 to 1.8 (it
touches `engine/collectors/vulns/`), so it runs in parallel.

- [ ] **Step 1:** Tests: `assessment` gains `unassessedAdvisoryIds` (at most 100; an id longer than 240 characters or
  with a control character is omitted) and `unassessedAdvisoryCount` (counts every candidate, 107 for 105 ids plus a
  duplicate plus a 241-character id plus `"control\nid"`); a candidate-only dependency renders "Not assessed", never
  a green `NONE`; the cap case adds no network request. The four two-key `assessment` assertions at
  `tests/engine/vulns/test_service.py:200, 258, 711, 713` are updated.
- [ ] **Step 2:** Red-check, then implement in `vulns/osv.py` and `vulns/service.py` (ids whose OSV detail fetch failed
  or hit the deadline). Mask candidate ids as other advisory text.
- [ ] **Step 3:** MCP: add BootUI's top-level `advisories` object to `get_vulnerabilities_report`
  (`advisories.unassessedCandidates`, `candidateIdsListed`, `candidateIdsOmitted`), an additive change.
  `vulnerabilities_scan` keeps returning the full report: switching it to BootUI's compact scan summary would remove
  keys that MCP clients read, so the summary (and its `unassessedAdvisoryCandidates`) stays a recorded deviation row
  until a maintainer decision. UI: the vulnerabilities view shows "Not assessed".
- [ ] **Step 4:** Matrix rows from the lane note; commit `feat: report advisories that could not be assessed (BootUI 2.6.0)`.

### Task 1.10: Wave 1 documentation

- [ ] Update `docs/reference/BOOTUI-CONTRACT-MVP.md`, `docs/reference/PARITY.md`, `docs/reference/BOOTUI-2.6.0-DELTA.md`
  status columns, and the matrix fragments; run `uv run python scripts/dev/generate_parity_deviations.py` and commit the
  regenerated output. Commit `docs: record the Wave 1 BootUI 2.6.0 changes`.

## Wave 2: rules and small parity (independent; run in parallel)

Each task follows the same shape: the failing test (named in the lane note), the red check, the smallest change, the
green run, a matrix row, a commit. The lane note gives file, line and signature; only the decisions are repeated here.

| Task | Row | Change | Red assertion | Size |
|---|---|---|---|---|
| 2.1 | A14 | one `is_test_module(name_parts, filename)` predicate in `engine/appsource.py`; excludes `tests`, `test`, `testing` segments and `conftest.py`, `test_*.py`, `*_test.py`; substring guard (`app/attestation.py` stays indexed) | `ARCH-CODE-001` reports `app.tests.test_x` and `app.conftest` today | S |
| 2.2 | A10 | `PT-A05-060` becomes LOW, folds missing `object-src` and `base-uri` into its value-free message, `PT-A05-067` only when 060 did not fire, adds the "no enforcing CSP restricts scripts" case (presence, not truthiness) | 060 is MEDIUM; both ids fire | S |
| 2.3 | A7 | `DB-SCHEMA-003` compares index direction and visibility (`sqla/inspect.py:227-235` drops them) | `(a)`, `(a DESC)` and an invisible `(a)` are reported as duplicates today | M |
| 2.4 | A3 | `Source.echo` becomes `str \| None`; `hide_parameters` read; `sqlalchemy.engine` logger effective level read only (never set); `DB-DRIVER-007` text corrected (parameters are logged at INFO under `echo=True`); an unreadable level is skipped, not clean | `echo=True, hide_parameters=False` yields no values hit today | S |
| 2.5 | A9 | a rule whose input is unreadable is not counted as evaluated and clean (`security/report.py:198`); report stays `PARTIAL` | an unreadable-input rule counts as evaluated today | M |
| 2.6 | A6 | FK enforcement and referential actions read for PostgreSQL feed `DB-HIB-007` and `DB-SCHEMA-011` (not `DB-PG-003`); unread stays unknown | no enforcement read exists at 2.5.0 | M-L |
| 2.7 | R1 | add `replace` to `DML` and `WRITE` in `collectors/insights/sql_readability.py`; limitation sentence "no finding does not prove read-only behavior" | `read_statement("replace into t values (?)")` has no verb today | S |
| 2.8 | R5 | connection-overlap and write-atomicity evidence wording conditional (`kinds/connections_per_request.py`) | per lane note | S |
| 2.9 | S6 | `engine/ignore_rules.py::ensure_ignored(directory: Path, patterns: Sequence[str]) -> None` (extracted from `engine/sqltext/identity.py:102-141`) called by `ConfigOverridesFileStore.save` before `os.replace` with `/overrides.env` and `/.overrides.env.tmp.*`; never overwrites a local rule | the first save writes no ignore rule today | S |
| 2.10 | contract | `LiveActivityReport.origins` (`[]`), nine `RuntimeJournalStatusDto` keys after `agentEvidence`, run id 32 hex as BootUI's conformance test requires (`AbstractBootUiApiConformanceTest.java:2045`; the instance id stays 8 hex) (`capture/journal.py:263`, `engine/context.py:45`, `tests/engine/test_overview.py:89`) | the keys are absent today | S |
| 2.11 | L1 | `get_live_activity` qualifiers `route:` and the type and severity words (non-durable half; `engine/tools.py:549`, `capture/activity.py:255-281`) | `SQL` and `slow` are matched as text today | S |
| 2.12 | S5, P8, P10 | tests only: concurrent override `put` serialised; owner-only file on Windows ACLs; SSE per-subscriber isolation and bounds; exception cause walk bound | none (pin existing behaviour; prove each bites) | S |
| 2.13 | matrix | `n-a` rows for A1, A2, A4, A11, A16, `SEC-AUTHZ-006`, `RAPI-VALID-001`; property rows C7 from the Task 0.1 capture; C6 deviation rows | parity ratchet | S |
| 2.14 | R3 | retained evidence through capture gaps and concurrent changes, parts a to c (lane note §3) | per lane note | M |

Order: 2.1, 2.2, 2.3, 2.4, 2.7 to 2.9 first (the smallest, self-contained changes), then 2.5, 2.6, 2.10 to 2.14. Wave 2 tasks touch
disjoint modules, so they can run in parallel worktrees, except 2.8 and 2.14, which both change
`kinds/connections_per_request.py`: 2.14 starts after 2.8 is merged. Tasks keep their numbers and commits; to bound
CI runs they ship in pull requests by subsystem: 2.7 + 2.8 (insights), 2.1 + 2.2 (source index and headers),
2.3 + 2.4 + 2.5 (database and security advisors), 2.10 + 2.11 + 2.13 (contract and matrix), 2.9 + 2.12 (overrides
and pinned behaviour), then 2.6 and 2.14 on their own.

## Wave 3: open issues and deferred features

Each lane below gets its own plan file in this folder after its predict and scenario steps, as the 0.9.0 plan did.
This plan does not pre-write their tasks because their scope depends on those outputs. Order inside the wave: defects
first, then the lanes in the dependency order shown. The defect lanes 3.1 to 3.3 depend on nothing in Waves 1 and 2
and may start once Task 0.1 is merged.

| Lane | Source | Gate | Depends on |
|---|---|---|---|
| 3.1 Side Effects view reports unavailable while sensors record | #359 | systematic debugging, regression test first | none |
| 3.2 Pytest plugin: recursion while running SQL stalls; nested in-process run ends capture | #343, #342 | systematic debugging | none |
| 3.3 SQL Trace group reentry counts | #320 | systematic debugging, SQL listener budget `tests/fastapi/test_sql_trace_overhead.py` | none |
| 3.4 Security advisor: shared target and dismissal in one sensitive file; reads without a security dependency; WebSocket origin check | #349, #335, #330 | predict + scenario | Task 2.5 |
| 3.5 SARIF carries what a run did not check; stable reason codes | #328, #325 | predict, report schema additive | none |
| 3.6 `paged-without-order` | #301 | predict (needs SQL row-limit analysis that holds under masking) | masking lane 3.8 |
| 3.7 API route parity | #347 | `routes_status.json` ratchet | Task 0.1 |
| 3.8 Masking: trace and journal masking on the matrix path, masked exception message, required reasons, whole-test-name masking | #302, #253 | predict + council high; corpus diff base against branch; one masking lane at a time | none |
| 3.9 Journal sources and insight kinds (transaction, ORM, authorization, `rest-client`); `split-transaction-writes`, `after-commit-writes`, `event-loop-blocking` | #299, D5 | transaction budget `tests/fastapi/test_transactions_overhead.py` (30 µs), paired on/off timings | Task 2.14 |
| 3.10 Security sinks for SQL statements and outbound URLs | 0.10.0 report | predict + council high; an outbound URL is masked (userinfo and query values) before it is stored or emitted | 3.8 |
| 3.11 Files-sensor budget performance audit | 0.10.0 report | `/sharpit:perf-audit`; a budget is never raised | none |
| 3.12 Flask console | #348 | predict + scenario; move the console pipeline into the engine | none |
| 3.13 Journal-fed Live Activity, then durable history | D1 to D4, S7, R6, L2 | predict + council high; amends the `sqlite3` gatekeeper in `tests/engine/test_import_boundary.py:40` and `AGENTS.md` together | 3.9 |
| 3.14 UI: GitHub view (G3), advisor rows (A18), Live Activity drawer focus (L3), Home guide and panel retry (P12), Runtime Insights check title (R7) | lane notes | Svelte unit and e2e tests; rebuild `src/sharpit/ui/static` | 1.8, 3.13 |
| 3.15 Original rules (D9) | A1, A11 | predict (gate) | none |

## Wave 4: release preparation

- [ ] Run the Dependabot protocol (Task 0.2) one last time; `main` green including Scorecard.
- [ ] `/sharpit:changelog` then `/sharpit:release` up to the point where it stops for the maintainer: bump
  `src/sharpit/__init__.py` (`__version__ = "0.11.0"`, the one version site) and the plugin manifests that
  `tests/test_agent_plugin.py` pins; update `README.md`, `README.zh-CN.md`, `ROADMAP.md`, `docs/README.md` and the
  skill banner to name BootUI 2.6.0 and 0.11.0; recompute `tests/parity` counts; write
  `docs/reports/<date>-0.11.0-decisions.md` with the defaults taken and the gaps moved on. Do not tag or publish.

## Self-review

- **Spec coverage:** every row of the 2.6.0 delta has a task, a matrix row or a recorded reason (S12, S14, C5, A5,
  A8, A12, A13, A15, A17, A19, R4, P1 to P7, P9, P11 are `n-a` JVM or Spring only; their rows come from Task 2.13).
  The dependency and security-tooling scope is Tasks 0.2 (Dependabot), 0.3 to 0.7 (workflow, dependency and release
  audits, ruff `S`, fuzzing, `SECURITY.md`), and the BootUI JSON-spec evaluation is Task 0.1.
- **Type consistency:** `_parse_origin` (Task 1.1) is the symbol Task 1.2 consumes; `ActivationStatus.inactivity`
  and `inactivity_message` (Task 1.4) are used only there.
- **Proportion:** Waves 0 and 1 carry full steps because their scope is verified; Waves 2 and 3 carry decisions and
  anchors and point to the lane notes for detail.
- **Unverified:** no code was run and no test was run while writing this plan. The new PostgreSQL and MySQL catalog
  reads (Task 2.6) are unverified against a live database. Whether the Scorecard Fuzzing alert closes on Hypothesis
  tests is unverified until the next Scorecard run.
