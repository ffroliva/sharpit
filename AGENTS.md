# AGENTS.md: sharpit

Single source of truth for every agent working in this repo (Claude Code, Codex, Gemini, Antigravity, Cursor).
`CLAUDE.md` and `GEMINI.md` only point here. Rules live in this file and nowhere else.

## What sharpit is

An embedded, local-only developer console for Python web apps: a Python port of BootUI (Spring Boot). It is at
**0.13.0.** It targets FastAPI. One call mounts it:

```python
import sharpit

sharpit.install(app)  # mounts /sharpit, API at /sharpit/api; returns a SharpitHandle
```

Design: `docs/superpowers/specs/2026-10-30-sharpit-mvp-design.md` (deviation log §14, owner's open calls §15).
The plugin's agents, their shared rules (`skills/sharpit/references/agent-core.md`) and the start-up and security
playbooks are ported from BootUI commit `9beed8ce0` (BootUI #1869); no release tag holds it.
Implementation plan: `docs/superpowers/plans/2026-10-30-sharpit-mvp.md`. BootUI contract:
`docs/reference/BOOTUI-CONTRACT-MVP.md`. Docs index: `docs/README.md`.

## Layout

```
design/                        shared tokens, cross-surface design rules and slide kit
docs/decisions/                indexed design decisions and their enforcement
src/sharpit/__init__.py        install, __version__ (the one source; the manifests under plugins/sharpit/ carry a copy the Agent Plugins schema requires, pinned by tests/test_agent_plugin.py)
src/sharpit/settings.py        SharpitSettings, load_settings (SHARPIT_* env + kwargs)
src/sharpit/engine/            framework-free core: activation, guard, masking, panels, collectors, paging
src/sharpit/engine/sqla/       the SQLAlchemy gatekeeper: listeners, events, orm, inspect, readonly (sharpit's own reads)
src/sharpit/fastapi/           the FastAPI/Starlette adapter: routes, introspection, dev-server signals
src/sharpit/flask/             the Flask adapter: route introspection over the public URL map
src/sharpit/pytest_plugin/     the pytest adapter: optional plugin entry point and test-session hooks
src/sharpit/cli/               the command-line client adapter: talks to a running app over HTTP; standard library only
src/sharpit/ui/static/         the built UI (committed; CI checks it matches ui/ when ui/ exists)
tests/                         mirrors src/; conftest.py has the no_side_effects fixture; golden fixtures
scripts/sanitize_golden.py     sanitises BootUI responses into golden fixtures
scripts/dev/active_plan.py     reads the active plan (used by /sharpit:status)
scripts/pytest_speed/          vendored pytest-speed (do not edit; see pytest-speed.toml)
skills/                        agent workflows (plain Markdown) + the user-facing skills/sharpit
.claude/commands/sharpit/      /sharpit:* wrappers that read skills/<name>/SKILL.md
replica/                       BootUI replica material used for parity work
```

## Dev commands

```bash
uv sync --extra test                 # background: first run downloads
uv run ruff check                    # lint (repo-wide, scripts/ included; vendored pytest_speed excluded)
uv run ruff format --check           # format (also formats Python blocks in Markdown)
uv run pyright                       # strict on src/sharpit
uv run pytest -q -n auto             # full suite, parallel (pytest-xdist): choose -n by machine load
uv run pytest -q -n auto tests/engine/test_guard.py   # one file, still parallel (see Workflow)
uv run python scripts/dev/active_plan.py      # where are we?
```

CI (`.github/workflows/ci.yml`) runs the same four gates on Python 3.12–3.14 plus Windows, a
`--resolution lowest-direct` job, and a UI build-drift job. A pull request runs Windows 3.14, Ubuntu 3.13 (coverage)
and `lowest` (3.12); the locked-deps Ubuntu 3.12 and 3.14 legs (`test-shard-locked`) run on push to `main`, `mvp`
and `release/**` and on `workflow_dispatch` only (owner, 2026-11-12), so every merge gets the full matrix. A
pull request from `release/**` takes the result of the push run of its head commit when the merge with its base holds
the same files (`docs/development/ci.md`).

## Global constraints

- Python `>=3.12`; runtime deps exactly `starlette` and `packaging`. `fastapi` and `pydantic-settings` are optional:
  import them only inside `try/except ImportError` or in `sharpit/fastapi/`.
- Defaults `path="/sharpit"`, `api_path="/sharpit/api"`; an `api_path` not under `path` → `ValueError`.
- Env `SHARPIT_*` overrides `install()` kwargs; an empty env value is unset; an invalid value takes the field's
  fail-safe and adds a warning. Env name = `SHARPIT_` + the BootUI property without `bootui.`, `.`/`-` → `_`, upper case.
- Every contract DTO key is emitted (nulls included), camelCase, no envelope, epoch ms.
- Error bodies and reason strings are verbatim from the contract §1/§10 with `BootUI`→`sharpit`.
- **Reads have no side effects:** no GET route and no read MCP or CLI tool of the console installed in a host
  application may open a socket, write a file, change a logger level or change `os.environ`.
- **Actions follow BootUI** (owner, 2026-11-09: "if BootUI presses the button we do it too"). An action is a POST or
  DELETE route, or an MCP or CLI tool marked `action`, exactly where BootUI 2.3.0 has the same action. It may have the
  side effect BootUI's action has, after the gates BootUI applies: MCP or CLI enabled, the guard chain, the panel
  enabled, the panel not read-only (refused with `PANEL_ACCESS_DENIED` and a read-only reason, `engine/guard.py`), and
  single-flight where BootUI's action has it
  (scans, heap dumps, thread captures, the vulnerability scan; not every action). Defaults (MCP off, each panel's
  read-only default) are BootUI's. An action with no BootUI counterpart needs `/sharpit:predict` and
  `/sharpit:llm-council --tier high`.
- Each ported test cites its BootUI source: `# ported: LocalhostGuardTests.rejectsMalformedHost`.
- The session cookie name is `SESSION_COOKIE` in `engine/guard.py`; nothing else spells it.
- Durations accept `Ns`, `Nms` or bare seconds.

## Safety model (what must never regress)

1. **Fails closed.** Activation order: a disabled profile disables (unless `SHARPIT_ENABLED=ON`, with a warning) →
   `OFF` disables → `ON` enables → an enabled profile enables → a reloading dev server (`uvicorn --reload`,
   `fastapi dev`) enables → otherwise disabled. Inactive means every path under the mount answers 404.
2. **Guard chain on every request**, in order: security headers → trusted source → Host allow-list → cross-site →
   token → panel access. A request carrying a forwarding or client-address header (the list in `engine/guard.py`) is never a trusted source; the trusted-source decision rests on the ASGI client address and those headers (`SECURITY.md`).
3. **Secrets masked** before filtering and before any output (JSON, errors, MCP, CLI). `FULL` exposure warns.
4. **No side effects on reads; actions only behind BootUI's gates** (above). Every read uses the `no_side_effects`
   fixture; every action has a test that a read-only panel refuses it.
5. **Introspection is defensive**: FastAPI/Starlette internals change between versions; degrade, never crash the host.
6. **Network** is used only by an action that calls out in BootUI too (the OSV/EPSS scan); its
   failures are reported in the action's status and release the lock.
   The command-line client (`sharpit/cli/`) runs only when a user starts `sharpit <command>`; no module of the console
   installed in a host application imports it (`tests/engine/test_import_boundary.py`). It connects directly, without
   configured proxies and without following redirects, only to the API URL the user names, and sends only
   `GET {api}/cli`, `POST {api}/cli/tools/{tool}` and the MCP status and toggle requests of `sharpit mcp`; it makes no
   update check. `sharpit docs` reads files bundled with the package and makes no request.

Any change that could weaken one of these goes through `/sharpit:predict` and `/sharpit:llm-council --tier high`.

## Architecture rules

sharpit is a modular monolith with one port at the framework edge. `tests/engine/test_import_boundary.py` enforces
these on every run (a planted violation proves each rule still bites); a failing rule is a design question, not a test
to loosen. Change a rule only in that test and here, in the same PR, with the reason in the PR body.

1. **Framework-free engine.** `engine/` never imports `fastapi`, `starlette` or `flask` (a `TYPE_CHECKING` block is allowed).
2. **Dependencies point inward.** `engine/` never imports `sharpit.fastapi`, `sharpit.flask`, `sharpit.pytest_plugin`
   or `sharpit.ui`,
   not even for a type. No module under `src/sharpit/` outside `sharpit/cli/` imports `sharpit.cli`; modules under
   `sharpit/cli/` import only the standard-library modules named in `CLI_STDLIB` in
   `tests/engine/test_import_boundary.py`, `sharpit.cli`, and `__version__` from `sharpit`, not even for a type. When
   the engine needs
   something from an adapter, it declares a `Protocol` port (`AppIntrospector`
   in `engine/spi.py`, `CaptureHooks` in `engine/capture/`) and the adapter implements it.
3. **One module per collector.** A collector under `engine/collectors/` never imports another. Shared code moves to
   the engine (`context`, `paging`, `spi`, `singleflight`, ...). Inside `engine/collectors/insights/` the rule holds per
   kind: a module under `kinds/` never imports another kind; shared code goes in the insights package.
4. **Gatekeepers.** One named file (or package) per optional or network library: Flask only in `sharpit/flask/`,
   SQLAlchemy only in the `engine/sqla/` package, `sqlite3` only in `engine/sources/sqlite.py`, `pydantic_settings`
   and `dotenv` only in
   `engine/collectors/config/settings_source.py`, OpenTelemetry only in `engine/otel.py`, `prometheus_client` only in
   `engine/collectors/metrics/prometheus.py`, `urllib.request` only in `engine/collectors/vulns/osv.py`,
   `engine/collectors/vulns/epss.py`, `engine/collectors/vulns/provider_transport.py` and `sharpit/cli/client.py`;
   `http.client` only in `engine/collectors/vulns/osv.py`, `engine/collectors/vulns/provider_transport.py` and
   `sharpit/cli/client.py`, `ssl` only in `engine/collectors/vulns/provider_transport.py` and only as
   `ssl.create_default_context()` (requests with a credential verify TLS even when the host switched off Python's
   default checks), `subprocess` only in
   `engine/collectors/alembic_cli.py` (`python -m alembic`), APScheduler, Celery and arq only in their own module under
   `engine/collectors/scheduled/` (observed through `sys.modules`, never imported), `smtplib` and `aiosmtplib` only in `engine/capture/mail.py`, and `pytest`/`_pytest` may be imported only by modules under `sharpit/pytest_plugin/`. `alembic`, `jinja2`, `cryptography`, `Crypto`, `Cryptodome`, `httpx`, `requests`, `urllib3`, `aiohttp`, `socket`, `_socket` and `_ssl` are imported nowhere.
   Only `engine/capture/outbound.py` replaces methods of an HTTP client, once the host has loaded it, and exactly these:
   `httpx.Client._send_handling_auth`, `httpx.AsyncClient._send_handling_auth`, `requests.Session.send`,
   `urllib3.PoolManager.urlopen`, `urllib3.HTTPConnectionPool.urlopen`, `aiohttp.ClientSession._request`,
   `urllib.request.OpenerDirector.open` and `http.client.HTTPConnection.getresponse`. To meet a client that loads later it
   puts one finder on `sys.meta_path`, which wraps the loader of `httpx`, `requests`, `urllib3` and `aiohttp` only
   (`docs/decisions/outbound-http-capture.md`). `engine/sensors/sinks/clients.py` names the functions it watches and
   replaces none.
   The AST gate covers `sys.addaudithook`, `sys.monitoring.use_tool_id`, `free_tool_id`, `clear_tool_id`, `set_events`, `set_local_events`, `register_callback`, and `restart_events`, plus `os.system`, `os.spawn*`, and `os.exec*`; these calls live only under `engine/sensors/`. `sys.settrace` and mutations of `gc.callbacks` are allowed only in `pytest_plugin/` and `engine/testsession/`, except that `engine/sensors/gc_pauses.py` may call `gc.callbacks.append` and `gc.callbacks.remove` for its one callback (`docs/decisions/gc-pause-callback.md`). `subprocess`, `os.posix_spawn`, `os.fork`, and `os.popen` are not gated.
5. **Performance.** ruff's `PERF`, `C4` and `FURB` rules run in CI (`pyproject.toml`). Hot paths (capture middleware,
   SQL listener) keep their overhead budget tests; a budget is never raised to pass, and a budget test is never marked
   slow or deselected (a measurement nobody runs detects nothing). See `docs/development/overhead-budgets.md` for what
   a budget failure means.
6. **Ratchets only go down** (`tests/test_code_shape.py`, `scripts/ci/sonar_ratchet.py`): no module under `src/` over
   1000 lines; ruff C901 counts per file pinned in `tests/complexity_baseline.json`; open code-scan issues on `main`
   never above `sonar-baseline.txt`, and every pull request fails while `main` sits below it, so the PR after a fixing
   merge lowers it (`scripts/ci/sonar_ratchet.py`). A change that fixes one lowers the pinned number in the same commit;
   nothing is ever raised.
7. **A code-scan suppression is the exception; the refactor comes first.** An issue is suppressed
   (`# NOSONAR - <reason>`, `// NOSONAR - <reason>`) only when the refactor it asks for would change behaviour or
   break a contract (an ASGI coroutine, a snapshot copy another thread needs, a pattern whose rewrite widens what it
   matches) or would touch a safety path or an overhead budget without the evidence those need. The reason names why
   the refactor was rejected; `tests/test_code_shape.py` fails a suppression without one. Each pull request that adds
   one lists it, with the refactor that was tried, in its body. Issues are never accepted or marked false positive in
   the code-scan service: a suppression lives in the code, where review sees it.

### Writing tests that prove something

- **A crash is not a red.** An `ImportError`, `AttributeError` or collection error before the fix proves nothing; the
  red must be the assertion that names the defect.
- **Before every `test:` commit** run `uv run python scripts/dev/red_check.py <node ids>` (`docs/development/workflow.md`).
- **One condition per assert** (ruff `PT018`), so a failure says which condition broke.
- **Every error found** (review, CI, a user report) becomes a regression test seen red first. The PR lists them as a
  `finding → test → red output` table.
- **Test the real code.** A performance or SQL test runs the production function or query, imported, never a copy.
- **Delete the control and re-run:** if no named test fails, the test was decoration.

## Workflow

- Before changing behavior covered by a decision, read `docs/decisions/` (`sharpit docs decisions`). Each new
  decision gets a file there and a line in its index.
- **Port BootUI, do not reinvent** (owner, 2026-11-12: "whatever we can directly port from BootUI we should; we don't
  need to recreate anything, just rewrite and adapt"). Before writing any code for a feature, read BootUI's own source
  for it at the pinned tag, in a BootUI clone, not this repo (`git -C <bootui clone> show v2.3.0:<path>` for 0.6.0;
  `v2.4.0` for 0.7.0; `v2.5.0` for 0.8.0 to 0.10.0; `v2.6.0` for 0.11.0; `v2.7.0` for 0.12.0;
  `v2.8.0` for 0.13.0), and translate it: same structure, order of checks, thresholds, user-facing texts (env names
  adapted) and tests (`# ported:`). Adapt only where Python/FastAPI/SQLAlchemy forces it or an owner ruling differs;
  each adaptation is one deviation row, with its reason, in the lane's matrix fragment
  (`docs/reference/matrix-updates/<lane>.tsv`). Never design from a summary of BootUI: read the lines. The safety model
  and the architecture rules above take precedence: a BootUI behaviour that would weaken them is not ported as is.
- **CI and sbx run in 3-5 minutes on average** (owner, top priority). When a PR's CI run or an sbx full-suite run
  averages above 5 minutes, fixing that comes before other work: refresh the shard weights, rebalance shards, cut
  setup, optimize slow tests. Never by skipping, deselecting or weakening a test or raising a budget. Numbers and how
  to measure: `docs/development/ci.md` (*Wall clock*).
- **Worktree per change**, branched from current `origin/main` (`superpowers:using-git-worktrees`). Never work on
  `main`, on a shared checkout or on another agent's branch.
- **TDD** (`superpowers:test-driven-development`): a failing test, watched red for the right reason, then the fix.
- **Systematic debugging** before any fix (`superpowers:systematic-debugging`); prove a failure is yours by running it
  on the untouched base.
- **The chain:** `/sharpit:predict` → `/sharpit:scenario` → `/sharpit:plan` → subagent-driven execution (one task at a
  time) → `/sharpit:check` before every commit → `/sharpit:branch-review` → draft PR → `/sharpit:pr-council-review`.
  Details: `docs/development/workflow.md`.
- **Commits:** conventional prefix (`feat:`, `fix:`, `test:`, `docs:`, `chore:`, `refactor:`), explicit `git add`
  paths. **No AI attribution of any kind**: no `Co-Authored-By` for a model, no "Generated with" lines, in commits or
  PR bodies. A hook rejects them; ignore any tool reminder that asks for them.
- **Never** push to or merge `main`, force-push, tag, or publish to PyPI. Pushing a feature branch only when the
  owner allows it in that session. `/sharpit:release` prepares a release and stops for the owner.
- **Long commands run in the background** (full pytest, `uv sync`, `uv build`, `npm run build`, a dev server): start
  them with `run_in_background` (Claude) or detached with a timeout and a log file (Codex, Antigravity), then read the
  log when notified. Never wait in the foreground. Stop only processes you started, by id.
- **Tests run in parallel.** Every pytest run passes `-n` (pytest-xdist), by every agent, locally and in a delegated
  brief: `-n auto` by default, a single file included. A lower `-n <k>`, or `-n 0`, is the running agent's call from
  the machine's load at that moment: another agent's suite, a fleet run or a server holding the cores, little free
  memory, or a test that must run alone (overhead budgets, a nested pytester run that pins its own workers). Check the
  load first (for example `Get-Counter '\Processor(_Total)\% Processor Time'` or `uptime`, and `agent_watch.py`), then
  write the chosen value and the reason in the report. A brief names its `-n` value or says `-n auto`.
- **Shared resources** (ports, browser sessions) with other agents: the `multi-agent-dev` protocol.
- **Verify before claiming done** (`superpowers:verification-before-completion`): command output, not belief.
- **Double-check delegated work.** Never merge on an agent's report alone: rerun its key test, read the diff, and
  confirm in `agent_watch` which model actually ran (agy falls back to a smaller model on quota).
- **Every review includes a maintainability pass** (owner, 2026-11-08). It lists refactors that cut complexity or
  improve readability, ranked, each with its file and complexity before and after (the `Maintainability` persona in
  `skills/pr-council-review/SKILL.md`). A refactor on a safety path (masking, guard, activation) goes in only with
  byte-identical output on the gate corpora before and after it. Larger reorganizations go to the next release's plan.

## Skills index

Each row is `skills/<name>/SKILL.md`; in Claude Code run it as `/sharpit:<command>`.

| Command | Use when |
|---|---|
| `predict` | Before building anything non-trivial: go/no-go from five personas |
| `scenario` | After predict: edge cases across sharpit's risk dimensions |
| `plan` | Turn a feature into a TDD plan in `docs/superpowers/plans/` |
| `status` / `next` / `active` | Where are we? Next step? Which plan? |
| `check` | Before every commit: auto-fix, CI gates, contract/safety checklist |
| `branch-review` | Council review of a local branch before opening a PR |
| `pr-council-review` | Council review of an open PR |
| `llm-council` | High-stakes change: council plus other model families |
| `doc-review` | Docs still match the branch |
| `live-verify` | Run a sample FastAPI app with sharpit and hit `/sharpit/api` |
| `spike` | Answer a question by experiment, time-boxed, verdict only |
| `optimize` | Test suite too slow: pytest-speed protocol, never weaken a test |
| `perf-audit` | sharpit slow in a host app, or a budget test fails: paired on/off measurement first |
| `issue-assessment` | Read-only triage of a GitHub issue |
| `issue-resolve` | Fix an issue: worktree, red test, fix, draft PR |
| `known-issues` | Before touching activation, guard, masking, introspection or OSV |
| `changelog` | What is queued since the last release |
| `release` | Owner-requested release prep; gated, never publishes |

`skills/sharpit/SKILL.md` is the user-facing skill (how to use sharpit), not a workflow. `skills/README.md` records what
was ported, adapted and dropped.

## Memory

MemPalace wing: `sharpit` (`mempalace.yaml`). Before deciding about a past decision, search it.
