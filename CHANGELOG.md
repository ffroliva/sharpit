# Changelog

All notable changes to sharpit are documented here. The format follows [Keep a Changelog](https://keepachangelog.com/en/1.1.0/)
and the project uses [Semantic Versioning](https://semver.org/).

## [Unreleased]

### Added

- Profile resources in Runtime Insights, ported from BootUI and adapted for Python:
  `POST /sharpit/api/runtime-insights/resource-profile` starts a session that reads the stacks of the application's
  threads every 50 ms, less often once that takes more than 3 % of one processor, `POST .../stop` ends it, and `GET` returns its state or its results. The report lists, for each
  route, the samples of threads that were not waiting and the frames that had most of them. It covers `async` and `def`
  endpoints, background tasks and tasks that a request starts; work whose request cannot be read counts as outside
  requests. A session lasts `SHARPIT_RESOURCES_JFR_MAX_DURATION` (30 seconds by default, 1 to 600), one runs in the
  process at a time, and nothing runs without one. Allocations and pinned threads are not measured in Python: those keys
  are `null`. The profile is unavailable on a free-threaded Python build.
- A finished Profile resources session is compared with the one before it, or with a pinned baseline:
  `POST /sharpit/api/runtime-insights/resource-profile/baseline` pins the last finished session and `DELETE` clears the
  baseline, each answering 409 with the reason when it is refused. The comparison lists the routes and frames that grew,
  shrank, are new or are gone. A baseline lives in the memory of the process and belongs to one application.
- The tool `get_resource_profile` (MCP and `sharpit resource-profile status`), whose query filters routes, frames and
  statuses of the comparison, and four actions, over MCP and the command line: `sharpit resource-profile start` and `stop`, and
  `sharpit resource-profile baseline pin` and `clear`.
- `--sharpit-runtime-gate request-input-in-sink` (ini `sharpit_runtime_gate`), ported from BootUI: a pytest session fails
  when a path or query value of a request reached a SQL text, a command, a file path, an outbound URL, an expression or a
  template unchanged. It also fails when the session cannot tell, which `--sharpit-allow-unknown` does not cover. The
  applications and xdist workers of the session are judged together. The terminal, the JSON report, the JUnit file and
  the SARIF log name the call sites, or what was watched and every limit, and never a value of a request. A session that
  imports aiohttp finds violations but cannot pass. Neither can one whose plugin module calls `gc.freeze()` after
  `sqlite3` is imported and before sharpit looks for open connections: Side Effects names that as a gap too.
- Beside a tool that listens to handled exceptions, as the plugin's swallowed-exception gate, the `security-sinks`
  sensor compares the URLs of `AsyncClient` of httpx and httpx2 through a plain function that `send` calls. It did not
  compare them there.
- Runtime Insights displays `unlistedReason` when an unlisted observation is opened, formats machine and call-site
  evidence columns in monospace, states the omitted row count when an evidence table is truncated, links exemplar
  request ids to `#/activity?request=<id>`, matches check titles and limitations in search, and recognizes `EVALUATED`
  and `NOT_APPLICABLE` check statuses in styling and empty-list coverage notices.
- Live Activity fetches `GET /sharpit/api/activity/request/{id}/journal` in the request profile drawer and renders
  route standing, a null-safe SQLAlchemy ORM session summary, the ordered request timeline (outbound HTTP calls, ORM
  flushes, SQL, connections, transactions, logs, and GC pauses worded as completed during the request, shown 200 rows
  at a time with a count and a button to reveal more), touched resources, and deduplicated notes, with empty-timeline
  wording that stays true when adaptive sampling did not select the request's children or a source panel is switched
  off.
- The `transaction-across-remote-call` Runtime Insights check, ported from BootUI, reports a transaction that was still
  open when an outbound HTTP or AI call of 20 ms or more started: the line that opened it, the call, how long the
  connection was held and, when the pool size is known, the request rate at which the route alone would use every
  connection. The advice depends on whether the transaction wrote, and says that SQLAlchemy keeps a transaction from
  the first statement until `commit()`, `rollback()` or `close()`, so a session dependency holds it during an awaited
  call.
- `route-time-breakdown` has the phases `REST client` and `AI calls`, ported from BootUI. Calls at the same time, and an
  HTTP call inside an AI call, count once. A call whose time was not recorded stays unattributed, and a limitation says
  how many requests had one.
- The runtime journal records the outgoing HTTP calls of httpx, requests, urllib3, `urllib.request` and aiohttp as
  `rest-client` events, one for each call, and the profile of a request shows them on its timeline: method, host, shape of
  the path, status, duration, and whether the call held the event loop. A path keeps ordinary words such as `users` and
  versions such as `v1`; every other segment reads `{…}`, because the address of a webhook is its credential. The query,
  the user information, headers, bodies and exception texts are never kept. A call ends with the head of its response, so
  the time to read a body is not counted. `errors-behind-2xx`, `route-latency-outliers`, `split-transaction-writes`,
  `work-after-response`, `route-time-breakdown`, `connection-reacquisition`, `pool-demand` and the pool sizing report
  read the events. A client that another tool has replaced is named in a log warning as not observed.
  `SHARPIT_RUNTIME_JOURNAL_SOURCES` without `rest-client` wraps no client.
- The `gc-inflated-latency` Runtime Insights check, ported from BootUI, compares a route's slowest requests with its
  others: it reports a route when garbage-collection pauses of 1 ms or more completed during at least two of the slowest
  requests, and at least twice as often as during the others. It says that a pause completed during a request, never that
  it caused the latency. While requests are recorded, sharpit keeps one function in `gc.callbacks` to measure the pauses,
  and it changes no setting of the collector. The pauses are the `gc` source of the runtime journal, and the `http` event
  of a request has their number in `gcPauses`, the time they overlapped it and the oldest generation. Suspending the recording removes the function. On a
  free-threaded Python build the pauses are not assessed, and the check says so.
- The console shows adaptive request sampling (`SHARPIT_RUNTIME_JOURNAL_SAMPLING_ENABLED=true`). Live Activity has a line
  with its state now (`active` above the threshold, else `quiet`) and how many requests were selected and not selected,
  and marks the error rate and the latencies as sampled once a request was not selected. The drawer of a request that
  was not selected says that its total SQL time and share are unknown.
  `#/activity?request=<id>` opens a request by its id. Runtime Insights names a sampled capture window, and Side Effects
  says how many requests were not checked in full. A number that is not known reads "unknown". With sampling off, the
  default, the three pages look the same and send the same requests as before.
- `GET /sharpit/api/activity` has `sampling` (null while sampling is off), `GET /sharpit/api/activity/request/{id}` has
  `childrenSampled`, and `GET /sharpit/api/side-effects` and `GET /sharpit/api/side-effects/sensor` have
  `requestsNotSampled`. The last two are null when the value is not known.
- The `oracle` panel, ported from BootUI, reports what Oracle Database 19c or later knows of itself: vital signs and DB
  time, sessions and locks, statements, wait events, tables, indexes, tablespaces and settings. It reads on request only,
  with `POST /sharpit/api/oracle/read` or `sharpit db oracle read`, in a read-only transaction on the application's own
  SQLAlchemy engines (python-oracledb, sync and async). `GET /sharpit/api/oracle`, `sharpit db oracle report` and the MCP
  tool `get_oracle_report` return the last read. BootUI also serves the read over MCP; sharpit does not. No view of the
  Diagnostics Pack or the Tuning Pack is queried, and a missing grant affects its own section only. The row limits are
  `SHARPIT_ORACLE_MAX_*`. The console page shows the last report, and only its button starts a read; a value that could
  not be read is shown as unknown, and a skipped or failed section names its reason and the grant that it needs.
- The `readonly-candidate-transaction` Runtime Insights check, ported from BootUI 2.8.0 and adapted for SQLAlchemy
  2.0, reports routes whose committed read-write ORM transactions changed no entity and issued no write. Implicit
  rollbacks from closing a read session without committing are ignored, and so are transactions that no ORM session
  committed. A statement counts as a read only when each part of it is known to read in its own database (PostgreSQL,
  MySQL, MariaDB or SQLite). It is judged once, as it was sent, and the `sql` journal event keeps only the answer in the
  new field `sqlEffect`: `read`, `write` or `unknown`. Functions that are not listed, `SELECT ... FOR UPDATE`, statements
  over 20,000 characters and incomplete ORM sessions cannot be judged, and a route with one of them is no candidate,
  also when it ran in a transaction that did not commit. Advice recommends omitting `session.commit()` for reads and
  using `execution_options(postgresql_readonly=True)` on PostgreSQL only.
- The `connection-reacquisition` Runtime Insights check, ported from BootUI 2.8.0 and adapted for SQLAlchemy 2.0,
  reports routes whose ORM session re-acquires a connection from the same engine (excluding multi-engine
  `Session(binds=...)` transactions via the new `maxPoolAcquisitions` field on `orm` events), exempts two borrows
  known to be cheap around an outbound HTTP or AI call, keeps the two-borrow `commit()` then `refresh(obj)` pattern unlisted by
  default, and suggests `flush()`, `refresh()`, then `commit()` together with `expire_on_commit=False`, and loading
  the relationships that the response reads before the commit, with a warning about stale values.
- Three ORM Runtime Insights checks (`slow-flush`, `orm-auto-flush`, `large-persistence-context`) and the `ORM
  flushes` phase of `route-time-breakdown`, ported from BootUI 2.8.0 and adapted for SQLAlchemy 2.0
  (`session.no_autoflush`, `session.execute(insert(Model), rows)`, `execution_options(yield_per=...)`,
  `session.expunge_all()`, and column selection). Weak-identity-map entity counts are shown as lower bounds (`at least
  N`, true for each request counted), incomplete ORM timings and unknown-origin flushes are reported as unknown or
  uncounted rather than zero, and routes without recorded ORM sessions report `NOT_APPLICABLE`.
- The runtime journal records the `orm` source: one event for each SQLAlchemy ORM session of a request, with its
  statements, connection acquisitions, flushes (automatic, explicit, and at a commit), flush time without the statements,
  and the largest number of entities seen in its identity map, which is a lower bound. Entities, parameters and
  statements are never recorded. The request profile in Live Activity and the route latency outliers show these numbers.
  What sharpit cannot know is reported as unknown: the statements of two sessions on one connection or of a transaction
  that began before the listeners, and the origin of a flush behind a wrapper. A request that stays open publishes a
  session once it is gone, and keeps at most 100 at a time; the others are counted as dropped.
  Sessions of `AsyncSession`, `scoped_session` and subclasses of `Session` are included. The listeners need SQL tracing
  on and `sqlalchemy.orm` imported by the time the application starts.
- The `work-after-response` Runtime Insights check, ported from BootUI, reports SQL, commits, email, AI calls,
  outbound HTTP calls (through `httpx`, `requests`, `urllib3`, `urllib.request` and `aiohttp`) and failures recorded
  after the last response body byte. It names where they ran: `BackgroundTasks` or middleware, the exit of a `yield`
  dependency, or a task or thread that the request started. Broker messages are not recorded, so they are not reported.
  The outcome of a commit is
  reported as unknown unless its error left the request, because a commit is recorded before the database answers it.
  Work that starts more than 5 minutes after its request, or whose request is not retained, is counted as unknown.
  Closing a session is not work. The `http` journal event has the new fields `responseEndedAt` and `callEndedAt`.
  The duration of a request, in that event and in HTTP Exchanges, now includes handing the last body part to the
  server.
- The `event-loop-blocking` Runtime Insights check, ported from BootUI, reports SQL statements of a synchronous driver
  that ran on the event loop: a synchronous engine or `sqlite3` used in `async def`. One statement is enough, and from
  three requests on the row says that it recurs. It gives the call site and the time the statements took. The same code
  in `def`, `run_in_threadpool` or `asyncio.to_thread`, and an asynchronous engine, are not reported. Neither
  are statements of a WebSocket handler, which belong to no request. The check also reports calls of a synchronous HTTP
  client (`httpx.Client`, `requests`, `urllib3`, `urllib.request`) that ran on the event loop, by method, host and shape
  of the path. The `sql` journal event has the new field `onEventLoop`, which is null when it is not known.
- `pytest --sharpit` can fail a test that writes a secret to its output. Declare made-up secrets in `sharpit_canaries`; the new `sharpit.secret-output` gate looks for them in the log records, stdout and stderr pytest captured during a test's setup, call and teardown. Off until a secret is declared (#488).
- `SHARPIT_RUNTIME_JOURNAL_SAMPLING_ENABLED=true`, ported from BootUI, records only some of the requests while more than
  `SHARPIT_RUNTIME_JOURNAL_SAMPLING_THRESHOLD_PER_SECOND` (100) arrive in a second, down to about
  `SHARPIT_RUNTIME_JOURNAL_SAMPLING_TARGET_PER_SECOND` (50) and at least
  `SHARPIT_RUNTIME_JOURNAL_SAMPLING_PER_ROUTE_FLOOR_PER_SECOND` (5; 0 disables the floor) of each route. A request that failed or was slow is
  kept, every request counts for its route, and Runtime Insights reads only the requests recorded in full. It is off by
  default, where BootUI's is on, and a test session of the pytest plugin records every request. Each worker process
  decides alone. SQL Trace and its insights, Transactions, HTTP Exchanges, SQLAlchemy Statistics and the database rule
  DB-RUNTIME-001 say how many requests were kept once one was left out.
- `SHARPIT_VULNERABILITIES_PROVIDER=snyk`, ported from BootUI, asks the REST API of Snyk for the issues of each installed
  package. It needs an API token, the id of the organization and, outside the default region, the address of the region
  (`SHARPIT_VULNERABILITIES_SNYK_*`). Snyk limits this API to Enterprise plans and to 180 requests per minute; when Snyk
  refuses a request for one of these reasons, the scan stops and keeps what it has. The provider was checked against
  Snyk's documentation and local test servers, not against a real Snyk account.
- `SHARPIT_VULNERABILITIES_PROVIDER=nexus-iq`, ported from BootUI, asks a Sonatype Nexus IQ server (Sonatype Lifecycle)
  for the advisories of the installed packages. It needs the server address, a user name and a token
  (`SHARPIT_VULNERABILITIES_NEXUS_IQ_*`), and no registered application. A package that Nexus IQ does not recognize, or
  an answer that cannot be matched to the request, makes the scan `PARTIAL`. The provider was checked against Sonatype's
  documentation and local test servers, not against a real Nexus IQ server.
- With `SHARPIT_VULNERABILITIES_NEXUS_IQ_APPLICATION_ID`, and optionally `SHARPIT_VULNERABILITIES_NEXUS_IQ_STAGE_ID`, the
  Nexus IQ provider also lists the newer versions that Nexus IQ suggests for each affected package, ported from BootUI.
  When the application is not found or a lookup fails, the findings stay and the scan is `PARTIAL`.
- `SHARPIT_VULNERABILITIES_PROVIDER=dependency-track`, ported from BootUI, reads the findings of one OWASP
  Dependency-Track project for the installed packages. It needs the server address, an API key with `VIEW_PORTFOLIO` and
  `VIEW_VULNERABILITY`, and the project (`SHARPIT_VULNERABILITIES_DEPENDENCY_TRACK_*`). By default it only reads. A
  package that is not in the project, or a list that was not read in full, makes the scan `PARTIAL`.
- `SHARPIT_VULNERABILITIES_DEPENDENCY_TRACK_UPLOAD_BOM` (default `false`), ported from BootUI, uploads a CycloneDX bill
  of materials to the Dependency-Track project before each scan, which replaces the component list of the project. It
  holds the name, version and package URL of all installed packages, and nothing is uploaded when one of them cannot be
  read. The report before the scan, the tool list of the command line and the result name the server and the project.
  sharpit cannot confirm that the analysis on the server has ended: a scan with an upload is `PARTIAL`, and its evidence
  holds that limitation.
  `SHARPIT_VULNERABILITIES_DEPENDENCY_TRACK_AUTO_CREATE` (default `false`) also creates a project given by name and
  version.
- `GET /sharpit/api/database-connection-pools/sizing`, the read tool `get_database_connection_pool_sizing` and
  `sharpit db pool-sizing`, ported from BootUI, say for each SQLAlchemy pool what the recorded checkouts show about its
  maximum size: `INSUFFICIENT_EVIDENCE`, `NO_RESIZE_NEEDED` under the observed traffic, or `SHORTEN_HOLD_TIME_FIRST`.
  The report proposes no size, because SQLAlchemy does not report how long a checkout waited; a figure that is not known
  is `null`. It covers one process. While low-footprint mode holds the recording, the result of the tool names the
  paused captures in `lowFootprint`.
- The Connection Pools page has a "Pool sizing" tab, ported from BootUI, with the status, the measured values, every
  limitation and the steps to verify for each pool. A value that was not measured reads "not known". "Copy for AI"
  previews the same content as Markdown without the host, port and database name. The report is requested only when the
  tab is opened.
- With a baseline, the SARIF log carries the digest of the baseline file and its new, present, fixed and inconclusive
  counts, ported from BootUI, and one note, `SHARPIT-BASELINE-INCONCLUSIVE`, when entries are inconclusive.
- Each rule in the SARIF log of `--sharpit-sarif` has a name, a short text, a level and its advisor as a tag, ported from
  BootUI; rules of the `security` advisor also have a `security-severity`. The run has the properties
  `routesNotExercised`, `checksNotRun`, `eventsDropped` and `requestsNotSampled`, which are `null`: a pytest session does
  not measure them yet. Rule, notification and fingerprint ids are unchanged.
- `sharpit config`, `mappings`, `beans`, and `loggers` accept `--offset <n>`, and `get_config`, `get_mappings`,
  `get_beans`, and `get_loggers` accept `offset`, so results past the first page can be read. The plain-text output
  names the next offset when more results remain.
- `GET /sharpit/api/overview` (and `get_overview`) emits `sharpitVersion`, `pythonVersion`, and `pythonImplementation`
  alongside the deprecated BootUI-named aliases `bootUiVersion`, `javaVersion`, and `javaVendor`.
- `GET /sharpit/api/fastapi-security`, `GET /sharpit/api/fastapi-security/endpoints`, and `get_fastapi_security` emit
  `authenticationMechanismFound`: `true` when a FastAPI security scheme (HTTP or WebSocket route) or a Starlette
  authentication backend (application or mount) was found. A `false` carries a limitation: hand-written authentication
  is not detected. `springSecurityPresent` is a separate field and still states whether a FastAPI application was found.
- `SHARPIT_ADVISORS_REQUIRE_DISMISSAL_NOTE` (default `false`), ported from BootUI's `require-dismissal-note`, refuses a
  finding dismissal without a note. Whole-rule dismissal is unchanged. The console has no note input, so with the
  setting on it refuses to dismiss a single finding.
- Security advisor rule SEC-AI-001 (high) reports an AI chat or MCP route that no security scheme guards. Versioned
  paths (`/v1/chat`, `/api/v1/chat`) and the OpenAI-compatible `…/chat/completions` are recognised. The rule reads
  route paths and the security model only; a mounted app, a custom or optional dependency, or a middleware that could
  refuse a request leaves the route unknown, and the skip reason names the middleware. CORS, GZip, HTTPS redirect,
  session, trusted host, proxy header and sharpit's own middleware do not. An application without such a route does
  not evaluate the rule.
- Security advisor rule SEC-SRC-002 (low) reports a call of `hashlib.md5` or `hashlib.sha1` in the application's
  source, and of `hashlib.new` for MD5, MD2 or SHA-1, unless the call passes `usedforsecurity=False`. Both remain fine
  for checksums and ETags; the finding asks to check that the digest protects no password, signature, or token. When
  the rule finds no such call but the algorithm of a `hashlib.new` is not a literal, the report calls it unknown, names
  the first place, and the scan is partial.
- Rule-based advisor panels (not Dependencies) have "Copy for AI" on each rule and "Copy visible findings" beside the severity filter, ported from BootUI. Both open a preview of the Markdown, list what it leaves out, and copy it to the clipboard. The export is built in the browser from what the panel already shows; no request is made.
- Advisor reports compare each scan with the one before it, ported from BootUI: `violationDetails.changes` counts the
  new, resolved, unchanged and unverified findings, per datasource for the database advisor. A rule that failed, was
  skipped or lacked evidence leaves its findings unverified and never counts them as resolved.
- The Pentesting report and the `pentest_scan` summary carry `violationDetails`.
- The database advisor's `suppression` block lists the dismissed findings with their state in the last scan, those
  without a note first when there are more than 100.
- Runtime Insights check `large-result-set`, ported from BootUI, reports a SELECT that returned 500 rows or more, or an
  unlimited one that returned 100 or more beside a page of the same table. It judges psycopg 3, asyncpg and PyMySQL
  results that are not streamed; a SELECT whose row count is not known is counted as not judged.
- A failed database connect appears in the runtime journal and the request timeline with its exception class and
  SQLState, ported from BootUI. The message, user and password are never stored; the data source name holds the host,
  port and database. The time waited is reported as unknown, because SQLAlchemy does not report it. A connection refused
  to asyncpg and a failed `Engine.raw_connection()` do not appear, because SQLAlchemy fires no event for them.
- Runtime Insights check `pool-demand`, ported from BootUI, reports the connection checkouts that timed out and their
  routes. BootUI names the data source; SQLAlchemy does not report which pool a timeout came from, so the finding lists
  the pools known in the process, by name, with the limit, the pool timeout and the most connections sharpit saw checked
  out at once of each, which is a lower bound. It also shows the share of hold time spent outside SQL per data source.
  SQLAlchemy does not report how long a checkout waited, so a data source whose waits are not ruled out is reported as
  undecided with the reason, such as a pool that was full at least once or a failed connect. For the others the check
  states only what was recorded; a wait while connection attempts were failing is not seen. No pool size is suggested.
  When a request held several connections at once, the finding says that such requests can wait for each other and
  advises one connection or session per request.
- `POST /sharpit/api/activity/journal/clear`, ported from BootUI's **Clear recording**, empties the runtime journal, the
  Side Effects rows and the retained HTTP exchanges. It needs the body `{"confirm": true}`; the counts since startup
  stay, and a running request that loses a recorded event to the clear is left out of Runtime Insights.
- `SHARPIT_SQL_TRACE_RESERVED_SHARE_PERCENT` (default `25`), ported from BootUI, reserves a share of the SQL Trace buffer
  for the most recent failed and slow statements, and `retention` reports it. sharpit reserves the same share again for
  the most recent other statements of HTTP requests, so a background job no longer evicts those, whether its own
  statements are fast, slow or failed (#476). A statement counts as one of a request until the request's ASGI call
  returns, which is after the response has ended: the teardown of dependencies, such as a commit after `yield`, and
  `BackgroundTasks` count. A task or a thread that outlives that call keeps the request id and takes none of that
  share. Above `50` the second share gets only what the first leaves, less one slot for the newest statement: of 200
  slots, `75` reserves 150 and 49, and `100` reserves 199 and none. `0` evicts strictly oldest first.
- A transaction's `sqlStatementCount` is taken once, when the transaction completes, as in BootUI, and no longer changes
  as the SQL Trace buffer turns over. It is `null`, shown as a dash in the Transactions panel, when a statement recorded
  while the transaction ran had already left the buffer, or when SQL Trace was paused at any time during the
  transaction. Statements missed while SQL capture was suspended for an idle console are not detected when the
  transaction had none recorded before the suspension. A transaction still open counts the statements it ran so far.
  This count and that of a released connection are also `null` when more than 1,000 statements, of any connection, were
  recorded meanwhile: the request waits while they are counted. `warnings`, shown in the panel, names the possible
  reasons while a listed transaction has an unknown count.
- Request-value matching of the `security-sinks` sensor also checks the text given to `eval`, `exec` and `compile`,
  ported from BootUI's expression sink. The Side Effects row names the parameter and never the text, and appears once a
  second request with another value confirms it. Text compiled under a file name other than `<string>` is not observed,
  as by `simpleeval` and `numexpr`. A parameter named like a credential (`new_password`,
  `apiKey`) gives no row.
- Request-value matching of the `security-sinks` sensor also checks the source given to Jinja2 (`Environment.from_string`,
  `Template`, a sandboxed environment, `compile_expression`), ported from BootUI's template sink. A value passed as a
  context variable gives no row. While Jinja2 is watched, the sensor holds one `sys.monitoring` tool id. Text that a
  loader returns (`DictLoader`, `FunctionLoader`), Mako, `string.Template`, Django and Chameleon are not observed. The
  sensor's reason counts the sources it could not check, such as `markupsafe.Markup`.
- Request-value matching of the `security-sinks` sensor also checks the URLs given to `httpx`, `httpx2` and `aiohttp`,
  before the call connects, so a host that does not resolve gives a row too. `requests`, `urllib3` and `http.client` are
  still seen only once connected, and `httpx` only with the URL a call starts with, not one a redirect leads to. A call
  the application makes to itself through `ASGITransport` gives a row. While one of the three libraries is watched, the
  sensor holds one `sys.monitoring` tool id. The sensor's reason counts the requests it could not read. The URL text a
  call was given is compared as well as the URL the library makes of it, so `../admin` in a path gives a row; a `URL`
  object, a request built beforehand, `requests` and `urllib3` are compared only after `../` is resolved.
- The `security-sinks` sensor lists a call that turns external entity resolution on for an `xml.sax` parser or filter,
  adapted from BootUI's XML parser check, with its call site and without a request value. Python's parsers leave external
  entities off, so a parser with its defaults gives no row. `lxml`, another SAX reader and a handler set on a `pyexpat`
  parser are not observed. The sensor is off by default.
- The `security-sinks` sensor lists a call of `hashlib.new` that asks for MD5, MD2 or SHA-1, as BootUI lists a weak
  `MessageDigest`, with its call site. `usedforsecurity=False` gives no row, and the digested data is not read. A direct
  `hashlib.md5()` or `hashlib.sha1()`, `hashlib.file_digest()`, `hmac` and the digests of other libraries are not
  observed; the Security advisor rule SEC-SRC-002 reads the application's source for the first two. `hashlib` is always
  loaded, so the sensor holds one `sys.monitoring` tool id while it is on.
- The `security-sinks` sensor lists a request for DES, Triple DES or RC4, and for AES, Blowfish or RC2 in ECB mode, as
  BootUI lists a weak `Cipher`, with its call site. It observes `Cipher` of `cryptography` and `new` of the
  PyCryptodome modules, under both package names; neither library is imported or required. No key, initialization
  vector or text is read. A constructor written in C or Rust, such as `AESGCM`, and what a library asks of itself are
  not observed.
- `get_side_effects` and `sharpit side-effects` end with `requestValueMatching`, `unconfirmedSinkMatches`,
  `requestValuesHeld`, `requestValueChecksSkipped` and `requestValueChecks`, ported from BootUI, so that "no request value
  reached a sink" can be told from "not checked". A figure that is not known is `-1`, also while matching is set
  but the sensor has not been on. The sensor's reason names four more
  causes of a check that was not made.
- `get_side_effects` and `sharpit side-effects` also answer `requestValueSqlChecks` (SQL statements compared with a
  value of their own request), `requestValuesTooShort`, `requestsWithValues` and `requestValueGaps`: what was not
  compared, by reason, such as a driver called beside SQLAlchemy, a library first imported by a request, a sensor that
  was off, or work after the response. An empty object means that nothing was left out.
  `requestsNotSampled` counts the requests that adaptive sampling left out and that were not checked in full, `null`
  when that is not known.
- During a request the files sensor also compares a path under `sys.prefix` with the request's values, for an
  application that keeps its data in `/usr/local`. A module that Python imports is not compared, and the value of a
  parameter named exactly like a credential adds no row for such a path.

### Changed

- Request-value matching of the `security-sinks` sensor gives no row for a parameter named exactly `password`, `passwd`,
  `secret`, `token`, `apikey`, `api-key`, `api_key`, `authorization`, `proxy-authorization` or `cookie`, as in BootUI. Its
  value is still redacted from process and file rows, which BootUI does not do. A value that is too short, too long or
  past the 32nd of its request cannot be held, and a process, file, SQL or outbound URL row can show it: the limitations
  state how many there were.
- Request-value matching of the `security-sinks` sensor treats `/` and `\` as one separator in a file path, ported from
  BootUI, so `../etc/passwd` is found in a path that Windows wrote with `\`. A parameter name may hold a colon
  (`filter:name`) and is shown as given instead of as `param#` and four digits.
- At its row limit the Side Effects table replaces the least recently seen unconfirmed `security-sinks` match with a new
  one, ported from BootUI. It refused every new match, so one that a second request would have confirmed never appeared.
- A baseline named by `--sharpit-baseline` that cannot be used (missing, unreadable, malformed) fails the run also with
  `--sharpit-allow-unknown`, which let such a run pass, and the terminal and every report say why. A baseline is now also
  refused when it is not strict UTF-8 JSON, is larger than 1 MiB, holds more than 10,000 entries, repeats a key, is empty,
  or is a symbolic link, a named pipe or a directory, and `--sharpit-write-baseline` writes none beyond those limits,
  through a symbolic link, or into a directory that is a symbolic link or a Windows junction. A baseline over 1 MiB that
  release 0.12.0 wrote and read (about 3,600 entries of average length) no longer loads: fix findings, or split the suite
  into runs with a baseline each.
- A refused `--sharpit-write-baseline` changes only the exit status of a run that pytest passed, to `4` as before. It
  replaced any other status of pytest, such as that of an internal error, also with `4`. The refusal is still printed.
- A vulnerability scan that reaches its deadline returns after its advisory fetches have ended, so no fetch thread
  outlives the scan. It could return while they were still running.
- `SHARPIT_VULNERABILITIES_REQUEST_TIMEOUT` limits each OSV and EPSS request as a whole, from connecting to the last
  byte of the answer and including its redirects, as in BootUI. It limited each wait, so a server that kept sending
  slowly could hold a scan past its deadline without an upper bound. An answer that arrives steadily but takes longer
  than the timeout (10 seconds by default) now fails; set a higher value for a slow connection. The host name lookup,
  and trying several addresses of one name in turn, stay outside the limit.
- Runtime Insights lists the routes no request reached also after the journal evicted events: an evicted request still
  counts for its route, as in BootUI. Evicted requests that matched no route, such as a CORS preflight or a static
  file, no longer empty the list: a limitation states their number and that a listed route may have been reached by one
  of them. A 404 for a path that no route and no mount takes leaves no such doubt. A 404 that a middleware hides from
  the router now empties the list while it is stored, when its path fits a declared route: the route may have given it.
  No route is listed when the run called more than 500 routes, a method and a route together being one, and a request
  has no recorded event left; the report then names the settings that enlarge the journal. `exercisedOwnerCounts`
  counts the requests of the whole run instead of the retained ones.
- Runtime Insights states why each of `heap-growth-after-gc`, `changed-code-not-executed`, `proxy-bypass`,
  `transactional-listener-skipped`, `after-commit-writes` and `paged-without-order` does not apply, instead of
  reporting that sharpit has not implemented it.
- The `security-sinks` sensor can be switched on without `SHARPIT_AGENT_SECURITY_SINKS_REQUEST_VALUES=true`. It then runs
  its security checks only and holds no request value. Previously the switch was not offered.
- The Live Activity panel is action-capable, as in BootUI: `SHARPIT_READ_ONLY` and
  `SHARPIT_PANELS_ACTIVITY_READ_ONLY` refuse its action, and `GET /sharpit/api/panels` reports it as read-only then.
- The FastAPI advisor no longer evaluates its framework-neutral checks on an application that serves no FastAPI
  route, such as a plain Starlette application: the scan reports `DISABLED`. A FastAPI application mounted inside a
  Starlette application is still scanned.
- `SHARPIT_VULNERABILITIES_PROVIDER` (default `osv`) and `SHARPIT_VULNERABILITIES_ENABLED` (default `true`), ported from
  BootUI. OSV is the only provider available; any other value disables scanning and never falls back to OSV.
- `SHARPIT_VULNERABILITIES_EPSS_ENABLED` is unset by default and follows the vulnerability provider: enrichment stays on
  for OSV.
- A vulnerability provider that fails unexpectedly gives an `ERROR` report with a fixed message instead of an error
  response, and the exception type is logged.
- An unscanned Dependencies report states why scanning is disabled instead of inviting a scan.
- The `database-connection-pools` panel title is renamed from "Database Connection Pools" to "Connection Pools", matching BootUI; the panel id, routes, tool name, and settings are unchanged.

### Security

- A URL inside a request path no longer shows its credentials when they hold a `;`, or when a proxy merged its `//`
  into `/`. The value of a path segment such as `token=...` is hidden also when it holds a `{`; only the placeholders
  of a route template stay.
- A password with an `@` in it is hidden to its last `@` in log lines, messages and SQL text, and a header value that is
  a percent-encoded URL with credentials is hidden.
- With value capture off, the error of a column type, a bind processor or a `default=` callable that SQLAlchemy wraps in
  a `StatementError` is shown by its class names alone, such as
  `sqlalchemy.exc.StatementError: (builtins.ValueError)`. Its message can hold a bound value, and Exceptions with its
  cause chain, Live Activity, Transactions, Log Tail, Traces, the runtime journal, Health and the Database Advisor
  showed it, as did their MCP tools and CLI commands. What the error was raised from is hidden with it, and so is an
  error the application was handling when the statement ran. SQLAlchemy's own explanation, such as a missing bind
  parameter, is hidden too. Errors of the driver keep their text, and capture on shows every text as before. Still
  shown: the inner error where nothing links it to its wrapper (`exc.orig` logged by itself, its message copied into
  another error or recorded alone on a span), a text cut before the line of the `StatementError`, an unquoted value in
  the text `str(exc)` of a class named like a DB-API one (`DataError`), and an error that `process_result_value` raises,
  which SQLAlchemy does not wrap.
- A key joined to a name (`worker-<key>`, `pool_<key>_0`) and a private key, from `BEGIN ... PRIVATE KEY` to the end of
  the text, are hidden in every answer of the console, its MCP server and the command line, in a downloaded email, and in
  the reports, terminal lines and stderr lines of the pytest plugin. They were shown where no other rule hid the text. A
  value that is sent back to an action or a lookup, such as the name of a logger, a pool or a setting, a route or the
  identity of a dismissed finding, stays as it is in the listing it is taken from. `SECURITY.md` names these fields
  and the forms that are not recognized.
- A secret in the name of a thread is hidden wherever the name is shown. SQL Trace, Live Activity, the request profile,
  Exceptions, Log Tail and its stream, Email and Transactions showed the name as it was. Insights still tell two threads
  apart whose names look alike once they are masked.
- At `METADATA_ONLY` exposure, a secret inside a name is hidden as it is at `MASKED`. A data source whose database is
  named like a key or holds `password=<value>`, for example a SQLite file, was shown as written by the connection pools,
  health, SQL trace, MySQL, PostgreSQL and Alembic panels and by their MCP tools and CLI commands. So was such a value
  inside a thread name, a metric name, an advisor text or the path of an Alembic file that cannot be read. Other names
  stay readable. `METADATA_ONLY` hides such a secret also when secret masking is switched off
  (`SHARPIT_MASK_SECRETS=false`), a setting with which `MASKED` shows it.
- An unusable baseline is reported without a value from the file. A repeated fingerprint was shown in the reports.
- The JSON and JUnit reports are no longer written through a link planted at their temporary file name.
- `--sharpit-sarif` refuses an output path that is a symbolic link, or that lies directly in a directory that is a
  symbolic link or a Windows junction, and no longer writes through a link planted at its temporary file name. The run is then `unknown`.
- An outbound URL row of the `security-sinks` sensor hides its host when the host holds a secret, such as an AWS access
  key ID used as a subdomain, whichever client made the call and at every exposure. Side Effects, its MCP tool and its
  CLI command showed such a host. A JWT or a Google API key in a host that the client wrote in small letters is not
  recognized.
- An invalid `SHARPIT_VULNERABILITIES_OSV_BASE_URI` disables OSV scanning, and an invalid
  `SHARPIT_VULNERABILITIES_EPSS_BASE_URI` skips EPSS enrichment. Both previously fell back to the public endpoint, so a
  mistyped private mirror address sent the dependency inventory or CVE identifiers to a third party. A URI with user
  info, a query or a fragment is now invalid. An unset or blank value still selects the public endpoint.
- The user and password of an Oracle connection string are masked in text and in configuration values:
  `jdbc:oracle:thin:user/password@host`, ported from BootUI, and `oracle://user/password@host` with or without a driver
  name. SEC-SRC-001 reports one written in the source. A connect string without a scheme, `user/password@host:1521/service`,
  is still shown: it has the shape of ordinary paths and addresses.
- The values of the `X-BootUI-Assessment-Id` and `X-BootUI-Pentest-Self` headers are masked, ported from BootUI.
- A path segment written `name=value` whose name ends in a credential word, such as `/proxy/svc_password=value`, has its
  value masked in HTTP Exchanges, security logs, traces and the runtime journal. Names such as `author` and
  `partition_key` are shown, and so is a segment of a route template.

### Removed

- The Copilot, Claude Code and GitHub panels are removed, along with their 14 REST and SSE routes, three MCP/CLI tools (`get_copilot_sessions`, `get_claude_code_sessions`, `get_github_dashboard`), three CLI commands (`sessions copilot`, `sessions claude`, `github`), 23 `SHARPIT_*` settings, the GitHub REST client and the `gh auth token` lookup (BootUI 2.8.0 #1853).
- Migration note: applications upgrading from 0.12.0 that still pass any of the 23 retired settings, the `copilot`, `claude-code` or `github` panel ids in `panels=`, or their `SHARPIT_*` environment variables continue to start with a startup warning while those values are ignored; remove the retired options from your configuration.

### Fixed

- Panels that load at the same time no longer disturb each other's reading of the application's routes. A protected
  route could appear as opaque and without a security scheme.
- A complete streaming response is no longer recorded as an error because the server reports the disconnect that
  follows every finished response. A client that leaves before the end still counts.
- A request whose query string is not the bytes that ASGI names keeps its row in HTTP exchanges. Text is read as it is;
  any other object counts as empty, and none of its methods run.
- MySQL reads that hit the wall-clock timeout now copy the collected section list before appending skipped sections, so
  a worker thread that finishes later cannot mutate the returned report or duplicate section entries.
- OSV advisory lookups refuse a blank id, `.` and `..` before a request is made: the request left `/v1/vulns/`.
- The Oracle panel now applies its 32-target cap to Oracle engines only, marks `storage` and `vital-signs` `AVAILABLE`
  when `SYS.V_$UNDOSTAT` or `SYS.ALL_INDEXES` populates rows after earlier queries were skipped or failed, enforces
  `max_settings` across `SYS.V_$PARAMETER` and `SYS.NLS_SESSION_PARAMETERS` while still marking boundary truncation,
  emits the index owner for cross-schema indexes, and updates `SYS.V_$SQLSTATS` to `READABLE` (recording `SYS.V_$SQL`
  as `DENIED`) when the container statement fallback succeeds.
- Security Advisor scan comparison now concludes conditional rules such as `SEC-AI-001` when their applicability check
  cleanly returns false on a complete scan, so adding the first or removing the last public AI/MCP route is reported as
  a verified change rather than unverified.
- Dependency-Track scans now mark a response whose `X-Total-Count` is lower than the received items as `PARTIAL` with
  that cause, and validate `attribution.referenceUrl` case-insensitively as an `http://` or `https://` address.
- The runtime gate no longer passes when it did not read values of a request because of the type that holds them.
- Asyncio tasks in the Threads panel are now sorted by their masked display name rather than their raw name. With more
  than 500 tasks, the raw name still decides which 500 are listed.
- `RequestValidationError` occurrences under a mounted router (including parameterized mounts, nested mounts and
  applications behind a `root_path`) now keep their mount route template prefix instead of dropping it to the
  inner route's path.
- The Security Advisor no longer counts security schemes of routes whose enclosing application is not FastAPI: such a
  route could take over the facts of a route read before it.
- A route whose `methods` hold a value that is not text no longer empties the routes in the console.
- FastAPI dependency providers declared with `Depends(..., scope="lifespan")` (including router-, app-, route-level,
  nested and overridden providers) are now reported with scope `singleton` instead of `request` in Beans A provider
  that is also used per request stays `request`.
- Low-priority frontend routes registered with FastAPI `app.frontend(...)` or `router.frontend(...)` (`_low_priority_routes`)
  are now inspected for Mappings, FastAPI Security, security scheme URLs and Beans while remaining after normal routes;
  routers without `_low_priority_routes` behave unchanged.
- Security dependencies attached to `include_router(...)`, `APIRouter(...)` or `FastAPI(...)` are now inspected for
  OAuth2/OpenID Connect scheme URLs in the Security advisor and for required authentication in the REST API exposure
  inventory, and including the same router twice with different dependencies keeps each route's guards separate.
- With anyio 4.17.0, a synchronous route or an awaitable health check whose worker thread hangs no longer holds the
  pentest scan or the health answer past its time limit.
- The SARIF log of a run whose baseline could not be read says `executionSuccessful: false` and names the reason in a
  notification `SHARPIT-BASELINE-UNUSABLE`. It said `true` and did not mention the baseline.
- The Dependencies page named OSV.dev whatever `SHARPIT_VULNERABILITIES_PROVIDER` was set to. It now names the scanner of
  the report, shows the server's message and the limitations of every result, and says that a package has no findings only
  when the evidence of the scan is complete. Before a scan that uploads to Dependency-Track it names the server, the
  project (by name and version, or by UUID when one is configured), and says that the upload replaces the component list;
  the server's present text stays on the page for as long as a scan can be started from it. A press of Scan first reads
  the report again: when the scanner or that text has changed, the page shows the new text and scans only after another
  press, and without an answer it does not scan. A restart in the moment between that read and the scan is not noticed.
  After a failed scan the previous result stays with its scanner and its time. A running scan shows the elapsed time;
  when another page or client started it, its result appears without a reload.
- After a complete scan whose findings are all dismissed, or triaged as not affected, false positive or accepted risk, the
  Dependencies page says "No open vulnerabilities", no longer "No known vulnerabilities". Its score is green only when
  the evidence of the scan is complete.
- The Scan button of every advisor page gets the keyboard focus back when the scan ends.
- When an upload to Dependency-Track is refused or the server cannot be reached, the message also names the server and the
  project and says that an upload replaces the component list.
- A vulnerability scan is `PARTIAL`, with incomplete coverage, when an installed distribution has no readable name or
  version, for every provider. The message, also before the first scan, says how many there are. Such a distribution was
  left out without a word, or its error ended the scan.
- A vulnerability scan is also `PARTIAL` when a folder on `sys.path` exists and cannot be listed: Python hides the error,
  and the packages in it were left out without a word.
- An installed distribution whose metadata raises a read error no longer ends the package inventory of the
  Vulnerabilities panel: the other packages are listed and scanned.
- With FastAPI 0.166 and later, the Beans page lists the application's own lifespan again instead of a FastAPI internal.
  With FastAPI 0.167 and later, a route guarded by `include_router(..., dependencies=[Annotated[T, Depends(...)]])` is no
  longer shown as unsecured. With Starlette 1.11.1 and later, the security explanation finds a mounted application again.
- A route whose security scheme, or a dependency that contains it, is replaced in `app.dependency_overrides` is no longer
  shown as `authenticated`: its rule is `unknown` and best-effort. Scopes of `Security(..., scopes=[...])` given to
  `include_router` or a router are shown as required roles.
- `--sharpit-write-baseline` keeps the existing file when the run ended with an internal error, was stopped inside its
  last test, collected no test, could not import a test module, or could not write one of its reports. Such a run counted
  as complete, so the baseline was replaced without the findings that were not seen.
- A value that sharpit does not measure is no longer shown as a number. The request timeline read "waited 0 µs" for every
  connection and "-1 statements" while SQL Trace was paused; it now says "wait not measured" and "number of statements
  unknown", and the `connection` journal event carries null for both. The slow-route check of Runtime Insights said that
  an unexplained gap was outside the connection wait; it now names a wait for a pooled connection as a possible cause. A
  transaction's statement count is null, not 0, while SQL Trace is off.
- The body of a redirect from an OSV or EPSS server is no longer read. It was held in memory whatever its size, outside
  the limits for answers.
- On current FastAPI versions, a route from `include_router` keeps its full template, prefix included, in HTTP Exchanges,
  Live Activity and Runtime Insights: `/api/items/{item_id}` instead of the masked path `/api/items/{value}`. Its
  `routeSource` is `FRAMEWORK_TEMPLATE`. Outside `FULL` exposure, a validation error of such a route is recorded in
  Exceptions with the template instead of the request path.
- A secret-shaped part of a declared route or mount path, such as a key in `/hooks/<key>/items/{item_id}`, is masked
  under the default exposure wherever the recorded route is shown. 0.12.0 showed it, for a route declared on the
  application and for a mount path, in HTTP Exchanges, in the request profile and, with the runtime journal off, in Live
  Activity, and in their MCP tools and CLI commands. Exceptions showed it after a validation error of a route declared
  on the application. Outputs read from the journal replaced the whole route by `******`; they now mask that part only.
- The same part is masked wherever the route table itself is shown: Mappings, FastAPI Security (endpoints, middleware
  stacks and the explained route), the error contract, and the findings and notes of the REST API, Security, FastAPI and
  Pentesting advisors and Runtime Insights, with their MCP tools and CLI commands. 0.12.0 showed a key as written in
  Mappings, FastAPI Security and the error contract, and a session id in a matrix parameter (`/hooks/x;sid=<id>/items`)
  in the advisors as well. A search in Mappings no longer matches the hidden part. The masked template is the same on
  every screen; two routes that differ only in the hidden part keep their own rows and are not reported as duplicates.
  In HTTP Probe, a route picked from the list has the mask in its path: type the hidden part to send the request. The
  `basePath` of Mappings and the `contextPath` of Overview are masked the same way.
- `openApiUrl` of Overview, its MCP tool and its CLI command is `null` when the application's `docs_url` holds a
  secret-shaped part, and the console then shows no link: a link with a masked part leads nowhere. Previously the address
  was shown as declared.
- The error text of a failed Alembic action that exceeds 4 KiB starts with a whole word: the cut no longer removes the
  start of a key and leaves the rest.
- A log message, a log template, an exception message and an advisor limitation that are cut before they are masked no
  longer end in the start of a key, and HTTP Exchanges reads a header name whole before it cuts it: the value of a name longer than 1,024
  characters is masked when the end of the name says it is a secret.
- `GET /sharpit/api/metrics/detail` finds a metric by its real name first. Two metrics whose names differ only in a hidden
  part gave the same answer; a masked name that fits several metrics is now refused with status 400.
- The `diagnose_runtime_issue` MCP prompt states that the `security-sinks` sensor sees the URLs given to `httpx`, `httpx2`
  and `aiohttp`, and what it misses. It said that these clients are not observed.
- Runtime Insights no longer lists a reached route with a masked part as not exercised.
- The pytest finding `sharpit.unbounded-read` names the whole route, with the prefix of its router and mounts, and masks
  only its secret-shaped part. Stored baselines of routes without such a part still match.
- A request with a non-standard method that its route does not declare is shown in HTTP Exchanges under its masked path,
  not under the route that refused it.
- SEC-AUTHZ-002 and the pentesting route exposure checks (PT-A05-016, PT-A05-040) no longer treat a route behind an
  `@app.middleware("http")` function, or another middleware that could refuse a request, as unauthenticated.
- Security sinks: a request parameter that stayed the same is no longer confirmed because another parameter of the same
  request changed. A match is confirmed when two requests change the parameter itself and the text it reaches.
- The `*_violations` tools refuse `offset: null` with "Argument 'offset' must be an integer", as every tool refuses
  `limit: null`.
- SQL Trace no longer shows 18446744073709551615 as the affected rows of a streamed PyMySQL SELECT.
- The runtime journal keeps the tenth of its capacity that its status reports as reserved, as in BootUI: when it is full,
  the most recent failed and slow events stay while routine ones are evicted first. Until now it evicted strictly oldest
  first and always reported `reservedEvents` as 0, so a burst of routine statements could remove a failed request before
  its profile was read. A profile whose other events were evicted says so. `oldestRetainedAt` and the `firstEventAt` of
  an insights report can now be the time of a reserved event, older than the events around it. The percentiles of a
  request's route comparison, the rates and percentiles of the Live Activity KPIs, and the checkouts and median holds of
  `pool-demand` leave out the events kept only by the reserve. A rate measured by none but those events is null, shown as
  a dash, and `pool-demand` says how many of its timeouts they are.
- SQL text reads `in`, `values`, `like`, `ilike` and `array` as keywords only as whole words, as BootUI 2.8.0 does for
  `in`, `like` and `ilike`. `check_in(1, 2)` is shown as `check_in(?, ?)` instead of `check_in(?)`, its arguments no
  longer count as predicate literals for DB-RUNTIME-001, and on PostgreSQL a quoted name such as the column in
  `INSERT INTO order_values ("createdAt")` is shown; SQLite and MySQL still hide it. The fingerprints of such statements
  change, so a DB-RUNTIME-001 finding dismissed for one of them can be reported again.
- The Pentesting scan no longer freezes the application when a handler or middleware reads the request until the client
  disconnects. The scan's two requests are delivered once each, and the disconnect follows when the response has ended
  or the two-second limit is reached. A handler that never answers is reported as timed out.
  Both this scan and the HTTP Probe give up the event loop after every body chunk that announces more, so the time limit also cancels a
  handler that streams without a pause. The HTTP Probe now sends the disconnect when the response has ended, so a
  handler that waits for it after answering is no longer reported as timed out.
- SQL Trace shows `connections opened before capture started are not traced` for a `sqlite3` connection opened after one
  installation was uninstalled or shut down and before the next one in the same process. The second installation reused
  the first one's count for 60 seconds and left the line out.
- The SQL Trace eviction warning says that the counts and the average cover the executions left in the buffer, in which
  the failed, slow and request ones kept longer weigh more. The statements per minute of the Live Activity feed built
  from the panel buffers leave out the executions kept only by a reserve, as the feed built from the runtime journal
  already does. SQL Trace insights say that SQL run in a WebSocket handler has no route.
- Texts name what a Python application has instead of Java's terms: DBAPI for JDBC, ORM flush for Hibernate flush,
  two-phase commit for JTA/XA, a second session for `REQUIRES_NEW`, vendored library for shaded library, and the process
  for the JVM. The rules ARCH-CODE-006, ARCH-CODE-007, SEC-CONFIG-001 and SEC-CONFIG-009 have new names and keep their
  ids. The category of ARCH-SPRING-015 (immutable settings classes) is "Coding practices" instead of "Spring
  stereotypes". The request timeline shows a savepoint or a separate transaction in words.
- An application's own `sqlite3` connection or cursor class works with SQL Trace as without it. Since 0.3.0 its `execute`,
  `executemany` and `executescript` were skipped on a connection, so one that refused a `DELETE` let it run, and a method
  that took fewer parameters than the one of `sqlite3` raised `TypeError`. Statements that the class sends through
  `super()` are now recorded, as they are sent. A class that runs code when it is subclassed is not traced, and SQL Trace
  says so; it also says when an object such as a `functools.partial` kept `sqlite3.connect` from before sharpit.
- A secret in the path of the Alembic configuration file, such as a folder named `password=<value>`, is hidden in the
  Alembic panel, in its reasons and in the list of panels. The path was shown as written at every exposure.
- A secret in the type of an event recorded with `record_security_event` is hidden in Security Logs, as in its principal.
  A type longer than 256 characters is hidden whole. The type filter takes the type as the panel shows it.
- The error of a failed Alembic action whose output is over 1 MiB names the exit code and no longer shows the end of the
  output: a statement or a secret that began before that end was shown there unmasked.
- SQL Trace no longer keeps the raw text of up to 1,024 statements, literals included, in memory after it is cleared. No
  output showed them.
- Database addresses with a password in URL paths are masked in HTTP exchanges, traces, logs and the runtime journal,
  including single-encoded forms whose password holds `%2F`, `%3F` or `%23` when the text arrives still percent-encoded
  (such as in logs and traces). On a server that percent-decodes the request path once, a password holding `%2F`, `%3F`
  or `%23` reaches HTTP exchanges and the runtime journal with a literal `/`, `?` or `#` and stays visible; database
  addresses with a password do not belong in request paths.
- Data values in the error message of a failed Alembic upgrade or downgrade, including SQL statements and PostgreSQL
  `DETAIL:` lines, are hidden while keeping migration log lines readable.
- An outbound URL row of the `security-sinks` sensor names its target when the URL ends in `?` with nothing after it, as
  `https://api.example.com/items?`. The row had no target.
- Clearing the recording or pausing another sensor no longer flips request-value matching figures of a never-enabled
  `security-sinks` sensor from unmeasured (`-1` / `null`) to `0`.
- When an `Other` summary row pushes the Side Effects table past `max_rows`, an arriving unconfirmed match evicts
  existing unconfirmed rows until room exists instead of evicting one and dropping the new row.
- Runtime Insights `insight(id)` evaluates only the observation kind named in the id, and `split-transaction-writes`
  skips shape and table parsing when a request cannot match while memoising them per distinct statement within a single
  report.
- Open transaction stubs read during a Runtime Insights snapshot are masked through the journal and deduplicated against
  already committed transactions, so a transaction finishing during the read no longer marks the request incomplete or
  suppresses `readonly-candidate-transaction` and `split-transaction-writes`.
- After a recording clear, `route-time-breakdown`, `route-latency-outliers` and `gc-inflated-latency` no longer label
  the first retained request as cold and include the cleared-recording limitation.
- `large-result-set` no longer treats `top`, `fetch` or table-qualified `limit` column names as row-limit clauses,
  `pool-demand` and `pool-sizing` no longer attribute hold time to non-SQL work when SQL capture is partial, and
  `transaction-across-remote-call` no longer treats a transaction with `sqlEffect: null` as read-only.

## [0.12.0] - 2026-12-14

### Added

- The Dependencies title appears in the advisor and pentesting A03 handoff; tool guidance describes supported exposure inventory, VEX triage, licence evidence, and incomplete WebSocket coverage.

- REST API advisor reports a bounded exposure inventory after an explicit scan. It records documentation and conservative authentication evidence, masks route paths at capture, and marks unsupported or unknown evidence as partial or unavailable.
- Vulnerability findings can be triaged through guarded `POST` and `DELETE /vulnerabilities/triage` actions. Decisions
  persist in a bounded CycloneDX 1.6 VEX file configured by `SHARPIT_VULNERABILITIES_VEX_FILE`; the Dependencies view
  provides explicit save and clear controls and preserves the server's reason when an action fails.
- Dependency vulnerability reports include locally read licence evidence from installed Python distribution metadata,
  with SPDX identifiers, categories, fixed source labels and an incomplete flag. The Dependencies view displays and
  filters this evidence, keeping unknown or incomplete evidence distinct from a permissive licence.
- The Dependencies route is canonical at `#/dependencies`; `#/vulnerabilities` redirects while the panel id and API
  paths remain `vulnerabilities`. The overview links to Dependencies, and the REST API view renders its masked-path
  exposure inventory with documentation and authentication evidence.
- The MySQL panel reports, on an explicit read, instrumentation readability, index and table I/O counters, qualified
  statement digests, status-counter changes between reads, sessions with their InnoDB transactions, row-lock and
  metadata-lock waits, InnoDB counters, replication channels and a fixed list of server settings.
- Database advisor ORM mapping rules DB-HIB-011 (medium), DB-HIB-012 (medium), DB-HIB-013 (high) and DB-HIB-014 (high)
  detect declared SQLAlchemy `Table.indexes`/`Column(index=True)` indexes absent from the observed schema, non-nullable
  owning to-one `relationship()` join columns backed by nullable database columns, `sqlalchemy.Enum` stored values
  exceeding bounded character column lengths, and `Sequence` declarations absent from the observed PostgreSQL sequence
  inventory.
- Database advisor rule DB-POOL-006 (medium) reports a PostgreSQL, MySQL or MariaDB datasource whose engine uses
  `NullPool`, so connection pooling is disabled. The finding can be dismissed when an external pooler such as PgBouncer
  multiplexes the connections.
- Database advisor rule DB-SERVER-009 (low) reports a PostgreSQL, MySQL or MariaDB server whose major version has
  reached end of life, from the version the driver reports; it runs no statement.
- The sharpit agents ship with the plugin for Claude Code and GitHub Copilot CLI: `sharpit-operator`,
  `sharpit-performance`, `sharpit-database`, and `sharpit-security`. Each recommends and never edits, runs one playbook
  against a running application, and returns evidence with a ranked plan. Scans run only within the scope the user
  delegated. They share one set of rules in the skill, `references/agent-core.md`
  ([AI agents](website/docs/ai-agents.md#sharpit-agents)).
- Start-up performance playbook: measures start-up without sharpit, over repeated runs with a behavior check, and
  ranks options cheapest first: server command, workers and preloading, compiled bytecode, deferred imports and lazy
  clients, lifespan work, container image, and Python version. The application checkup includes a start-up step.
- Security review playbook: ranks Security advisor, FastAPI security, pentest, and dependency findings by real
  exposure; every scan needs approval or a delegated scope.
- The MCP instructions name the skill and the agents, and `sharpit --help` names `sharpit-operator`.
- The local pentest scan reports publicly cacheable authentication challenges and cross-origin embedding of responses
  that set session cookies. HTML and SVG content types, HTML doctypes, and `<html` or `<svg` markers at the start of an
  untyped body identify browser documents; JSON content types remain outside browser-header checks.
- The Security advisor marks coverage incomplete when a WebSocket route has no readable origin policy. It does not
  attempt a handshake or emit a WebSocket finding.
- Security scans identify disabled Python TLS verification, JWT decodes without an expected issuer, and
  unauthenticated mounted operations and metrics routes from source and route metadata.
- Pentesting scans identify unsafe Python deserialization calls (`PT-A08-001`) from application source. A scan that
  cannot read all of the source is reported as `PARTIAL`.

### Changed

- MySQL panel: with `performance_schema` off or unreadable, the sessions, indexes and lock-wait sections
  are reported as skipped, as in BootUI. 0.11.0 still read them in that case: sessions from
  `information_schema.PROCESSLIST`, index definitions from `information_schema`, and MariaDB lock waits.
- `SEC-SESSION-004` reports `same_site="none"` at MEDIUM, up from LOW, when `https_only` is off, including when
  it is omitted (Starlette's default): browsers reject such a cookie.
- The Security advisor preserves per-finding severity overrides in its results and severity counts. Explicit
  `SessionMiddleware(https_only=False)` is reported at LOW outside production; production behavior is unchanged.
  Retired session-cookie check IDs remain reserved, and A01 plus unmatched A07 coverage hands off to the Security
  panel.
- REST API advisor: `rest_api_naming_extra_action_words` and `rest_api_naming_ignored_words` refine RAPI-NAME-001;
  invalid values use the fail-safe vocabulary and make the scan partial.
- REST API advisor: RAPI-VER-001 reports uneven version signals; APIs that consistently omit versioning pass.
- REST API advisor: RAPI-NAME-001 uses the local action lexicon to distinguish action paths from noun-shaped segments, as BootUI 2.7.0 does, so a hyphenated segment such as `get-pets` is no longer reported.
- REST API advisor: collection reads with numeric `size`, `pageSize` or `limit` query parameters and no readable upper
  bound are reported; unreadable constraints remain unknown.
- REST API advisor: HTTP QUERY handlers without a declared request body are reported; QUERY counts as a read only for
  RAPI-PAGE-005.
- REST API advisor: the retired rules `RAPI-ERR-011`, `RAPI-NAME-002`, `RAPI-DOC-001` and `RAPI-DOC-002` leave the
  catalogue and are no longer reported as skipped, so the rules evaluated count falls by two, from 27 to 25. All 15 retired
  `RAPI-` ids stay reserved and are never registered again, to match BootUI 2.7.0.
- Dependency vulnerability totals use clustered advisory counts and can drop when multiple advisories share an alias.
  The CLI `--fail-on` gate reads the report's severity counts, so its result can change with the revised counts.
- When valid CVSS v4.0 and v3 scores are both available, severity now uses CVSS v4.0. This can change severity counts
  and `--fail-on` results. Each score badge identifies the selected CVSS version.

### Fixed

- A dot in a source file or folder name no longer puts a directory above the package into source findings.
- Saving a triage decision is no longer recorded as an application side effect, and a VEX file setting that
  names a directory falls back to the default.
- `QS-AUTH-004` reports `verify_iss=False` when the issuer is not a literal, and the deserialization finding's
  evidence is cut like other evidence.
- The MCP instructions, the `review_application` and `assess_application` prompts, the playbook, the skill, the MCP
  page and the Pentesting panel disclaimer state that `pentest_scan` reads the application source.
- A CLI or MCP tool argument that is not valid Unicode is refused instead of answering 500.
- `sharpit.install` on an app that is not FastAPI or Starlette raises a `TypeError` that says so.
- The Exceptions view no longer shows a late answer for a group that was closed.
- The Dependencies panel no longer shows the legacy Dismiss/Restore button beside the VEX triage editor; findings dismissed earlier remain marked as dismissed and are restored through Clear triage.
- An installed package whose `METADATA` file is not valid UTF-8 no longer makes the dependency report fail; it is
  listed, with its licence evidence marked incomplete.
- The low-footprint toggle refuses an oversized request body with 413 and a deeply nested one with 400, instead of answering 500.
- The REST API exposure inventory keeps the known methods of a route that also serves a method it does not
  classify, such as `GET` beside `QUERY`; only the unknown method is counted as unclassified.
- The MySQL panel no longer fails with a server error once a replica records an error: the error time is
  reported as text.
- A vulnerability triage key holding an unpaired surrogate is refused with status 400 instead of a server error, and
  the triage file is written off the event loop.
- A hand-edited VEX file holding an unpaired surrogate in a package URL no longer makes the dependency report fail.
- Advisor ownership now matches the findings reported: Security owns its `QS-*` rules, and Pentesting reports and gates `PT-A08-001` from application source during an explicit scan.
- Database advisor DB-SERVER-001 passes on PostgreSQL 17+ when `transaction_timeout` is positive, and reports an
  unreadable `transaction_timeout` as a gap.
- The MCP instructions and prompts name `pentest_scan`, the one action served over MCP, and require approval for it.

## [0.11.0] - 2026-12-12

### Added

- Live Activity reads the bounded runtime journal by default, with request, SQL, log, mail, AI and exception rows, request profiles, filters, counts, and KPIs. `GET {api}/activity` accepts journal and buffer source selection; the API, UI, MCP and CLI retain the buffer fallback when journal capture is unavailable. The feed examines the newest 200 events per read; `SHARPIT_ACTIVITY_MAX_ENTRIES` (200 by default) caps the rows returned. The journal remains in memory and is not durable across process restarts.
- `GET {api}/activity/request/{id}/journal` returns a bounded request profile with its timeline, GC pauses, retained-event route comparison, touched resources and ORM summary. Durable archive reads, handoff details and baseline comparison are unavailable.
- Runtime Insights correlates request SQL with transaction boundaries and adds split-transaction-writes, unbatched-write-loop transaction grouping, repeated-select transaction status, and transaction-aware errors-behind-2xx evidence. `REPLACE` is classified as a write. SQL capture gaps and uncertain transaction placement remain incomplete evidence rather than clean results.
- With the security-sinks sensor enabled and `SHARPIT_AGENT_SECURITY_SINKS_REQUEST_VALUES=true` (off by default), request values are matched against SQL statement text and outbound URLs as well as command and file-path sinks. SQL statements are matched only when SQL Trace captures them (SQLAlchemy and `sqlite3`): with SQL Trace or its panel disabled they are not checked. The sensor observes `urllib` and `http.client`/`urllib3` traffic; rows expose masked matches through Side Effects, MCP and CLI. `httpx` and `aiohttp` traffic is not observed.
- GitHub assessment supports selecting `origin` or `upstream`, includes repository context, follows paginated security-alert responses, and reserves the request budget across pages. The dependency vulnerability scan reports advisory candidates that could not be assessed.
- `DB-SQLA-001` identifies joined eager loading of SQLAlchemy collections. Architecture analysis excludes local test modules from production import checks. Pytest SARIF output carries advisors not checked, partially assessed advisors and report warnings.
- The console adds a Live Activity request profile drawer and BootUI 2.6.0 advisor-rule search and severity filters. The vulnerabilities view identifies dependencies whose advisory candidates could not be assessed.
- `get_live_activity` accepts type, severity, text, route and run qualifiers in its query. `get_vulnerabilities_report` includes dependencies with unassessed advisory candidates and reports candidate counts.
- A Flask-SQLAlchemy example demonstrates the pytest N+1 gate with a deliberately inefficient route and a `selectinload` fix.

### Changed

- Live Activity uses the runtime journal while it records instead of the panel buffers. Under `SHARPIT_EXPOSE_VALUES=METADATA_ONLY`, journal entries are withheld and the feed falls back to buffers with a warning. Journal filters, counts and grouping operate on masked values and cover the newest 200 events, even when the ring retains more. A filtered MCP or CLI read reports when older retained entries may match; the REST API and UI do not show that sentence.
- `GET /github` and `POST /github/refresh` accept `remote=origin|upstream`; MCP and CLI continue to use `origin`. A GitHub refresh follows alert pagination within a 30-second overall deadline.
- The pytest gate reports `unknown` when required capture is incomplete, including loss of SQL capture or an unavailable advisor input.
- Cross-site checks require a serialized HTTP(S) origin. For API paths, a supplied `Origin` must match the request scheme, host and effective port even when `Sec-Fetch-Site` says `same-origin`; malformed or unreadable origins are refused. A previously accepted request can now receive 403.
- Security and database advisor scans retain findings supported by readable evidence and report required unreadable or unsupported inputs as incomplete instead of treating them as clean.
- Advisor panels show dismissed rules without a visibility toggle. Live Activity focuses the profile dialog after each profile load, calls `focus()` on its recorded opener when the dialog closes, and keeps Tab and Escape handling within the dialog. If the opener has been removed, the dialog has no fallback focus target. Retry stays disabled while a load is pending.
- When saving configuration overrides, sharpit adds its ignore rules to `.sharpit/.gitignore` if needed. This can modify a tracked ignore file on the first override save.

### Fixed

- The Side Effects panel remains available while its sensors record ([#359](https://github.com/ffroliva/sharpit/issues/359)).
- A test that recurses while executing SQL completes with the pytest plugin enabled ([#343](https://github.com/ffroliva/sharpit/issues/343)).
- A nested in-process pytest run leaves the outer session's capture attached ([#342](https://github.com/ffroliva/sharpit/issues/342)).
- SQL Trace counts remain correct during same-thread reentry, and a failed store does not leave queued clear work ([#320](https://github.com/ffroliva/sharpit/issues/320)).
- Source findings in sensitive-named files retain distinct identities, so dismissing one finding does not hide another ([#349](https://github.com/ffroliva/sharpit/issues/349)).
- Trace and journal request paths mask sensitive matrix parameters consistently ([#302](https://github.com/ffroliva/sharpit/issues/302)).

### Security

- GitHub token resolution refuses a repository host that contains control characters other than whitespace, and applies the same check to `GH_HOST` for Enterprise hosts.

## [0.10.0] - 2026-11-29

### Added

- Baseline entries record a digest of their test (`owner`); reports list `inconclusive` and `inconclusiveFindings`. Inconclusive entries are listed and kept on rewrite also while an advisor entry is carried. A max-queries entry is checked against the queries of all phases of its test summed, so queries moved into or split across fixtures are inconclusive, not fixed; a fixture that seeds rows keeps a fixed max-queries entry inconclusive until it is cleared. Max-queries, N+1 and unbounded-read entries are inconclusive when the run used a sqlite3 connection factory or cursor class that sharpit does not trace. Known limits: SQL sent through a raw driver cursor beside SQLAlchemy is not traced, and unbounded reads are recorded only in the call phase, so such a change can read fixed.
- Runtime Insights lists declared HTTP routes not exercised during the run, with report and agent limits and explicit limitations when recording loss, suspension, exposure, or missing templates prevent classification.

### Changed

- A baseline entry written before this release is inconclusive until the baseline is rewritten once with both `--sharpit-baseline` and `--sharpit-write-baseline` on a complete run; an older sharpit that rewrites the file drops `owner`.
- Runtime Insights reports the anonymous-data-reach and anonymous-success-on-restricted-route checks as not applicable, with the reason: sharpit observes no authorization decision, and a missing principal does not prove a request was anonymous. SEC-AUTHZ-002 and SEC-AUTHZ-001 cover part of it statically.
- The Side Effects panel reports process and file activity and, when enabled, request input reaching a command or file path. The security-sinks sensor and request-value matching are off by default; enable matching with `SHARPIT_AGENT_SECURITY_SINKS_REQUEST_VALUES`. MCP `get_side_effects` and the `sharpit side-effects` CLI command expose the rows. SQL statements and outbound URLs are not checked: the security-sinks sensor covers commands and file paths only.
- Pentest reports describe Python host evidence and link to framework guidance where applicable.
- The pytest terminal summary lists all five runtime gates.
- The pytest terminal summary reports how many processes could not attach swallowed-exception capture and why.
- The pytest gate reports `unknown` when a hook of the pytest plugin or of its session sink fails before the report is written, or when a nested in-process pytest run ends capture early. A statement that has no text (`None`, bytes, a number or a query object, including one the stdlib `sqlite3` driver refuses) is counted once with empty text and does not make the run `unknown`.

### Fixed

- A baseline entry is reported fixed only when its test ran and completed, the run's evidence was whole and the test no longer shows it; such entries were reported fixed even when their test was deleted, skipped or failed early (#329).
- SEC-OAUTH-002 reports `jwt.decode` with `verify_signature` set to `False` in a literal `options=` keyword, also when an audience is passed, and its message is readable for a file named `auth.py` (#332).
- Source-rule findings (SEC-AUTH-001, SEC-AUTH-002, SEC-AUTH-006, SEC-SRC-001, SEC-CONFIG-007, SEC-OAUTH-002) begin with the file and line (`<path> line <N>: <message>`), so the message stays readable when the file name looks sensitive, such as `tokens.py` (#334). A name or key from the application is shown only when it holds word characters, dots and hyphens. Targets, fingerprints and dismissals are unchanged.
- Pytest reports lazy-load, repeated-statement, and unbounded-read finding locations relative to the pytest root directory.
- HTTP exchange capture reads the request user as plain data and never runs a property, descriptor or `__getattr__` of it; a user whose name or authentication flag is computed is no longer named in HTTP Exchanges and Live Activity.

### Security

- GitHub credentials are bound to the detected repository host (BootUI 2.6.0). For github.com (including
  `ssh.github.com`) the GitHub refresh uses `GITHUB_TOKEN`, then `GH_TOKEN`. For an allow-listed GitHub Enterprise
  host it uses `GH_ENTERPRISE_TOKEN`, then `GITHUB_ENTERPRISE_TOKEN`, only when `GH_HOST` names that host, and
  otherwise the host's stored login through `gh auth token --hostname <host>`, run with the token variables removed
  from its environment. A github.com token is no longer sent to an Enterprise host. A setup that relied on
  `GITHUB_TOKEN` for an Enterprise host sets `GH_HOST` and `GH_ENTERPRISE_TOKEN`, or runs
  `gh auth login --hostname <host>`.
- The pytest plugin masks node ids, and the targets and messages of gate findings, in the JSON report, the JUnit
  report, the written baseline and sharpit's own terminal summary lines, as the SARIF report already did: a
  secret-shaped parametrize value is no longer stored in clear. pytest's own lines (`FAILED`, `-v` output) still print
  the clear node id. Baseline entries still match by fingerprint, so an existing baseline keeps matching. Known limit:
  the masker treats a file, class or parameter name that contains a sensitive word (`auth`, `token`, `key`, `secret`)
  as a key, so `tests/test_auth.py::test_login` is written as `tests/test_auth.py:******` and a secret-shaped
  parameter blanks the whole identifier; counts and test owners still use the clear id.

## [0.9.0] - 2026-11-23

sharpit 0.9.0 stays on BootUI 2.5.0 and closes part of the gaps recorded against it. These move to 0.10.0: the Flask
console (#260), the remaining journal sources (#299), route parity (#300), the `paged-without-order` insight (#301),
the masked exception message in swallowed-exception findings (#253, item 1) and trace and journal masking on the
matrix path (#302). The reasons are in `docs/reports/2026-11-23-0.9.0-decisions.md`.

### Added

- `sharpit docs` lists, reads, and searches documentation bundled with the installed package, with optional JSON output.
- Design decision records cover activation signals and WSGI request target validation.
- The documentation site publishes `llms.txt` with page links and offline lookup commands.
- The pytest accept marker takes a `reason=` that the terminal summary, the JSON report and SARIF carry with the
  accepted finding; `--sharpit-require-reason` (ini `sharpit_require_reason`) rejects an accepted finding without one
  (#253 item 2).
- Five BootUI 2.5.0 database rules: `DB-SCHEMA-011` (a `SET NULL` foreign key on a `NOT NULL` column), `DB-PG-006`
  (an empty partitioned table, adapted to `current_schema()`), `DB-SERVER-008` (MySQL strict SQL mode),
  `DB-MYSQL-004` (an unenforced MySQL check constraint) and `DB-POOL-005` (adapted to SQLAlchemy's `QueuePool` timeout).

### Changed

- The SQL listener costs about 7 µs less per statement (paired sandbox runs): context routing, call-site lookup,
  dialect resolution, OpenTelemetry span lookup and recorder bookkeeping do less work per statement.
- SQL Trace reports itself available only once a SQL source is wrapped, as BootUI does.
- The connection journal derives each connection's statement count when the connection is checked in; executed
  statements pay nothing for it. The count comes from the SQL Trace rows, which carry the connection, and is -1
  (unknown) when they cannot answer: no SQL Trace recorder, a paused panel, or rows that left the ring.
- Five BootUI 2.5.0 REST API rules that depend on Spring or Spring Data (`RAPI-MAP-012`, `RAPI-MAP-013`,
  `RAPI-VER-008`, `RAPI-VALID-007`, `RAPI-PAGE-004`) are recorded as not applicable, with their reasons.

### Fixed

- The MySQL, PostgreSQL and Database advisor tools cancel their read and release its lock when the caller times out,
  like the pentest tool (#285).
- On a host with several event loops, tool calls run on the requesting request's loop instead of the last recorded
  one (#287).
- Concurrent class-level SQLAlchemy listener attach and detach register each listener once.
- A failed SQLAlchemy listener attach is rolled back and reported as unrecorded SQL instead of looking recorded.
- An invalid `SHARPIT_EMAIL_MASK_CONTENT` value keeps email content masked and adds a warning.
- The reason on an accepted finding is masked in the JSON report and the terminal summary, as in SARIF.

### Internal

- The unused `is_validation_error` helper and a dead test clause are removed (#284, #286); two 0.8.0 tests now exercise
  the production code instead of a stand-in (#288).
- Exception capture moves out of `fastapi/capture.py` into its own modules, unchanged in behaviour.
- The API route inventory (`tests/parity/routes_status.json`) is rebuilt against BootUI 2.5.0.
- The console contract for the coming Flask console is in `engine/console`; nothing uses it yet.
- The session-stream test waits on events instead of fixed sleeps.

## [0.8.0] - 2026-11-22

### Added

- Application responses include `X-Sharpit-Request-Id` by default when sharpit records the HTTP exchange. Set `SHARPIT_HTTP_EXCHANGES_EXPOSE_REQUEST_ID_HEADER=false` to opt out; requests from sources that are not trusted do not receive the header (#269).
- The pytest plugin names a swallowed exception a test double raised (a `unittest.mock` frame on its traceback, or text naming `MagicMock`, `AsyncMock`, `NonCallableMock`, `PropertyMock` or `ThreadingMock`): the finding adds "a test double raised this, so this code path did not run" and keeps its severity. The exception text decides this and is never stored or written; the worker facts carry one boolean, `testDouble`. The terminal summary adds a grouped `swallowed exceptions:` block with one line per `except` clause and its test count, most tests first (`swallowed exceptions: 13 clauses, 95 tests`). Per-test findings remain in the report (#68, #254).
- The Pentesting panel (`GET {api}/pentesting`, `POST {api}/pentesting/scan`) and CLI commands (`sharpit pentest scan`, `sharpit pentest report`) probe the in-process ASGI app with one synthetic GET and one OPTIONS request, bounded in time, header count and body size (8 KiB of body), without opening a socket. They check the security response headers (`X-Content-Type-Options`, clickjacking protection, `Content-Security-Policy`, HSTS, `Referrer-Policy`, `X-XSS-Protection`, COOP and CORP), TRACE and TRACK handling, error disclosure and technology disclosure (BootUI 2.5.0 parity, #271).
- CORS pentesting checks read the same synthetic probe, using the fixed preflight origin `https://evil.example`: credentialed and broad cross-origin access (`PT-A05-007`, `PT-A05-008`), the literal `null` origin (`PT-A05-065`), any method or header allowed for a permissive origin (`PT-A05-023`) and sensitive authentication headers exposed by `Access-Control-Expose-Headers` (`PT-A05-073`). `PT-A05-069` reports that the preflight evidence was incomplete, so the dependent checks are indeterminate (BootUI 2.5.0 parity, #275).
- Opt-in per-endpoint HTTP security gate for the pytest plugin: `--sharpit-http-security` observes the requests a test sends through the `sharpit_http_observed` fixture and checks them against configured expectations (`--sharpit-required-response-header 'METHOD ROUTE=HEADER'`, `--sharpit-expected-status 'METHOD ROUTE=STATUS[,STATUS...]'`, or the matching ini options). It sends no request and opens no socket. A violated expectation is a `HIGH` finding; an expectation never observed is `UNKNOWN` (#272).
- Flask route model for the test-session gates (`sharpit.flask`): the pytest plugin reads a Flask app's routes from `app.url_map` without calling a view, so `--sharpit-app` and application detection accept Flask and the REST API advisor assesses its routes; an unreadable URL map degrades to `UNKNOWN`. The N+1 and query-budget gates work on a Flask-SQLAlchemy app. Part of #75; the Flask console continues in #260 (#261, #255).
- Runtime Insights implements `route-latency-outliers`: a route whose warm latency is a multiple above its baseline, with the child-work comparison and the masked SQL statements of the slow requests (BootUI 2.5.0 parity, #264).
- Configurable vulnerability scan deadline via `SHARPIT_VULNERABILITIES_SCAN_TIMEOUT` (default 60s, keyword `vulnerabilities_scan_timeout`): when it expires the scan stops and reports `PARTIAL`, keeping the results already read; the deadline also bounds each OSV and EPSS request. Advisory interpretation follows BootUI 2.5.0 (BootUI 2.5.0 parity, #258).
- FastAPI binding diagnostics for exception capture, extracting Pydantic validation error details (`type`, `loc`) in the adapter while redacting unknown path segments (BootUI 2.5.0 parity, #270).
- Application `basePath` from ASGI `root_path` in mappings (`GET {api}/mappings/flat`), and route selection in the HTTP Probe UI (BootUI 2.5.0 parity, #266).
- Investigation navigation in the console: HTTP Exchanges ranks routes (requests, total duration, p95, max duration, errors) and opens a route's exchanges in a drawer, and the Activity request profile steps to the previous and next profileable request (BootUI 2.5.0 parity, #267).
- Pentesting cookie checks (BootUI 2.5.0 parity): the HttpOnly, SameSite and Secure flags, the `__Host-` and `__Secure-` prefix requirements, the session cookie configuration and cacheable `Set-Cookie` responses are read from the scan's GET probe and the application's session middleware configuration; no request is added and cookie values are never kept (#277).
- Pentesting framework-exposure checks (BootUI 2.5.0 parity): `PT-A05-041` reports API documentation served by FastAPI's own handlers and `PT-A05-044` reports uvicorn's `ProxyHeadersMiddleware`, read from the application's route table and middleware configuration without a request (#279).

### Changed

- Rules `RAPI-NAME-002`, `RAPI-DOC-001` and `RAPI-DOC-002` are retired to match BootUI 2.5.0: they stay registered and return `SKIPPED`. `ARCH-CODE-004`, `ARCH-CODE-018`, `DB-POOL-004` and `DB-SERVER-002` are removed from evaluation and their ids reserved (#263).
- The 2.5.0 contract keys are emitted: the four resource-profile pinning keys (`false` or `0`, Python has no JFR pinning) and `requestId` on exception occurrences (#265).

### Fixed

- `pytest --sharpit --sharpit-app` no longer reports the REST API advisor as `PASSED` for an object whose routes it cannot read (a WSGI app, a hand-wrapped middleware, the coroutine of an `async` factory, any factory result with no stored route list): the advisor is `UNKNOWN` with the reason `"application routes cannot be inspected (<module.Class>); expected an app, a router or a zero-argument factory"`. A suite that named such an object went green before and is now `unknown` (exit 1) unless `--sharpit-allow-unknown` is passed. An explicit FastAPI or Starlette app with no routes stays the confirmed-empty `PASSED`. Contributed by @michaelegner (#207, #276).
- `--sharpit-app` accepts an `APIRouter` or a Starlette `Router`: it was called as if it were a factory and reported `"application could not load (TypeError)"`. A router's assessment covers its routes only, not the handlers an app adds around it. The named object is called only when it accepts no arguments; one that is inspectable, has a `router` attribute, needs arguments or has an unreadable signature is used as it is. Contributed by @michaelegner (#207, #276).
- Rule accuracy fixes from BootUI 2.5.0 for the REST API, database and architecture advisors, for example `DB-SCHEMA-007` recognising PostgreSQL `serial2`, duplicate-route detection normalising path-variable names, and `RAPI-MAP-007` no longer flagging POST, PUT or PATCH routes whose path starts with a domain noun (#268).
- A request that carries a forwarding or client-address header (for example `Forwarded`, `X-Forwarded-For`, `X-Forwarded-Proto`, `X-Forwarded-Host`, `X-Real-IP` or `Via`, as a local development proxy adds) is no longer a trusted source and needs the console token, even when it comes from loopback.
- Matrix parameters in recorded request paths, and sensitive values in SQL text and exception messages, are masked as the masking policy says.

### Internal

- Pinned BootUI 2.5.0 parity targets (#259, #262), repaired the BootUI capture script and re-captured 2.4.0 (#257), added regression tests pinning that SQLite double-quoted runs are hidden on every SQL surface (#273, #59), refreshed CI test shard weights and Windows runner performance (#274), added a CI DCO sign-off check (#252), and updated contributor documentation (#256).
- The test suite runs faster on CI: repeated setup work is removed from the shared fixtures and the shard weights are refreshed, with no test skipped, deselected or weakened (#278).

## [0.7.0] - 2026-11-19

### Added

- Guided agent playbooks and an AI agents guide ported from BootUI 2.4.0 (`skills/sharpit/references/playbooks/` and `website/docs/ai-agents.md`): application checkup, database efficiency, slow endpoint diagnosis, errors and hidden failures, verifying changes, and Python performance/memory. The skill and shipped plugin include playbooks with side-by-side MCP tools and `sharpit` CLI commands.
- MCP prompt guidance follows BootUI 2.4.0: all four prompts advertise optional arguments, echo masked and bounded context, and include `verify_after_change`.
- Interactive tutorial (`website/docs/tutorial.md`): step-by-step walkthrough of application inspection, issue diagnosis, and change verification with sharpit.
- The `sharpit` command-line client (`sharpit` console script): connects to a running sharpit application over HTTP without extra dependencies, executing any tool from the catalogue with BootUI 2.4.0 exit codes (0 success, 1 error, 2 refused, 3 threshold), global options (`--url`, `--api-path`, `--token`, `--timeout`, `--json`, `--no-color`, `-v`), `--fail-on` gates on finding severity (`critical`..`info`) or `insufficient` runtime evidence, `sharpit tools` listing, and `sharpit mcp status|enable|disable` controls.
- Runtime Insights implements `repeated-selects` and `unbatched-write-loop` with BootUI 2.4.0 thresholds and request counts.
- Rule SEC-STATIC-001 (BootUI 2.4.0 #1597): detects local static security analyzer declarations (Bandit, Semgrep, CodeQL, a `sonar-project.properties` file, or Ruff with `S` selected) without running them; bounded to 1 MiB per file and at most 64 workflow files, refuses symlinks and special files, evaluating to INDETERMINATE on error or oversize. Evaluated only on the security scan action (the Security panel and the CLI `sharpit security scan`; never over MCP, never on reads).

### Changed

- The CLI gives BootUI-equivalent guidance for disabled endpoints, authentication, missing tools and panel refusals. Help labels environment-backed options and required arguments; verbose failures retain redacted causes, and timeout messages preserve fractional seconds and milliseconds.
- The CLI command paths of eight tools now follow BootUI's, in `GET {api}/cli` and in the Runtime Insights next steps: `get_request_profile` `activity profile` to `request-profile`, `get_transactions` `transactions` to `tx list`, `clear_transactions` `transactions clear` to `tx clear`, `pause_transaction_recording` `transactions pause` to `tx pause`, `resume_transaction_recording` `transactions resume` to `tx resume`, `get_traces` `traces` to `traces list`, `get_security_logs` `security-logs` to `security logs`, and `get_sqlalchemy_statistics` `sqlalchemy-statistics` to `sqlalchemy-statistics list`. The tool names and the `POST {api}/cli/tools/{tool}` route are unchanged.
- MCP runtime-diagnosis, change-verification, application-review, and application-assessment guidance is adapted to sharpit evidence and available tools; CLI-only actions include their command, change verification checks both repeated-SQL insights, and unsupported previous-run comparisons are not promised. Prompt arguments follow Java whitespace and UTF-16 truncation semantics and are masked before appearing in replies or errors.
- The caught-exceptions report (`GET /sharpit/api/exceptions/caught`) emits `insufficient` and `partial` integer counters (zeros when the sensor is unavailable), and the runtime insights agent view (`get_runtime_insights`) emits `insufficient` and `partial` counts covering every observation matching the query, including rows omitted by `limit`. The MCP tool descriptions for `get_exceptions`, `get_runtime_insights`, and `get_runtime_insight` adopt BootUI 2.4.0 explanations for incomplete-evidence states (BootUI 2.4.0 #1589).
- The web UI enforces read-only panel policies across views and navigation: action buttons are disabled with their canonical refusal reasons instead of remaining interactive or hidden, panels state refusal reasons on 403 access denials without masking them as generic connection failures, and mutating actions guard execution against policy changes (BootUI 2.4.0 #1602).
- Database advisor discovery reports missing driver metadata (driver name, DBAPI version, or URL) or failed ORM model
  discovery as WARNING diagnostics with incomplete evidence coverage (`PARTIAL` scan status, never a clean `SCANNED`),
  while unconfigured or absent ORM models remain a neutral INFO skip (BootUI 2.4.0 #1600). BootUI's incomplete
  PostgreSQL relation-inventory diagnostic is not reported yet: sharpit's catalog does not observe that signal.
- Registering a capture hook twice in `HookRegistry` is idempotent: an aggregate is never counted twice (BootUI 2.4.0
  #1598).
- HTTP exchange recording failures never alter or disrupt streamed or committed HTTP responses, never mask host application exceptions, and log a warning naming the exception class only (BootUI 2.4.0 #1615).
- The advisor status enum of `sharpit-report/1` widens to include `PARTIAL` (both copies of the schema): a partly
  assessed advisor is reported as `PARTIAL`. A consumer that switches on the status should accept the new value.

### Fixed

- CLI output preserves server JSON bytes except where the token occurs: values and object keys are replaced, and a matching number literal becomes the string `"[redacted]"`. Invalid JSON also receives plain-text redaction. Terminal output escapes control characters while retaining multiline diagnostics; resolved and token-like argv values are redacted in usage errors. Expired deadlines never set a non-blocking socket timeout.
- The CLI redacts tokens that appear with JSON escapes, returns exit 1 for usage errors and broken output pipes, and reports MCP action failures after sending the request as unknown outcomes.
- The CLI redacts parser errors for built-in commands, keeps piped JSON UTF-8 and verbatim, and preserves MCP guard refusals without retrying the action.
- The CLI limits only connection establishment to 10 seconds; a tool response can use the full `--timeout`, and read timeouts are reported separately from connection and TLS failures. Server text is preserved; normal API responses are not capped at 1 MiB.
- A dismissed `sharpit.swallowed-exception` finding no longer comes back when a line above it moves (#66). The finding
  is keyed by `<path>:<scope qualified name>:<ExceptionType>#<key>` instead of the line of the `except` header. The key
  is 8 hex digits of a hash of the clause itself: its `try` body and its handler, without positions. A line added
  above the `try` or elsewhere in the function keeps the key; an edit inside the `try` body or the handler changes it,
  so the finding comes back. Swapping two `try` blocks, or moving a log call from one clause to another, cannot hand a
  dismissal to another clause. Byte-identical clauses of one scope get `.<n>/<m>` after the hash (n is the place among
  the m twins), so adding or deleting a twin changes every twin key instead of moving a dismissal. The path is
  relative to the pytest rootdir, and the message prints the key so it can be pasted into `dismissedFindings` (copy it
  from the terminal or the JSON report: the SARIF message is masked like every other output). A key that cannot be
  stored as a `dismissedFindings` entry (over 512 characters, or with a control character) is reported as such, with
  the fingerprint to list under `dismissedRules`, which covers one test only. Migration:
  - a `dismissedFindings` entry in the earlier `<path>:<line>:<ExceptionType>` form no longer dismisses anything: the
    finding comes back once, and the report warns naming the key of the clause now on that line, to replace the entry
    with if that is the clause meant (the warning matches the path relative to the rootdir and to the working
    directory);
  - the finding fingerprint follows the new key, so a baseline needs one `--sharpit-write-baseline` rewrite, a
    `dismissedRules` fingerprint for a swallowed exception is dismissed once more, and a code-scanning alert for a
    swallowed exception is reopened once (the SARIF `sharpitFingerprint/v1` key is unchanged);
  - the `FASTAPI-ERR-001` violation of the REST API advisor uses the same scope and key as its target instead of
    `module:line`: its `dismissedFindings` entries and `dismissedRules` fingerprints must be re-dismissed once with
    the new target (no line-keyed matching is kept for it), and its baseline entries rewritten.
- `pytest --sharpit` no longer exits 1 on a run with no finding when an advisor read part of an application and met
  an opaque mounted sub-app (#65). The advisor is `PARTIAL`: the run passes with a warning that names what was not
  read and says that having no finding at or above `--sharpit-fail-on` is not proof there is none, and a finding at
  or above it still fails. An unread router or exception handler, an errored scan, a rule that threw and an advisor
  with no usable routes and a limitation stay `UNKNOWN`; lost capture stays `unknown`. A partly assessed advisor does
  not count as having run for baselines: its baselined entries are neither reported fixed nor dropped.
- The pytest plugin's report and terminal line say when the REST API advisor's application was found through the modules the selected tests imported (`evidence.detectedFrom`, with `detectedBy` workers under xdist), and the skip and `--sharpit-require-app` reasons say that no application was found among the modules the tests imported, or name the candidates. Only `--sharpit-app` makes the assessed application independent of the selection; `--sharpit-require-app` turns a missing one into `unknown`. Exit codes are unchanged (#67).
- The skill `skills/sharpit/SKILL.md` named 0.5.0 as the current version.

### Not in this release

Deferred lanes from the 0.7.0 plan move to the next release:

- W0 live goldens: per-panel 2.4.0 live captures deferred until BootUI 2.4.0 is deployed in the reference application with live databases (the static 2.4.0 fixtures pin tools, rules, and properties).
- A2 (observed transaction boundaries): porting `TransactionBoundary.observed` and failed-begin reporting is deferred until transaction tracking overhead is reduced within the 30 µs budget.
- B2 (transaction journal source and kinds): `transaction` journal events, `split-transaction-writes`, and `transaction-across-remote-call` deferred pending performance audit.
- B3 (ORM journal source and kinds): SQLAlchemy session events as `orm` source and ORM flush/context insight kinds deferred pending overhead measurement.
- B4 (authorization journal source and kinds): observing FastAPI security dependencies as `authorization` source deferred pending security surface review.
- B5 (remaining insight kinds): app-event, garbage collection, and background executor insight kinds deferred pending council review and overhead evaluation.
- B6 (missing routes): 33 unserved BootUI API routes deferred for lane-by-lane implementation by panel group.
- B7 (partial routes): bringing the 28 partial routes to shape-identical parity deferred to panel-owning lanes.
- D1 (SQLAlchemy listener race): class-level listener race resolution across Engine, Pool, and Mapper deferred to the SQL capture lane.
- D2 (SQL listener per-statement path): evaluating BootUI 2.4.0 runtime event-sink capture against listener overhead deferred.
- D3 (SQL Trace panel availability): aligning SQL Trace panel availability before a data source is wrapped deferred.
- D4 (connection and SQL facts): connection statement count and recorded-SQL presence flag follow-ups deferred.
- D6 (masking double pass, the `SHARPIT_EMAIL_MASK_CONTENT` fallback): masking changes need predict, council review and a base-against-branch corpus diff.
- paged-without-order: deferred until SQL row-limit and shape analysis is ported without relying on regex approximation under masking.
- E0 / #207: a pull request from a fork; it waits for its author and a maintainer's review (handling `--sharpit-app` naming an object with no route list).

## [0.6.0] - 2026-11-13

### Fixed

- Runtime insights leave out, and count in the check's reason and the report's limitations, a request that started before events the journal evicted or cleared (BootUI's `LEFT_OUT_BEFORE_LOSS`): a request that lost its statements is no longer reported clean, including one whose statement was larger than the journal's whole byte bound, and the window's request count and the coverage no longer include a left-out request or its events, and a trace-only event of one joins no later request that shares its trace.
- The log handler no longer holds its own lock across the journal offer: a GC finalizer logging on a thread that held the journal lock could deadlock against another logging thread, and hang interpreter exit. The pytest plugin's exception handler no longer holds its own lock across the sink's, and the log tail buffer's `append` and `clear` and the exception-mark lock drop a finalizer's record on a thread that already holds them, never wait on it. The finalizer's record on a thread holding the journal lock is counted `reentrant`.
- Runtime insights treat SQL capture that is switched off as a state, not a clean result (BootUI `SqlCapture.DISABLED`). SQL trace flag off, sql-trace panel on: a check that requires SQL evidence (`safe-method-dml`) is UNAVAILABLE with the capture reason, and a check that reads it optionally is evaluated and carries the caveat. sql-trace panel off, flag on or off: a check that requires SQL evidence is NOT_APPLICABLE (the disabled-panel reason wins), and an optional reader carries the caveat. Both on: unchanged. Whether SQL is recorded at all is one per-context fact (BootUI `SqlCapture.of`, `hasWrappedDataSource`): a SQLAlchemy engine registered with the context, or any SQL statement routed to it (write-once, so a paused or suspended capture keeps it). With neither, a SQL-reading check is UNAVAILABLE (`NOT_RECORDED`); with the hook of one database in use suspended it is evaluated with a caveat naming what is missed; with every such hook suspended it is UNAVAILABLE. The sql-trace panel off with the flag on no longer names the flag. The SQL Trace panel and its reads keep their availability (BootUI makes them unavailable until a DataSource is wrapped: a deviation row).
- Runtime journal: an offer made while the same thread holds the journal lock (a garbage-collection finalizer that logs during `records`, `view`, `status` or an append) is refused and counted `reentrant`, instead of raising "deque mutated during iteration" or running host code under the lock. The host copy of an offered event now runs before the lock is taken, and an offer made from inside that copy is refused and counted `reentrant` as before.
- Runtime Insights counts a journal source as evidence only while its panel is enabled (BootUI `visible()`/`available()`): a disabled panel reads as absent evidence and the check names it; with the http-exchanges panel off, a kind that examines requests answers not applicable for its unit-of-work evidence.
- The live BootUI capture rejects every request outside GET and the allow-listed POSTs, keys uncaptured routes individually, and confines raw output outside git work trees. Machine identity values, including short logins and home path variants, are retained by the artifact leak gate.
- In test fixtures, `golden._folder()` honours `fixture_version` when `ROOT` has been patched, selecting the versioned fixture folder instead of an unversioned one.
- BootUI 2.3.0 test catalog lists test classes outside `src/test`, including abstract base classes in the `bootui-conformance` module (`AbstractMcpConformanceTest`, `AbstractBootUiApiConformanceTest`, `AbstractCliConformanceTest`, `AbstractCorrelationCoverageTest`).
- MCP negotiates only protocol revision `2025-06-18`, while retaining BootUI's supported-version list in status. A `2026-07-28` header is now refused as BootUI refuses it (it used to be accepted).
- Email dev trap: an `aiosmtplib` imported after `install()` (inside a handler or a background task) is now wrapped the moment it loads, so the trap holds and its mail is captured; while a dev trap is on, an `aiosmtplib` the hook cannot wrap (a loader it cannot patch, a failed wrap, a registry lock still busy after 5 s, no wrapped `connect`) is not imported: `import aiosmtplib` raises `ImportError` naming the dev trap and none of the package stays loaded, instead of sending real mail unwrapped (BootUI fails open here; with no trap on the module loads as before); a non-ASCII address no longer makes the capture fail.

### Added

- Runtime insights `safe-method-dml` (a GET or HEAD request that executed an INSERT, UPDATE, DELETE or MERGE, one finding per route naming the verb, never the statement); `lazy-sql-after-handler` answers not applicable because sharpit marks no handler end.
- Email panel (GET /email, /email/{id}, /email/{id}/eml, DELETE /email, get_emails, CLI mail): outgoing mail captured at `smtplib` and `aiosmtplib` `sendmail`, bounded, with SHARPIT_EMAIL_MAX_ENTRIES, _MAX_BODY_LENGTH, _DEV_TRAP and _MASK_CONTENT; secret-shaped text is masked even when content is shown, unless the exposure is FULL; the dev trap never connects.
- Internal: a shared class-method wrap helper for capture integrations (`engine/capture/wraps.py`).
- Runtime journal `sql` source: one literal- and parameter-free event per executed statement (BootUI `SqlPayload`), joined to its request by `requestId` or `traceId`; the runtime insights now treat `sql` as recorded when enabled.
- Runtime journal `connection` source: one event per logical connection the application releases (BootUI `ConnectionPayload`: data source, held time, monotonic checkout time; `statements` is always -1, unknown, so no statement pays for a count), joined to its request by `requestId`; `waitNanos` is always 0 because SQLAlchemy reports no wait.
- Runtime insights `connections-per-request` (BootUI `ConnectionsPerRequest`): a route whose request held two or more connections of one data source at the same time, from the `connection` journal events' checkout time and held time, with the hold-and-wait pool estimate when the pool's maximum size is known (a queue pool's size plus overflow); a connection with no data source name is counted apart and named in the check reason.
- Agent sensors `processes` and `files` (`SHARPIT_AGENT_SENSORS`, off by default): one resident, inert `sys.addaudithook` dispatcher records the commands the app starts (file name only) and the files it opens, deletes, moves and copies (path patterns only) into the runtime journal; the `files` sensor switches through the Java Agent sensor action.
- Runtime journal `exception` source: the exception store offers one metadata-only event per captured exception (class, group id, line-free signature, class chain up to 8 causes deep; never the message, `args` or a frame; BootUI `ExceptionPayload`), so the insights treat `exception` as recorded when enabled.
- Runtime journal `log` source: the log handler offers one event per WARN-or-above record (logger, `WARN`/`ERROR`, the unformatted `msg` template masked and cut at 500 characters, exception class), so `framework-warnings-by-route` and `errors-behind-2xx` see them whenever `log` is in `runtime_journal_sources`, even with the Log Tail and Exceptions panels off (as BootUI installs its journal appender with the journal). An argument never enters the journal, but an f-string (or `str(exc)` concatenated into the message) IS `msg`: it is shown masked at MASKED and unmasked at FULL, withheld at METADATA_ONLY (BootUI `LogPayload` has the same limit).
- Exceptions panel: an exception's detail lists up to 8 causes, as BootUI 2.3.0 (`ExceptionStore.MAX_CAUSE_DEPTH`); it was 5.
- Runtime journal `http` source: the capture middleware offers one metadata-only event per finished request (method, masked path, route template, status, duration, request and trace id; BootUI `RequestCorrelationFilter.publish`), so `ai-usage-by-route` (the only insight reading real requests today) sees them when `http` is in `runtime_journal_sources`.
- Alembic panel: `POST /alembic/migrate` runs `python -m alembic upgrade heads` in a child process (confirm must be `true`, single-flight, gated like BootUI's Flyway migrate).
- Alembic panel: `POST /alembic/clean` runs `python -m alembic downgrade base` in a child process, off by default (`SHARPIT_ALEMBIC_CLEAN_ENABLED=true`, checked before `confirm: true`); it shares migrate's single-flight and the report's `cleanEnabled` is now real.
- Cache clear action (REST POST {api}/cache/clear, BootUI parity) behind confirmation and SHARPIT_CACHE_CLEAR_ENABLED (off by default) for functools and cachetools caches; reachable once the Cache read panel lands.
- GitHub dashboard (`GET /github`, `get_github_dashboard`, CLI `github`): local repository identity and cached report, read without network access.
- GitHub refresh action (`POST /github/refresh`, REST only): calls the GitHub REST API with `GITHUB_TOKEN`, `GH_TOKEN` or `gh auth token`, never follows redirects, refused when the panel is read-only.
- Scheduled Tasks panel (GET /scheduled, get_scheduled_tasks, CLI scheduled): in-memory APScheduler 3 jobs and arq cron jobs, never a remote job store.
- SQL Trace `requestPhase` is `STARTUP` or `SHUTDOWN` for statements outside a request while sharpit observes the host's lifespan in that phase; null (unknown) otherwise.
- `pytest --sharpit-sarif=PATH` (ini `sharpit_sarif`) writes the findings as SARIF 2.1.0: masked text, root-relative URIs, location-free fingerprints, baselined findings as suppressions; written by the xdist controller only.
- REST API error contract (GET /rest-api/error-contract): the app's exception handlers by type, scope and declared status, read from declarations only (BootUI 2.3.0).
- REST API rules RAPI-ERR-004, -005, -007, -008, -010 on the error contract; RAPI-ERR-011 kept as retired (BootUI 2.3.0).
- Runtime Insights panel slot (`runtime-insights`), the registry of BootUI's 28 insight kinds (each a stub until ported), and SHARPIT_RUNTIME_INSIGHTS_AI_TOKEN_THRESHOLD and SHARPIT_RESOURCES_JFR_MAX_DURATION.
- Runtime Insights engine: the journal projected into a snapshot, a report of per-kind checks, coverage and window over the sources a merged producer publishes (a kind reading an unproduced source is not applicable), and BootUI's per-kind default-listing outcomes. No route or tool yet.
- Runtime Insights is served: `GET {api}/runtime-insights`, `GET {api}/runtime-insights/insights/{id}`, MCP `get_runtime_insights` and `get_runtime_insight` (CLI `insights list` and `insights show`), and the Profile resources floor (`GET`/`POST {api}/runtime-insights/resource-profile` and `/stop`): sharpit has no resource sampler, so it answers `UNAVAILABLE` and starts nothing.
- Runtime insight `ai-usage-by-route` (model calls, agent loops, input growth, length-limited stops and tokens per route, read from `ai` events joined to http requests by request or trace id; reads `SHARPIT_RUNTIME_INSIGHTS_AI_TOKEN_THRESHOLD`) and `work-after-response`, which stays not applicable because no `agent.executors` producer exists.
- Runtime insight `route-time-breakdown` (a route's warm requests split into SQL and unattributed time, cold request apart, overlapping statements counted once; statements are placed on the request by the monotonic clocks the http and sql events carry, and sharpit records no handler, authentication, connection, REST client or authorization phases).
- Runtime insight `errors-behind-2xx` (2xx requests behind a rolled-back transaction, an exception, an ERROR log or a failed downstream call): it reads `transaction`, `exception`, `log` and `rest-client` events that no sharpit producer writes yet, so it answers not applicable.
- Runtime insights `exception-hotspots` (exception groups per route, a specific check for well-known SQLAlchemy exceptions, groups seen only behind 4xx counted in one row) and `framework-warnings-by-route` (WARN and ERROR events from uvicorn, starlette, fastapi, sqlalchemy and other framework loggers, per route, plus framework ERRORs with no request id): both read only journal fields, never an argument or message, and say so when METADATA_ONLY withholds the request ids.
- Profile Diff panel (GET /profile-diff, get_profile_diff, CLI profile diff): the app's .env.<profile> files, masked like Configuration.
- Copilot panel (GET /copilot/*, get_copilot_sessions, CLI sessions copilot): local Copilot CLI sessions, allow-listed fields only, no watcher thread; raw reveal off by default.
- Claude Code panel (GET /claude-code/*, get_claude_code_sessions, CLI sessions claude) and the session streams (GET /copilot/stream, /claude-code/stream), polled per stream with no background thread.
- AI Framework panel (GET /ai/overview, /ai/chats, /ai/chats/{spanId}, /ai/tokens, get_ai_overview, CLI ai overview): GenAI spans from the app's own OpenTelemetry SDK; prompt and completion content hidden unless SHARPIT_EXPOSE_VALUES=FULL.
- Agent-sensor panel floor (Java Agent, Code Inventory, Code Paths, Side Effects; get_agent_status, enable/disable_agent_sensor, CLI agent status): BootUI's shapes, unavailable with the reason; sensor actions refused as BootUI refuses them without the agent.
- Runtime journal records ai events (operation, provider, model, tokens, finish reason) from GenAI spans.
- Startup Timeline panel (GET /startup, get_startup_timeline, CLI startup) with SHARPIT_STARTUP_ENABLED and SHARPIT_STARTUP_CAPACITY: host lifespan startup timing.
- Low-footprint controls on the Live Memory panel, CLI, and guarded API; idle capture suspension uses a lifespan-managed daemon timer.
- Free on idle (`SHARPIT_FREE_ON_IDLE_ENABLED`, on by default as in BootUI 2.3.0; `SHARPIT_FREE_ON_IDLE_TIMEOUT`, 300 s):
  after the console has been idle for the timeout, sharpit suspends its capture hooks and releases their buffers; the
  next console request resumes them, so capture refills from live traffic. Set it to `false` to keep recording
  continuously.
- Metrics panel (GET /metrics, /metrics/detail, get_metrics, CLI metrics) over the host's prometheus_client registry, label values masked.
- Config overrides actions (`POST {api}/config/overrides`, `DELETE {api}/config/overrides/{name}`), REST only, behind the guard, the Configuration panel gate and read-only; the config report now flags overridden properties (`override`, `overrideCount`, `overridesOnly`).
- W8 action groundwork: the Configuration panel is action-capable as in BootUI (read-only now reports and refuses its writes), Cache and Dev Services panel slots, and SHARPIT_OVERRIDES_FILE, SHARPIT_ALEMBIC_CLEAN_ENABLED, SHARPIT_DEV_SERVICES_RESTART_ENABLED, SHARPIT_CACHE_CLEAR_ENABLED.
- BootUI 2.3.0 parity tests for the security advisor rules with location-only assertions and leak prevention.
- Production-gated the five security rules BootUI suppresses outside production and added a partial local JWT audience check.
- BootUI 2.3.0 parity tests and tracker markers for architecture advisor rules (`ARCH-*`) in `tests/parity/test_rules_architecture_23.py`.
- Architecture rules ARCH-CODE-009 (uses of PEP 702 deprecated application symbols, incl. same-module and relative imports) and ARCH-SPRING-015 (mutable pydantic `BaseSettings` fields, per field, subclasses included), Python analogues of BootUI's rules.
- BootUI 2.3.0 rule markers and source citations for existing REST API fire/pass tests.
- BootUI 2.3.0 REST API rule parity tests (`tests/parity/test_rules_rapi_23.py`): fire and pass cases per rule, 2.3.0 severities, handler locations, and a planted-secret leak test.
- REST API RAPI-VER-001 no longer counts generated documentation routes (`/v3/api-docs`, `swagger-ui`) as API handlers (BootUI 2.3.0 `isNonApiEndpoint`).
- BootUI tracker row markers on matched property and MCP/CLI parity tests.

- Attempt-1 CI critical-path table measurement tool (`scripts/ci/ci_walls.py`) reproducing metrics (a) and (b), queue wait, step timings, and noise gain calculations per spec §7.1.
- Panel GET route parity tests and classification against BootUI 2.3.0 live goldens, excluding fixtures with empty lists from matched parity (W3 lane C1).
- Live BootUI 2.3.0 capture runner (`scripts/capture_bootui_live.py`) with a hard allow-list covering advisor scans and database reads, forbidding raw reveals and destructive actions, and recording uncaptured endpoints with status.
- Machine values leak gate generator (`scripts/dev/machine_values.py`) collecting workstation identifiers and environment secrets to gate fixture commits via `scripts/ci/artifact_scan.py --values-file`.
- Sanitised BootUI 2.3.0 live goldens with route completeness and empty-list metadata.

- A bounded in-memory runtime journal behind a `JournalSink` port (`NULL_SINK` when off), with the
  `runtime-journal.enabled/max-events/max-bytes/queue-capacity/sources` settings (BootUI defaults; `max-bytes` is a
  fixed 32 MiB), drop counters by source, read-time masking, and a live `GET /activity/journal` status. It is a
  capture-hook registry entry (`runtime-journal`): suspending it refuses events and counts them.

### Changed

- `import sharpit` no longer imports `sharpit.fastapi` or FastAPI: `sharpit.install`, `attach_sql_sources`,
  `detach_sql_sources` and `record_security_event` are imported on first access, so the pytest plugin starts faster.
- Added an engine-owned capture-hook registry and low-footprint suspend/resume service; each capture hook the FastAPI wiring installs (middleware recording, exception handlers, log handler, security-log hook, SQLAlchemy and sqlite3 listeners, traces and transactions lanes) is its own registry entry, suspended and resumed alone.
- MCP method dispatch now uses a method-to-handler table while preserving existing response construction.
- The golden sanitiser now validates nested capture versions from the source, rejects encoded and provider token variants, and limits 2.3.0 raw enum snapshots to 64 enum constants per key path; versioned shaping retains the 0.6.0 default for existing callers.
- CI can be dispatched manually for attempt-1 noise measurements, and an always-running `live-check` now aggregates
  every live leg. The workflow must first reach the default branch for GitHub to dispatch it.
- The Ubuntu 3.14 test-shard and masking-gates legs install the `full-extras` dependency group and publish JUnit evidence
  under the artifact names the reader already accepts; the live legs install the same locked driver versions through
  that group.
- Every CI artifact upload is scanned for planted canary values before upload; an artifact carrying a canary in any
  form (raw, URL-encoded, JSON-escaped, base64) is withheld and skips the upload.
- The masking linearity gate reuses first-attempt timings across adjacent size steps.
- The masking mutant gate computes each unmutated baseline once per surface and seed set in each worker.

### Documentation

- Added user documentation for pytest gate failures, exit statuses, fail-closed unknown results, report-only mode and baselines.
- Every MCP tool and every setting is documented, and the installation page has the panel to library to extra table: the MCP page lists the 37 read tools and, separately, the 17 action tools (CLI endpoint only, never MCP); the settings page lists the 28 settings it was missing (`SHARPIT_APP_PACKAGE`, `SHARPIT_TRANSACTIONS_*`, `SHARPIT_POSTGRESQL_MAX_*`, `SHARPIT_MYSQL_MAX_*`, `SHARPIT_DATABASE_ADVISOR_MAX_*`, `SHARPIT_ARCHITECTURE_MAX_*`, `SHARPIT_SECURITY_LOGS_MAX_LOGS`, `SHARPIT_ACTIVITY_UNBOUNDED_READ_FACTOR`) and all 31 panel ids; `tests/test_tracker_docs.py` fails when a registered tool, a setting or an extra is missing from the docs.

### Known limitations

- SQLAlchemy's class-level listeners (`Engine` statement events, `Pool` checkout and checkin, `Mapper` load, the
  transactions panel's checkin) are added and removed at runtime when a hook is first attached, suspended, resumed or
  uninstalled. A host call that SQLAlchemy is dispatching at that moment on another thread can fail with "deque
  mutated during iteration". This was already true in 0.5.0; a fix for every class-level listener is planned for 0.7.0.
- `connection` journal events: `statements` is always -1 (unknown, so no SQL statement pays for a count; only BootUI's
  `ConnectionReacquisition`, not built yet, reads it) and `waitNanos` is always 0 (SQLAlchemy reports no pool wait).
- The SQL Trace panel, its report, insights and MCP/CLI reads stay available before any database is in use; BootUI
  makes them unavailable until a DataSource is wrapped (planned for 0.7.0).
- Runtime insights: after a SQLAlchemy listener attach that failed (or after `uninstall_capture()`) with an engine
  registered, a SQL-reading check still reads as recorded.
- On SQLite, a double-quoted run that names no column is a string, so with parameter capture off sharpit can show a
  literal value it reads as an identifier (#59, unchanged since 0.4.0).
- sharpit can mask a quoted text twice, so its masked text can differ from BootUI's, which masks it once (cosmetic;
  planned for 0.7.0).
- The transactions journal source (P-transaction) is not in this release (planned for 0.7.0).

## [0.5.0] - 2026-11-08

### Added

- Scheduled Tasks panel (GET /scheduled, get_scheduled_tasks, CLI scheduled): in-memory APScheduler 3 jobs and arq cron jobs, never a remote job store.
- `transactions` panel: SQLAlchemy transactions per request (status, duration, savepoint depth, connection hold time) in a bounded ring, with slow-transaction and connection-hold thresholds; error messages masked; MCP read tool. Settings `transactions_*`.
- `mysql` panel: MySQL and MariaDB vital signs, sessions, statements, indexes, tables, lock waits, replication and settings, read on an explicit `POST {api}/mysql/read` through a verified read-only session with statement and lock timeouts and row limits; statement text normalised, masked and truncated at 400 characters. Settings `mysql_max_*`. `asyncmy` and `mysqlclient` are untested.
- `security-logs` panel: 401 and 403 responses recorded as `AUTHENTICATION_FAILURE` / `AUTHORIZATION_FAILURE`, filterable by principal, type and time, with a stream and MCP `get_security_logs`. Needs the capture middleware.
- `sharpit.record_security_event(type, principal=None, data=None)`: records an audit event (for example `AUTHENTICATION_SUCCESS`) for the current request. It never raises and does nothing outside a request, with sharpit inactive or with the panel disabled.
- `fastapi-security` panel (BootUI's `spring-security`): routes, their security dependencies and scopes, and an explain view for a path.
- `security` advisor: 27 rules (21 ported, 6 sharpit-only) over CORS, trusted hosts, auth dependencies, configuration and source literals; the catalogue and the 33 dropped BootUI rules with reasons are in `docs/security-advisor-checks.md`.
- `database-advisor`: 33 checks over the bounded schema catalog, SQLAlchemy engine and pool settings, mapped models (`install(models=...)`), the SQL Trace window and PostgreSQL/MySQL vendor catalogs; read in one read-only transaction; the 15 dropped BootUI checks are listed with reasons in `docs/database-advisor-checks.md`. Settings `database_advisor_max_*`.
- `architecture` advisor: 20 `ARCH-*` rules over the application's import graph (package cycles, module isolation, layering, coding practices, `pyproject.toml` import-linter contracts). Settings `architecture_max_files`, `architecture_max_file_bytes`.
- `fastapi` advisor (BootUI's `spring`): 10 rules over route handlers and the app (blocking calls in async handlers, background tasks, Pydantic models, response models, events, exception handlers); catalogue in `docs/fastapi-advisor-checks.md`.
- Each advisor scans on `POST {api}/<advisor>/scan` or through the HTTP CLI tool (`POST {api}/cli/tools/<advisor>_scan`, with `-` as `_`; sharpit ships no console script); `GET` returns the last scan, violations page per rule; MCP tools are read-only.
- SQL Trace insights: `GET {api}/sql-trace/insights`, statement rankings and per-route attribution (top 20 routes, by masked path, joined on the request id); MCP `get_sql_trace_insights` and CLI `sql-trace insights` (sharpit-only). With HTTP exchange capture off, route attribution is unavailable and the rankings stay.
- `install(app_package=...)` (env `SHARPIT_APP_PACKAGE`): the dotted package the advisors and config scan read, resolved through `sys.modules` only, never imported. Source reads go through one bounded index (file count, size and time limits, no symlinks followed).
- `sharpit.unbounded-read` gate: during a test, an ORM read that loads at least twice the bound page size in a request to an endpoint with paging parameters is a finding; marker `@pytest.mark.sharpit(allow_unbounded_read=True)` relaxes it. Needs `sharpit.install`.
- BootUI 2.2.0 capture drift: `http-exchanges` rows carry `route`, `routeSource` (`FRAMEWORK_TEMPLATE` or `MASKED_PATH`) and `requestId`, the report carries `retention`, `GET {api}/http-exchanges?route=` filters by route and `GET {api}/http-exchanges/routes` rolls up per-route counts, errors and p50/p95/p99 (MCP `get_http_routes`, CLI `http routes`); `sql-trace` entries carry `durationMicros`, `requestId`, `executionId`, `threadKind` and `requestPhase` (the last three null) and the report `retention`; `exceptions` groups carry `lastRequestId` and `lastExecutionId` (null); `log-tail` lines carry `messageOmitted`; `GET {api}/exceptions/caught` answers `available: false` (sharpit has no caught-exception sensor); `activity` gains the 2.2.0 profile keys, entry `badges` (empty) and `exceptionGroupId`, the KPIs `latencySampleCount` and `slowestEndpointRoute`, `slowestEndpointRouteId`, `slowestEndpointRouteSource`, `GET {api}/activity/journal` and `GET {api}/activity/resources` (both report unavailable: sharpit keeps no runtime journal and samples no memory or CPU) and MCP `get_request_profile` (CLI `activity profile`); `get_live_activity`, `get_sql_traces` and `get_log_tail` take a query and a limit. Memory keys, the journal clear route and compacted default limits for these tools are not built.
- BootUI 2.2.0 drift for `vulnerabilities`, `mcp-server` and `rest-api`: the vulnerabilities report and its dependencies carry `runtimeReach`, `advisorySymbols` and `advisorySymbolSource` (reported unavailable, empty and `NONE`), and `get_vulnerabilities_report` returns a compacted view (default limit 10); the `mcp-server` status lists protocol `2026-07-28` ahead of `2025-06-18` and gains `cancellations` (counts `notifications/cancelled`; calls are synchronous, so a cancel cannot stop one) and `progressDropped` (always 0, sharpit sends no progress notifications); the `rest-api` advisor ports `RAPI-RESP-011` (a GET whose declared response is `X | None` with the default status) and does not port `RAPI-RESP-010`, `RAPI-VALID-006` and `RAPI-VER-007`: the reasons are in the rule registry, and no report or panel lists them. CVSS v4.0 score selection and `sampleLocations` are not done: the score falls back to the database label and `sampleLocations` stays `[]`.
- N+1 findings on a repeated statement that is not a relationship lazy load now give the application line of the repeat.
- `database-connection-pools` gains `poolLibraryPresent` and `implementation`; `readOnly`/`autoCommit` are nullable; `get_threads` defaults to 25 entries (BootUI 2.2.0).
- The `pytest --sharpit` terminal summary says which gates and advisors the run checked and which it did not, plus routes and SQL the tests did not exercise and that sharpit does no security testing.

### Changed

- The docs site uses the console's neutral palette and ochre accent; `design/` holds the tokens and rules every surface shares.

- `sql-trace` entry `timestamp` is epoch milliseconds, as the contract says; it was an ISO-8601 string. This also applies to the `sql` rows of a request profile.
- Advisor rule results use BootUI's status values: `VIOLATION`, `PASS`, `SKIPPED`, `ERROR` (were `FAILED` and `PASSED` in the `rest-api` panel). A rule whose every finding is dismissed reports `PASS`. `sharpit-report/1` (`PASSED/FAILED/UNKNOWN/SKIPPED`) is unchanged.
- `pytest --sharpit` is about 1.24x the plain run on a query-heavy suite (was about 1.48x): the test-session sink memoises the masked SQL fingerprint of each repeated statement per sink, which halved the suite overhead (2.05 s to 1.02 s on a 12,343-statement suite) and cut the per-statement hook cost from about 50 µs to about 11 µs. Masked output is unchanged, and the memo is never shared across sinks or masker settings.
- `sharpit.swallowed-exception` gate: a PEP 249 database error (`DatabaseError`, `OperationalError`, `IntegrityError`, `DataError`, `InternalError`, `ProgrammingError`, matched by class name) handled by a broad `except` that neither re-raises nor logs now fails the test, as programming errors already did; it was an INFO note in 0.4.0. `programmingError` in the report stays `false` for these. This widens the 0.4.0 rule.
- `sharpit.swallowed-exception` gate: a method call counts as logging only on a logger receiver (`log`, `logger`, `logging`, `warnings`, a `getLogger(...)` result, chained structlog loggers, and similar); passing the caught exception to a recognised sink or to a one-level helper in the same module counts as handled. Bare `log(...)`/`warn(...)` calls still count.
- `beans`: a provider class's `resource` comes from the class object (`__firstlineno__` on Python 3.13+, the first method's line on 3.12) instead of reading the source file; on 3.12 the line can differ by a few lines.
- `fastapi-security`: scopes are de-duplicated (FastAPI 0.115 accumulates `security_scopes` down the tree).
- `config`: explicit `config_scan` module names are also found on `sys.path` without importing them; undecodable bytes in a source file are replaced instead of being recorded as a limitation.
- SQLite test-session baselines use a machine-local identity key by default; set `SHARPIT_IDENTITY_KEY` to the same secret in CI jobs that compare a committed baseline.
- An unregistered engine that reports the wrong database name in an application using a different single family is read as the name it reports; a comment that family keeps can therefore remain visible.
- Test-session group keys are built from masked text, so a key changes for a statement the masker edits (`password = ?` reads `password = ****** where id = ?`). N+1 baselines and dismissals on those groups re-flag after an upgrade: 1,396 of 20,000 generic rows and 2,048 of 20,000 MySQL rows in the corpus change.
- A statement whose database family is unknown or in conflict shows nothing past a `#`, on any line: it is a comment on MySQL, an operator on PostgreSQL and a variable on SQLite.
- The SQL dialect is resolved per event from what the connection or exception proves; an application using a single database family applies that family to unwired events.
- A database driver exception shows its class, one structured code, the masked `[SQL: ...]` statement, and `[parameters: ******]` when parameters were bound, and never the driver's free-text message.
- A statement of an unsupported database family shows `[statement hidden: unsupported database]` at every exposure level, and parameter capture does not reveal it.
- Under `METADATA_ONLY` exposure, no statement text or database error text is shown; SQL Trace groups keep the masked statement shape (`SELECT ? FROM users WHERE id = ?`), never more than `MASKED` shows.

### Fixed

- Phone layout of the rail and fluid tables, heading styles, and Retry on load errors.

- Route introspection (mappings, rest-api, fastapi-security, beans) no longer drops routes of an `APIRoute` subclass set through `route_class`, no longer raises on an app object without `__dict__`, and classifies an `APIRoute` inside a plain Starlette sub-app as `unknown` instead of inspectable.
- `sharpit.swallowed-exception`: a handler that passes the exception to a helper that logs it is no longer a finding; an `error(...)` call on a non-logger object no longer counts as logging.
- A lazy load with no application frame on the stack (for example during FastAPI response serialisation) names the relationship's declaration line instead of "unknown".

### Security

- Introspection reads route, mount and router attributes from the instance `__dict__` and matches route types with `issubclass(type(route), ...)`, so a property or `__class__` defined by the application is never evaluated by a GET or MCP read.
- MySQL/MariaDB and SQLite reads run only after the session is verified read-only, and are refused on an `AUTOCOMMIT` connection.
- The database advisor reads only URL key names from an allow-list (`connect_timeout`, `charset`, `sslmode`), never a value and never the password.
- `security-logs` masks event values when they are read (keys, secret values, `Bearer`, `Basic` and `Token` credentials, `token=` text) and caps stored strings. A value over the length cap is masked at record time, before the cut, so it stays masked under `FULL` exposure; a shorter one follows the exposure setting.
- In the compacted `get_vulnerabilities_report` view, the scan message and advisory summaries and details are masked, because an OSV failure message can carry proxy credentials.
- Literals inside square brackets (`ARRAY['x']`, `ARRAY [lower($$x$$)]`, `doc['x']`, `items[3]`, `a[1][2]`) are normalised in SQL Trace and everywhere else the statement scan runs. A bracket that opens with a letter or underscore, holds only word characters and spaces and is no subscript stays readable (`[col name]`). Any other bracket is scanned as a value: `[2024 sales]` shows `[? sales]`, and the apostrophe in `[it's]` opens a string, so the statement reads `[it?` from there on.
- `mask_text` matches `Bearer`, `Basic` and `Token` in any case, takes the word `token` after a scheme (`bearer token abc123`), and masks the whole value after an `Authorization` key.
- Masking and the trace error scan no longer take quadratic time on a crafted value (runs of quotes after `token`, closing punctuation at a word's end, repeated `eyJ`, `BEGIN` or `[SQL: `, unclosed `[` or `(` after a key), so a logged client value cannot freeze the host.
- With parameter capture off, an error with an `[SQL: ` marker is masked, normalised from the marker on and masked again on every surface that shows it: `exceptions`, `log-tail`, `transactions`, `http-probe`, `health`, `alembic`, `postgresql`, `mysql`, `data`, traces, SQL Trace (also for an error raised for another statement) and the test-session report, so `[SQL: SELECT a[1], 'x']` no longer shows `'x'`. The first mask reads the raw text, because the scan turns a key or a token into `?`. They kept its literals before. Quoted values on the message's first line and the lines between it and the block (a `DETAIL:` line) are dropped there too; SQL Trace drops them before the first mask, as 0.4.0 did. An OpenTelemetry statement and the `mysql` panel's query text are masked, normalised and masked the same way.
- `mask_text` runs the 0.4.0 text pipeline first and a stricter pass over its output, so whatever either masks stays masked: a quoted value spanning lines and a secret inside a token as in 0.4.0, and a sensitive value to the end of its line, so a value with a space, a nested bracket or a closer inside a string no longer shows its tail.
- `SHARPIT_VULNERABILITIES_OSV_BASE_URI` and `SHARPIT_VULNERABILITIES_EPSS_BASE_URI` accept only `http` and `https`, because the default opener also reads `file:` and `ftp:`. Any other value takes the default and adds a warning that does not repeat the value, as a URI can carry credentials.
- ruff's `S` (security) rules run on `src/` in CI.

### Known limitations

- Post-scan or post-read goldens are absent (they need captures only the owner can make), so the parity test for each of these panels checks the pre-scan golden and skips the post-scan one: `security`, `database-advisor`, `architecture`, `fastapi`, `mysql` (a post-read golden needs a MySQL datasource on the reference app) and `vulnerabilities` (its golden is a failed-scan capture, so items are unchecked). `data` and `sqlalchemy-statistics` stay unverified: BootUI's golden list for `data` is empty and the reference app has no Hibernate statistics. `docs/reference/PARITY.md` has the per-panel table.
- `fastapi` advisor: six rules are not built (`docs/fastapi-advisor-checks.md`, "Not yet"): FASTAPI-ASYNC-003, FASTAPI-ASYNC-004, FASTAPI-DEP-001, SPRING-WEB-001, SPRING-CONFIG-002, SPRING-DATA-001. `functools.partial` and library handlers are skipped.
- `security` advisor: the masker turns `allow_credentials=True` into `******` in the CORS message; any `key="..."` keyword argument of 8 or more characters is a HIGH SEC-SRC-001 false positive.
- `sharpit.swallowed-exception` matches a database error by class name: a non-database exception named `DataError` or `InternalError` can fail a test, and a driver exception with another name that is not wrapped is missed.
- `transactions`: a connection held idle after `commit()` adds the idle time to the transaction until the next pool check-in, `begin` or `rollback`.
- `database-advisor`: models mapped to a view are reported by DB-HIB-002 (the catalog lists no views); tables outside the default schema are not compared; DB-HIB-005 is skipped on SQLite.
- `app_package` is not honoured by every advisor: `rest-api` ignores it and reads the app's routes. A package that is not imported leaves `fastapi` at `PARTIAL` with 0 handlers.
- `app_package` widens a dotted name to its top-level package, so the advisors scan sibling subpackages; only the first directory of a namespace package is scanned; `config` may pick a different root than the advisors when `install()` runs outside the package and `app_package` is unset.
- MariaDB read-only verification is tested with fakes only; the leased test checks MySQL 8.4.
- SQL Trace insights groups routes by masked path, not by route template; thread and time-window correlation are not offered.
- `pytest --sharpit` still adds about 11 µs per repeated statement (rule filtering, normalisation and counters), about 1.24x the plain run on a query-heavy suite.
- `GET {api}/activity/service-map`, `GET {api}/activity/request/{id}/journal` and `GET {api}/rest-api/error-contract` are not built: they answer 404. The BootUI goldens for the first and last stay unchecked.
- `activity` merges requests, SQL and exceptions only, so `typeCounts` never has `TRANSACTION`, `SECURITY`, `MESSAGING` or `MARKER` keys.
- `fastapi-security` reports a route guarded by `HTTPBearer(auto_error=False)` plus a check in a dependency as `secured: false` / `permitAll` with `bestEffort: true`, and drops its scopes: an anonymous request passes the scheme, and sharpit does not read the dependency's body.
- The 2.2.0 capture drift reports `activity` journal and resources, caught exceptions and the reserved retention share as unavailable (null with a reason).
- Every sharpit read through a pool that shares one connection (`StaticPool`, `SingletonThreadPool`, `AssertionPool`) is refused before the checkout, because returning that connection would roll back the host's open transaction. An in-memory SQLite host gets `SHARED_CONNECTION_REFUSED`: its health ping is `UNKNOWN`, Alembic reports the database unavailable, and the `postgresql` and `mysql` panels and advisor scans that read the database report it as an error. A connection shared through `creator=` on an ordinary pool cannot be detected.
- MySQL-aware statement normalisation applies where the dialect is known: the `mysql` panel, SQLAlchemy statements in SQL Trace, activity, insights and the test-session report (from the engine's dialect), OpenTelemetry spans that carry `db.system` or `db.system.name`, and on any span a SQL error whose text names a MySQL driver (`pymysql`, `MySQLdb`, `asyncmy`, `mariadb`, `mysql.connector`). Raw `sqlite3` statements, other text on spans without either attribute and the unbounded-read shape of a `Session` built on a binds map keep the generic scan, and their text still goes through the masker.
- `mask_text` masks a sensitive value to the end of its line: sharpit does not guess where a value ends, so whatever follows it on that line is hidden too, other keys and closing quotes or brackets included, and JSON on one line stops being valid after the first sensitive key. A quoted value is masked whole across lines, as in 0.4.0; an unquoted sensitive value stops at its line. A key's bracketed value is treated as one value up to 256 characters, a bound 0.4.0 did not have; past it the strict pass still masks a sensitive value to the end of its line.
- A driver error with no `[SQL: ...]` block keeps its values (`Key (email)=(bob@example.com) already exists`), and a MySQL replication error's `Query: '...'` text goes through `mask_text` only. Key-named secrets and credential shapes are masked in both; other literals are not.
- An error with an `[SQL: ` marker is masked, normalised and masked again. Everything after the marker is normalised, not only the statement: `[parameters: ...]` and the `Background` link too, digits and quoted text read `?`, line breaks collapse, and text past 20,000 characters is dropped. The statements stored by SQL Trace, the test session and the N+1 messages are normalised and then masked, as in 0.4.0.
- `mask_text` masks the word after `basic` or `bearer` in any case, also in English or SQL (`basic usage` shows `basic ******`, `SELECT basic FROM t` shows `SELECT basic ****** t`), and does not mask `Digest` parameter lists. With no key before it, an ordinary word or a punctuation-only value after `token` stays readable (`Token expired`, `FROM Token WHERE`), so a credential of 16 letters or fewer in one case, or of punctuation alone, is not masked there.
- On FastAPI 0.16x an `include_router` prefix cannot be recovered from the route, so those routes report `MASKED_PATH` instead of a template.
- A driver error read from text alone keeps an unquoted driver value visible in four shapes: a SQLite `ATTACH` path or a trigger's `RAISE` message on a driver line with no quote, a chain line planted by a value on the driver line, and a docs-link line planted by a value in a `StatementError` that has no link of its own. Quoted values, the `[SQL: ...]` block and its parameters stay masked.
- Text an application writes as a statement is read as SQL.
- In free text, a value with no key name before it can be shown.
- An unquoted value after `PASSWORD` or `IDENTIFIED BY` is shown as written: PostgreSQL and MySQL reject it as a syntax error, so it appears only on a mistyped, failed statement. A quoted value is hidden.
- An unproven event from a second database that sharpit has not seen is read as the application's one registered family.
- Database forks (such as Percona or Aurora) are read as their parent family; no fork runs in the live tests.
- SQL Server and Oracle statements are hidden (`[statement hidden: unsupported database]`): sharpit has no verified rules for them.
- On SQLite a `"..."` run is hidden: SQLite reads it as a name, or as a string when no column matches.
- Live fuzzing with MySQL's ANSI_QUOTES session mode is deferred past 0.5.0.

## [0.4.0] - 2026-11-02

### Added

- Scheduled Tasks panel (GET /scheduled, get_scheduled_tasks, CLI scheduled): in-memory APScheduler 3 jobs and arq cron jobs, never a remote job store.
- `traces` panel: OpenTelemetry spans from the application's own SDK `TracerProvider`, with SQL literals in `db.statement` normalised and masked; MCP `get_traces`. sharpit never imports OpenTelemetry or installs a provider, it attaches one span processor to the provider the app already set up.
- `data` panel: SQLAlchemy 2.0 mapped classes (table, primary-key type, relationships) from the new `install(models=...)` keyword (a declarative base, registry, or a list of them or of mapped classes); MCP `get_data_repositories`. sharpit never configures mappers or runs SQL to read them.
- `postgresql` panel: vital signs, sessions, statements, indexes, tables, vacuum, replication and settings, read on an explicit `POST {api}/postgresql/read` in one read-only transaction with statement and lock timeouts, a read budget and row limits; query text masked (numbers and comments too). `GET` returns the last read; MCP `get_postgresql_report`. `pg_stat_statements` created but not preloaded makes that section `SKIPPED`.
- `sqlalchemy-statistics` panel (BootUI's `hibernate-statistics`): statement counts from SQL Trace's lifetime totals, the slowest statement and N+1 candidates per route; Hibernate-only counters are `null` with a reason; MCP `get_sqlalchemy_statistics`.
- Per-finding dismissal: `GET`, `POST` and `DELETE {api}/dismissed-findings` (BootUI 2.2.0), stored under `dismissedFindings` in `sharpit.yml`; mutations check the owning panel is enabled and writable.
- Report-only mode (`--sharpit-report-only`, ini `sharpit_report_only`): findings never fail the build, any unknown reason still does. The report gains `mode` and `unknownReasons`.
- Baselines: `--sharpit-baseline=PATH` (ini `sharpit_baseline`) and `--sharpit-write-baseline=PATH`. A baselined finding is `existing` and does not fail, an unlisted one is `new`, a missing one `fixed`; a count gate above its baselined count is `new`. Writing refuses a partial run or one with unknown reasons. Vulnerability findings are not baselined.
- GitHub Action (`action.yml` at the repository root) that runs pytest with sharpit, report-only by default, and writes a findings summary to the job summary; `python -m sharpit.report summary <report.json>` renders that Markdown.
- `sharpit.swallowed-exception` gate: during a test, an exception handled by a broad `except` in application code that neither re-raises nor logs is a finding. It fails the test for programming errors (`AttributeError`, `TypeError`, `NameError`, `ImportError`, `UnboundLocalError`) and is an INFO note otherwise; marker `@pytest.mark.sharpit(allow_swallowed=True)` relaxes it.
- N+1 findings caused by a SQLAlchemy lazy load name the relationship (`Player.performances lazy-loaded 1018 times`), suggest `selectinload` or `joinedload`, and give the application line of the first lazy load and the masked statement. Fingerprints are unchanged.
- App autodetection for `pytest --sharpit`: the one FastAPI or Starlette app already imported by the suite is used without `--sharpit-app`; `--sharpit-require-app` (ini `sharpit_require_app`) restores the 0.3.0 fail-closed behaviour.
- `--sharpit-verbose` (or `-vv`) lists every advisor note in the terminal.
- Overview run metadata from BootUI 2.2.0.
- `SECURITY.md`: supported versions, private reporting, and the network-egress statement (only the OSV and EPSS clients use the network).

### Changed

- With no single app (none, several, or one without routes), the `rest-api` advisor is `SKIPPED` rather than `unknown`, so a clean suite passes; the advisor run status gains `SKIPPED` (additive in `sharpit-report/1`).
- The terminal gate counts list only findings that fail the gate; other advisor notes become one count line pointing at the report. The JSON and JUnit reports are unchanged.
- A test-runtime gate finding that failed its test is a JUnit `<failure>` under any `--sharpit-fail-on`.
- INFO findings never fail a gate, at any `--sharpit-fail-on`.
- Finding identities in `sharpit.yml` may contain inner spaces; existing entries still parse.
- The overview view is titled Scorecard, as in BootUI 2.2.0. MCP no longer suggests config property names.

### Security

- With parameter capture off, SQL Trace, traces and the test report no longer show a double-quoted SQL value or
  secret. The leak affected 0.3.0; upgrade (#41).

## [0.3.0] - 2026-11-01

### Added

- Scheduled Tasks panel (GET /scheduled, get_scheduled_tasks, CLI scheduled): in-memory APScheduler 3 jobs and arq cron jobs, never a remote job store.
- Finding contract (`Finding`, `AdvisorRun`) and advisor registry with pass/fail/unknown status semantics (#19).
- `pytest --sharpit` plugin with test-id tagging, unattributed bucket, phase split, xdist merge, and JSON (`sharpit-report/1`) and JUnit reports (#20). Count gates (queries per test with `--sharpit-max-queries`, N+1, swallowed exceptions) fail the test; advisor findings at or above `--sharpit-fail-on` fail the run; `unknown` fails it unless `--sharpit-allow-unknown` (limit for unattributed SQL: `--sharpit-max-unattributed`).
- Per-test budget marker `@pytest.mark.sharpit(max_queries=..., allow_n_plus_one=..., max_exceptions=...)` (#21).
- REST API advisor on the contract, per-finding dismissal via fingerprint in `sharpit.yml`, and panel detail action (#22).
- Raw `sqlite3` SQL source, unified source dispatcher, and public `attach_sql_sources()` / `detach_sql_sources()` helpers (#23).
- `SHARPIT_SQL_TRACE_SQLITE3_ENABLED` (`sql_trace_sqlite3_enabled`, default `true`) controls the raw `sqlite3` source in the console; `pytest --sharpit` always attaches it.

### Changed

- REST API scanner evidence for an app with no routes reports `usable: false, coverageComplete: true` (confirmed-empty scope), matching BootUI.
- REST API finding targets now name the handler (`<METHOD> <path> <module:qualname>`), so two handlers on one route stay two findings; fingerprints of 0.3.0 REST API findings depend on it.
- The test-session SQL filter treats migration tables (`alembic_version`, `schema_migrations`, `flyway_schema_history`, `django_migrations`, `knex_migrations`) as noise, not only `alembic_version`.
- A rule whose every occurrence is dismissed by fingerprint stays `dismissed: false` with a count of 0.
- The JUnit report fails only non-dismissed findings at or above `--sharpit-fail-on`.
- Secret values matching vendor token prefixes (`sk_live_`, `sk_test_`, `ghp_`, `glpat-`, `xoxb-`, `AIza`, `sk-ant-`, `sk-proj-`, and related keys) are masked.

## [0.2.0] - 2026-10-31

### Added

- Scheduled Tasks panel (GET /scheduled, get_scheduled_tasks, CLI scheduled): in-memory APScheduler 3 jobs and arq cron jobs, never a remote job store.
- F1 (HTTP Exchanges): `http-exchanges` panel and endpoint with a ring buffer of recent HTTP requests, duration, headers, status code, and path masking.
- F2 (Exceptions): `exceptions` panel and endpoints capturing unhandled errors from middleware, wrapped handlers, and log records, grouped by class and innermost application frame.
- F3 (SQL Trace): `sql-trace` panel, endpoints, and live SSE stream capturing SQLAlchemy queries via class-level events with statement categorization, normalized SQL, and slow query alerts.
- F4 (Live Activity): `activity` panel and live SSE stream correlating HTTP requests, SQL queries, and exceptions with N+1 query detection.
- F5 (Log Tail): `log-tail` panel, endpoints, and live SSE stream buffering recent logs with a 1 MiB memory cap and resume token support.
- F6 (Migrations): `alembic` panel inspecting Alembic migrations in Flyway-compatible format, with database versions read on POST `alembic/refresh`.
- F7 (Database Connection Pools): `database-connection-pools` panel and endpoint reporting SQLAlchemy pool sizes, active checkouts, and overflow status.
- F8 (Health): `health` panel and endpoint checking registered database engines via dialect ping and running custom checks on POST `health/check`.
- F9 (Threads and asyncio tasks): `threads` panel and endpoint dumping active threads and running asyncio tasks with request correlation.
- F10 (REST API advisor): `rest-api` advisor panel and endpoints running static analysis checks over FastAPI routes with severity scoring and violation paging.
- F11 (Shared advisor plumbing): shared rule definitions, single-flight scans, violation retention endpoint, and per-panel dismissal gates.
- F12 (HTTP Probe): `http-probe` panel and endpoint executing in-process ASGI calls against local routes with loopback protection and response masking.
- MCP and CLI tools for the new panels: `get_http_exchanges`, `get_exceptions`, `get_exception_detail`, `get_sql_traces`,
  `get_live_activity`, `get_log_tail`, `get_alembic_migrations`, `get_database_connection_pools`, `get_health`, `get_threads`,
  `get_rest_api_report`, `get_rest_api_rule_violations`.
- Documentation site (MkDocs Material) published to GitHub Pages; the README links to it.
- `fastapi_sqla` sample app for trying the SQL panels against a real FastAPI app.

### Changed

- Rule dismissals now check the owning panel's enabled and read-only state (`RAPI-` for `rest-api`, `::pypi:` for `vulnerabilities`), returning 403 when the panel is read-only or disabled.
- Client disconnect before response completion records status 499 in HTTP exchanges.
- Exception fingerprints group by exception class and innermost application frame rather than top stack frames.
- SQL trace uses SQLAlchemy class-level listeners rather than JDBC proxies; SQL literals are normalized and masked when parameter capture is disabled.
- Live streams (SSE) close every 3 seconds (`SHARPIT_STREAM_MAX_SECONDS`) with a retry hint to prevent blocking uvicorn reload or lifespan shutdown.
- Total concurrent live streams across all panels are capped at 20, returning HTTP 503 when full.
- Alembic database-version reads and database health checks run on POST requests (`alembic/refresh`, `health/check`) and serve cached results on GET to ensure GET requests have no side effects.
- Database connection pool reports strip query strings from database connection URLs (emitted in `jdbcUrl` for BootUI parity) to prevent secret leakage.
- Threads panel includes asyncio tasks with request correlation; OS thread states are inferred as RUNNABLE or WAITING without JVM CPU or lock metrics.
- HTTP probe executes directly via in-process ASGI calls without opening network sockets, refusing paths under the sharpit mount.
- Release workflow uploads only `.whl` and `.tar.gz` assets to GitHub Releases.
- The default branch is `main` (was `master`); CI, docs, skills and badges point at it.

## [0.1.0] - 2026-10-31

First release: an embedded, local-only developer console for FastAPI apps, ported from
[BootUI](https://github.com/jdubois/boot-ui) (Julien Dubois, Apache-2.0).

### Added

- Scheduled Tasks panel (GET /scheduled, get_scheduled_tasks, CLI scheduled): in-memory APScheduler 3 jobs and arq cron jobs, never a remote job store.
- `sharpit.install(app, settings=..., **options)` mounts the console at `/sharpit` and a BootUI-compatible JSON API at
  `/sharpit/api`. `settings=` takes pydantic-settings instances so the Config panel can show each value's source.
- Panels: Overview, Configuration (environment, `.env`, pydantic-settings and `os.getenv` keys, masked), Mappings,
  Loggers (runtime level changes), Beans (dependency providers, middleware, lifespan), Vulnerabilities (OSV scan with
  EPSS scores, on explicit request; dismissable rules in `.sharpit/sharpit.yml`), MCP Server and CLI.
- Read-only MCP endpoint (`POST /sharpit/api/mcp`, off by default; `SHARPIT_MCP_ENABLED=ON`) with the tools
  `get_overview`, `get_config`, `get_mappings`, `get_loggers`, `get_beans` and `get_vulnerabilities_report`; the CLI
  HTTP endpoint (`/sharpit/api/cli`) offers the same catalogue plus the vulnerability scan.
- Configuration through `SHARPIT_*` environment variables and `install()` keywords; the environment wins. Invalid values
  fall back to a fail-safe value and record a warning.
- Fail-closed activation: on for `SHARPIT_ENABLED=ON`, a dev profile, `uvicorn --reload` or `fastapi dev`; a `prod`
  profile switches it off unless `SHARPIT_ENABLED=ON` forces it. When off, the mount stays in place (as in BootUI) and
  every path under it answers a plain 404 from the host's 404 handler; a host with a catch-all or authenticate-first
  route answers those paths differently, so the mount can be told apart. `path="/"` and a trailing slash are refused.
- Request guard: loopback-only by default, `Host` allow-list, full-origin (API paths) and `Sec-Fetch-Site` cross-site checks on
  every method, bearer token with `HttpOnly` session cookie for untrusted sources.
- Secret masking of values, defaults and suggestions in API, MCP and CLI output, including pydantic `SecretStr` and any URL with userinfo.
- Extras `sharpit[fastapi]` and `sharpit[settings]`; typed package (`py.typed`); prebuilt UI in the wheel, so end users
  never need Node.

### Deviations from BootUI

Listed in section 14 of the design spec. The main ones:

- FastAPI only; Django and Flask are out of scope.
- A new Svelte UI instead of BootUI's Vue UI, over the same JSON contract.
- Activation uses profile variables and a dev-server signal read from the command line (no DevTools equivalent);
  `uvicorn.run(..., reload=True)` from a script is not detected.
- The cross-site check applies to every method, compares the full origin on API paths, and any forwarded header makes a caller
  untrusted unless a trusted proxy is configured.
- `defaultValue` is masked as well, because Python defaults come from code.
- Beans are dependency providers, middleware and lifespan rather than an IoC container.
- Deferred: config overrides, health, profile diff and the `sharpit` command-line client (the HTTP endpoint ships).

### Known limitations

- State (token, MCP switch, logger levels, scan cache) is per process under `--workers` and `--reload`.
- Behind a TLS-terminating proxy, uvicorn needs `--proxy-headers` for the Origin check to pass.
- Masking is name- and shape-based: vendor-prefixed tokens under harmless names (`sk_live_...`, `ghp_...`) can show.

[Unreleased]: https://github.com/ffroliva/sharpit/compare/v0.12.0...HEAD
[0.12.0]: https://github.com/ffroliva/sharpit/releases/tag/v0.12.0
[0.11.0]: https://github.com/ffroliva/sharpit/releases/tag/v0.11.0
[0.10.0]: https://github.com/ffroliva/sharpit/releases/tag/v0.10.0
[0.9.0]: https://github.com/ffroliva/sharpit/releases/tag/v0.9.0
[0.8.0]: https://github.com/ffroliva/sharpit/releases/tag/v0.8.0
[0.7.0]: https://github.com/ffroliva/sharpit/releases/tag/v0.7.0
[0.6.0]: https://github.com/ffroliva/sharpit/releases/tag/v0.6.0
[0.5.0]: https://github.com/ffroliva/sharpit/releases/tag/v0.5.0
[0.4.0]: https://github.com/ffroliva/sharpit/releases/tag/v0.4.0
[0.3.0]: https://github.com/ffroliva/sharpit/releases/tag/v0.3.0
[0.2.0]: https://github.com/ffroliva/sharpit/releases/tag/v0.2.0
[0.1.0]: https://github.com/ffroliva/sharpit/releases/tag/v0.1.0
