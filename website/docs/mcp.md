# MCP for AI agents

sharpit can serve the same data as its panels to an AI agent over [MCP](https://modelcontextprotocol.io), the protocol
coding agents use to call tools. The MCP endpoint serves the read tools and five actions, and the same
guard chain and masking apply as in the UI.

## Turn it on

The MCP endpoint is **off by default**. Enable it in one of three ways:

- the environment variable `SHARPIT_MCP_ENABLED=ON`
- the keyword `sharpit.install(app, mcp_enabled="ON")`
- the switch in the MCP Server panel

Then point a streamable-HTTP MCP client at `http://127.0.0.1:8000/sharpit/api/mcp` (POST only).

## Tools

52 read tools, grouped by what they answer. Search tools take a `query` and a `limit`, and `get_config`,
`get_mappings`, `get_loggers` and `get_beans` also an `offset`; every result is capped by `SHARPIT_MCP_MAX_RESULTS`. The names and the read or action split match BootUI 2.3.0 wherever BootUI has the same
tool.

### The app

- `get_overview`: app identity, Python and package versions (`sharpitVersion`, `pythonVersion`, `pythonImplementation`; the BootUI-named aliases `bootUiVersion`, `javaVersion` and `javaVendor` are deprecated and retained for compatibility), active profiles and sharpit's status. Call it first.
- `get_config`: search the effective configuration by name or value, with the source each value came from. Secrets are masked.
- `get_profile_diff`: compare configuration across active profiles using masked local data.
- `get_mappings`: search routes and their handlers by path, HTTP method or handler name.
- `get_beans`: search dependency providers, middleware and the lifespan handler, to check how the app is wired.
- `get_loggers`: search loggers and read their configured and effective levels.
- `get_data_repositories`: the SQLAlchemy mapped classes passed to `install(models=...)`, with table, primary-key type and relationships. Never configures mappers or runs SQL.

### Requests and errors

- `get_live_activity`: newest requests, SQL statements and exceptions on one timeline, linked by request id. Start here to diagnose one request.
- `get_request_profile`: what one request did, by request id: its SQL statements grouped by shape with N+1 suspects, its exceptions and the time spent in SQL.
- `get_http_exchanges`: recent HTTP requests with status, duration, size and masked headers.
- `get_http_routes`: the routes the app served, grouped by method and route template, with request counts, errors and duration percentiles.
- `get_exceptions`: recent exception groups, newest first.
- `get_exception_detail`: stack frames, causes and occurrences for one group id from `get_exceptions`.
- `get_log_tail`: the latest buffered log lines, masked when captured.
- `get_security_logs`: newest authentication and authorization audit events (401 and 403 responses, and events from `sharpit.record_security_event`).

### Database

- `get_sql_traces`: recent SQL statements with timings.
- `get_sql_trace_insights`: the retained statements ranked by total, max, average, p95 and p99 duration, executions and errors, attributed to the routes that issued them. Statements are normalised: no literal or bound value is shown.
- `get_sqlalchemy_statistics`: lifetime statement counts, the slowest statement and N+1 candidates per route, from the SQL Trace recorder.
- `get_transactions`: recent SQLAlchemy transactions with status, duration, savepoint depth and connection hold time.
- `get_database_connection_pools`: each SQLAlchemy engine's pool settings and live counters. Never borrows a connection.
- `get_database_connection_pool_sizing`: what the recorded checkouts say about each pool's maximum size: `INSUFFICIENT_EVIDENCE`, `NO_RESIZE_NEEDED` under the observed traffic, or `SHORTEN_HOLD_TIME_FIRST`. It proposes no size, because SQLAlchemy does not report how long a checkout waited, and covers this process only. Under `METADATA_ONLY` exposure the recorded checkouts are withheld, so their counts are null and more traffic does not change that. Never opens a connection.
- `get_alembic_migrations`: migration history from the revision files and each database's last read version. Never connects to a database.
- `get_postgresql_report`: the last completed PostgreSQL runtime view. Before the first read its `status` is `NOT_READ`, which means nothing has been looked at. Does not query the server.
- `get_mysql_report`: the same for MySQL and MariaDB.
- `get_oracle_report`: the same for Oracle Database 19c and later. A change of the exposure (`SHARPIT_EXPOSE_VALUES`) discards the last read. See [what an Oracle read needs](#what-an-oracle-read-needs).

### Runtime

- `get_health`: the cached health tree (database pings and your own checks). Never runs a check.
- `get_threads`: threads and asyncio tasks with their stacks, and the request each task serves. No variable values.
- `get_startup_timeline`: the host's startup steps in order, with their durations; search by `query`, capped by `limit`.
- `get_scheduled_tasks`: the app's scheduled tasks by function name and trigger: in-memory APScheduler 3 jobs, configured Celery beat entries and arq cron jobs. Never reads a remote job store, never job arguments. A scheduler must be a module global of your app's own modules: one created inside a lifespan, kept on `app.state` or held in a dict or list is not found.
- `get_traces`: the OpenTelemetry traces the app recorded, newest first, with masked span attributes. Needs the app's own SDK `TracerProvider`.
- `get_metrics`: the host's already-imported Prometheus registry, collected on request (each read runs every host collector once), with label values and HELP text masked.
- `get_low_footprint`: low-footprint mode status and capture hook outcomes.
- `get_runtime_insights`: what this run did that no single panel shows, compacted: coverage first, the checks that did not fully run, then at most `limit` (8) observations, each with an exemplar request id. Search by `query`.
- `get_runtime_insight`: one observation by `id`, with every check to verify and at most 20 masked evidence rows.
- `get_resource_profile`: the state of the Profile resources session, the sampled routes with their hot frames, and the comparison with the baseline. Search by `query`: a route, a frame or a status such as `grew`. Starts nothing. CLI: `resource-profile status`.

### AI Framework

- `get_ai_overview`: GenAI usage from the app's recorded OpenTelemetry spans; CLI alias `ai overview`.

### Email

- `get_emails`: the bounded outgoing-mail capture inventory (`smtplib` and `aiosmtplib` `sendmail`); content follows the exposure policy, and secret-shaped text is masked unless `SHARPIT_EXPOSE_VALUES=FULL` (a body over the length limit is masked before it is cut, at any exposure). CLI alias `mail`. Never sends, downloads or deletes.

### Pentesting

- `get_pentest_report`: the cached pentesting report: bounded GET and OPTIONS probe findings against the host application, with dismissals applied. Reads the cache only; run `pentest_scan` to refresh it. CLI: `pentest report`.

### Agent sensors

- `get_agent_status`: the sharpit agent's status; `NOT_ATTACHED` with its reason in this version, which ships no agent sensors. Never claims, installs or changes anything. CLI alias `agent status`.

The sensor tools (`get_code_inventory`, `get_code_paths`, `start_method_probe`, `get_method_probe`, `get_side_effects`) are advertised only while the agent's sensor records. `get_side_effects` is listed, over MCP and by `sharpit side-effects`, while a processes, files or security-sinks sensor records; the others are never listed in this version. A call to an unlisted tool answers "Tool not available in this application: <tool>." with the panel's reason.

### Advisors and security

Each advisor has a cached report tool and a tool that pages the retained violations of one rule
(`id` and `scanId` from the report, plus `offset` and `limit`). None of them starts a scan.

- `get_vulnerabilities_report`: the cached vulnerability report, or the package inventory before the first scan. No network call.
- `get_rest_api_report`, `get_rest_api_rule_violations`: the REST API advisor.
- `get_security_report`, `get_security_rule_violations`: the security advisor.
- `get_database_advisor_report`, `get_database_advisor_rule_violations`: the database advisor.
- `get_architecture_report`, `get_architecture_rule_violations`: the architecture advisor.
- `get_fastapi_report`, `get_fastapi_rule_violations`: the FastAPI advisor.
- `get_fastapi_security`: the FastAPI security configuration: routes, their security dependencies and scopes, and `authenticationMechanismFound` (`springSecurityPresent` is a separate field: whether a FastAPI application was found to inspect). Sends no request through any of them.

## Actions

27 action tools change state, send data off the machine, or start a scan. **Five are served over MCP**, `pentest_scan`
and the four of Profile resources, as BootUI serves them: the `tools/list` answer holds the 52 read tools above and these
five. The other 22 are listed
here because each is part of the tool catalogue. All 27 are available through the CLI endpoint,
`POST /sharpit/api/cli/tools/<tool>` (`SHARPIT_CLI_ENABLED`, on by default), behind the same guard chain.
An action is refused when sharpit is read-only (`SHARPIT_READ_ONLY=true`: "sharpit is read-only via SHARPIT_READ_ONLY=true") or its panel is read-only (`SHARPIT_PANELS_<ID>_READ_ONLY=true`: "Panel is read-only via SHARPIT_PANELS_<ID>_READ_ONLY=true"), and when its panel is disabled; a read tool still answers on a read-only panel.

Scans and reads that call out:

- `vulnerabilities_scan`: query the configured vulnerability provider (OSV.dev by default, and FIRST for EPSS scores) for known vulnerabilities in the dependencies. Sends package names and versions off the machine. With `SHARPIT_VULNERABILITIES_DEPENDENCY_TRACK_UPLOAD_BOM=true` it also replaces the component list of the configured Dependency-Track project.
- `rest_api_scan`: inspect the routes and API design.
- `security_scan`: review the security configuration.
- `database_advisor_scan`: introspect the schema of every registered engine through a verified read-only connection.
- `architecture_scan`: inspect the import graph and package structure.
- `fastapi_scan`: inspect route handlers and source for FastAPI risks.
- `postgresql_read`: read PostgreSQL's own `pg_stat_*` and catalog views and record what the server reports.
- `mysql_read`: read MySQL's `performance_schema` and `information_schema` views.
- `oracle_read`: read Oracle's `V$` and dictionary views in a read-only transaction.
- `pentest_scan`: send one bounded GET and one OPTIONS request to a synthetic missing-resource path of the host application, in process (no network), read its source files, and refresh the pentesting report.

Buffers and recording, which only touch sharpit's own bounded in-memory capture:

- `clear_exceptions`: clear the exception groups and occurrences.
- `clear_sql_traces`: clear the SQL trace buffer.
- `pause_sql_trace_recording`, `resume_sql_trace_recording`: stop and restart SQL trace recording.
- `clear_transactions`: clear the retained transactions.
- `pause_transaction_recording`, `resume_transaction_recording`: stop and restart transaction recording.
- `clear_traces`: clear the span buffer. The app's tracer provider and exporters are untouched.
- `enable_low_footprint`, `disable_low_footprint`: pause/resume sharpit's capture hooks; enabling also discards retained buffers. These are CLI and guarded API actions, not MCP tools.
- `enable_sqlalchemy_statistics`: acknowledge statistics collection. Statistics are always on while SQL Trace records, so nothing changes.

Profile resources (Runtime Insights):

- `start_resource_profile`, `stop_resource_profile`: sample the stacks of Python threads that are not waiting, for `SHARPIT_RESOURCES_JFR_MAX_DURATION` (30 seconds by default) or until the stop.
- `pin_resource_profile_baseline`, `clear_resource_profile_baseline`: keep the last finished session as the baseline of later ones, or drop the baseline.

Agent sensors:

- `enable_agent_sensor`, `disable_agent_sensor`: switch one agent sensor (`id`) on or off for this run. This version ships no agent sensors, so an id that can be switched is refused with 409 ("not armed") and any other id with 400.

## What an Oracle read needs

`oracle_read`, `sharpit db oracle read` and `POST /sharpit/api/oracle/read` read every registered SQLAlchemy engine of
Oracle Database 19c or later through the application's own pool. `get_oracle_report`, `sharpit db oracle report` and
`GET /sharpit/api/oracle` return the last read and never connect.

**Which account.** sharpit reads nothing with SYS, SYSDBA or another administrative account, on a connection in
autocommit mode, or when the server refuses `SET TRANSACTION READ ONLY`. An account of the application without extra
grants gets the tables, indexes, invalid objects and NLS settings it can see, and the segment sizes and tablespace quotas
of its own schema. A section that needs more is `SKIPPED` or states a reason, with the grant as its `hint`; the other
sections are not affected. Each grant is optional:

| Section | Views that need a grant (`GRANT READ ON ... TO <account>`) |
|---|---|
| Vital signs | `SYS.V_$SYSSTAT`, `SYS.V_$CON_SYSSTAT`, `SYS.V_$SYS_TIME_MODEL`, `SYS.V_$CON_SYS_TIME_MODEL`, `SYS.V_$SGAINFO`, `SYS.V_$PGASTAT`, `SYS.V_$INSTANCE`, `SYS.V_$CONTAINERS`, `SYS.V_$RESOURCE_LIMIT` |
| Sessions | `SYS.V_$SESSION`, `SYS.V_$TRANSACTION`, `SYS.V_$STATNAME`, `SYS.V_$SESSTAT`, `SYS.V_$LOCK` |
| Statements | `SYS.V_$SQLSTATS`, `SYS.V_$SQL`, `SYS.V_$SQLAREA` |
| Waits | `SYS.V_$SYSTEM_EVENT`, `SYS.V_$CON_SYSTEM_EVENT` |
| Tables | `SYS.V_$SEGMENT_STATISTICS`, and `SYS.DBA_SEGMENTS` for the sizes in a schema that is not the account's own |
| Indexes | `SYS.DBA_INDEX_USAGE`, `SYS.V_$INDEX_USAGE_INFO` |
| Storage | `SYS.DBA_TABLESPACES`, `SYS.DBA_TABLESPACE_USAGE_METRICS`, `SYS.DBA_DATA_FILES`, `SYS.DBA_TEMP_FREE_SPACE`, `SYS.V_$UNDOSTAT` |
| Settings | `SYS.V_$PARAMETER` |

**What is never queried.** No statement reads a view of the Diagnostics Pack or the Tuning Pack, which need a paid
licence: AWR (`DBA_HIST_*`), ASH (`V$ACTIVE_SESSION_HISTORY`), SQL Monitor (`V$SQL_MONITOR`), `DBMS_SQLTUNE`,
`DBMS_XPLAN`. Neither does one read the other instances of a cluster (`GV$*`), `V$OPEN_CURSOR` or `DBA_FREE_SPACE`, or a
table of the application. Every statement is a fixed `SELECT` with a row limit (`SHARPIT_ORACLE_MAX_*`), and a check
before it is sent refuses one that breaks these rules.

**What is hidden.** Under every exposure, the literals of a statement and the password of a connection string are hidden.
`METADATA_ONLY` also hides the text of the statements, the names of schemas, users and services, the values of the
settings, and what a session says of itself (module, action, program, machine, client identifier). The names of tables,
indexes, tablespaces, the database and the container stay visible.

`null` means unknown, never zero: a value that the server did not report, did not time or did not let the account read.

## What an agent cannot do

Over MCP an agent cannot change a logger level, clear a buffer, pause SQL recording, operate Live Memory controls or start a scan of any kind. Those
stay in the UI, or a plain HTTP call to `POST /sharpit/api/cli/tools/<tool>`, so anything that changes state or sends
data off the machine needs a person.

## Plugins and clients

The repository ships one plugin directory, `plugins/sharpit`, that holds the connection (`mcp.json`) and the skill. Three
marketplace files advertise it.

| Client | How to connect | Tested |
|---|---|---|
| Claude Code | `/plugin marketplace add ffroliva/sharpit`, then `/plugin install sharpit@sharpit` | Yes: `claude plugin validate` passes, and a headless session with `--plugin-dir plugins/sharpit` called `get_overview` against the sample app |
| Cursor | the plugin in `.cursor-plugin/marketplace.json` | Manifest shape only (`tests/test_agent_plugin.py`); not run in Cursor |
| Codex | the plugin in `.agents/plugins/marketplace.json` | Manifest shape only; not run in Codex |
| Gemini CLI | in `settings.json`: `"mcpServers": {"sharpit": {"httpUrl": "http://127.0.0.1:8000/sharpit/api/mcp"}}` | Not run; the key is from Gemini CLI's configuration reference |

Turn the endpoint on first (`SHARPIT_MCP_ENABLED=ON`); until then the plugin connects and every call answers that the server is
disabled. The URL assumes port 8000. Claude Code reads `SHARPIT_MCP_URL` to override it; elsewhere edit the URL in the client's
MCP settings. The plugin holds no token: it is for the loopback endpoint only, and a remote agent needs sharpit's bearer
token, which you set in your own client configuration.

Not published to any MCP registry yet: sharpit's MCP endpoint lives inside your application, and the official MCP Registry,
Smithery and Glama's checks expect a server they can start themselves.

## Agent skill

An agent skill that teaches an AI assistant to install and use sharpit is in
[`skills/sharpit`](https://github.com/ffroliva/sharpit/tree/main/skills/sharpit). The [`sharpit` command-line client](cli.md) calls this endpoint.
