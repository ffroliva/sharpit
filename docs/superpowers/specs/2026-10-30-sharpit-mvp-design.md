# sharpit MVP — design (REA + Replica port of BootUI to Python/FastAPI)

Status: rev 2, after LLM-council round 1 (Codex gpt-6-luna, Gemini 3.8 Flash, Claude Opus) · 2026-10-30 ·
owner: Flavio Oliva · coordinator: Claude. Council reviews: `docs/superpowers/specs/council/`.

## 1. Intent

sharpit is a **port, not a new product**. BootUI (github.com/jdubois/boot-ui, Apache-2.0) already works for Spring
Boot and Quarkus: an embedded, local-only developer console that makes a running application understandable in
minutes, for humans (browser) and AI agents (MCP). sharpit reverse-engineers that proven design and adapts it to
Python, FastAPI first, framework-neutral underneath.

**Method.** The owner named two tools:
- **REA** (Reverse Engineer Anything, `C:\development\github\rea`) supplies runtime evidence. BootUI's sample app was
  run locally, its UI walked with Playwright, the traffic recorded as a HAR and inspected with REA. The golden
  responses become sharpit's conformance fixtures.
- **Replica** (`C:\development\github\replica-skill`) supplies the process: recon (`replica/recon.md`,
  `replica/features.csv`), architect (this spec), build, test, and diff (`parity.py`, score in the final report).

**Rule for every builder: when in doubt, do what BootUI does.** Sources of truth, in order:
1. This spec where it is explicit (it overrides BootUI only where §14 logs a deviation).
2. `docs/reference/BOOTUI-CONTRACT-MVP.md`: the contract extracted from BootUI's source, with citations.
3. Golden runtime responses (sanitised fixtures under `tests/fixtures/bootui/`).
4. BootUI source and **its unit tests** at `C:\development\github\boot-ui` (read-only). Where §12 names a BootUI test
   class as an oracle, its cases are ported to pytest one for one.

Unlogged deviations are bugs.

## 2. Goals (MVP)

| # | Goal | Contract § |
|---|---|---|
| G1 | Activation and the request guard chain, BootUI semantics, Python signals (§7) | §10, §1 |
| G2 | Panel registry `GET {api}/panels`, `platform: "fastapi"` | §1 |
| G3 | Overview `GET {api}/overview` incl. `activation` | §2 |
| G4 | Config `GET {api}/config`: sources, winning source, masking, filters, paging | §3 |
| G5 | Mappings `GET {api}/mappings/flat` | §4 |
| G6 | Loggers `GET {api}/loggers`, `POST {api}/loggers/{name}` | §5 |
| G7 | Beans `GET {api}/beans` incl. `dependencies` (UI builds the dependency graph) | §6 |
| G8 | Vulnerabilities: GET report (no network), POST scan (OSV + EPSS), dismissed-rules | §8 |
| G9 | **Read-only** MCP server (opt-in) with `get_*` tools only; `{api}/mcp-server` status + toggle | §9 |
| G10 | `{api}/cli` endpoints (dispatcher shared with MCP) | §11 |
| G11 | New web UI at `/sharpit/` consuming the contract | — |
| G12 | Installable wheel (`uv build`) and editable install; `sharpit.install(app)` | — |
| G13 | Dogfood: KliperMedia runs locally with sharpit enabled | — |

Defaults: `path=/sharpit`, `api_path=/sharpit/api` (`{api}` below). `api_path` must start with `path`, or `install()`
raises `ValueError` (the UI uses relative `api/...` URLs).

## 3. Non-goals (MVP)

Django/Flask adapters (the engine is built for them; next), gflow-cli mode, config overrides (they write config
files), health, profile diff, conditions, every other BootUI panel, a PyPI release, Trusted Publishing.

## 4. Anti-goals

- A secret leaves the process unmasked via API, UI, MCP, logs or error text. **The only exceptions are explicit
  opt-ins:** `SHARPIT_EXPOSE_VALUES=FULL` (logs a warning at install) and the generated access token, which is
  printed once to stderr in the banner and never through `logging`.
- sharpit is reachable in production or from a non-loopback source without an explicit override.
- Any GET performs a network call, a scan or a mutation. Any cross-site page can read sharpit data.
- Any code execution surface (`eval`, `exec`, dynamic import from input, shell).
- Work on requests that are not under sharpit's mount; `install()` doing more than settings, activation and mounting
  (budget: median of 5 runs ≤ 50 ms on the example app, measured by a test, with sockets blocked).
- The UI does not copy BootUI's visual design: it is a new Svelte look (see §14, "Vue UI"). Only the JSON contract is shared.

## 5. Constraints

- Python ≥ 3.12 (KliperMedia is 3.14; CI 3.12–3.14). Host: FastAPI ≥ 0.115.
- Runtime dependencies: `starlette` (comes with FastAPI) and `packaging`. Nothing else. OSV/EPSS through stdlib
  `urllib` in a worker thread. MCP implemented on the contract (no SDK). `.env` files are read only through
  pydantic-settings' own sources (no built-in dotenv parser). pydantic-settings is read **if installed**, never
  imported otherwise.
- License Apache-2.0; `NOTICE` credits BootUI for the ported design, contract and test cases.
- Tooling: uv, ruff, pyright (strict on `src/sharpit`), pytest. Branch `mvp` on `ffroliva/sharpit`; agents never
  merge or publish. No AI attribution in commits.
- The UI is prebuilt into `src/sharpit/ui/static/` and committed; end users never need Node.

## 6. Architecture (BootUI's engine/adapter seam)

```
src/sharpit/
  __init__.py        install(app, **options), __version__
  settings.py        SharpitSettings: every option; env SHARPIT_* overrides install() kwargs; frozen at install
  engine/
    activation.py    decide(settings, signals) -> ActivationStatus — pure (port of BootUiActivationCondition)
    guard.py         port of LocalhostGuard + ApiAuthenticationFilter + PanelAccessFilter decisions — pure
    headers.py       BootUiSecurityHeaders
    masking.py       `Masker`, `is_sensitive_key`, `is_secret_value`, `Exposure` (KeywordPatternMasker + SecretValueDetector + ValueExposure)
    relaxed.py       RelaxedNames.canonicalize
    paging.py        PagedList / PageMetadata
    panels.py        registry
    singleflight.py  single-flight actions -> 409 body
    collectors/      overview, config, mappings, loggers, beans, vulnerabilities (osv, epss, cache, dismissals)
    spi.py           AppIntrospector protocol: routes(), providers(), app_info(), dev_signal()
    tools.py         tool catalogue shared by MCP and CLI endpoints
    mcp.py           JSON-RPC dispatcher (transport-free)
  fastapi/
    adapter.py       install(): plain Starlette sub-app (not FastAPI: no 422s), Mount inserted at routes[0]
    introspector.py  FastAPI AppIntrospector
    signals.py       dev-server signal
  ui/static/         built UI
ui/                  UI source (Svelte 5 + Vite + TypeScript)
```

`install(app)` reads settings once, decides activation once, and inserts a `Mount(path, sub_app)` at
`app.router.routes[0]` so host catch-all routes cannot shadow it. `path` must not be `/` or end with `/` (install raises
`ValueError`). Inactive → the mount stays, as BootUI's shell guard does, and answers a plain 404 to every path and
method under `path` and one INFO line is logged. The 404 is the host's own handler, but sharpit still owns those paths:
a host route cannot answer under `path`, and a host with a catch-all or authenticate-first route answers `path/*`
differently from its other paths, so sharpit's presence can be inferred. Active → console + API, banner to stderr when
`show_banner`. Everything expensive (AST scan, `distributions()`, gateway detection) runs lazily on the first GET that
needs it and is memoised. Host middleware still wraps the mount (documented); sharpit's own guard is the sub-app's
middleware, so it adds nothing to host requests.

Request handlers parse query parameters by hand with PagedList semantics: numeric out-of-range values are clamped,
non-numeric values give `400 {"error": "..."}`. Logger routes use `{name:path}`.

## 7. Activation and safety (G1)

### 7.1 Settings
Every BootUI property has an env var `SHARPIT_<PROPERTY>` (dots and dashes → `_`, upper case) and an `install()` kwarg
(snake case). **Env overrides kwargs** for every key, so production can always force `SHARPIT_ENABLED=OFF`. Empty
values count as unset. Booleans accept true/false/yes/no/on/off/1/0; anything else is invalid → that setting is treated
as its fail-safe value and a warning is added to `activation.warnings` (for `SHARPIT_ENABLED`, invalid → disabled with
BootUI's reason text). `SHARPIT_STATE_DIR` (default `.sharpit`, relative to the working directory) holds
`sharpit.yml` (dismissals); it is created only on the first dismissal, files written atomically (temp + replace).

### 7.2 Active profiles
Python has no profiles. sharpit reads the **union** of the variables named by `SHARPIT_PROFILE_VARS`
(default `SHARPIT_PROFILES,APP_ENV,ENVIRONMENT`; the bare `ENV` is excluded because POSIX shells set it to a file
path). Values are split on commas, trimmed and lower-cased. There is no fallback default profile: the runtime capture
proved BootUI ignores Spring's fallback `default`, so sharpit has none.
Defaults: enabled profiles `dev,local,development`; disabled profiles `prod,production`.

### 7.3 Decision (port of BootUiActivationCondition.resolve; reasons verbatim, BootUI→sharpit, property→env name)
1. any active profile in disabled profiles → disabled, unless `SHARPIT_ENABLED=ON` (enabled + warning);
2. `OFF` → disabled; 3. `ON` → enabled; 4. any active profile in enabled profiles → enabled;
5. dev-server signal → enabled; 6. otherwise disabled.

### 7.4 Dev-server signal (the DevTools equivalent)
uvicorn starts its reload children and its `--workers` children the same way (spawn), so process shape cannot tell
them apart. Spawned children inherit the parent's `sys.argv` (verified 2026-10-30 on Windows/spawn with uvicorn: the
child of `--reload` and of `--workers 2` both see the full parent argv; a council claim that children see
`--multiprocessing-fork` was checked and is wrong). Activation is decided in `install()`, which for `--factory` and
`module:app` runs inside the child. Algorithm, in order; anything else returns False:
- argv contains `--reload` (uvicorn CLI, incl. `--factory`, incl. `--reload --workers N` where reload wins) →
  `"uvicorn --reload"`;
- the program is the FastAPI CLI (`argv[0]` basename `fastapi`/`fastapi.exe` or `-m fastapi`) and the subcommand is
  `dev` → `"fastapi dev"`;
- programmatic `uvicorn.run(..., reload=True)` is **not** detected (argv shows only the script); users set a profile.
  Logged in §14.
Tests: `--reload`, `--reload --workers 2`, `--workers 2`, `fastapi dev`, `fastapi run`, gunicorn + UvicornWorker,
plain script, programmatic reload (→ False). Reason text: `"Enabled because a reloading development server was
detected (<which>)"`.

### 7.5 Request guard chain (port of LocalhostGuard and friends, applied to every request under `path`)
Order as BootUI: security headers → trusted-source → Host allow-list → cross-site → token → panel access.
- **Trusted source.** The peer is `scope["client"][0]`. uvicorn may already have rewritten it from
  `X-Forwarded-For` (`proxy_headers` defaults on; `FORWARDED_ALLOW_IPS=*` is common in containers). So, **when any of
  `Forwarded`, `X-Forwarded-For`, `X-Real-IP` is present and `SHARPIT_TRUSTED_PROXIES` is empty, the source is
  untrusted** regardless of the peer address. Forwarded headers are never used to *grant* trust. Container gateway:
  port BootUI's rule; detection is lazy and never resolves DNS (read `/proc/net/route` on Linux only).
- **Host allow-list** and **malformed Host** handling: port `LocalhostGuard.extractRequestHost` / `isAllowedHost`
  exactly (authority-form only, IPv6 brackets, lower-case, port ignored, malformed → reject, absent/blank → allow).
- **Cross-site — deviation, stricter than BootUI:** applied to **all methods**, not only writes. Reject when
  `Sec-Fetch-Site: cross-site`, or `Origin` is present and, on API paths, its full origin (scheme, host and port) differs from the request's
  (stricter than BootUI's host-only comparison). Reason: a host app's `CORSMiddleware(allow_origins=["*"])` wraps sharpit's mount, so a cross-origin GET
  would otherwise be readable by any website the developer visits.
- **Token.** Only loopback or the trusted container gateway, with no forwarded header, skip it. Every other admitted
  caller (through `SHARPIT_ALLOW_NON_LOCALHOST` or a `SHARPIT_TRUSTED_PROXIES` peer) must present it. Token from
  `SHARPIT_AUTHENTICATION_TOKEN`, else generated per process with `secrets.token_urlsafe(32)` when remote access is
  enabled, printed once to stderr in the banner. Multi-worker deployments must configure the token (documented).
  `POST {api}/auth/session` with `Authorization: Bearer` → 204 and `SHARPIT_SESSION=<token>; Path=<root_path><api_path>;
  HttpOnly; SameSite=Strict[; Secure on https]`. 401 body and `WWW-Authenticate: Bearer realm="sharpit"` per contract.
- **Panel access.** Global read-only and per-panel enabled/read-only, bodies per contract §1.

### 7.6 Guard matrix
| Path | Source/Host/cross-site | Token | Panel gate |
|---|---|---|---|
| `{path}` → 307 to `{path}/` | yes | no | no |
| `{path}/` shell, `{path}/assets/*` | yes | no (the UI must load to show the token prompt) | no |
| `{api}/auth/session` | yes | bearer in header | no |
| `{api}/panels`, `/overview`, `/cli` | yes | yes | no |
| panel endpoints | yes | yes | panel id from §8 table |
| `{api}/dismissed-rules*` | yes | yes | global read-only only |
| `{api}/mcp` | yes | yes | MCP enabled switch only |
| any path, sharpit inactive | — | — | 404 |

### 7.7 Masking
Port KeywordPatternMasker, SecretValueDetector and ValueExposure (one `engine/masking.py`) with their BootUI
tests. Any URL carrying userinfo is masked, user name included. Additions for Python (logged §14): values whose type is pydantic `SecretStr`/`SecretBytes` are always masked;
**`defaultValue` (properties and suggestions) is masked with the same rules**, because Python defaults come from code
(`os.getenv("JWT_SECRET", "dev-secret")`). Masking happens **before** filtering, so `q` searches only displayed
values. Middleware constructor arguments are never exposed.

## 8. Endpoints and panels

| Method | Path | Panel gate | Notes |
|---|---|---|---|
| GET | `{api}/panels` | — | registry: overview, config, mappings, loggers, beans, vulnerabilities, mcp-server, cli |
| GET | `{api}/overview` | — | |
| GET | `{api}/config` | config | `q, source, overridesOnly, offset, limit`; `overrideCount` 0; panel not action-capable in MVP |
| GET | `{api}/mappings/flat` | mappings | `q, offset, limit` |
| GET | `{api}/loggers` | loggers | `q, offset, limit` |
| POST | `{api}/loggers/{name:path}` | loggers (write) | `{"level": ...}` |
| GET | `{api}/beans` | beans | `q, classification, offset, limit` |
| GET | `{api}/vulnerabilities` | vulnerabilities | cached report or "not scanned" DTO; never network |
| POST | `{api}/vulnerabilities/scan` | vulnerabilities (write) | single-flight, 409 busy |
| GET/POST/DELETE | `{api}/dismissed-rules[/{ruleId}]` | global read-only | `{"dismissed":[...]}` |
| GET | `{api}/mcp-server` | mcp-server | status |
| POST | `{api}/mcp-server/toggle` | mcp-server (write) | in-memory, contract §9 |
| POST | `{api}/mcp` | MCP switch | JSON-RPC; GET → 405 |
| GET | `{api}/cli` · POST `{api}/cli/tools/{tool}` | — | contract §11 |
| POST | `{api}/auth/session` | — | §7.5 |

Shapes, status codes, error bodies and cache headers are the contract's: API `no-store, must-revalidate` + `Pragma:
no-cache`; shell `index.html` `no-cache`; hashed assets `public, max-age=31536000, immutable` (set explicitly; Starlette
`StaticFiles` does not). `GET {api}/mcp` → 405 with `Allow: POST`. Keys are never renamed; Java-named keys carry
the nearest Python value. Every DTO key is emitted, `null` when unknown.

- **Overview.** `bootUiVersion` = sharpit version; `applicationName` = FastAPI `title` or `"application"`;
  `frameworkName` `"FastAPI"`; `frameworkVersion` = installed fastapi; `javaVersion` = `platform.python_version()`;
  `javaVendor` = `platform.python_implementation()` (+ `" (free-threaded)"` when the GIL is disabled);
  `activeProfiles`; `defaultProfiles` `[]`; `webApplicationType` `"ASGI"`; `serverPort` = `scope["server"][1]` of the
  current request or null; `managementPort` null; `contextPath` = `scope["root_path"]` or null; `startupTimeMillis` =
  monotonic ms from `install()` to the first lifespan startup, or null if lifespan never ran; `activation`;
  `openApiUrl` = `app.docs_url` or null.
- **Config.** Every property is keyed by the **environment variable name** it is read from. Sources:
  1. *pydantic-settings instances* passed as `install(app, settings=[...])` (if pydantic-settings is installed). For each
     field, compute the env name from `env_prefix`, `alias`/`validation_alias` and case-sensitivity, and decide the
     winning source in pydantic-settings' own order: `systemEnvironment` (present in `os.environ`) → `dotenv: <path>`
     (the model's own `env_file`, in its order) → `secrets: <dir>` → `default (<ClassName>)`. The value shown is the
     instance's value, serialised with `str()` (JSON scalars kept), then masked. `description`/`defaultValue` from the
     field. Init-kwarg values are reported as source `init (<ClassName>)`. Nested models use `env_nested_delimiter`
     when set, else are shown as one JSON value.
  2. *systemEnvironment*: every other `os.environ` key.
  3. *getenv scan*: an AST scan of the packages in `install(..., config_scan=[...])`, default the top-level package of
     the module that called `install()`, `False` disables it. Supported forms with a literal key: `os.getenv(K[, D])`,
     `os.environ.get(K[, D])`, `os.environ[K]`, `environ.get` after `from os import environ`, `getenv` after
     `from os import getenv`. It contributes keys not set anywhere: they appear in `propertySuggestions` with
     `defaultValue` = the literal default (masked) and `description` = `"<relpath>:<line>"`. Files over 1 MB and
     unparsable files are skipped silently. Fixture corpus with expected findings in tests.
  `sources` lists the sources that contributed, in precedence order. `q` relaxed matching per RelaxedNames.
  `.env` files are reported only when a settings model names them; a file merely present in the working directory is
  never treated as active.
- **Mappings flat.** Walk `app.routes` recursively: `APIRoute`/`Route` (methods minus Starlette's implicit HEAD),
  `WebSocketRoute` (method `WS`), `Mount` with routes (recurse, join paths), `Mount` without routes (e.g.
  `StaticFiles`: one row `ANY <prefix>/{path}`), `Host` (recurse, host recorded). Exclude sharpit's own mount. Handler
  = `module:qualname` (for mounted apps without routes, the class's). `produces` = `route.response_class.media_type`;
  `consumes` = the body field's media type (`application/json`, `multipart/form-data`, `application/x-www-form-urlencoded`)
  or null without a body. Output sorted by path then method.
- **Loggers.** `logging.root.manager.loggerDict` without `PlaceHolder`s, plus root named `ROOT` (POST accepts `ROOT`
  and `root`). Levels list `CRITICAL, ERROR, WARNING, INFO, DEBUG, NOTSET`. POST level `null` resets: `NOTSET` for
  named loggers, `WARNING` for root. Unknown level → 400 `{"error":"Unknown level 'X'"}`. Changing `sharpit` or
  `sharpit.*` → 400 with BootUI's message, renamed: `"Refusing to change the level of sharpit's own logger '<name>'."`
  Process-local, runtime only.
- **Beans.** One bean per dependency provider: every callable in any route's `dependant` tree (incl. router-level and
  app-level dependencies), each user middleware class, the lifespan handler, each `dependency_overrides` entry.
  `name` = `module:qualname` (for callable instances, the class's; when two distinct objects share a name, the second
  and later get `#2`, `#3` in discovery order), deduplicated by object identity;
  `dependencies` = names of direct sub-dependencies (every one must resolve to a bean `name` — tested);
  `scope` `"request"` for dependencies, `"singleton"` for middleware/lifespan; `resource` =
  `inspect.getsourcefile:line` or null; `classification` per contract, application vs framework by whether the module
  lives under site-packages. Routers are not beans (`include_router` keeps no reference). Overrides: the overriding
  callable is the bean; the original is listed with `overriddenBy`, if the contract has no such field it goes in
  `description`.
- **Vulnerabilities.** Inventory from `importlib.metadata.distributions()`, deduplicated by (normalised name, version)
  keeping the first on `sys.path`, skipping distributions without a version, excluding sharpit. Mapping:
  `groupId="pypi"`, `artifactId` = `packageName` = PEP 503 normalised name, dismissal rule id `<vulnId>::pypi:<name>`,
  `source="importlib.metadata"`, Maven-worded messages rewritten (§14). OSV `querybatch` with ecosystem `PyPI`, caps
  `max_packages`/`max_advisories`/`request_timeout`, details fetched with concurrency 10, severity from CVSS vectors by
  porting BootUI's `CvssV3BaseScore` (pure arithmetic, no dependency) and its tests,
  EPSS enrichment (failure keeps OSV results), fix availability via `packaging.version`, BootUI ordering. Report cached
  in memory until restart. A scan that outlives a caller's timeout keeps running, holds the single-flight lock until it
  finishes, then caches its report.

## 9. MCP (G9) and CLI endpoints (G10)

The tool catalogue: `get_overview, get_config, get_mappings, get_loggers, get_beans, get_vulnerabilities_report` with
BootUI's names, schemas (verbatim from `McpToolSchema`/`BootUiMcpService.schema`) and caps. **MCP exposes no action
tool** (the goal says read-only); `vulnerabilities_scan` exists in the catalogue only for `POST {api}/cli/tools/...`,
gated by the vulnerabilities panel and read-only. MCP transport: BootUI's POST-only subset of streamable HTTP, every
HTTP case in contract §9 ("HTTP-level responses") is one test row. `serverInfo.name` `"sharpit"`; `instructions` and
messages ported from BootUI's `McpGuidance` with names substituted; `prompts/list` returns `[]`. Response-size caps
count UTF-8 bytes of the serialised JSON. Timeout → -32002 and the MCP semaphore is released. Default
`SHARPIT_MCP_ENABLED=OFF`.

## 10. UI (G11)

Flows and states come from BootUI (recon S00–S07, F01–F05); the look is new. Direction: calm, dense, keyboard-first.
Acceptance checks, each verified in a real browser over the example app:
1. Left rail from the registry; unavailable and read-only panels show their reason.
2. Ctrl/Cmd+K palette jumps to any panel, logger or config key; every action reachable by keyboard.
3. Tables filter as you type and page from the server (page size 200).
4. Config grouped by source with the winning source marked; masked values visibly badged.
5. Dependency graph: interactive node-link view with focus on a bean and its neighbours.
6. Vulnerabilities: never-scanned, scanning, busy (409), failed, results and dismissed states.
7. Token prompt for untrusted sources calls `auth/session`.
8. Light and dark themes; WCAG AA contrast (axe check in Playwright); `prefers-reduced-motion` honoured.
9. Runs under sharpit's CSP (no inline script, no eval); the production build is loaded with that CSP in Playwright.
Stack: Svelte 5 + Vite + TypeScript, relative `api/...` URLs. Built with the `impeccable`/`frontend-design` skills.

## 11. Dogfooding (G13)

KliperMedia (`C:\development\github\klipermedia`): a local-only worktree and branch, never pushed. Editable install of
the sharpit worktree; `sharpit.install(app)` inside `kliper.adapters.web.fastapi_app.create_app`; started with its normal
command `uv run uvicorn kliper.adapters.web.fastapi_app:create_app --factory --reload --port 8001` and
`SHARPIT_PROFILE_VARS=KLIPER_ENV,SHARPIT_PROFILES` in the local environment; `localhost` in `KLIPER_ALLOWED_HOSTS`.
Done when: `/sharpit/` loads; each MVP panel returns non-empty `properties`/`mappings`/`loggers`/`beans`/inventory;
a secret-named variable is masked; a scan completes; with `KLIPER_ENV=production` every sharpit path returns 404.

## 12. Testing

- **Oracles ported from BootUI tests:** LocalhostGuardTests, SecretValueDetectorTests, RelaxedNamesTests,
  SensitiveNamesTests, UriMaskingTests, CredentialRedactionTests, BootUiActivationConditionTests (+Additional),
  ConfigServiceTests, LoggersServiceTests, OsvVulnerabilityScannerTests, BootUiMcpServiceTests, AbstractMcpConformanceTest.
  Each ported case cites its source test.
- **Conformance:** golden responses captured from BootUI 1.17.0 (sample app, profile dev, recorded in fixture
  metadata). Sanitisation replaces only an enumerated list of volatile values (paths, versions, hostnames, timings);
  keys, types, nullability, enums and masking are preserved. Shape tests per endpoint, minus §14 deviations.
- **Safety:** every decision-table row and every guard-matrix row; spoofed `X-Forwarded-For` with
  `FORWARDED_ALLOW_IPS=*`; host app with `CORSMiddleware(allow_origins=["*"])`; catch-all route; inactive 404 for every
  path and method; env-overrides-kwargs.
- **No side effects on GET:** every GET and every MCP tool runs with sockets blocked and a spy that fails on
  `Logger.setLevel`, writes under `state_dir` and `os.environ` changes.
- **Masking corpus** asserted across API, MCP and CLI-endpoint outputs, incl. secret defaults and `q` probing.
- OSV/EPSS from recorded responses; a fake OSV that sleeps past the MCP timeout.
- `examples/fastapi_sample/` exercises every panel. UI: vitest + Playwright (§10 checks).
- CI: GitHub Actions, Python 3.12–3.14, ruff, pyright, pytest, UI build, built UI committed and up to date.
- **Parity:** `replica/features.csv` updated as features land; the must-priority rows must all be `yes` and
  `parity.py` reported in the morning summary.

## 13. Left to the builder

Internal module structure, caching details, UI component structure and visuals within §10, fixture sanitisation tooling.

## 14. Deviation log

| BootUI | sharpit | Reason |
|---|---|---|
| `/bootui`, `bootui.*`, `BOOTUI_SESSION`, realm BootUI | `/sharpit`, `SHARPIT_*`, `SHARPIT_SESSION`, realm sharpit | name; env config |
| Spring active profiles | union of `SHARPIT_PROFILE_VARS`; `development` added to enabled | no profiles in Python |
| DevTools on classpath | argv-based dev-server signal; programmatic reload not detected | no DevTools; safe default |
| cross-site check on writes only | on every method | host-wide CORS middleware in Python |
| forwarded headers ignored (raw socket peer) | forwarded headers present → untrusted | ASGI servers rewrite the peer |
| JPA eager collection mappings reviewed at HIGH | DB-SQLA-001 reports SQLAlchemy collections using joined loading (`lazy="joined"` or `lazy=False`) at MEDIUM | `selectin`, `subquery` and `immediate` load in separate statements without multiplying rows; MEDIUM findings do not fail a default `fail_on="HIGH"` assessment |
| XSRF cookie priming | dropped | Spring Security only |
| `defaultValue` unmasked | masked | Python defaults come from code |
| `platform` spring-boot/quarkus | `fastapi` | framework |
| `javaVersion`, `javaVendor`, `webApplicationType` | same keys, Python values, `ASGI` | keep contract keys |
| property sources, config metadata | settings instances, environ, getenv scan | no single Environment |
| beans, application context | dependency providers, middleware, lifespan | no IoC container |
| Maven coordinates, messages | `pypi` group, normalised names, PyPI wording | ecosystem |
| config overrides, health, profile diff | deferred | MVP scope |
| SQLite statement `id` | opaque HMAC-SHA256 using a private key in `state_dir`; optional `SHARPIT_IDENTITY_KEY` shares identities across machines | preserves grouping without exposing guessed SQL shapes; differs from BootUI's lower-cased SQL id |
If `identity.key` was already committed, remove it from Git manually; `.gitignore` does not untrack it.
| MCP `vulnerabilities_scan` | CLI endpoint only | MCP read-only goal |
| `bootui update`, `bootui ci`, `bootui docs` | omitted; sharpit provides a single-query CLI and pytest gates | `update` performs network self-updates, `ci` runs multi-step orchestration (assess, attach, check), and `docs` serves offline JVM documentation; sharpit stays a single-query tool client |
| BootUI CLI update check on invocation | no update check; connects directly to target API only | safety model: the CLI makes no outbound network requests (AGENTS.md safety rule 6) |
| picocli CLI framework | `argparse` from the Python standard library | standard library only for `sharpit.cli` (AGENTS.md architecture rules 2 and 4); no extra runtime dependencies |
| `--token` CLI option as default bearer token pattern | `--token` supported, but `SHARPIT_TOKEN` recommended in documentation | command-line arguments are visible in host process listings (`ps`, Task Manager) to other users on the host, whereas environment variables are process-private |
| BootUI tool catalog (no Python-specific tools) | 9 sharpit-only command paths: `db alembic` (`get_alembic_migrations`), `data repositories` (`get_data_repositories`), `sqlalchemy-statistics list` (`get_sqlalchemy_statistics`), `sqlalchemy-statistics enable` (`enable_sqlalchemy_statistics`), `fastapi-security` (`get_fastapi_security`), `fastapi report` (`get_fastapi_report`), `fastapi violations` (`get_fastapi_rule_violations`), `fastapi scan` (`fastapi_scan`), `sql-trace insights` (`get_sql_trace_insights`) | Python/FastAPI- and SQLAlchemy-specific tools that have no BootUI counterpart; command paths follow consistent noun-verb naming without colliding with built-in commands |
| BootUI composes base-path segments from framework-specific settings | FastAPI `AppInfo.base_path` reads the application's ASGI `root_path`, normalizes it, and emits an empty string at the root | FastAPI provides one effective ASGI prefix rather than Spring or Quarkus setting segments |
| BootUI's HTTP Probe route picker filters route rows, supports keyboard selection and applies route media types | Svelte uses a keyboard-accessible combobox backed by `mappings/flat?q=&limit=50`; selecting a row applies its composed base path, method and media headers, with an empty JSON body when needed | Keep the picker in the existing Svelte component; route-template parameters remain editable in the path field |
| BootUI request-profile description mentions journal authorization evidence | The description is ported; authorization evidence remains unavailable until sharpit has the journal source in lane B4 | Tool wording follows the 2.5.0 catalogue while the source gap stays recorded in the A2 matrix |
| `.bootui/boot-ui.yml` | `.sharpit/sharpit.yml`, created lazily | name |
| Vue UI | Svelte UI, same contract | owner wants a new look |
| validation errors → host 500 | `400 {"error"}` | contract ambiguity #1 |
| Docker Desktop `gateway.docker.internal` DNS lookup for gateway trust | route-table gateway only, no DNS | no network or DNS at request time |
| bare `{path}` handled by the host router (Spring) | guarded `SharpitMount` also matches bare `{path}` | a Starlette `Mount` never receives it |
| `pydantic-settings` custom `settings_customise_sources` | source shown as `settings (<Class>)` | provenance cannot be inferred |
| Host-only Origin check on writes | full origin (scheme+host+port) compared on every API path | stricter against cross-port and cross-scheme requests; a TLS-terminating proxy must run `uvicorn --proxy-headers` or same-origin writes are refused |
| No per-endpoint body caps | per-endpoint caps answer `413 {"error":"Request payload exceeds limit"}` | bounded memory for a console on a dev machine; oversized payloads are refused |
| Forwarded-header 403 generic text | 403 text names `SHARPIT_TRUSTED_PROXIES` and `SHARPIT_ALLOW_NON_LOCALHOST` | the user can fix it without reading source |
| `BOOTUI_ENABLED` boolean | `SHARPIT_ENABLED` accepts 1/0/true/false/yes/no/on/off, case-insensitive; `ON` overrides a disabled profile and adds a warning | env var ergonomics; a loud opt-in instead of silent profile precedence |
| Vulnerabilities `scannedAt` always a timestamp | `scannedAt` is `null` before the first scan | no scan has happened; no invented time |
| BootUI 2.5.0 vulnerability scan and advisory interpretation | `SHARPIT_VULNERABILITIES_SCAN_TIMEOUT` bounds the scan, with `PARTIAL` on deadline; PyPI aliases prioritize CVE/GHSA and include upstream identifiers | PyPI has no Maven archive names, package URLs, Code Inventory reach, or advisory symbols; urllib socket timeouts cannot stop a trickling response mid-read (A5 matrix fragment) |
| Beans carry no `overriddenBy` key | provider `overridden_by` is appended to `resource` as `(overridden by X)` | keeps the bean DTO keys; the override is still visible |
| URL userinfo masked only with a non-empty user | any URL with userinfo is masked, including an empty user (`scheme://:x@host`) | fail closed; an odd non-secret `://:x@` URL is masked too |
| FULL exposure shows raw values | FULL keeps the `SecretStr` placeholder `**********` and shows plain-`str` defaults | Pydantic `SecretStr` cannot be unwrapped safely; FULL is an explicit opt-in |
| Config suggestions unfiltered | suggestions are filtered by `q` (relaxed name or description) | contract §3 is silent; fewer, relevant hits while searching |
| MCP `prompts/list = []` (spec §9) | BootUI's 3 prompt names and 5 conformance fragments kept, rewritten for sharpit's tools and Python | the conformance tests need them; wording follows the Python port |
| Localhost grant survives forwarded headers | a forwarded header voids the localhost grant unless a trusted proxy is configured | uvicorn `FORWARDED_ALLOW_IPS=*` rewrites the peer; a local reverse proxy that adds `X-Forwarded-For` needs a token |
| A trusted-proxies peer needs no token (`ApiAuthenticationFilterTests.sourcesTrustedViaTrustedProxiesDoNotRequireAuthentication`) | a trusted-proxies peer is admitted past the source check but must present the token | the ASGI server may have rewritten the peer from `X-Forwarded-For` (`--forwarded-allow-ips='*'`), so a spoofed header could land inside the range |
| Vue UI look and feel (Svelte row above) | the UI is a new design (DESIGN.md), not a restyle of BootUI's | owner wants a new look; behaviour follows the contract |
| Spring MVC, WebFlux and Quarkus adapters | FastAPI is the only adapter in the MVP | scope; the engine is framework-neutral behind the `spi` |
| Panel copy says "beans" | panel copy says "providers"; ids and keys (`beans`) are unchanged | no IoC container in Python; the contract stays stable |
| OSV and EPSS base URIs resolved with an absolute path (`URI.resolve("/v1/querybatch")` drops the base path) | the base URI's path is kept (`https://mirror/osv` + `v1/querybatch`) | a mirror or proxy under a path prefix works |
| `activation.localhostOnly` = `!allow-non-localhost` | `localhostOnly` is false whenever remote access is configured: `allow_non_localhost`, `trusted_proxies` or container gateway trust | the Overview's "This machine only" must not show while proxies or the gateway are admitted; the key is unchanged |
| `bootui.path` taken as configured | `path="/"` and a trailing slash are refused with `ValueError` at install | `/` would mount over every host route even while inactive; a trailing slash produced `/sharpit//api` |
| sharpit's own token follows the exposure policy | sharpit's own token value is masked under every exposure except `METADATA_ONLY` (which shows no values), even with `mask_secrets=false` or `FULL` | the token grants the whole console; an MCP client would pass it to an LLM provider |
| The panel stores statement and error raw | the panel shows literal-free text and scans error text | a panel value is an output; fail closed |
| No masker on statements | relaxed masker passes on statements | a statement's `password=` name beside a value still masks; literals are already gone, so no value's end is guessed |
| MCP modern protocol revision `2026-07-28` | status advertises BootUI's list, but requests negotiate only `2025-06-18`; a valid modern request carrying `_meta` is refused with `-32600` where BootUI 2.3.0 serves it, until sharpit builds the modern era | sharpit has not built modern request metadata handling |
| `"..."` is a quoted identifier | `"..."` is a literal in a value position (0.4.0) | MySQL reads it as a string |
| `.5`, `0x...`, `0b...`, `0o...`, `1_000` shown by the normalizer | literals in every mode | BootUI hardens them only in the journal; sharpit's hot path shows the normalizer's text |
| No masker runs on a statement | relaxed passes on statements: the passes without the two that mask to the end of a line, so `password=****** WHERE id=?` keeps its clauses; text on a statement surface is a statement whatever its first word (the surface says), and the raw text's secret spans, each with its joined tail, are hidden before the emit | sharpit shows statement text, so a secret in code must be hidden; with the literals gone a value's end is no guess in a statement |
| A digit after a name character and a `.` is part of the name | after a word, a `.` is copied and a digit run after it is a literal, in every mode (r8): `THEN.?`, `t.?`; `t.1col` shows as `t.?col`; a `.` after that run stays apart, so `rv.1.$$` is a name on MySQL (r9); on MySQL what follows `@` is one token, `[w.$]*`, a user variable or a host, and a number in it hides all of it, `@1.5.$$` gives `?`, `@a.b` stays (r10) | a keyword is a word, `SELECT.1234567` returns the fraction on PostgreSQL and SQLite, and no keyword list is complete; a name's spelling costs less than a value |
| A `/*!` comment is not read | it cuts at the first quote: `/*!` (and MariaDB's `/*M!`) in a statement holding a quote, on the MySQL family | MySQL runs `/*!` and ends it past the first `*/` |
| A cut stops at the first quote | at the first `'`, `"`, `` ` `` or dollar quote, one constant, and a `#` counts with any of them after it (r7, r6 added the backtick) | with a backtick as the only opener nothing stopped the statement, and a number in a `/*!` comment or past a tight `--` showed (r6); a nested comment or a lone CR flips the state before a dollar quote, and `AS # $$` and `/*! AS $$ */` are bodies MySQL stores (r7) |
| A `$` after an identifier character opens nothing | also after a number; in MySQL mode also after `.` or `@`, a tag may start with a digit there and the closing match does not step back (r7, r6 said a `$` opens nothing on MySQL) | `1$a$` is a name on MySQL and an error elsewhere; MySQL 8.4 takes a dollar quote as a routine body, `$1$` included, and stores it, though `SELECT` refuses one; `t.$$` is a name on MySQL and 0.4.0 hid `x.$$SECRET$$` |
| MySQL mode reads a dollar quote where a token starts, as MySQL 8.4 does | `MYSQL_FAMILY` reads with the MySQL 8.4 and MariaDB rule sets. Text holding a `$` or a `\` is read again with MariaDB's, and text holding a `\` also under `NO_BACKSLASH_ESCAPES` and `ANSI_QUOTES`; the statement stops at the first run any two place apart, and the head that shows is read again, as a run that swallowed the rest hides that the rest parts. The backslash, bracket, `/*!`, `/*M!` and TiDB `/*T!` cuts run whatever that test says. An ORM statement pays one read. `mysql`, `mariadb` and forks that report as them, TiDB included, take this family; no fork's lexer was read, which is why `/*T!` is a cut. This replaces the reading of a dollar quote as MySQL 8.4's | MariaDB 12.3.3 and MySQL 8.0.44 have no dollar quote: `$$` is a name there, so `SELECT $$, 'a $$ SECRET ' FROM (SELECT 1 AS $$) t` returned the value and the 8.4 reading showed it. MariaDB also executes `/*M!`, unlike MySQL, and TiDB's `/*T!` is conservatively cut. No version lookup is needed. Live confirmation of these session readings remains with the reviewer. |
| Digits then `$` open nothing on MySQL | integers only: a number with a point or an exponent ends its token, so a `$` after it opens a dollar quote on 8.4 and the family stops there | `1$a$` is a name, `1.5$$` is `1.5` and a dollar quote (sql_lex.cc:1682-1728, 1805-1828); 0.5.0's fuzz on a port of the lexers showed values here |
| A number's end on MySQL | `1.5e` with no digit after it stops the statement, and so does a signed exponent with a name character after it | MySQL reads the byte after a bad exponent and drops it, a quote too (sql_lex.cc:1809-1817); after a name `5e+0x7` is `5e`, `+`, `0x7`, and which one it is takes the whole chain to tell |
| `.digits` after a word on MySQL | digits that run on into a name character keep their place in the name (`t.1col`); all digits stay hidden (`t.123`) | MySQL reads all of it as a name (sql_lex.cc:1611-1612), so a `?` in it is a mask inside a name. All digits stay hidden as `THEN.5` does, which hides more than the server's reading |
| `\` outside a string | a token with the next byte on MariaDB, so the family stops where that parts the reads | `\N1` and `\'` are read so (charset.c:95, sql_lex.cc:2091-2096); the study's "no state effect" holds for `\N` alone |
| A `"...":` on MySQL | stops the statement at the run | the scan hides the key, so the masker's last pass cannot see the value it keys; no MySQL statement holds this shape |
| Ambiguity check in the journal only, triggers anywhere | ambiguity cut in the scan, a trigger inside a literal is text; the nested and backslash checks also run on MySQL (D7) | `normalize` is the hot path, and `color='#fff'` merged fingerprints in the journal's form |
| `[...]` is an identifier run to `]` | a non-subscript `[...]` is read inside (`e6a07c8`), and any `[` whose body, up to the next `[` or `]`, leaves a literal, comment, name or dollar quote open stops the statement at its first opener (r6, was an odd count per quote type); a body holding a word led by a digit is no identifier and is read inside (r7) | a value in brackets must be scanned, and `a [CASE WHEN TRUE THEN 1234567 END]` is one on PostgreSQL; `[it's]` read inside and `['a]', 'x']` read whole each show a value; on SQLite `a[it's]` is an alias, so a subscript position proves nothing; `[$$]`, `[-- ]`, `[/*]` and crossing quotes flip the state with even counts |
| No driver-line rule | the driver line's first-to-last-quote rule | a driver line echoes values |
| `SqlStatementNormalizer` reads `Character.isWhitespace` characters as whitespace (`SqlStatementNormalizer.java:200`); of the 19 non-ASCII characters `str.isspace` accepts, 15 are whitespace there and U+0085, U+00A0, U+2007 and U+202F are not | whitespace is ASCII (`_SPACE`): a Unicode space is a name character (0.4.0 used `str.isspace`) | MySQL, PostgreSQL, MariaDB and SQLite read it as a name character; candidate for upstream only after measurement, and the owner sees it first |
| The recorder stores the normalised statement | the recorder's statement takes the masker pass too, so a sensitive key's placeholder reads `password = ******`, and `id` is the lower-cased masked text | a secret in code position is no literal, so the scan keeps it; `id` equals `lower(sql)` as before on a statement with no secret |
| `mysql-live` Maven profile, `-Dbootui.mysql.image`, `check-mysql-live-tests.py` reading Surefire reports by class name | `--live`, `SHARPIT_LIVE_IMAGE_<KEY>`, `SHARPIT_LIVE_<KEY>_URL`, `scripts/ci/check_live_tests.py` reading one pytest JUnit file by test function name | pytest has no profile or class suites; a server already running (the portable ones, Docker not answering here) is named by URL; the CI `live` job is Linux only because GitHub's Windows runners cannot run Linux containers |
| The panel stores an error raw | an error renders by region, each with one owner: frames with code lines' quotes hidden, the first driver line, the `[SQL: ` block as a statement, `[parameters: ******]` to the last docs link, and a trailer; every other driver line is dropped | a driver's `DETAIL:`, `LINE n:`, `HINT:` and `CONTEXT:` lines echo values, and one string shared by three rewriters is what leaked |
| Where a block ends is not read | the closer is the first `]` outside a literal at bracket depth 0, in the scanned range, that ends the text or comes before `[parameters: `, `(Background on `, `[SQL parameters hidden` or `[SQL: `; a statement that reads two ways has none; a block starts at a line start; a mid-line `[SQL: ` hides the rest of its line; a second block gives `[SQL: ******]` | a value can hold each of those strings, and a wrong guess shows a literal |
| A `sqlalchemy.engine` log line is stored as logged | it is a statement and reads like one, with the application's family, or is hidden as `UNSUPPORTED`; nothing past SQLAlchemy's `... N characters truncated ...` is read | such a record shows `UPDATE t SET note='x'`, and that cut can take a quote and flip the rest |
| `lastErrorMessage` is shown as read | the driver-line rule, as for the PostgreSQL and MySQL collectors' own errors (`known=True`) | it names the row: `Duplicate entry 'x' for key 'u.name'` |
| MySQL's tuple is a message | `(1062, "...")` is opened first, so the driver-line rule runs inside it, and MySQL mode comes from the driver line up to its first quote | `(1062, ?)` loses the message, and a literal holding `pymysql.` must not switch the mode |
| Double-quoted runs read as names in SQL statements, with BootUI's journal hiding double-quoted identifiers | every `"` hides on SQLite, as BootUI's journal does; looser reading elsewhere (PostgreSQL keeps `"` as a name, MySQL family as a string unless `ANSI_QUOTES`) | on SQLite, `tokenize.c` scans `"` as `TK_ID`, but SQLite's resolver falls back to string literals when no column matches; sharpit hides every `"` on SQLite to fail closed against secrets in string fallbacks (A1/D6) |
| BootUI generic scanner on PostgreSQL | PostgreSQL reads exact rules (`scan.l`): nested `/*` comments count depth, `--` ends at `\r` or `\n`, `[` and `` ` `` and `#` are operators, a `$` opens a dollar quote only at the start of the text or after ASCII whitespace or punctuation and any other run that could open one cuts (`1$$`, `$1$$`, `é$$`), `\` escapes in `'...'` only after `E` (**Proposed:** keep the cut for `standard_conforming_strings=off`), `"` is a name unless in value position, and `query_text`, which BootUI keeps as-is, hides a `"` run no name is spelled like (spec A1) | BootUI's generic rules over-cut or mis-parse PostgreSQL syntax (predict F4 item c); exact server rules verified against `scan.l` keep statements readable without leaking secrets |
| BootUI generic scanner on SQLite | SQLite reads `tokenize.c`'s rules, and a variable opener (`$`, `@`, `:`, `#`) reads as one only at the start of the text or after ASCII whitespace or punctuation, in the source; any other character before it, a suffix left open, or a quote in a suffix, stops the statement there (`x$a` gives `x ?`, `$a('x')` gives `?`) | `$` continues a name in SQLite and a BOM or a non-ASCII space is a name character, so `x\ufeff$a(')x,')` is a name holding a quote; the same ruling as PostgreSQL's: this context is not read exactly, and what reads two ways is hidden. `SELECT :a, @b, $c` stays readable |
| BootUI generic scanner reads `#` as an operator | with no family known, or a conflict between families, the statement is hidden whole (`UNSUPPORTED`); a known family reads `#` by its own rules: a comment on MySQL, an operator on PostgreSQL, a variable on SQLite | `SELECT 1 # password hunter2` showed the comment on a statement whose family was in conflict; generic mode went with `UNSUPPORTED` hiding (Task 29) |
| A `#` comment is masked like the rest of the statement | on the MySQL family a `#` comment is dropped with the other comments (`SELECT 1 # note` gives `SELECT ?`); on PostgreSQL and SQLite `#` is not a comment, so the words after it are shown and only its literals are masked (`SELECT 1 # x 'abc'` gives `SELECT ? # x ?`) | each family reads `#` as its server does (architecture Task 29); a word written after `#` on PostgreSQL or SQLite is statement text, not a value, the same as any other unquoted word |
| A statement of any database is shown with a cut | a statement whose database sharpit has no rules for (`UNSUPPORTED`: no proof and no single family, a conflict, or an unmapped name) is `[statement hidden: unsupported database]`, at every exposure, `FULL` included, and capture on does not lift it; `METADATA_ONLY` shows nothing; the event keeps its class, code, duration and count, and it has no identity, so it is never grouped, an N+1 finding, a baseline or a dismissal | owner, 2026-11-05: text that cannot be read properly is not presented; owner, 2026-11-07 (item 7): hidden at every exposure, capture on or off. Stricter than BootUI, which renders it with a cut |
| `mssql` and `oracle` statements are shown | hidden as `UNSUPPORTED` | no server source was read for either, so no rules are verified; BootUI shows them through its generic scanner |
| A driver error of any database shows its driver line | an `UNSUPPORTED` driver error renders as a classified one: a leading `(module.Class)` that the secret passes leave whole, a structured code read from the exception's fields (never from text), the marker in place of the `[SQL: ...]` block, and `[parameters: ******]` when values were bound; the driver's free text never shows | owner, 2026-11-07 (item 8): `The duplicate key value is (SECRET).` showed through `_driver_line`, which hides only quoted text |
| A database exception shows its driver message | a classified exception shows its driver class, a structured code (`args[0]` an exact `int`, else an exact `sqlstate`, `pgcode` or `sqlite_errorname` string of its code's shape), its statement and the constant parameters region; the driver's text never | owner, 2026-11-07 (Task 27): a value can shape the driver's text, and its structured fields cannot be shaped by one |
| Capture on warns in the SQL trace report only | capture on (`SHARPIT_SQL_TRACE_CAPTURE_PARAMETERS=true`, any exposure but `METADATA_ONLY`) adds an activation-status warning that inline literals and error text show unmasked, as `FULL`'s does | owner, 2026-11-07 (item 7): capture on prints the raw statement and error text, and nothing at install said so |
| A span's statement shows its inline literals when capture is on (sharpit 0.4.0, base `523eb1e5` `traces.py:127`) | a trace span's `db.statement` hides inline literals at every exposure, capture on or off; capture on shows only the bound-value attributes (`db.statement.parameters`, `db.query.parameter.*`). SQL Trace and error text still show literals under capture, as the install warning says | fail closed (`0db8f7b2`): a span statement is read with its family's rules (`statement_text`), which never reads the capture flag, so a span never shows a statement's raw text. Pinned by `test_capture_parameters_does_not_show_inline_sql_literals` |
| A MySQL driver named on the driver line is read as MySQL | a MySQL driver named on the driver line with a proof that is not MySQL's is a conflict, and the `[SQL: ...]` block hides; the name never chooses a reading. **Owner's word pending:** stricter than spec section 6, which lets driver text only mark regions | Task 28: removing the name showed secrets on 8 no-proof MySQL surfaces; a name can only hide, so a value naming a driver can cost text but never show it |
| Free text on a statement surface is the journal's text | text a statement surface receives is read as SQL, with its family's rules: free text placed there (an app-written span attribute, an executed string that is not SQL) shows its words, and only the masker's key and token passes hide values in it; free text on the log and exception surfaces is read as text, and a dotted name that ends in a secret header (`request.Cookie:`) is that header | owner ruling 2026-11-08: text an application writes as a statement is read as SQL (Task 29); the verb-branch rows read the log and exception surfaces, where such text arrives |
| A driver error's text is read as BootUI's journal reads it | four text-only shapes keep an unquoted driver value visible: a SQLite `ATTACH` path and a trigger's `RAISE` message on a driver line with no quote, a chain line a value planted on the driver line, and a docs-link line a value planted in a `StatementError` with no link of its own; their rows are `xfail(strict=True)` in `tests/masking/test_error_regions.py`, so a fix that closes one fails loudly until the mark goes | owner ruling 2026-11-08: a text-only surface has nothing to route an unquoted driver value on; a stated limit, not a gate |
| `KeywordPatternMasker`'s names, matched as substrings | `pass` and `pw` are secret names too, as a whole name segment only (`pass`, `DB_PASS`, `pw`, `user_pw`; never `bypass`, `passenger`, `PWM`, `upward`); `pwd` and `passwd` stay substrings | owner ruling 2026-11-08: `WHERE pw = hunter2` showed its value; a segment rule keeps `compass` and `passenger` readable |
| BootUI's MCP unavailable-tool error carries `data` {tool, panel, reason} (`McpDispatcher.unavailableTool`) | sharpit's answers the same code and message ("Tool not available in this application: <tool>. Its <Panel> panel is unavailable: <reason>") with no `data` member: sharpit's `RpcError` has no data field. Known gap of the W6 floor | W6-S2, 2026-11-11: adding `data` touches every protocol error path; the message already names tool, panel and reason |
| `SqlTraceEntryDto.requestPhase` is `FILTERS`, `HANDLER`, `RESPONSE` or null (request phases from `RequestPhases`) | sharpit records no request phase (null inside a request), and labels a statement run outside a request `STARTUP` or `SHUTDOWN` while sharpit's lifespan wrapper observes the host's lifespan starting up or shutting down; with no observed lifespan, or after startup, it stays null (unknown) | ruling (h), W9 task 4: startup SQL is the one place sharpit can say where a statement ran without request phases; a label without an observed lifespan would be a guess |
| Pentesting sends a GET then an OPTIONS to the loopback listener over HTTP | the scan calls the FastAPI app passed to `install()` in process, without a socket, with the same fixed requests, literal loopback Host, 8 KiB body and header-retention limits and a 2-second budget per request on cooperative async work; listener-added headers, TLS, outer ASGI wrappers and lifespan work are unobservable, so dependent checks are reported incomplete, never clean; an AnyIO threadpool handler may outlive its timeout and the single-flight release, and synchronous loop blocking delays timeout delivery; the elapsed scan time is not a hard bound | the Python console opens no sockets; transport limits in `docs/reference/matrix-updates/0.8.0-a10.tsv` |
| Pentesting evaluates the CORS preflight on a loopback HTTP response | the CORS checks (PT-A05-007, PT-A05-008, PT-A05-023, PT-A05-065, PT-A05-073) read the in-process app's response to BootUI's fixed preflight and its GET probe; a failed or header-truncated preflight raises PT-A05-069 and makes the dependent rules indeterminate, a required header that could not be retained withholds its rule with a stated gap, host-echoed fragments of the evidence are masked, and the A02 coverage follows BootUI's precedence; cookie and session checks stay pending | no socket, and secrets are masked before any output; rows in `docs/reference/matrix-updates/0.8.0-a11.tsv` |
| Pentesting evaluates cookie flags on the loopback response and reads Spring session properties | the cookie checks (PT-A02-001, PT-A02-002, PT-A02-003, PT-A02-007, PT-A02-008, PT-A05-005, PT-A05-064) read a value-free observation of the in-process GET's Set-Cookie headers (names and flags, never a value; a name that is a value or a secret reads `(unnamed)` or `(redacted)`), PT-A02-008 rebuilds its evidence from the recognised Cache-Control directives, and the two session checks (PT-A02-004, PT-A02-006) read the `SessionMiddleware` keyword options from the static security facts, read once per completed scan after the probe, with BootUI's configuration gap when the facts are unreadable; cookie names and mount paths are masked and cut like every host-echoed fragment, and the Capture panel shows the probe exchange like any exchange of the host (`FULL` shows its cookie); rows in `docs/reference/matrix-updates/0.8.0-a12.tsv` |
| Pentesting evaluates Spring mappings and `server.forward-headers-strategy` | PT-A05-041 reports the route paths of FastAPI's own OpenAPI, Swagger UI and ReDoc handlers (matched by module and qualified name, not by configured URL) and PT-A05-044 reports uvicorn's `ProxyHeadersMiddleware` on the root stack and on mounted stacks, both from attribute reads of the route table and the shared security facts, read once per completed scan after the probe; unreadable, unrecognised or truncated route evidence is BootUI's endpoint gap and unavailable facts, a non-FastAPI host or a wrapped mount is BootUI's configuration gap, each making the scan partial; route and mount paths are masked and cut like every host-echoed fragment; the other BootUI framework-metadata checks are recorded as not applicable by id (Actuator, H2, Spring Security, JVM), adapted to the security advisor (PT-A07-006) or owned by the cookie lane; the report says the evidence is registered routes and middleware, not authorization or reachability, and that non-Starlette mounts, a host's own documentation handler and server-level forwarded-header flags are not recognised | the Python console opens no sockets and the scan stays read-only on the host; rows in `docs/reference/matrix-updates/0.8.0-a13.tsv` |
| `pentest_scan` returns BootUI's compact summary over MCP and CLI | the MCP and CLI tools submit the scan to the host loop and wait at most 5 seconds, answering 504 on expiry while the coroutine keeps its single-flight acquisition until it finishes; the route returns the full report | a worker thread cannot own an async probe; the wait bound keeps a stalled loop from hanging the tool thread |
| BootUI HTTP Probe and security headers | opt-in pytest observation of existing in-process test requests with explicit response expectations | BootUI's HTTP Probe sends an explicit loopback request and its security-header filter applies runtime headers; neither provides passive per-test observation or a configured endpoint expectation contract. sharpit generates no probe requests and infers no authorization policy |

## 15. Coordinator's calls (owner to check)

1. "REA" = REA tool for runtime evidence + Replica for process.
2. Deps: starlette + packaging only; MCP on the contract, no SDK; own `.env` parser.
3. Profiles: union of `SHARPIT_PROFILE_VARS`; `development` enabled by default; env beats kwargs.
4. Dev signal is argv-only; programmatic `reload=True` needs a profile.
5. Cross-site rejection on all methods; forwarded headers make a source untrusted.
6. MCP strictly read-only; CLI client deferred.
7. getenv scan on by default for the caller's package, lazy.
8. Svelte 5 + Vite UI.
