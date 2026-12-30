# Pytest plugin

The sharpit pytest plugin turns runtime capture into findings you can gate CI on.
Running `pytest --sharpit` requires no changes to your application code. It tags every SQL statement
and observable exception with the running test, checks query budgets and N+1 patterns, runs the REST API advisor,
and generates JSON and JUnit reports.

The plugin reads `sharpit.yml` from the state directory given by `SHARPIT_STATE_DIR` (or the default), not from an
`install(state_dir=...)` keyword.

## What `pytest --sharpit` does

When invoked with `--sharpit`, the plugin:

- Attaches capture hooks for SQLAlchemy and raw `sqlite3` before any tests run.
- Correlates queries and observable exceptions to the active test using context variables.
- Evaluates query budgets, N+1 query patterns, logged or framework-handled exceptions, silently swallowed exceptions,
  and unbounded ORM reads during the test's `call` phase.
- Runs the REST API advisor across all discovered ASGI applications (the security, database, architecture and
  FastAPI advisors need a running app and are not part of the pytest run).
- Writes a consolidated `sharpit-report/1` JSON report and optional JUnit XML.
- Returns exit code 1 if any gate fails, or if capture was incomplete (`unknown` status).

Without `--sharpit`, installing sharpit does not alter `pytest` execution. Importing the plugin registers options
and markers but performs no patching, sets no context variables, and opens no files.

## Options

Configure the plugin via command-line arguments or `pytest.ini` / `pyproject.toml`.
Command-line options take precedence over ini settings. Shared settings (such as masking and profiles)
continue to use `SHARPIT_*` environment variables.

| CLI option | ini key | Default | Description |
|---|---|---|---|
| `--sharpit` | `sharpit = true` | off | Turn the plugin on for this session |
| `--sharpit-report=PATH` | `sharpit_report` | `sharpit-report.json` | Path to write the JSON report (controller only) |
| `--sharpit-junit=PATH` | `sharpit_junit` | none | Path to write the JUnit XML report; omitted when unset |
| `--sharpit-sarif=PATH` | `sharpit_sarif` | none | Path to write the findings as SARIF 2.1.0 (controller only); omitted when unset |
| `--sharpit-max-queries=N` | `sharpit_max_queries` | none | Default per-test query budget for the call phase |
| `--sharpit-fail-on=SEV` | `sharpit_fail_on` | `HIGH` | Minimum advisor finding severity that fails the session |
| `--sharpit-allow-unknown` | `sharpit_allow_unknown = true` | off | Allow `unknown` run status without failing the build |
| `--sharpit-app=MOD:ATTR` | `sharpit_app` | none | Import path to a FastAPI, Starlette or Flask app, a router or a zero-argument factory for offline advisors; an object whose routes cannot be inspected makes the advisor `UNKNOWN` |
| `--sharpit-http-security` | `sharpit_http_security` | off | Observe requests sent through the `sharpit_http_observed` fixture and check them against per-route expectations (`--sharpit-required-response-header`, `--sharpit-expected-status`; ini `sharpit_required_response_headers`, `sharpit_expected_statuses`) |
| `--sharpit-no-advisors` | `sharpit_advisors = false` | advisors on | Run count gates only and skip advisor scans |
| `--sharpit-max-unattributed=PCT` | `sharpit_max_unattributed` | `10` | Maximum percentage of non-filtered statements allowed unattributed before run is `unknown` |
| `--sharpit-report-only` | `sharpit_report_only = true` | off | Report findings without letting them change pytest's exit status (unknown still fails) |
| `--sharpit-runtime-gate=KIND` | `sharpit_runtime_gate` (one kind per line) | off | Fail when a path or query value of a request reached a sink unchanged, or when the session cannot tell. The kind is `request-input-in-sink`. `--sharpit-allow-unknown` does not cover a kind that was not assessed. No baseline accepts a violation. A session that imports aiohttp finds violations but cannot pass |
| `--sharpit-baseline=PATH` | `sharpit_baseline` | none | Compare findings with a baseline: existing findings do not fail, new ones do |
| `--sharpit-write-baseline=PATH` | none | none | Write a baseline after a complete run; refused for a partial or `unknown` run |
| none | `sharpit_canaries` | none | `label=value` lines declaring made-up secrets that no test output may hold; enables `sharpit.secret-output` |

### Which application the REST API advisor assesses

Without `--sharpit-app` or an installed app, the plugin looks for FastAPI, Starlette or Flask applications in the project modules that the collected test files imported (conftest files, test modules and installed packages are not searched). The check runs at the end of the session, after collection, so `-k`, `-m` and `--deselect` do not change it; which test files are collected does. A run that collects a file importing the application assesses it, and a run that collects none skips the REST API advisor. The report (`advisors[].apps[].evidence.detectedFrom` is `imports`) and the terminal line state when an application was found this way, with its `module:attr`; under pytest-xdist the evidence also lists the workers that saw it (`detectedBy`) and the terminal line gives their number. When no application is found, or several are, the reason says so and names the candidates. Only `--sharpit-app module:attr` makes the assessed application independent of the selection. `--sharpit-require-app` makes a missing application an error (`unknown`) instead of a skip. Exit codes do not otherwise change.

### Per-endpoint HTTP security gate (`--sharpit-http-security`)

Pass `--sharpit-http-security` and build each test client from `sharpit_http_observed(app)`. The requests sent through it are checked against the configured expectations: a response header a route must carry (`--sharpit-required-response-header 'GET /items=X-Content-Type-Options'`) and the statuses a route may answer (`--sharpit-expected-status 'GET /items/{item_id}=200,304'`), or the ini options `sharpit_required_response_headers` and `sharpit_expected_statuses`. The gate sends no request of its own. A violated expectation is a `HIGH` finding (`HTTP-SEC-001`, `HTTP-SEC-002`); an expectation with no observed exchange is `UNKNOWN`. See `docs/security-advisor-checks.md`.

## Count gates and the marker

The `test-runtime` advisor evaluates six gates during the test's `call` phase. `sharpit.secret-output` also reads the output of the setup and the teardown.

| Rule ID | Fails when | Severity |
|---|---|---|
| `sharpit.max-queries` | Total executed queries exceed budget (via marker or `--sharpit-max-queries`) | `HIGH` |
| `sharpit.n-plus-one` | A single normalized `SELECT` group executes at or above threshold (default 5) | `HIGH` |
| `sharpit.exception` | Exceptions observed through log records with `exc_info` or registered framework exception handlers exceed `max_exceptions` (default 0) | `HIGH` |
| `sharpit.swallowed-exception` | With capture attached, a broad handler silently swallows a programming or database error | `HIGH` for those errors, `INFO` for other swallowed exceptions |
| `sharpit.unbounded-read` | An ORM query without a limit materializes at least the configured multiple of the requested page size (default 2) | `HIGH` |
| `sharpit.secret-output` | A made-up secret declared in `sharpit_canaries` appears in the log records, stdout or stderr that pytest captured during a test's setup, call and teardown; off until one is declared | `HIGH` |

A query is counted as one `execute`, one `executemany` batch, or one `executescript`.
N+1 detection groups queries by normalized fingerprint (folding literals, collapsing `IN` lists, and ignoring case).

### The `@pytest.mark.sharpit` marker

Use `@pytest.mark.sharpit` to set custom query limits or relax checks on specific tests:

```python
import pytest


@pytest.mark.sharpit(max_queries=5)
def test_list_items():
    pass


@pytest.mark.sharpit(allow_n_plus_one=True, max_exceptions=1)
def test_bulk_legacy_sync():
    pass
```

The marker accepts keyword arguments for budgets and accepted findings:

- `max_queries: int`: maximum queries allowed in the `call` phase.
- `allow_n_plus_one: bool`: allow N+1 query patterns without triggering a failure.
- `max_exceptions: int`: maximum allowed swallowed exceptions (default 0).
- `allow_swallowed: bool`: allow broad exception handlers swallowing errors without triggering a failure.
- `allow_unbounded_read: bool`: allow unpaged queries without triggering a failure.
- `reason: str`: explanation for accepted findings (required when `--sharpit-require-reason` is set).

Any other argument raises `pytest.UsageError` during test collection.
The closest marker wins (function level over class level over module level).
Without `--sharpit`, the marker has no effect.

## Attribution and phases

### Attribution

Statements and exceptions are tracked in the thread and coroutine context using context variables.
A fact counts against a test only when its tagged `nodeid` and attempt number match the active test window.

Any fact that cannot be attributed to the active test goes to the **unattributed** bucket:

- Statements from uninstrumented background threads that do not propagate context.
- Stale tags from persistent workers started by earlier fixtures.
- Exceptions logged inside object finalizers (`__del__`, `_finalize_fairy`, weakref callbacks).

Unattributed statements are recorded in the report but are never gated against individual tests.
However, if unattributed queries exceed `--sharpit-max-unattributed` percent (default 10%) of non-filtered queries,
the session outcome becomes `unknown`.

### Test phases

Every statement and exception records the lifecycle phase: `setup`, `call`, or `teardown`.
Count gates apply exclusively to the `call` phase. Queries executed during fixture setup or teardown
are recorded in the report for visibility but do not fail test budgets.

### Built-in SQL filters

Database setup, migration verification, and transaction management frequently execute routine queries.
The test-session sink automatically filters these from gate evaluation:

- `PRAGMA ...`
- Reads from `sqlite_master`, `sqlite_schema`, or `sqlite_temp_master`
- Reads and writes to migration tables: `alembic_version`, `schema_migrations`, `flyway_schema_history`, `django_migrations`, and `knex_migrations`
- Transaction statements: `BEGIN`, `COMMIT`, `ROLLBACK`, `SAVEPOINT`, `RELEASE`

Filtered statements are counted in `filtered.count` but never count against query budgets or N+1 gates.

## Session status and outcomes

The session produces one of three overall statuses in the report:

1. `fail`: Any test failed a sharpit count gate, or an advisor run produced `FAILED`.
2. `unknown`: Capture could not observe enough to verify compliance. Occurs if:
   - No SQL source was attached at session end.
   - SQL queries were executed (`totals.queries > 0`), but none was attributed to any test (reason: `"no SQL statement was attributed to a test"`).
   - Pre-existing SQLite connections or early `from sqlite3 import connect` bindings were detected with zero attributed statements.
   - Unattributed statements exceeded `--sharpit-max-unattributed` percent (default 10%).
   - An untraced DB-API driver (`aiosqlite`, `asyncpg`, `psycopg`, `psycopg2`, `pymysql`, `MySQLdb`, `oracledb`, `pyodbc`) was imported without being backed by a detected SQLAlchemy engine.
   - An exception source failed to attach, or any worker reported `attached: false`.
   - An advisor ended with `UNKNOWN` (such as `rest-api` without an app: `"no application: pass --sharpit-app or call sharpit.install in the tests"`, or an uninspectable application passed to `--sharpit-app`: `"application routes cannot be inspected (<module.Class>); expected an app, a router or a zero-argument factory"`).
   - An xdist worker crashed or failed to return facts.
3. `pass`: All gates passed and advisors completed with full coverage. A test suite with zero database queries passes with a warning (`"no SQL statement was executed"`), provided no uninstrumented drivers were detected.

## What a run proves and does not prove

The terminal summary lists the `test-runtime` gates and the advisors that assessed an application during this session.
It also lists advisors from the registry that did not run. A `pass` means those gates passed and the reported advisors
completed; it does not mean the application is secure. Routes and SQL that the tests did not exercise were not checked,
and sharpit performs no attack or penetration testing.

## The safety gate

The safety gate is the pass/fail decision `pytest --sharpit` adds to your test run. It is the existing fail-on gate,
nothing more: there is no separate gate to turn on.

What fails the gate:

- a `test-runtime` finding (a count gate a test broke), whatever `--sharpit-fail-on` says;
- an advisor finding at or above `--sharpit-fail-on` (default `HIGH`) that is neither dismissed nor `existing` in the
  baseline. `INFO` findings are notes and never fail.

It fails closed. When sharpit cannot establish that the run was fully observed, the status is `unknown` and the run
fails too (the reasons are listed under [Session status and outcomes](#session-status-and-outcomes)). A missing,
malformed or unreadable baseline is `unknown`, not a pass. `--sharpit-allow-unknown` accepts an `unknown` status; it
never accepts a finding that meets the gate.

### Exit codes

| pytest's own exit status | sharpit status | Final exit status |
|---|---|---|
| `0` | `pass` | `0` |
| `0` | `fail` | `1` |
| `0` | `unknown` | `1`, or `0` with `--sharpit-allow-unknown` |
| `0` | `unknown`, a kind of `--sharpit-runtime-gate` was not assessed | `1`, also with `--sharpit-allow-unknown` |
| non-zero (failed tests, interrupted, internal or usage error, no tests collected, `pytest.exit(returncode=N)`) | any | pytest's own, unchanged |
| any | `--sharpit-write-baseline` refused (partial or `unknown` run) | `4` (usage error); the report is still written, the baseline is not |

A gate failure only ever turns a `0` into a `1`. It never replaces or lowers a non-zero status pytest already chose, so
a failing test's exit code is never hidden behind the gate's. An internal sharpit error follows the same rule: it turns
a `0` into a `1` and leaves anything else alone.

With `--sharpit-report-only` the report and the terminal still show which findings would fail, but findings do not
change the exit status; an `unknown` status still fails unless `--sharpit-allow-unknown` is passed.

### Adopting the gate with a baseline

Record the findings you accept today, then gate only new ones:

```bash
pytest --sharpit --sharpit-write-baseline=sharpit-baseline.json   # once, on a complete run
pytest --sharpit --sharpit-baseline=sharpit-baseline.json         # in CI
```

Findings in the baseline are reported as `existing` and do not fail; new findings are `new` and do. A baselined
test-runtime finding no longer seen counts as `fixed` only when its test ran and completed, the run's evidence was whole
and the test no longer shows it; otherwise it counts as `inconclusive`, its reason is listed in `inconclusiveFindings`,
and a rewritten baseline keeps it. Baseline fingerprints hold no line number or timestamp, so reformatting code does not
turn an existing finding into a new one. Writing a baseline is refused for a partial or `unknown` run. Review changes to
the baseline file like code: a change that adds its own findings to it accepts them.

### Dismissing a swallowed exception

A `sharpit.swallowed-exception` finding ends its message with its identity,
`<path>:<scope>:<ExceptionType>#<key>`: for example `src/app/weeks.py:Week.count:AttributeError#1a2b3c4d`. The path is
relative to the pytest rootdir, the scope is the qualified name of the function or class body that holds the clause, and
the key is a hash of the clause itself (its `try` body and its handler, without positions); byte-identical clauses of
one scope end `.<n>/<m>`. Copy it from the terminal or the JSON report (the SARIF message is masked like every other
output) and paste it after the rule id in `.sharpit/sharpit.yml`:

```yaml
dismissedFindings:
  - sharpit.swallowed-exception src/app/weeks.py:Week.count:AttributeError#1a2b3c4d
```

The identity holds no line number, so a line added above the `try` or elsewhere in the function does not bring the
finding back, and swapping two `try` blocks or moving a log call from one clause to another cannot hand the dismissal to
another clause. An edit inside the `try` body or the handler changes the key, and the finding comes back. An identity
that cannot be stored as an entry (over 512 characters) is reported with a fingerprint to list under `dismissedRules`,
which covers one test only. The earlier `<path>:<line>:<ExceptionType>` form no longer dismisses: the finding comes
back, and the report warns with the key of the clause now on that line.

## Parallel runs with pytest-xdist

`pytest --sharpit` supports parallel execution with `pytest-xdist`:

- Each worker process attaches capture hooks and evaluates its own tests.
- Offline advisors run inside worker processes on application snapshots; the controller never imports application code.
- Workers send raw execution facts to the controller via `config.workeroutput`.
- The controller merges facts, evaluates session-level conditions (such as overall unattributed percentage and untraced drivers), and writes the final reports.
- When using rerun plugins, only the final attempt's gates determine test outcome.

## Safety model

The pytest plugin enforces strict safety rules:

- **Fails closed on disabled profiles**: If an active profile is in `SHARPIT_DISABLED_PROFILES` (such as `APP_ENV=production`), running `pytest --sharpit` fails immediately with `pytest.UsageError`. Setting `SHARPIT_ENABLED=OFF` together with `--sharpit` also raises `pytest.UsageError`.
- **No HTTP surface**: The plugin runs in-process only. It opens no listening ports, mounts no HTTP endpoints, and starts no server threads.
- **No parameters in reports**: Reports never contain SQL bind parameter values, regardless of `SHARPIT_SQL_TRACE_CAPTURE_PARAMETERS`.
- **Masked values**: The report masker always applies the default `MASKED` policy. If `SHARPIT_EXPOSE_VALUES=FULL` or `SHARPIT_MASK_SECRETS=false` is set, the report ignores it and adds a warning.

## Known limitations

- **aiosqlite worker thread**: `aiosqlite` runs queries on an internal worker thread that does not inherit Python context variables. Statements appear in the `unattributed` bucket and count toward the `--sharpit-max-unattributed` limit.
- **Connections opened before attach**: SQLite connections established before the plugin hook runs (or early `from sqlite3 import connect` imports) bypass tracing.
- **Direct `sqlite3.dbapi2.connect` calls**: Code calling `sqlite3.dbapi2.connect` directly is untraced.
- **Exception capture**. `sharpit.exception` tracks emitted log records with `exc_info` and exceptions handled by
  registered framework exception handlers. When capture is attached, `sharpit.swallowed-exception` tracks broad
  handlers that swallow an exception without logging or re-raising it during the test's `call` phase. Narrow handlers,
  `except*`, and exceptions swallowed in setup or teardown are outside that gate's coverage.

## CI example

Here is a GitHub Actions job that runs `pytest --sharpit`, generates JUnit and JSON reports, and uploads them as build artifacts:

```yaml
name: Test

on: [push, pull_request]

jobs:
  test:
    runs-on: ubuntu-latest
    steps:
      - uses: actions/checkout@v4

      - name: Set up Python
        uses: actions/setup-python@v5
        with:
          python-version: "3.12"

      - name: Install dependencies
        run: |
          pip install -e ".[test]"

      - name: Run tests with sharpit gates
        run: |
          pytest --sharpit --sharpit-junit=sharpit-junit.xml

      - name: Upload test reports
        if: always()
        uses: actions/upload-artifact@v4
        with:
          name: sharpit-reports
          path: |
            sharpit-report.json
            sharpit-junit.xml
```
