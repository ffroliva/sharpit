# The safety gate

`pytest --sharpit` runs sharpit's test-session gates and the REST API advisor. The run fails when a finding meets the
configured severity threshold (`--sharpit-fail-on`, default `HIGH`), or when sharpit cannot establish that the run was
fully observed. INFO findings and dismissed findings do not fail. With a baseline, existing findings do not fail; new
findings do.

Sharpit fails closed on unknown results. An incomplete capture, unreadable or malformed baseline, or other unknown
reason exits non-zero by default. `--sharpit-allow-unknown` permits unknown results, but does not permit findings that
meet the gate, nor a named baseline that cannot be used.

An advisor that read the routes it could and met one opaque mounted sub-app (`Mounted application at /x has no
inspectable routes.`) is reported as `PARTIAL`. It does not make the run `unknown`: the gate passes with a warning
that names what was not read and says that having no finding at or above `--sharpit-fail-on` is not proof there is
none, and a finding at or above the threshold still fails. Everything else stays `UNKNOWN`: an advisor with no usable
routes and a limitation, a router or exception handler sharpit could not read, an errored scan or a rule that threw.
An app with no routes and no limitation is confirmed empty and passes, as it has since 0.3.0. These cases of lost
capture stay `unknown` whatever the advisors report: no SQL source, a missing worker, a hook of the
pytest plugin or of its session sink that fails before the report is written (the report lists the `pytest-plugin` source as not attached, for the worker or the `controller`), and
capture ended before the session did, as a nested in-process pytest run (`pytest.main`,
`pytester.runpytest_inprocess`) does; start such a run with `-p no:sharpit` or in a subprocess. A failed hook in one
attempt of a rerun test keeps the run `unknown`, also when a later attempt is clean. A partly assessed
advisor does not count as having run for baselines: its baselined entries are neither reported fixed nor dropped.

A statement that has no text (`None`, `b""`, a number or a query object passed to a cursor class, to SQLAlchemy's
`exec_driver_sql` or to the stdlib `sqlite3` driver, which refuses it) is counted once with empty text. It does not
make the run `unknown`. Its empty text has no shape, so the N+1 rule does not check it: a repeated statement sent as
query objects counts toward the query total only.

Pytest's exit status is preserved when pytest already returns non-zero. Sharpit changes a successful pytest exit (`0`)
to `1` when the gate fails; it does not replace pytest's status for failing tests, interruption, an internal error, a
usage error or no collected tests. Report-only mode (`--sharpit-report-only`) still writes the report and displays
which findings would fail, but findings do not change pytest's exit status. Unknown results still fail unless
`--sharpit-allow-unknown` is set.

| Result | Exit status |
|---|---:|
| Pytest succeeds and the sharpit gate passes | `0` |
| Pytest succeeds and a finding or disallowed unknown fails the gate | `1` |
| Pytest already has a non-zero status | Pytest's status is preserved |
| Report-only with findings and no disallowed unknown | Pytest's status |
| Pytest succeeds and `--sharpit-write-baseline` is refused | `4` |

To adopt the gate on a suite with existing findings, first run report-only and review the report. Then create and commit
a baseline after a complete, known run:

```bash
pytest --sharpit --sharpit-write-baseline=sharpit-baseline.json
```

Use that file in CI:

```bash
pytest --sharpit --sharpit-baseline=sharpit-baseline.json
```

Existing findings are recorded as `existing`; newly detected findings are `new` and can fail the gate. A missing,
malformed or unreadable baseline is unknown and fails the run, also with `--sharpit-allow-unknown` and in report-only
mode. So does one that is not strict UTF-8 JSON (a byte order mark, UTF-16 and `NaN` are refused), is larger than 1 MiB,
holds more than 10,000 entries, repeats a key or a fingerprint, is empty, or is a symbolic link, a named pipe or a
directory. The terminal and every report say why, without a value from the file.

Baseline writing is refused for partial or unknown runs, for a run that collected no test, could not import a test
module, was stopped inside a test or ended with an internal error, beyond the same limits, and through a symbolic link or
into a directory that is a symbolic link or a Windows junction. The baseline is written after every report, so a report
that could not be written also refuses it. The existing file then stays as it is. A refusal ends a run that pytest passed
with status `4`; any other status of pytest is kept, and the refusal is printed.
Protect the baseline in code review so a change cannot silently accept its own findings.

A baselined test-runtime finding that is no longer seen counts as `fixed` only when the run proves it: its test ran,
every call phase of its deciding attempt passed, the run's evidence was whole, and no attempt or phase of the test still
shows the finding once every gate is evaluated without relaxation. Each baseline entry records `owner`, a 16-hex digest
of its test's node id, to find that test. Any other test-runtime finding not seen counts as `inconclusive`; the report
lists it in `baseline.inconclusiveFindings` with the first reason that applies:

1. `recorded without its owner`: the entry was written before baselines recorded owners.
2. `the run's evidence is incomplete`: the run has an unknown reason or a failed session hook; or, for a max-queries,
   N+1 or unbounded-read entry, the `sqlite3` source lists evidence of untraced SQL in this run (`connections opened
   before capture started are not traced`, `connections opened before capture started could not be counted`, or
   `a connection factory or cursor class that does not subclass sqlite3.Connection / sqlite3.Cursor, or that runs code
   of its own when it is subclassed, is not traced`);
   or, for an unbounded-read entry, the unbounded-read source lists a limitation; or, for a `sharpit.secret-output`
   entry, its declared label was not present in `sharpit_canaries` for this run (other declared labels stay
   unaffected).
3. `its test did not run`: no test of the run has the entry's owner (deleted, renamed or not collected).
4. `its test did not complete`: a call phase of its deciding attempt did not pass, or it never reached its call phase
   (skipped, a setup error).
5. `its test has a new finding of the same rule`: the finding's identity may have changed.
6. `its test still shows it outside the gate`: a marker, a fixture phase or a raised budget hides it from the gate. A
   `sharpit.max-queries` entry compares the queries of all phases of the attempt, summed, with its observed count here,
   although the gate counts only the call phase. A fixture that runs queries, such as one that seeds rows, therefore
   keeps a fixed max-queries entry inconclusive; clear it as described below. The other rules are checked phase by
   phase: N+1 is a pattern of repeated queries within one phase, so queries split across a fixture and the call phase
   are not summed.
7. `the same declared secret still reaches that stream in another test`: for a `sharpit.secret-output` entry, an attempt
   of another test wrote the same declared secret to the same stream, whether that finding is new or in the baseline (a
   shared fixture's output belongs to the test that ran it first).

Limits of this check: SQL a test sends through a driver beside SQLAlchemy (a raw `aiosqlite`, `psycopg`, `asyncpg` or
`pymysql` cursor; raw `sqlite3` is traced) is not traced, so an N+1 or query count moved onto such a cursor reads as
fixed. The `sqlalchemy` source note `<driver> calls outside SQLAlchemy are not traced` is listed whenever the driver
module is loaded, so it does not by itself make the evidence incomplete. Unbounded reads are recorded only in the call
phase, so an unbounded read moved into a fixture is not seen and its entry reads as fixed.

An advisor finding not seen counts as `fixed` when its advisor assessed the whole app, as before.
`--sharpit-write-baseline` combined with `--sharpit-baseline` keeps every inconclusive entry, so an entry is never
dropped on evidence the run did not have. The inconclusive entries are listed and kept also when an advisor entry is
carried and `fixed` is `null`; only a partial run reports `inconclusive` as `null`. An `inconclusive` count never changes the exit status. A baseline written
before owners were recorded makes every test-runtime entry inconclusive until it is rewritten once with both
`--sharpit-baseline` and `--sharpit-write-baseline` on a complete run, while those findings are still seen.

To clear an entry that stays inconclusive, for example one whose test was deleted, either rewrite the baseline without
`--sharpit-baseline` (with the `sharpit_baseline` ini option set, pass `--sharpit-baseline=`) on a complete run, which
also drops entries carried for an advisor that did not run in full, or delete its row from the baseline file, found by
the fingerprint the report lists.

## Secrets in test output

`sharpit.secret-output` fails a test when a made-up secret you declared appears in what the test wrote. It is off until
you declare one in the pytest configuration; until then the report holds `"secretOutput": false` under `gates`, and the
terminal names the gate after `sharpit did not check:`.

```toml
[tool.pytest.ini_options]
log_level = "DEBUG"
sharpit_canaries = ["api-token=made-up-token-0123456789"]
```

Use the same value in the tests, for example as the token of a fake server or in a request header. The gate reads the
log records, stdout and stderr that pytest captured during the test's setup, call and teardown. The finding names the
label and where it appeared, never the value. A secret seen only in the teardown is an error of that test, and the
finding says `in its teardown`; a leak that moves there stays the same baseline entry.

- Declare made-up values only, never a real secret. A value needs at least 12 characters, in plain
  ASCII without quotes or backslashes. A label holds letters, digits, `.`, `_` and `-`, and
  shares fewer than eight characters in a row with any declared value, because sharpit prints it.
- pytest captures log records from the root logger's level up, which is `WARNING` by default. `log_level = "DEBUG"`
  includes the rest.
- Without captured output (`-s`, or pytest's `capturemanager` or `logging-plugin` plugin disabled with `-p no:` or
  unregistered at session start) sharpit refuses to start instead of passing without a check.
- With `--capture=sys` or `--capture=tee-sys` pytest does not capture the output of child processes and C code, so it
  is not checked either. The run says so: once as a `warning:` line in the terminal, and in the report among the
  limitations of the `secret-output` source, which also names the output below that the gate does not read.
- The gate looks for the whole value as declared. A shortened or encoded value, for example the first 12 characters of a
  token or the base64 text of a Basic authorization header, is not reported. Neither is a value split across lines by
  wrapping or interrupted by ANSI colour codes.
- With `--reruns` only the last attempt counts, as for every sharpit gate. A value written once per process, for
  example by a cached function, can pass on the second attempt.
- A baseline does not record the log level, the declared values or the capture method. Compare runs with the same
  `log_level`, values and `--capture` mode: a higher `log_level`, a new value declared under the same label, or a
  switch from `--capture=fd` to `--capture=sys` (or `--capture=tee-sys`) can report an unchanged leak as fixed.
- Not read: output that a test takes itself (`capsys.readouterr()`, `capfd.readouterr()`, `subtests`) or writes while
  capture is disabled, output written while a test module is imported, Python warnings, log records below pytest's log
  level, values passed to a log call through `extra=`, and log records of a logger with `propagate = False` (pytest 9
  captures those of a logger that was already set so before the phase started).
- A background thread started by one test that writes while another test runs is captured under the running test and
  blames that test.
- The setup output of a shared fixture belongs to the test that ran the fixture first, and its teardown output to the
  test that ran last. With another test order or with
  `pytest-xdist`, the finding can move: a baseline then reports it as `new` at the other test, and the first test's
  entry stays `inconclusive` while the same secret still reaches the same stream in any test.
- Files and network requests are not read, and only the code your tests run is checked. A pass means that no declared
  secret was seen, not that none can leak.

Everything sharpit writes masks a declared value as `******`: the JSON, JUnit and SARIF reports, the baseline, the
terminal summary, its error messages, and what a `pytest-xdist` worker sends. Masking covers more than the gate reports:
the value and any run of eight or more characters of it, in upper or lower case, percent-encoded, or escaped as in JSON or
a Python `repr`. Limits of the masking:

- Base64 and other encodings are not recognized.
- A run of characters that is also part of a name or text sharpit itself writes, such as a rule id or the baseline
  schema, stays visible on its own. The whole value is always masked: if a declared value equals or is contained in such
  a fixed text (for example `sharpit-baseline/1`), that text is masked to `******`, the secret does not reach the file,
  and the written baseline is rejected when read back. Prefer random characters to words in a made-up value. The names
  and texts of the runtime gate do not stay visible, apart from three keys of the JSON report; its result is the same
  when they are masked.
- pytest itself prints a failed test's captured output and test id, and errors about its own options.

## Accepted findings and required reasons

Individual tests can accept findings using `@pytest.mark.sharpit(...)`:

- Swallowed exceptions: `@pytest.mark.sharpit(allow_swallowed=True, reason="intentional fallback in mock")`
- N+1 queries: `@pytest.mark.sharpit(allow_n_plus_one=True, reason="batching covered by integration test")`
- Unbounded reads: `@pytest.mark.sharpit(allow_unbounded_read=True, reason="reference table with bounded size")`

The `reason=` keyword argument records the justification with the accepted finding across all outputs: the terminal summary, the JSON report (`sharpit-report/1`), and SARIF 2.1.0 output (under `suppressions` and `properties.reason`).

To enforce in CI that every accepted finding carries a non-empty explanation, use `--sharpit-require-reason` (or the ini option `sharpit_require_reason = true`). When enabled, any accept marker without a reason fails the session with a message naming the test and the marker. When disabled (the default), existing markers without reasons continue to behave as before.

## Runtime gate

`--sharpit-runtime-gate request-input-in-sink` fails the session when a path or query value of a request reached a sink
unchanged: SQL text, a command, a file path, an outbound URL, an expression or a template. It is off by default. The ini
option `sharpit_runtime_gate` takes one kind per line. An unknown kind, and one that sharpit cannot judge, is a usage
error before the first test. The application needs these settings, which the gate does not change:

```bash
export SHARPIT_AGENT_SENSORS=processes,files,security-sinks
export SHARPIT_AGENT_SECURITY_SINKS_REQUEST_VALUES=true
pytest --sharpit --sharpit-runtime-gate request-input-in-sink
```

| Result | Meaning | Exit code |
|---|---|---|
| `PASS` | None of the texts that were compared held a value of its request as it was sent. The result names what was watched and every limit. | unchanged |
| `VIOLATION` | At least one did. The result names up to five call sites. | 1, or unchanged with `--sharpit-report-only` |
| `NOT_ASSESSED` | The session cannot tell. The result names the reason and the setting to change. | 1, also with `--sharpit-allow-unknown` and `--sharpit-report-only` |

The applications and the xdist workers of a session are judged together: one violation is enough, and one application or
worker that cannot be assessed blocks a pass. This includes an application that a plugin module (`-p`) installed before
the session. An application without a database is not assessed. A gate that cannot start ends the run as a usage error.

A baseline never accepts a violation of this gate: the result lists at most five call sites and does not identify the
rest, so an accepted entry could hide a new one.

**A session that imports aiohttp cannot pass.** A violation is found there all the same. sharpit does not watch the
coroutine `BaseConnector.connect` beside its own swallowed-exception gate, because CPython can stall when both watch, and
reports the kind as not assessed. A session that uses httpx, as one with Starlette's `TestClient`, can pass.

The terminal, the JSON report (`runtimeGate`), the JUnit file (one test case for each kind) and the SARIF log carry the
result. None of them holds a value of a request. The rules and the limits are in the
[runtime gate decision](decisions/runtime-gate.md).

## SARIF output

`--sharpit-sarif PATH` writes one SARIF 2.1.0 log with one result per finding. The run also carries what it did not
check, without adding a result or changing the gate. `runs[0].properties` holds `advisorsNotChecked` (the advisors the
terminal lists after "sharpit did not check", each with the `status` and `reason` of its report entry, or `null` when
it has none), `advisorsAssessedInPart`, and the report's `warnings`. `runs[0].invocations` holds one invocation with
`executionSuccessful` (`false` when the runtime gate was not assessed or the baseline could not be read, else `true`)
and a `note` for each advisor that was expected to run and did not (report status
`UNKNOWN` or `SKIPPED`, descriptor `SHARPIT-ADVISOR-NOT-CHECKED`) or that assessed an application in part
(`SHARPIT-ADVISOR-PARTIAL`). A fully assessed run has no notification, whatever its warnings. The properties
`routesNotExercised`, `checksNotRun`, `eventsDropped` and `requestsNotSampled` are `null`: a pytest session does not
measure them yet. Every text is masked. The names are sharpit's own; see the
[SARIF run coverage decision](decisions/sarif-run-coverage.md).

With `--sharpit-baseline`, `runs[0].properties.baseline` holds the SHA-256 digest of the baseline file
(`baselineSha256`) and the `new`, `present`, `fixed` and `inconclusive` counts of the comparison; a count the run cannot
give, as in a partial run, is `null`. Inconclusive entries raise one note, `SHARPIT-BASELINE-INCONCLUSIVE`.

Each rule in the log has a name, a short text, a level and its advisor as a tag. Rules of the `security` advisor also
have the `security-severity` that code hosts sort by.

The log is written beside the output path and renamed over it. An output path that is a symbolic link, or that lies
directly in a directory that is a symbolic link or a Windows junction, is refused: the run is `unknown` and the report says why.
