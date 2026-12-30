# Roadmap: how close sharpit is to BootUI

sharpit is a Python/FastAPI port of [BootUI](https://github.com/jdubois/boot-ui), the Spring Boot developer console.
Each sharpit release targets one BootUI tag: 0.6.0 targets BootUI 2.3.0, 0.7.0 targets BootUI 2.4.0, and 0.8.0 targets BootUI 2.5.0. 0.9.0 stays on BootUI 2.5.0 and closes recorded gaps, 0.11.0 ports BootUI 2.6.0 changes, 0.12.0 ports BootUI 2.7.0 changes, and 0.13.0 ports BootUI 2.8.0 changes.

## Where it stands

| | sharpit 0.5.0 | sharpit 0.6.0 | sharpit 0.7.0 | sharpit 0.8.0 | sharpit 0.9.0 | sharpit 0.10.0 | sharpit 0.11.0 | sharpit 0.12.0 | sharpit 0.13.0 | BootUI 2.3.0 | BootUI 2.4.0 | BootUI 2.5.0 |
|---|---|---|---|---|---|---|---|---|---|---|---|---|
| MCP/CLI tools | 54 | 71 | 71 | 73 | 73 | 74 | 74 | 74 | 79 | 116 | 116 | 116 |
| Tools under BootUI's exact names | 45 | 62 | 62 | 64 | 64 | 65 | 65 | 65 | 62 | - | - | - |
| Panels | 31 | 48 (46 listed in the console) | 48 (46 listed in the console) | 49 (47 listed in the console) | 49 (47 listed in the console) | 49 (47 listed in the console) | 49 (47 listed in the console) | 49 (47 listed in the console) | 47 (45 listed in the console) | 65 (Spring) | 65 (Spring) | 65 (Spring) |
| Runtime insight kinds that evaluate | none | 8 of 28 registered | 10 of 28 registered | 11 of 29 registered | 11 of 29 registered | 11 of 29 registered | 12 of 29 registered | 12 of 29 registered | 23 of 31 registered | 28 | 28 | 29 |
| Applicable BootUI GET fixture cases served | not measured | 33 (5 shape-identical, 28 partial) | 33 (5 shape-identical, 28 partial) | 33 (5 shape-identical, 28 partial) | 33 (5 shape-identical, 28 partial) | 41 across 38 routes (5 shape-identical, 36 partial) | 42 across 39 routes (5 shape-identical, 37 partial) | 42 across 39 routes (5 shape-identical, 37 partial) | 41 across 38 routes (5 shape-identical, 36 partial) | 65 | not captured | 56 |

`tests/docs/test_parity_matrix.py` recomputes the sharpit 0.13.0 column
from the code and the fixtures on every run.
Released sharpit columns preserve their published counts, and BootUI columns use their respective tags.
The 2.5.0 static fixtures pin tools, properties, and rule identifiers. Route shape comparisons use the 2.3.0 live
goldens while 2.5.0 live goldens await the reference app and databases.

How each row is counted:

- **Tools:** sharpit's MCP/CLI tool catalogue (`sharpit.engine.tools.TOOLS`) against BootUI's
  (`tests/fixtures/bootui/2.5.0/tools.json`; at BootUI's tags, `bootui-cli/src/main/resources/bootui-tools.json`).
  "Exact names" counts the sharpit tools whose name is also a BootUI tool name.
- **Panels:** sharpit's panel registry, and the panels `GET /sharpit/api/panels` lists. BootUI's count is the Spring
  sample app's (the live capture fixture, `tests/fixtures/bootui/2.5.0/panels.json`; at BootUI's tags,
  `bootui-conformance/.../expected-panels-spring.json`). Some BootUI panels are Java-only, so 46 of 65 is not a
  percentage of the work left.
- **Runtime insights:** sharpit registers all 28 of BootUI's insight kinds; 10 evaluate in 0.7.0; of the other 18, `proxy-bypass` and
  `event-loop-blocking` were recorded as not applicable (sharpit had no evidence source for them) and 16 were not
  implemented yet. `event-loop-blocking` and `gc-inflated-latency` evaluate since 0.13.0.
  A kind evaluates when it is implemented and every journal source it requires is one sharpit produces (all 10 do).
  BootUI counts the classes implementing `Observation`.
- **Routes** count 97 fixture cases at 0.12.0 and 94 at 0.13.0 in `tests/parity/routes_status.json`, including
  cases that use the same GET route after an action. Sharpit 0.12.0 serves 42 of 56 applicable fixture cases across 39 GET routes. Of these cases,
  5 match BootUI's shape and 37 have recorded differences. 14 applicable cases are missing. Of the 41 cases marked
  `n-a`, 10 are classified as JVM-only and 31 are served with fixtures that cannot establish parity.
  Sharpit 0.13.0 serves 41 of 55 applicable fixture cases across 38 GET routes. Of these cases,
  5 match BootUI's shape and 36 have recorded differences. 14 applicable cases are missing. Of the 39 cases marked
  `n-a`, 10 are classified as JVM-only and 29 are served with fixtures that cannot establish parity.
  The GitHub, Copilot and Claude Code cases leave with their panels in 0.13.0.
  The increase from 33 to 41 reflects an inventory correction for existing routes. The sharpit 0.6.0 to 0.8.0
  counts use the BootUI 2.3.0 inventory with 65 applicable cases. The inventory introduced against BootUI 2.5.0 and used by sharpit 0.9.0 to
  0.12.0 classifies 10 cases as JVM-only and adds the request journal case, leaving 56 applicable cases in 0.12.0 and 55 in 0.13.0.

## The 8 insight kinds that evaluate in 0.6.0 and the 10 that evaluate in 0.7.0

0.6.0: `ai-usage-by-route`, `connections-per-request`, `errors-behind-2xx`, `exception-hotspots`,
`framework-warnings-by-route`, `lazy-sql-after-handler`, `route-time-breakdown`, `safe-method-dml`.

0.7.0 adds `unbatched-write-loop` and `repeated-selects`. `paged-without-order` remains deferred to 0.8.0 until BootUI's
SQL row-limit and shape analysis is ported without relying on regex approximation under masking.

## What 0.7.0 delivered (BootUI 2.4.0)

sharpit 0.7.0 targets BootUI 2.4.0 behaviour and engine robustness across existing features:

- **Evidence counters and descriptions (A1):** `insufficient` and `partial` counters on caught exceptions and runtime
  insights agent views, and adopted 2.4.0 tool descriptions (BootUI 2.4.0 #1589).
- **Static security analysis rule `SEC-STATIC-001` (A3):** detects local static security analyzer declarations (Bandit,
  Semgrep, CodeQL, a `sonar-project.properties` file, or Ruff with `S` selected) without execution, bounded to 1 MiB per
  file and 64 workflows (BootUI 2.4.0 #1597).
- **Database advisor incomplete discovery (A4):** missing driver metadata or failed ORM model discovery report WARNING
  diagnostics and leave advisor status `PARTIAL` rather than clean (BootUI 2.4.0 #1600); BootUI's incomplete PostgreSQL
  relation-inventory diagnostic is not reported yet.
- **Runtime journal robustness (A5a):** idempotent aggregate registration (BootUI 2.4.0 #1598); the request-profile
  timeline tie-break does not apply, since sharpit's request profile has no journal timeline.
- **UI read-only panel policy (A6):** action buttons are disabled with canonical refusal reasons, and 403 access denials
  display explicit refusal reasons rather than generic failure states (BootUI 2.4.0 #1602).
- **HTTP exchange recording resilience (A7):** recording failures never alter or disrupt streamed or committed HTTP
  responses or mask host exceptions (BootUI 2.4.0 #1615).
- **Runtime insights kinds (B1):** ports `unbatched-write-loop` and `repeated-selects` using BootUI 2.4.0 thresholds
  and request correlation.
- **`sharpit` command-line client (#60 / Track C):** standalone console script connecting over HTTP without extra
  dependencies, executing any tool from the catalogue with BootUI 2.4.0 exit codes (0 success, 1 error, 2 refused,
  3 threshold), global options (`--url`, `--api-path`, `--token`, `--timeout`, `--json`, `--no-color`, `-v`),
  `--fail-on` gates on finding severity or insufficient evidence, and MCP status/toggle commands.
- **Agent playbooks and AI-agents guide (G1):** six guided agent playbooks (`skills/sharpit/references/playbooks/`) with
  side-by-side MCP and CLI commands, plus an AI agents guide (`website/docs/ai-agents.md`).
- **MCP prompt arguments and verification (G2):** optional prompt arguments with Java whitespace and UTF-16 truncation
  semantics, masked context echoing, and the `verify_after_change` prompt.
- **Interactive tutorial (G3):** hands-on guided walkthrough (`website/docs/tutorial.md`) stepping through inspection,
  diagnosing issues, and verifying fixes with sharpit.
- **Bug fixes:** stable swallowed-exception identity hashing (#66 / E2), non-failing exit code for
  partial advisor coverage (#65 / E1), and explicit import-basis reporting for REST API app detection (#67 / E3).

## What 0.8.0 delivered (BootUI 2.5.0)

sharpit 0.8.0 targets BootUI 2.5.0 behaviour, pentesting diagnostics and framework independence:

- **Request ID header:** application responses include `X-Sharpit-Request-Id` by default when recording HTTP exchanges ([#269](https://github.com/ffroliva/sharpit/issues/269)).
- **Swallowed exceptions from test doubles:** the pytest plugin attributes swallowed exceptions raised by test doubles in terminal summaries and reports ([#68](https://github.com/ffroliva/sharpit/issues/68), [#254](https://github.com/ffroliva/sharpit/issues/254)).
- **Pentesting panel and CLI:** synthetic in-process GET and OPTIONS probes check response headers, TRACE and TRACK handling, error disclosure, and technology disclosure without opening a socket ([#271](https://github.com/ffroliva/sharpit/issues/271)).
- **Pentesting CORS, cookie, and framework checks:** probes verify cross-origin policies, cookie security attributes and prefixes, FastAPI docs handlers, and proxy middleware exposure ([#275](https://github.com/ffroliva/sharpit/issues/275), [#277](https://github.com/ffroliva/sharpit/issues/277), [#279](https://github.com/ffroliva/sharpit/issues/279)).
- **HTTP security test gate:** opt-in pytest gate (`--sharpit-http-security`) validates observed requests against required response headers and statuses ([#272](https://github.com/ffroliva/sharpit/issues/272)).
- **Flask route inspection:** test-session gates read Flask `url_map` for the REST API advisor and enable SQLAlchemy checks without importing FastAPI ([#75](https://github.com/ffroliva/sharpit/issues/75), [#255](https://github.com/ffroliva/sharpit/issues/255), [#261](https://github.com/ffroliva/sharpit/issues/261)).
- **Route latency outliers:** Runtime Insights implements `route-latency-outliers` with baseline comparison and masked SQL statements ([#264](https://github.com/ffroliva/sharpit/issues/264)).
- **Vulnerability scan deadline:** configurable timeout bounds OSV and EPSS requests and reports partial findings on expiry ([#258](https://github.com/ffroliva/sharpit/issues/258)).
- **Binding diagnostics:** FastAPI exception capture extracts Pydantic validation error details and redacts path segments ([#270](https://github.com/ffroliva/sharpit/issues/270)).
- **Console navigation and mappings:** supports `basePath` from ASGI `root_path`, route selection in HTTP Probe, route ranking in HTTP Exchanges, and request profile stepping ([#266](https://github.com/ffroliva/sharpit/issues/266), [#267](https://github.com/ffroliva/sharpit/issues/267)).
- **Contract keys and retired rules:** emits BootUI 2.5.0 contract keys and retires or removes outdated rules ([#263](https://github.com/ffroliva/sharpit/issues/263), [#265](https://github.com/ffroliva/sharpit/issues/265)).
- **Application detection and advisor fixes:** uninspectable `--sharpit-app` objects degrade to `UNKNOWN`, routers are supported directly, and rule accuracy is improved ([#207](https://github.com/ffroliva/sharpit/issues/207), [#268](https://github.com/ffroliva/sharpit/issues/268), [#276](https://github.com/ffroliva/sharpit/issues/276)).
- **Security and masking guardrails:** forwarding headers require tokens even from loopback, and matrix parameters, SQL text, and exception messages are masked.

## What 0.9.0 delivered (BootUI 2.5.0 gaps)

sharpit 0.9.0 stays on BootUI 2.5.0 and closes part of the gaps recorded against it:

- **Housekeeping:** the 0.8.1 issues ([#284](https://github.com/ffroliva/sharpit/issues/284)–[#288](https://github.com/ffroliva/sharpit/issues/288)): database tool reads cancel on a caller timeout, host tools run on the requesting event loop, dead code removed, and two tests now exercise the production code. Exception capture moves out of `fastapi/capture.py`.
- **SQL capture hot path:** the SQL listener costs about 7 µs less per statement (paired sandbox runs), class-level listener attach is safe under concurrency, SQL Trace reports availability only when a source is wrapped, a failed listener attach is reported as unrecorded SQL, and the connection journal counts statements at check-in.
- **Route inventory:** `tests/parity/routes_status.json` is rebuilt against BootUI 2.5.0 and classifies every route.
- **2.5.0 rules:** five database rules are ported (`DB-SCHEMA-011`, `DB-PG-006`, `DB-SERVER-008`, `DB-MYSQL-004`, `DB-POOL-005`); five Spring-only REST API rules are recorded as not applicable.
- **Accepted findings:** the pytest accept marker takes a `reason=`, and `--sharpit-require-reason` makes it mandatory ([#253](https://github.com/ffroliva/sharpit/issues/253) item 2). An invalid `SHARPIT_EMAIL_MASK_CONTENT` keeps email content masked.
- **Offline documentation:** `sharpit docs` lists, reads and searches the documentation bundled with the package; the site publishes `llms.txt`.

## What is next (after 0.13.0)

Still deferred from 0.11.0, 0.12.0 and 0.13.0 (`docs/reports/2026-12-11-0.11.0-decisions.md`,
`docs/reports/2026-12-14-0.12.0-decisions.md`, `docs/reports/2026-12-31-0.13.0-decisions.md`):

- **Live Activity and Runtime Insights:** the route-timing breakdown in the UI, streaming for log, mail and AI events,
  async handoff rows and durable history.
- **Flask console** ([#348](https://github.com/ffroliva/sharpit/issues/348)): the handler move, `sharpit.install(app)` for Flask and request correlation.
- **API route parity** ([#347](https://github.com/ffroliva/sharpit/issues/347)): missing routes, same-route baselines and partial route differences.
- **Journal sources and insight kinds** ([#299](https://github.com/ffroliva/sharpit/issues/299)): the remaining sources, within the 30 µs transaction budget.
  The 8 kinds that do not evaluate are recorded as not applicable, each with its reason.
- **Masking follow-ups:** the masked exception message in swallowed-exception findings ([#253](https://github.com/ffroliva/sharpit/issues/253)), the bare `sk-` prefix in free
  text ([#401](https://github.com/ffroliva/sharpit/issues/401)) matrix-path masking ([#402](https://github.com/ffroliva/sharpit/issues/402)), and masking only the secret in a test identifier rather than the rest of the name.
- **`paged-without-order`** ([#301](https://github.com/ffroliva/sharpit/issues/301)): not applicable in 0.13.0, because reading the row limit at capture exceeds
  the overhead budget of the SQL listener (`docs/decisions/sql-row-limit-facts.md`).
- **BootUI 2.7.0 gaps:** scheduled run history, thread-dump download, the live memory report, change impact analysis
  and the Oracle branch of the Database advisor.
- **BootUI 2.8.0 gaps:** the extended Pentesting with targets, personas and probes, rule `PT-A05-074`, and the console
  views of the changes between two advisor scans and of the SQL Trace retention.

## After 0.7.0: Flask

The next framework adapter is Flask ([#75](https://github.com/ffroliva/sharpit/issues/75)). The engine is already
framework-free: the adapter implements the `AppIntrospector` port (`engine/spi.py`) over Flask's `url_map`, `config`,
`extensions` and blueprints, and Flask imports live only under `sharpit/flask/`. The route model and the pytest gate
were delivered in 0.8.0 ([#75](https://github.com/ffroliva/sharpit/issues/75), [#255](https://github.com/ffroliva/sharpit/issues/255), [#261](https://github.com/ffroliva/sharpit/issues/261)):
the pytest plugin discovers Flask applications through adapter lookup, inspects routes over `url_map` for the REST API
advisor, and enables N+1 and query-budget checks on Flask-SQLAlchemy.

The console contract moved into the engine in 0.10.0 ([#260](https://github.com/ffroliva/sharpit/issues/260)); the rest remains deferred ([#348](https://github.com/ffroliva/sharpit/issues/348)): moving the console request
pipeline into the framework-free engine, providing `sharpit.install(app)` for Flask, request building and response translation in `sharpit.flask`,
and a `flask` extra.
