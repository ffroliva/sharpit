# Overhead budgets

How sharpit measures its performance impact, how to read a budget failure, and how to tell a busy machine from a slower sharpit.

## What the budget tests guard

sharpit runs inside someone else's app, so what counts is the time it adds. Several budget tests guard the hot paths:

- `tests/fastapi/test_capture_overhead.py`: capture middleware, 0.2 ms per request.
- `tests/engine/capture/test_request_sampler_overhead.py`: one decision of the request sampler on a path of six segments, 10 µs, at half the threshold and at ten times the threshold (the clock is injected, so the load of the machine does not choose the branch). Measured 2026-12-23, `-n 0`, five runs, Windows, Python 3.13.7, 35 to 84 % processor load: 4.0 to 4.5 µs and 4.1 to 4.5 µs (noise up to 0.8 µs). No sampler is installed by default, so a request does not pay it today. The same file compares a path of 100,000 characters, one of 10,000 segments and one of 100,000 slashes with a path of twelve segments: the fastest round of each is at most three times that of the twelve.
- `tests/fastapi/test_sampling_overhead.py`: the FastAPI capture middleware's sampling decision (`_sampled`, below at 0.5x and above at 20x the default 100 req/s threshold, target 50 req/s, per-route floor 5 req/s, against the sampler-off short-circuit) and the overhead sharpit adds to a whole unsampled request on 0-statement and 10-statement endpoints (bare FastAPI against sharpit shedding at `step_ns=0`), with an injected clock so machine speed does not choose the branch. Measured 2026-12-28 on a quiet machine, three runs of `scripts/dev/profile_request_sampling.py`, Windows, Python 3.13.7, best difference (`min(on) - min(off)`):
  - `test_sampling_decision_overhead_budget`: 8.6 µs per decision. Measured base: 0.5x 3.38, 3.91, 3.19 µs; 2x 4.32, 2.84, 3.22 µs; 20x 3.08, 2.85, 3.09 µs (run-to-run spread up to 1.48 µs). Margin: twice the highest measured base (4.32 µs), rounded down to two significant digits (~2x). A failure past the reported split-half noise points to added work on the decision path (`_sampled`, header inspection, path normalization, or `RequestSampler.sample`).
  - `test_unsampled_request_overhead_budget`: 150 µs per whole unsampled 0-statement request. Measured base: 72.98, 67.35, 76.78 µs (run-to-run spread 9.43 µs). Margin: twice the highest measured base (76.78 µs), rounded down to two significant digits (~1.95x). A failure past the reported split-half noise points to added work in the capture middleware for a shed request (request setup, response wrapping, route lookup, or `count_unsampled`).
  - `test_unsampled_sql_request_overhead_budget`: 770 µs per whole unsampled 10-statement request. Measured base: 369.79, 349.56, 385.12 µs (run-to-run spread 35.56 µs). Margin: twice the highest measured base (385.12 µs), rounded down to two significant digits (~2x). A failure past the reported split-half noise points to routine SQLAlchemy statement, transaction, or connection listener work running on unsampled requests instead of being skipped.
  - Noise and failure reading: quiet-machine run-to-run spreads across the three profile runs are listed above (quiet-machine split-half noise was not recorded); if a failure's overshoot (`overhead - budget`) sits within the split-half `noise` printed by `check_budget`, suspect a busy machine and follow the checklist below.
  - Default-off rationale: in the same quiet-machine runs on the 10-statement endpoint, an unsampled request against a sampled one cost 0.60, 0.66, 0.56 of total request time in best rounds (0.62, 0.74, 0.48 median) and 0.37, 0.47, 0.35 of capture overhead alone (0.35, 0.52, 0.31 median). Because an unsampled 10-statement request still costs about 0.6 of a sampled one in total request time (more than half in every best round and in two of three medians) and sampling leaves request-value checks out, `runtime_journal_sampling_enabled` stays off by default.
- `tests/engine/test_security_checks_overhead.py`: the `security-sinks` checks, sensor on against off through `build_lane`. Measured 2026-12-22, `-n 0`, three runs, Windows, Python 3.13.7, 24 % processor load: a watched call with nothing to report 1.0 to 1.1 µs (budget 4 µs), a recorded one 4.9 to 5.0 µs without its later move to the journal (budget 40 µs), a request start while a group waits for its module 0.1 µs and while six coroutines are watched 0.3 to 0.4 µs (budget 1 µs each). A request end with nothing to move adds under 0.1 µs (budget 1 µs) and one that moves five rows 26 to 47 µs (budget 100 µs), measured the same day on a busy machine. The watched functions that sharpit ships are timed on the libraries themselves, with every group on, in a second child. `hashlib.new`, `setFeature`, `Cipher` of `cryptography` and `new` of a PyCryptodome module (the last two on stand-ins with the same signature) have 6 µs for a call with nothing to report, as the other sinks, and 40 µs for a row; measured 2026-12-23, `-n 0`, three runs, 51 % processor load: 1.8 to 2.1, 1.3 to 1.4, 2.0 to 2.3 and 1.7 to 2.0 µs, and 6.4 to 11.0 µs for a row. Six runs each on Python 3.12.11 and 3.14.7 at 54 to 97 % load: `hashlib.new` 1.8 to 4.7 and 2.6 to 5.8 µs, the other three at most 4.3 and 4.8 µs. The 4 µs of the first row are too few for them: `setFeature` took 4.1 µs in one run at 60 % load. A request start while all these groups wait for their modules: 0.3 to 0.4 µs (budget 1 µs); one call looks for all 14 modules, since a loop over them cost 0.7 to 0.9 µs.
- `tests/engine/sensors/test_gc_pause_overhead.py`: the function that sharpit keeps in `gc.callbacks`, against an empty function. Measured 2026-12-28, `-n 0`, three runs, Windows, Python 3.13.7, a machine that other work loaded: both calls of one collection 0.3 to 0.5 µs when it is shorter than 1 ms and 0.8 to 1.1 µs when it is recorded (budget 3 µs), the end of a request without a new pause 1.4 to 1.6 µs (budget 4 µs), and the end of a request that ran through all 256 pauses the ring holds, which is at least 256 ms of collections, 205 to 211 µs (budget 500 µs).
- `tests/engine/insights/test_resource_profile_overhead.py`: one reading of the stacks by the Profile resources sampler, the production `StackSamples.tick`, against an empty call. The sampler runs only while a session does and reads once every 50 ms, less often once its thread has used more than 3 % of one processor; it holds the interpreter's lock for that time. Stacks are 40 frames deep. Ten AnyIO workers that serve a request take the longest way: each sample reads the worker's context and looks at the stack a second time. Measured 2026-12-30, `-n 0`, four runs, Windows, Python 3.13.7, about 25 % processor load: 132 to 145 µs (noise 10 to 15 µs, budget 550 µs), and 35 to 41 µs for 100 waiting threads (noise 0 to 10 µs, budget 250 µs). On Linux (WSL 2, one run each) the results were 209 and 67 µs with Python 3.12.16, and 172 and 61 µs with 3.14.10. At 93 % processor load on Windows, 100 waiting threads took 91 to 103 µs and ten plain threads, which have no context to read and no second look, 172 to 223 µs. The budgets leave room for such a machine: they are about two and a half times the highest result. A reading of 250 µs is 0.5 % of one core. Deeper stacks and more busy threads cost in proportion. A prototype of the sampler, not this code, cost three whole workloads 1.17 % at most at this period (Windows, Python 3.13). The report of a session at its bounds (9,000 requests on as many routes, 50,000 distinct frames) took 1.7 s to make, once, on the sampler's thread when the session ends.
- `tests/engine/test_text_sink_overhead.py`: the text sinks of the `security-sinks` sensor, on against off through `build_lane`. Every import raises the audit event `compile`. Measured 2026-12-22, `-n 0`, three runs, Windows, Python 3.13.7, 36 % processor load: an event of an imported file adds 0.4 to 0.5 µs outside a request and 0.7 to 0.8 µs inside one that holds 32 values (budget 6 µs), an evaluated text compared with 32 values and not matched 3.1 to 3.7 µs (budget 7.5 µs, as an outbound URL compared with 32 values), and a matched one 32 to 35 µs without its later move to the journal (budget 120 µs, as a matched outbound URL). The caller is read at its fixed depth: walking up the frames of the hook doubled the unmatched figure. A template source given to Jinja2 is timed the same way on a stand-in for its `Environment`, against the same three budgets. Measured 2026-12-23, `-n 0`, Windows, Python 3.13.7, sixteen runs in turn with the version before the changes below: 0.4 to 0.7 µs outside a request (budget 6 µs; 2.2 to 3.4 µs before), 2.4 to 3.0 µs compared with 32 values and not matched (budget 7.5 µs; 2.9 to 4.1 µs before), 24 to 47 µs matched (budget 120 µs; 23 to 53 µs before, no difference beyond the noise). The figures grow with the load of the machine: while other work held it, the version before took 8.2 to 8.7 µs for a source that is not matched, over the budget, and this one 5.1 to 7.0 µs in the same runs. Three changes made the difference, each measured alone in 16 or 20 paired runs: a call outside a request is left out before its frame is taken (2 to 3 µs), the code object is looked up by its identity hash instead of `id()`, which raises an audit event that the sensor's own hook receives (about 0.7 µs per watched call), and the text is matched without testing the request a second time (about 0.4 µs). What is left of a call inside a request is mostly the look at its frame, which raises such an event too, and the comparison itself.
- `tests/fastapi/test_sql_trace_overhead.py`: SQL listener, 50 µs per statement. `test_statement_overhead_budget_on_the_serving_loop` and its counterpart in `test_sql_journal_overhead.py` time a statement on the event loop that serves the application, whose event says that it held the loop, against the same limits. Deciding that takes 0.23 µs (2026-12-28, Windows, Python 3.13, a machine near full load). `test_the_python_calls_of_a_statement` limits the functions of sharpit that one statement enters: 28, and 29 on a full ring, on Python 3.13 and 3.14, where the version before 2026-12-29 entered 51 and 56. The number depends on neither the machine nor its load. The time does: on five CI runs of 2026-12 every row was 1.45 times higher on the slower of two kinds of Windows runner, which put the full ring at 50.5 µs there. Measured 2026-12-29 against the version before, in CPU cycles of alternating rounds, one process per version on the same core, Windows, Python 3.13 and 3.14, a machine at 40 to 65 % load: 5 to 10 % less added time for a statement and 8 to 12 % less on a full ring (median and tenth percentile; two processes of the same version agree within 5 %). A runner of the slower kind has not been measured since, and the full ring stays near its limit there.
- `tests/fastapi/test_sql_journal_overhead.py`: the `sql` journal event offered per recorded statement, 25 µs. Measured 2026-11-12, five paired runs, `-n 0`: 7.4 to 12.3 µs. The 50 µs test above runs with the journal on by default, so it includes this cost; on a loaded workstation it passed 4 of 5 five-run sets' files and failed once at 55 µs (base with the offer stubbed out failed 1 of 4 at 60 µs: the baseline sits near the budget when the machine is busy). Round 2 (`22ff97e5`, `97735e08`: the producer charges the event's size itself instead of the journal walking it, and the recorder truncates the shape once): 10 runs, `-n 0`, 5.8 µs median (3.4 to 8.8); `test_statement_overhead_budget` 30.2 µs median (28.0 to 33.3) against 23.9 µs (20.9 to 25.9) on `origin/release/0.6.0` in the same interleaved loop, so the event still adds about 6 µs to the 50 µs row.
- `tests/fastapi/test_log_journal_overhead.py`: the `log` journal event offered per WARN-or-above record the log handler sees, on an 84-character template with three arguments. Two budgets. `test_log_journal_event_overhead_budget`, a template the handler has masked before (a cache hit): 60 µs; measured 2026-11-12, `-n 0`, 13.2 to 20.3 µs over five paired runs (noise 6.5 to 24.8 µs) and, in a later set of three on a busier machine, one run at 43.7 µs with noise 41 µs (off-side median 138 µs). 2x the first five would be 40 µs, which that run broke, so the budget sits at 60 µs. It does not catch a lost cache (with the cache disabled the hit budget still passed 3 of 3 runs, at 47.6 to 57.4 µs); `test_log_journal_a_template_with_arguments_is_masked_once` is the guard for that. The miss budget is about 2x its largest run. `test_log_journal_event_on_a_template_never_seen_overhead_budget`, 1,024 distinct templates in turn past the 256 the handler keeps (a miss, which masks the template): 200 µs; 75.6 to 102.9 µs, noise 4.3 to 21.1 µs. Both on a workstation at 34 to 80 % CPU from other agents (a record without the event costs 38 to 73 µs here); the sbx fleet is the arbiter. The cache holds only a template of a record with arguments, keyed by the masker's exposure, identity key and capture setting. A source the journal does not accept pays no masking (one `accepts` call and a counter); records below WARNING pay one integer compare.
- `tests/fastapi/test_connection_journal_overhead.py`: the `connection` journal event, per released connection, 40 µs. "Off" detaches the pool `checkout` and `checkin` listeners and "on" attaches them, so it covers the whole path: the checkout hook, routing (`connection_targets`), the pool's engine name (a dict hit after the first release of a pool) and the offer. The engine is a file-backed `QueuePool` of one connection, so each checkout and release also reads the counters of a bounded pool; before 2026-12-22 it was in-memory SQLite, whose pool has no limit to read. Measured 2026-12-22 on a shared Windows machine at 65 to 85 % CPU, eight pairs in alternating order against `release/0.13.0` on the same pool: 30.0 µs median (25.9 to 36.1), release 33.0 µs (20.9 to 46.2), paired diff median -1.4 µs, inside the noise. Measured 2026-11-13 on one sbx box (2 vCPU), `sbx_ab.sh 10`, `-n 0`: 20.2 µs median (round medians 18.3 to 21.6); base `origin/release/0.6.0` cannot run this test (no `connections` module). `test_statement_overhead_budget`, base vs the branch, same box, `sbx_ab.sh 10`: at `73e8860a` the paired diff was +0.8 to +1.8 µs and 3 of 10 branch runs went over 50 µs (base's none). Knock-out on one box (2026-11-13; `knockout/conn-*`, deleted): no count -0.5, release's routing back +1.0, both removed +0.6 against the branch's +1.1, all inside a stdev of 1.9 to 2.8 µs; an in-process timing of the pieces (`timeit`, 100,000 calls, a quiet interval) found the routing wrapper at +0.2 µs and the `conn.info` count at 0.2 µs. Fix: the per-statement path is release's own `_targets` (the pool route is a separate function) and the count reads the checkout's fairy `__dict__` (about 0.1 µs; `getattr` on a fairy falls through to the DBAPI connection and costs 0.8 µs when the attribute is absent). Final head, two paired sets of 10: +0.35 and -0.35 µs (base 46.3 and 46.2 µs, branch 46.7 and 46.2 µs). Fleet (`test_statement_overhead_budget` on shard 5, 5 runs at `864f1f86`, 2026-11-13): 50.9, 48.7, 53.0, 50.4 and 48.1 µs, three over the budget; `origin/release/0.6.0` in the same fleet, 3 runs: 47.0, 49.8 and 47.4 µs, none over; the branch with the count knocked out, 2 runs: 49.8 and 48.4 µs. The fleet's run-to-run spread (about 2 µs) is as large as these gaps, so the base sits at 47 to 50 of the 50 µs budget and any added cost can push a run over; unresolved, for the owner. After the merge of #181 (`9be71b3a`, one sbx box, `sbx_ab.sh 10`, 2026-11-13): base 49.0 µs, branch 49.6 µs, paired diff median +1.1 µs (stdev 4.0, range -5.1 to +8.7); the base itself went over 50 µs in 2 of 10 rounds. After removing the per-statement count (`c4bf253a`, `statements` is -1; one sbx box, `sbx_ab.sh 15`, 2026-11-13): base 46.29 µs, branch 46.45 µs, paired diff median +0.24 µs (stdev 1.31); rounds over 50 µs: base 0, branch 1. 40 µs is a first number, for the owner to confirm.
- `tests/fastapi/test_orm_journal_overhead.py`: the `orm` journal event, per ORM session of one request, 400 µs or 17 % of the time the session takes without the listeners, whichever is less. The session adds an entity, commits, reads it back in a second transaction, deletes it and commits: two flushes, three statements, one event. "Off" removes the session listeners and "on" adds them, so it covers the state, the stack walk of each flush, the statement times and the offer. The overhead is the median of the differences between each "on" round and the "off" round beside it, over 600 rounds of one session, while the Live Activity feed is read. The share is there because a busy machine slows the session and its listeners alike. Measured on 2026-12-28 on a shared Windows workstation at 85 % CPU (Python 3.13, SQLAlchemy 2.1.6): 10 to 13 % in five runs (330 to 460 µs), and 23 to 27 % in five runs in which every listener took twice its time; all five of those failed. On a machine that busy the 400 µs are the smaller limit, and two of the five plain runs were over them. Neither a quiet machine nor a CI runner has been measured. The same file limits the Python calls that the metering adds to that session to 115 (`test_the_python_calls_that_metering_adds_to_a_session`): 111 on Python 3.12, 3.13 and 3.14, where the version before 2026-12-28 added 270. The number depends on neither the machine nor its load, so it shows a slow growth before the time does; a change that raises it on purpose takes calls out elsewhere. It also holds a statement that a session owns to the 50 µs of the statement listener, meter included; that limit is taken over from the listener and has not been measured for the two together on a quiet machine. Its functions of sharpit are limited too (`test_the_python_calls_of_a_statement_of_a_session`): 29, where the version before 2026-12-29 entered 55, on a journal that takes no `sql` events, as this file configures it: no such event is built then. Measured 2026-12-29 as for the statement listener: 19 to 28 % less added time. A statement that belongs to no session pays one attribute lookup (63 ns on that machine); 300 alternating rounds of 100 statements against the listener without it: paired difference -0.07 µs, inside the noise.
- `tests/fastapi/test_sql_trace_overhead.py::test_recorder_cache_miss_within_budget`: SQL listener on a statement the recorder has not seen, 300 µs. The 50 µs test repeats one statement, so it never reaches the scan or the masker. Measured 2026-11-05 with `uv run python -m scripts.dev.overhead_check <test> --runs 10`, 1,000 distinct statements a side, on a quiet workstation: 58 µs median (57 to 64) on `9725dc1`, 213 µs median (199 to 230) with the recorder's masker pass. The rise is the price of masking, paid once per distinct text while the statement stays in the recorder's 1,024-entry cache; a statement with inline literals is a new text every time. With one scan on a miss and no second read of unchanged text: 114 µs median (96 to 136), 130 µs (120 to 176) under `--load`. The test's statement is 43 characters and the cost grows with length: paired on and off, a 736-character statement adds 581 µs (350 at `9725dc1`), a 4,901-character one 4,175 µs (2,349). A miss also judges whether the statement reads or writes; statements that differ only in their numbers share one judgement. Measured 2026-12-28 inside the listener on Windows, Python 3.13, a machine near full load: 12 µs median for a statement that differs from an earlier one only in its numbers, 88 µs for one that is read in full, as when a string literal differs. 300 µs is a first number, set from that measurement, for the owner to confirm.
- `tests/fastapi/test_sql_trace_overhead.py::test_recorder_cache_miss_on_a_large_statement_within_budget`: SQL listener on a distinct 138 KB statement (10,000 `'k=v'` literals), 40 ms. Nothing past the scan's 20,000 characters is shown, so the masker reads that window and a 4,096-character margin, not the whole statement (council finding, Task 35). Measured 2026-11-08 on a workstation at 64 to 68 % CPU from other agents, `-n 0`: 4.5 ms on base `523eb1e5` (same shape, a scratch script: the test needs HEAD's modules), 90 ms on `6975ff94` before the bound (52 ms in this test, red against 40), and with the bound, `overhead_check --runs 10`: 24.6 ms median (20.9 to 31.2), noise 1.8 ms. The residual over base is the masker's pass over the bounded window, the price a 24 KB statement pays too. 40 ms is a first number, for the owner to confirm.
- `tests/fastapi/test_sql_trace_overhead.py::test_mysql_family_read_budget`: distinct ORM-style backtick statements, family scan against one MySQL read, maximum 1.2x. There is no statement cache in this direct lexer measurement, so each input reaches the reader. A statement holding a `$` or a `\` pays the second read, and one holding a `\` four more for the session readings: no budget covers those, and no statement of an ORM holds them unless its values are inline.
- `tests/fastapi/test_sql_sink_overhead.py`: SQL listener with `security-sinks` request-value matching on and 32 non-matching request values per request (measured 2026-12-06, `-n 0`, `paired` against bare SQLAlchemy; direct `RequestValues.match` base: 0.95 µs repeated, 1.58 µs unique miss, 72.2 µs 16 KiB). Seven budgets:
  - `test_sql_sink_repeated_statement_within_budget`: repeated statement, 70 µs per statement (measured base 34.6 µs, noise 1.4 µs; SQL Trace base 32.2 µs here, 46.3 to 49.6 µs on CI runners; 50 µs SQL Trace ceiling + 20 µs margin).
  - `test_sql_sink_unique_literals_within_budget`: distinct literal per call so the miss cache never hits, 400 µs per statement (measured base 179.8 µs, noise 4.1 µs; 300 µs SQL Trace miss ceiling + 100 µs margin).
  - `test_sql_sink_large_statement_within_budget`: distinct ~16 KiB statement, 20 ms per statement (measured base 9.50 ms, noise 0.59 ms; ~2x measured base margin).
  - `test_sql_sink_matcher_added_cost_within_budget`: paired cost of the matcher alone (`SQL Trace on` vs `SQL Trace + matcher`, same repeated statement, 32 values), 20 µs per statement (measured base 5.2 to 10.0 µs across three runs at ~60% CPU load, noise 9.7 to 26.8 µs; ~2x margin over top measured base so a 10x matcher regression fails).
  - `test_sql_sink_matched_mask_sql_within_budget`: `mask_sql` on a short matching statement, 400 µs (measured base 167.0 µs quiet, 176.7 to 208.5 µs under ~60% CPU load; ~2x margin).
  - `test_sql_sink_matched_16k_code_heavy_within_budget`: `mask_sql` on a 16 KiB code-heavy matching statement (1,200 `col = col` pairs), 50 ms (measured base 23.1 ms, and 27.1 to 33.1 ms under ~60% CPU load; ~1.5-2x margin). Note: ~23-33 ms per matched 16 KiB code-heavy statement is far above what an interactive request can afford if triggered on a large dynamic query (`secret_spans` runs `_TEXT_PAIR_V04` on all 1,200 `=` pairs in `masking.py`, ~20 ms, plus `LEXER.scan`, ~9 ms).
  - `test_sql_sink_per_request_budget_within_budget`: 24 distinct 16 KiB code-heavy matched statements in one request through `SinkMatcher.check_sql`, 260 ms (measured base 153.2 ms, noise 7.0 ms, ~1.7x margin; uncapped base before the 64 KiB per-request render budget and `keep_target=False` positions-only fast path was 402.1 ms).
- `tests/engine/collectors/sideeffects/test_store_overhead.py`: what one new unconfirmed match costs a Side Effects read
  when the table is full and the least recently seen one has to make room, 5 us a row, which is 50 ms for a full ring.
- `tests/engine/test_url_sink_overhead.py`: `SecuritySinksSensor` subscribed audit events (`http.client.send` and `urllib.Request`), paired on against unsubscribed off:
  - Short URLs / misses, 6 µs per event (equal to the `processes` sensor budget), except the two 32 non-prefix-value rows, 7.5 µs per event since 2026-12-07 (see "Moved budgets"). Measured 2026-12-06 over 5 runs (`-n 0`, `--runs 5`, ~21.5% CPU): `no request` 0.396 µs median (0.306 to 0.474, noise 0.062), `body chunk` 1.664 µs median (1.530 to 2.727, noise 0.410), `url (matcher on, 1 value)` 3.500 µs median (3.328 to 4.000, noise 0.465), `url (matcher on, 32 prefixed values)` 3.729 µs median (3.383 to 4.808, noise 0.616), `url (matcher on, 32 non-prefix values)` 4.944 µs median (4.716 to 5.236, noise 0.218), `urllib.Request (matcher on, 32 non-prefix values)` 4.293 µs median (4.174 to 4.405, noise 0.421).
  - Long 1 MB `urllib.Request` URL cut to 8 KiB (`MAX_FIRST_LINE = 8192`) before parse/hash, 32 non-prefix values, `stopped == 0`: 1.45 times the bare search over the cut since 2026-12-30, 1.40 times from 2026-12-12, 1.25 times before (see "Moved budgets"); the absolute 100 µs it replaced was set on a measured base of 44.055 µs median (2026-12-06, 5 runs `-n 0`, ~21.5% CPU, 40.820 to 46.405, noise 2.120 µs).
  - Matched `http.client.send` path (request entry created once outside timed loop, `Url` parse + `target()` + `_build_rows` + `TeeSink.offer`): 120 µs per event (measured base 2026-12-06, 5 runs `-n 0`, ~21.5% CPU: 64.565 µs median, 57.495 to 67.745, noise 1.920 µs; ~1.9x margin).
- `tests/fastapi/test_mask_error_overhead.py`: `mask_error` on a log line, 350 µs per line. That is about 2x `fa2d51e`, the tree the masking redesign started from: a line with no SQL marker takes the path of `mask_text`. `test_error_text_overhead` times the facade's `error_text`, the call the log tail makes, on the same line against the same budget. Measured 2026-11-08 on the SQL output architecture (Task 32, five runs alone, `-n 0`): `mask_error` 236 µs median (173 to 251), `error_text` 233 µs median (181 to 248), noise 11 to 15 µs. The facade adds no pass.
- `tests/engine/insights/test_pool_sizing_budget.py`: the pool sizing report, 2 s, over one request with 4,000 checkouts and over a full journal of 25,000 checkouts of 100 pools. Measured 2026-12-23, `-n 0`, Windows, Python 3.13: 0.08 to 0.09 s and 0.70 to 0.76 s. Merging the SQL of a request per checkout, and what a request held per pool, took 3.4 to 3.8 s and 5.0 to 5.2 s.
- `tests/fastapi/test_live_activity_overhead.py`: the Live Activity read over a full runtime journal (50,000 events: 40 % SQL with a different literal in every statement, 20 % HTTP on distinct routes, 30 % log, 10 % exception), the production `activity_report` at the default limit, best of three, against an absolute 50 ms (`check_wall_budget`, so the file runs alone in each leg's `-n 0` budget step). Two budgets: `test_live_activity_read_over_a_full_ring_budget` (the default read, 200 rows of the four types) and `test_live_activity_text_read_over_a_full_ring_budget` (`q=owners`). No masking cache survives a read, so every read is as cold as the first. Measured 2026-12-07 on one workstation, five runs alone with `-n 0`, CPU load 16 to 44 %: default 17, 18, 18, 20 and 37 ms; text 16, 17, 17, 18 and 35 ms. No CI or sbx runner number yet; the 50 ms ceiling is the plan's and is never raised.

- `tests/pytest_plugin/test_http_security_overhead.py`: the HTTP security observer (lane T1), observed against bare, one exchange each. ASGI (`ObservedASGI` over a Starlette route): 30 µs; Windows 11, CPython 3.13, `-n 0`, six runs: 6.2 to 14.9 µs (noise 0.4 to 12.4 µs). WSGI (a patched Flask `wsgi_app`): 150 µs; the same runs: 33.6 to 109.2 µs (noise 22 to 71 µs), about a quarter to a third of the bare request (136 µs). The WSGI cost is the second `url_map` match the plan fixes (about 15 µs to bind the adapter and 20 µs to match, each measured with `timeit`): Flask makes its own match on the same request. Neither budget is raised to pass; both are first numbers, for the owner to confirm.

CI's coverage job deselects them because coverage tracing distorts timing. Every other test job runs them.

## How they measure

Each test runs the same workload with the hook on and off, in one process. Rounds alternate on/off and the side that goes first swaps every round (`tests/overhead.py`). The fastest round of each side is kept, because contention only adds time.

Both rules exist to prevent machine noise from distorting the measurement:

- **Alternating on and off.** A runner can slow down for seconds at a time. Timing all off rounds before all on rounds puts that slowdown on on, reporting 60 for a true cost of 10 in `tests/test_overhead_harness.py`.
- **Swapping which side goes first.** The first round after a switch pays for a cold cache. Always running off first charges that penalty to off and hides overhead, reporting -40 for a true cost of 10 in `tests/test_overhead_harness.py`.

### Round size: many short rounds beat a few long ones

The minimum works only if some rounds of each side run without contention. On a shared runner (four vCPUs, `pytest -n auto` workers alongside) the machine slows down in waves lasting a fraction of a second. A round longer than a wave always overlaps one, so its minimum still carries contention and the on-minus-off difference swings by more than the budget.

The SQLAlchemy lazy-load budget (`tests/engine/test_n_plus_one_overhead.py`, 35 µs per lazy load) hit this. A lazy load costs about 200 to 450 µs of wall time on a runner. With 21 rounds of 1,000 lazy loads (about 0.3 s per round), CI failed now and then on different jobs: for example "overhead 49.9 µs, noise 148 µs". The test now runs 1,001 rounds of 20 lazy loads (about 5 ms per round), for the same total work and wall time. It still measures real lazy loads through the production hooks that `sqla.attach_session()` attaches.

Measured on a workstation already at 60% CPU from other jobs, with five repetitions per shape:

| Shape | Overhead, no injected cost (µs) | Spread | With 50 µs busy work in the hook (µs) |
|---|---|---|---|
| 21 × 1,000 loads | 11.0, -37.9, -27.3, 58.0, 5.9 | 96 | 81.7, 55.2, 71.4, 67.6, 119.7 |
| 1,001 × 20 loads | 12.4, 11.0, 11.7, 17.5, 15.2 | 6.5 | 69.3, 75.9, 74.8, 73.5, 63.5 |

**Blind spot: costs rarer than once per round.** The minimum bounds only work that recurs in every 20-load round. A cost paid in bursts further apart passes, even if its amortised total is over budget. An independent review measured this: 4 ms of busy work every 100th lazy load (40 µs amortised) passed 4 runs out of 4, because the fastest "on" round was a clean one. The same 40 µs paid every load, every 4th load or every 20th load failed every time. Today's hook has no such periodic path: no bounded buffer, counter or flush in `_record_relationship` / `_lazy_seen`. If one is ever added, give it its own test: one long timed run of the whole workload on each side, checking total time divided by lazy loads, so a rare burst counts at its amortised weight.

The reading is also not quite "per lazy load in steady state". `detach_session()` clears `_lazy_seen`, so in every round the first lazy load pays the full first-seen observation (1 load in 20, against 1 in 1,000 before). This over-reports, which is the safe direction.

**Noise column.** For short rounds, `noise` (median minus min of one round) describes how much a single 5 ms round varies, not how stable the minimum is. It stays far above the overshoot even for a real regression, so the "suspect a busy machine" hint is not evidence for this test. Use the paired runs and the comparison against main from the checklist below.

CPU time (`time.thread_time`) would not help. The variation is in how fast the CPU runs, not in time spent descheduled: QueryThreadCycleTime showed the same spread. On Windows, `thread_time` also only ticks every 15.6 ms. The harness (`tests/overhead.py`) is unchanged, so the other budget tests mean what they did. A budget test that flakes the same way should get shorter rounds before anything else.

## Reading a failure

The failure message prints overhead, noise, and min/median/max per side.

Noise is how far the fastest round moves between the first and the second half of the run, on the less stable side. The overhead is a difference of two minimums, so the question is how much a minimum depends on which rounds were timed. A busy stretch moves it. A wide but steady spread of single rounds does not, which is normal when there are many short rounds. If the overshoot (overhead minus budget) is within the noise, the message says so: suspect the machine.

Until 2026-11-03, noise was the median minus the min of one side. With many short rounds (the lazy-load budget, 1,001 rounds of 5 ms) that figure stayed between 124 and 274 µs even for real regressions. Every injected regression then printed "suspect a busy machine". `tests/test_overhead_harness.py` holds the cases that tell the two definitions apart. Noise figures in older job summaries and in the known numbers below use the old definition.

## Is it a false positive? A checklist

Follow these steps when a budget test fails:

1. **Read the noise in the message.** Check if the overshoot sits within the reported noise. Low noise means a real rise: an overshoot well past the noise is not a busy runner. Never blame the runner without a noise figure.
2. **Run the check script locally.** Run `uv run python -m scripts.dev.overhead_check <test> --runs 10` locally; then with `--load` to see how it behaves on a busy machine.
3. **Compare against main.** Run the same on a clean worktree of `origin/main`. If main fails the same way, it is not your change.
4. **Evaluate the result.** Only a failure larger than its noise, that also does not happen on main, is a regression.

## Watching the trend

Every CI run appends a row per budget test to the job summary (overhead, budget, noise). Compare runs there before deciding a number moved.

## What never to do

- Raise a budget to pass.
- Mark a budget test slow, skip or deselect it.
- Retry until green.
- Change the harness without a separate PR and a test seen red first.

Moving a budget is a product decision for the owner, with the measurements in the PR.

## Known numbers (2026-10-31)

Capture overhead measured 0.12 to 0.18 ms per request.

Under bursty load (every core busy 0.7 s, idle 0.7 s) the old sequential harness failed 3 of 12 runs (0.530, 0.244 and 0.259 ms against a 0.2 ms budget). On a quiet machine it passed 10 of 10 runs.

After the alternating harness, on the same machine and load: 0 of 12 runs failed under load (overhead 0.119 to 0.191 ms, median noise 0.044 ms) and 0 of 10 quiet (0.117 to 0.160 ms, median noise 0.024 ms). The worst loaded run is still close to the budget, so a rare failure on a very busy runner remains possible; the noise in the message tells it apart.

## Moved budgets

### Files sensor 6.0 to 7.0 µs per event (2026-11-30, owner's decision)

`FILES_SENSOR_BUDGET` in `tests/engine/test_sensors_overhead.py` moved from 6.0 to 7.0 µs per audit event.

Why: from 2026-11-28 every Windows 3.14 run measured about 1.33 times slower than before on every row, including the
side with no sensor enabled and the bare audit hook, with the same runner image (`win25-vs2026/20261123.321`), the same
Python (3.14.10) and no change to the sensor code:

| Windows 3.14 run | bare audit hook | files off-side minimum | files, matcher on, 32 values |
|---|---|---|---|
| last passing (`a925b7c6`) | 0.031 µs | 0.554 µs | 4.42 µs |
| failing (`a6e300ba`) | 0.043 µs | 0.737 µs | 6.04 µs |

The cause is most likely the machine, not the code: the `windows-latest` pool appears to have moved these jobs to slower
hardware, since the code-free rows slowed by the same factor. If a later run measures back near the earlier numbers,
the budget can return to 6.0 µs. The worst failing run measured 6.20 µs.

A dedicated sbx cloud box (Linux, 2 CPUs, Python 3.14, 6 rounds of `main` at `a6e300ba`) shows
the same margin problem away from GitHub's pool: the 32-value row measured 5.01 to 6.27 µs, and one round of six went
over 6.0. On a small machine 6.0 µs was already at the edge. Inlining the audit delivery, the journal append and the matcher check gained
about 2.5 % in an alternating A/B against `origin/main` (32 values, minimum 3509 to 3417 ns locally), not the 15 to 20 %
the slower runner needs, so that change was not kept. 7.0 µs leaves about 12 % over the worst run on either machine. The other sensor
budgets are unchanged: the processes sensor measured 4.86 µs on the slower runner against 6.0.

**Faster path, budget kept at 7.0 µs (2026-12-06):** the `RuntimeJournal.offer_flat` fast path and pre-sized flat rows delivered from `FilesSensor.record_flat` through `AuditHub` and `TeeSink` make the 32-value row about 0.23 µs (6 %) cheaper: in 12 alternating rounds against the base (Windows 11, 22 CPUs, Python 3.13.3, `-n 0`, CPU load below 12 %) the base measured 3.36 / 3.90 / 4.27 µs (min / median / max) and the change 3.09 / 3.67 / 4.03 µs, the change faster in 10 of 12 pairs. Earlier single runs suggested a larger gain, but they compared runs taken under different machine loads. The budget stays at 7.0 µs: the slower Windows runners that measured 6.04-6.20 µs would land near 5.7-5.8 µs, too close to 6.0 µs.

### Outbound-URL sensor, 32-value rows 6.0 to 7.5 µs and the long-URL row made relative (2026-12-07, owner's decision)

In `tests/engine/test_url_sink_overhead.py`, the two 32-value rows (`url` and `urllib.Request`, matcher on) moved from
`URL_SENSOR_BUDGET` (6.0 µs per event) to `URL_32_VALUES_BUDGET` (7.5 µs). The long-URL row (a 1 MB URL cut to 8 KiB,
32 values) moved from an absolute 100 µs to `LONG_URL_FACTOR` (1.25) times the bare search it cannot avoid: the URL cut
to `MAX_FIRST_LINE` and the 32-value `in` search over the cut, timed in the same subprocess. The no-request,
body-chunk, one-value and prefixed rows stay at 6.0 µs, and the matched-path row stays at 120 µs.

Why: both budgets were set on a machine or an interpreter other than the one CI uses, and neither moved because the
sensor became slower.

- **32-value rows.** They were set about 10 % under budget on a workstation. On the Windows runner pool, where the files
  sensor budget had already moved for the same reason (above), the worst run measured 6.80 µs. A Linux sbx box on
  uv-installed CPython 3.12, 3.13 and 3.14 measured 4.2 to 5.4 µs, so the interpreter is not the cause here. 7.5 µs
  leaves about 10 % over the worst runner run; the files sensor sits at 7.0 µs.
- **Long-URL row.** Its cost is the search, and the search's speed depends on the interpreter build. On the same Linux
  sbx box the row measured 97 to 100 µs on uv standalone CPython 3.12, 3.13 and 3.14 and 38 µs on the distribution's
  CPython 3.14.10. The base was measured on a Windows workstation at 44 µs, and the worst CI run, on uv standalone
  CPython, at 125.3 µs. An absolute budget would have to be set per platform and interpreter. A budget relative to the
  bare search, measured in the same process, follows the interpreter. The bare search is the production `_scan` over
  the cut, and its fastest round is the base, as the overhead is a difference of fastest rounds. The row still fails
  when sharpit's own work beyond the cut and the search (the audit dispatch, the URL split, building the match text,
  the hash and the matcher's bookkeeping) grows past a quarter of the search.
- **Measured ratio** (one CI run per leg, 2026-12-08; overhead over the fastest bare search): coverage leg 1.073
  (bare 72.0 µs, sensor's own work 5.3 µs), `lowest` 1.070 (75.0, 5.3), `no-sqlalchemy` 1.173 (28.4, 4.9), Windows
  3.14 1.235 (36.8, 8.6). The sensor's own work is close to a fixed cost, not a share of the search, so the factor
  leaves about 1 % headroom on Windows, where the search is fastest. The factor stays at 1.25 (2026-12-11, owner's
  decision): Windows runs have measured 1.235 to 1.29 times, and an occasional miss in that range is rerun. The factor
  moved on 2026-12-12 (below).

The slower search on uv standalone builds is a property of the interpreter: every program on that build pays it, not
only sharpit. Real inputs can cost more than the fixture: an 8 KiB random URL measured 70 to 250 µs on every
interpreter tried, because the search does more work on text with more partial matches.

Return condition: if the 32-value rows measure under 5.4 µs on the Windows runners again for a week, the 32-value
budget returns to 6.0 µs. The relative long-URL budget stays unless a cheaper search than `str.__contains__` is found,
in which case an absolute budget measured on CI's interpreter replaces it.

### Long-URL row factor 1.25 to 1.40 (2026-12-12)

`LONG_URL_FACTOR` in `tests/engine/test_url_sink_overhead.py` was 1.40 until 2026-12-30.

- **Measured.** On the Windows 3.14 CI leg, six runs of `main` and of a pull request on 2026-12-11 and 2026-12-12
  failed at 1.25, measuring 1.253 to 1.321 times the bare search. Passing would have needed 0.1 to 2.5 µs less per
  event, before any margin. A workstation on CPython 3.14.7 measured 1.178 to 1.224 over four runs.
- **Why the factor moved rather than the code.** Building the match text takes 3.56 µs on the workstation and 1.00 µs
  with every safety check removed, so the checks are about 2.56 µs of it. They cannot be dropped, no cheaper form was
  found (a single regular expression takes 26.6 µs), and hashing the 8 KiB text (about 1.8 µs) is what detects a
  repeated URL.
- **Consequences.** The row fails when the sensor's own work passes 40 % of the bare search, against 25 % to 32 %
  measured on the Windows leg. A smaller regression than that passes this row; the other URL sink rows keep their
  absolute budgets.

### Long-URL row factor 1.40 to 1.45 (2026-12-30)

`LONG_URL_FACTOR` in `tests/engine/test_url_sink_overhead.py` is 1.45.

- **Measured.** 44 runs of the Windows 3.14 CI leg from 2026-12-27 to 2026-12-30 measured 1.237 to 1.419 times the bare
  search (median 1.308, 90th percentile 1.382). Three of them, at 1.410, 1.415 and 1.419, were over 1.40. 88 runs of the
  Ubuntu legs measured 1.020 to 1.080.
- **Why the factor moved rather than the code.** Runs of the same source differ by about as much as the whole range.
  Three attempts at cheaper code saved at most 1.5 %. The hash of the 8 KiB text stays: it is what detects a repeated
  URL. The factor is the highest measured value, rounded up to the next 0.05.
- **Consequences.** The row fails when the sensor's own work passes 45 % of the bare search. A smaller regression than
  that passes this row; the other URL sink rows keep their absolute budgets.

### URLs of httpx and aiohttp, 10.0 µs a call without a match (new rows, 2026-12-23)

`tests/engine/test_text_sink_overhead.py` times what the watch of `httpx.Client.send` and of aiohttp's
`BaseConnector.connect` adds to a call. Outside a request the budget is 6.0 µs and for a matched URL 120 µs, as for the
other sinks. A URL compared with 32 values and not matched has a budget of its own, `UNMATCHED_CLIENT_BUDGET`.

- **Measured.** Eight alternating rounds against the version before the text a call was given was compared (Windows 11,
  CPython 3.13.7, a machine at about 18 % load, medians in µs):

  | Row | httpx, before | httpx | aiohttp, before | aiohttp |
  |---|---|---|---|---|
  | outside a request | 0.58 | 0.59 | 0.65 | 0.62 |
  | no match, values a client leaves as they are | 4.61 | 4.38 | 4.94 | 4.50 |
  | no match, values a client may rewrite | 4.70 | 4.96 | 4.69 | 5.24 |
  | one row | 55.3 | 55.3 | 54.7 | 57.7 |

  The template row beside them measured 2.92 and 2.88 µs. Both rows without a match keep the same budget.
- **What the two rows without a match are.** Values of small letters, digits, `-` and `_` cannot be rewritten by a
  client, so only the URL that is sent is compared. For any other value the text the call was given is read from the
  library's own calling function as well. A text that differs from the URL sent, as one with `../`
  or a default port does, is compared too. No row times that: with 32 values it took 20.9 and 21.3 µs against 8.6 and
  8.9 µs for a text that does not differ (five rounds, a machine loaded to where the template row took 4.5 µs).
- **What was made cheaper.** Reading a frame's `f_code` raises an audit event that the sensor's own hook receives, so
  the caller is recognized by its module's name. The URL's parts are checked where they are read, and a URL with nothing
  to decode is compared without being split.
- **Why not the 7.5 µs of an audit event.** The event carries the URL's text. Here the caller's frame, the request and
  the URL's stored parts are read first. At 7.5 µs the row would sit as close to its budget as the 32-value rows of the
  audit event did before a slower runner moved them.
- **Consequences.** The rows fail when the path costs about twice its measured median. For scale, `httpx.Client.get`
  over a mock transport, without a network, took 160 µs on the same machine.

### Outbound HTTP calls, 75 µs a recorded call and 1.0 µs without a recorder (new rows, 2026-12-28)

`tests/engine/capture/test_outbound_overhead.py` times what the wrap of an HTTP client adds to one call, on a function
that returns at once, so the figure holds no network and no client.

- **Measured.** Three times 101 paired rounds of 100 calls in one process (Windows 11, CPython 3.13.7): a recorded call
  added 28.5, 29.3 and 29.0 µs. With no recorder left, as after an uninstallation that finds the wrapper covered by
  another tool, it added 0.15 µs each time.
- **What the recorded call pays for.** The shape of the URL, the masking of its host and path, and one event in the
  runtime journal.
- **Consequences.** The first row fails at about two and a half times its measured cost, which leaves room for a slower
  runner. For scale, `httpx.Client.get` over a mock transport, without a network, took 160 µs on the same machine.

## Removed budgets

### security-logs hook per request (removed 2026-11-04, owner's decision)

`tests/fastapi/test_security_logs_overhead.py` held a 2.000 µs wall-clock budget for what the enabled `security-logs`
panel adds to a 200 request. It is gone, on purpose, as an explicit owner exception to architecture rule 5 for this one
test.

Why: the number it measured is zero by construction. The capture middleware reaches the hook only for a 401 or 403
(`if sent in (401, 403) and wiring.on_security_event is not None`), so on a timed 200 the hook-on and hook-off apps run
the same code. What the test reported was the error of the estimator, and the error is larger than the budget:

- 65 results from 13 CI runs on 2026-11-04: 36 were negative (down to -45 µs, a hook cannot speed a request up), 6 were
  over the budget (2.13 to 21.6 µs; four on Linux 3.14, one of them on `release/0.5.0` before any masking gate), and a
  quiet runner scatters about ±1 µs against a 2 µs budget. A passing run and a failing run of the same code, hours apart.
- A control with two identical hook-off apps, 12 fresh processes: -3.8 to +3.7 µs, as wide as the real pair.
- The `noise` figure cannot see the cause. A constant offset between two apps is the same in both halves of the run, so
  it does not show in the split-half gap, and a 2 µs margin is 1.25 % of a 130-160 µs request.

What replaces it: `test_200_request_runs_no_security_logs_code` in the same file. It profiles a round of 200 requests and
asserts that no function of `engine/capture/securitylogs.py` is entered, and that a 401 does enter it (so the profile can
see the lane). It was checked to bite: with the guard in `capture.py` changed to call the hook on every request, it fails
on `assert ['hook', ...] == []` (110 calls). The 0.2 ms capture budget still covers the middleware as a whole.

This is not a precedent. A budget that measures real work (the other budget tests time 20 to 50 µs per call, or 0.2 ms)
stays, and moving one is still the owner's decision with the measurements in the PR.
