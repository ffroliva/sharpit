# Settings

Every setting is an environment variable and an `install()` keyword. **The environment variable wins over the
keyword**, so a deployment can always force `SHARPIT_ENABLED=OFF`. An empty value counts as unset. The name rule is
`SHARPIT_` + the keyword in upper case. An invalid value never raises: that setting takes its fail-safe value
(disabled, read-only, masked) and a warning is recorded and shown on the Overview panel. Only an unusable `path` or
`api_path` raises `ValueError`, and an unknown keyword raises `TypeError` with a suggestion. Booleans accept
`true/false/yes/no/on/off/1/0`; durations accept `10s`, `500ms` or a bare number of seconds.

The request id response header is enabled by default when the `http-exchanges` panel is enabled and the raw request peer is trusted. Set `SHARPIT_HTTP_EXCHANGES_EXPOSE_REQUEST_ID_HEADER=false` to opt out. A same-host tunnel that adds no forwarding headers can make outside callers appear local, and a shared cache in front of the app can serve the header to outside callers; disable the header when either applies.

| Env var | Keyword | Default | Meaning |
|---|---|---|---|
| `SHARPIT_ENABLED` | `enabled` | `AUTO` | `ON`, `OFF` or `AUTO` (see [Activation](activation.md)) |
| `SHARPIT_ENABLED_PROFILES` | `enabled_profiles` | `dev,local,development` | profiles that turn it on |
| `SHARPIT_DISABLED_PROFILES` | `disabled_profiles` | `prod,production` | profiles that turn it off |
| `SHARPIT_PROFILE_VARS` | `profile_vars` | `SHARPIT_PROFILES,APP_ENV,ENVIRONMENT` | variables the profiles are read from |
| `SHARPIT_PATH` | `path` | `/sharpit` | console mount point |
| `SHARPIT_API_PATH` | `api_path` | `/sharpit/api` | must sit under `path` |
| `SHARPIT_ALLOW_NON_LOCALHOST` | `allow_non_localhost` | `false` | accept non-loopback callers (token required) |
| `SHARPIT_ALLOWED_HOSTS` | `allowed_hosts` | empty | extra `Host` names to accept |
| `SHARPIT_TRUSTED_PROXIES` | `trusted_proxies` | empty | proxy addresses or ranges admitted as remote callers (token still required) |
| `SHARPIT_TRUST_CONTAINER_GATEWAY` | `trust_container_gateway` | `OFF` | `AUTO` trusts the detected container gateway |
| `SHARPIT_AUTHENTICATION_TOKEN` | `authentication_token` | generated | bearer token for untrusted sources |
| `SHARPIT_READ_ONLY` | `read_only` | `false` | refuse every write action |
| `SHARPIT_PANELS_<ID>_ENABLED` | `panels={"<id>": {"enabled": ...}}` | `true` | per-panel switch |
| `SHARPIT_PANELS_<ID>_READ_ONLY` | `panels={"<id>": {"read_only": ...}}` | `false` | per-panel read-only; `<ID>` is the panel id in capitals with `-` as `_`: `OVERVIEW`, `CONFIG`, `MAPPINGS`, `LOGGERS`, `BEANS`, `VULNERABILITIES`, `MCP_SERVER`, `CLI`, `ACTIVITY`, `HTTP_EXCHANGES`, `EXCEPTIONS`, `SQL_TRACE`, `LOG_TAIL`, `ALEMBIC`, `DATABASE_CONNECTION_POOLS`, `HEALTH`, `THREADS`, `REST_API`, `HTTP_PROBE`, `LIVE_MEMORY`, `DATA`, `TRANSACTIONS`, `POSTGRESQL`, `MYSQL`, `ORACLE`, `TRACES`, `SECURITY`, `SECURITY_LOGS`, `DATABASE_ADVISOR`, `ARCHITECTURE`, `SQLALCHEMY_STATISTICS`, `FASTAPI_SECURITY`, `FASTAPI`, `METRICS`, `STARTUP`, `PROFILE_DIFF`, `SCHEDULED`, `AI`, `JAVA_AGENT`, `CODE_INVENTORY`, `CODE_PATHS`, `SIDE_EFFECTS`, `EMAIL`, `PENTESTING`, `CACHE`, `DEV_SERVICES`, `RUNTIME_INSIGHTS` |
| `SHARPIT_EXPOSE_VALUES` | `expose_values` | `MASKED` | `MASKED`, `METADATA_ONLY` or `FULL` (FULL logs a warning) |
| `SHARPIT_MASK_SECRETS` | `mask_secrets` | `true` | mask secret-looking names and values; sharpit's own token is masked even when `false` |
| `SHARPIT_SHOW_BANNER` | `show_banner` | `true` | print the startup banner to stderr |
| `SHARPIT_STATE_DIR` | `state_dir` | `.sharpit` | holds `sharpit.yml` (dismissed rules and findings, created on first write) and `identity.key` (created by an active `install()` or `pytest --sharpit`, with a `.gitignore` naming it: never commit the key) |
| `SHARPIT_IDENTITY_KEY` | `identity_key` | unset | optional shared key (at least 32 UTF-8 bytes) for stable SQLite statement identities, overriding `identity.key`, so CI and laptops share baselines; masked by value in every exposure, `FULL` included. One repeated character warns |
| `SHARPIT_CONFIG_SCAN` | `config_scan` | `true` | `true` scans your top-level package for `os.getenv` keys, `false` disables, or a list of package names |
| `SHARPIT_APP_PACKAGE` | `app_package` | unset | the dotted package the advisors and the Config scan read; resolved through `sys.modules` only, never imported. Unset: sharpit infers it from the app |
| `SHARPIT_VULNERABILITIES_ENABLED` | `vulnerabilities_enabled` | `true` | allow on-demand vulnerability scans, whichever provider is selected; an invalid value disables them |
| `SHARPIT_VULNERABILITIES_PROVIDER` | `vulnerabilities_provider` | `osv` | vulnerability provider; `osv`, `nexus-iq`, `dependency-track` or `snyk`. Any other value disables scanning and never falls back to OSV |
| `SHARPIT_VULNERABILITIES_OSV_ENABLED` | `vulnerabilities_osv_enabled` | `true` | allow the scan when the provider is `osv` |
| `SHARPIT_VULNERABILITIES_VEX_FILE` | `vulnerabilities_vex_file` | `sharpit-vex.cdx.json` | CycloneDX VEX file for triage decisions; relative paths resolve from the working directory and become absolute when settings load. Concurrent writes by multiple server workers or processes are unsupported and can lose updates; the in-process lock does not coordinate them |
| `SHARPIT_VULNERABILITIES_OSV_BASE_URI` | `vulnerabilities_osv_base_uri` | `https://api.osv.dev` | OSV endpoint: an absolute `http` or `https` URI without user info, query or fragment. An invalid value disables OSV scanning and never falls back to the public endpoint |
| `SHARPIT_VULNERABILITIES_DEPENDENCY_TRACK_BASE_URI` | `vulnerabilities_dependency_track_base_uri` | unset | address of the OWASP Dependency-Track server, for the provider `dependency-track`: `https`, or `http` to `127.0.0.1`, `[::1]` or `localhost` only, without user info, query or fragment. Missing or invalid: scanning is disabled |
| `SHARPIT_VULNERABILITIES_DEPENDENCY_TRACK_API_KEY` | `vulnerabilities_dependency_track_api_key` | unset | API key of at least 8 characters, sent only to that address; a shorter one is ignored with a warning; `VIEW_PORTFOLIO` and `VIEW_VULNERABILITY` are enough to read. Masked in the Configuration panel unless `SHARPIT_EXPOSE_VALUES=FULL` or `SHARPIT_MASK_SECRETS=false`, and in no report, error or log |
| `SHARPIT_VULNERABILITIES_DEPENDENCY_TRACK_PROJECT_UUID` | `vulnerabilities_dependency_track_project_uuid` | unset | the project to read. An invalid UUID disables scanning |
| `SHARPIT_VULNERABILITIES_DEPENDENCY_TRACK_PROJECT_NAME`, `SHARPIT_VULNERABILITIES_DEPENDENCY_TRACK_PROJECT_VERSION` | `vulnerabilities_dependency_track_project_name`, `vulnerabilities_dependency_track_project_version` | unset | the project to read when no UUID is set; both are needed |
| `SHARPIT_VULNERABILITIES_DEPENDENCY_TRACK_UPLOAD_BOM` | `vulnerabilities_dependency_track_upload_bom` | `false` | upload the names and versions of all installed packages before each scan: every distribution on `sys.path` except sharpit, which includes stale copies, private packages and the application itself when it is installed. The upload replaces the component list of the project. The API key also needs `BOM_UPLOAD`. Nothing is uploaded when the list is empty, an installed distribution has no readable name or version, or a folder on `sys.path` cannot be listed. An invalid value keeps it off |
| `SHARPIT_VULNERABILITIES_DEPENDENCY_TRACK_AUTO_CREATE` | `vulnerabilities_dependency_track_auto_create` | `false` | with an upload, create the project of the configured name and version when it does not exist; the API key also needs `PROJECT_CREATION_UPLOAD`. Without `UPLOAD_BOM`, or with `PROJECT_UUID`, it has no effect and a warning is logged at start. An invalid value keeps it off |
| `SHARPIT_VULNERABILITIES_DEPENDENCY_TRACK_INCLUDE_SUPPRESSED` | `vulnerabilities_dependency_track_include_suppressed` | `false` | also list the findings suppressed in Dependency-Track, marked as such |
| `SHARPIT_VULNERABILITIES_NEXUS_IQ_BASE_URI` | `vulnerabilities_nexus_iq_base_uri` | unset | address of the Sonatype Nexus IQ server, for the provider `nexus-iq`, with a path such as `/platform` when the server has one; the same forms as for Dependency-Track. Missing or invalid: scanning is disabled |
| `SHARPIT_VULNERABILITIES_NEXUS_IQ_USERNAME` | `vulnerabilities_nexus_iq_username` | unset | user name, or the user code of a user token, sent only to that address; it cannot contain a colon. Masked like the API key above |
| `SHARPIT_VULNERABILITIES_NEXUS_IQ_TOKEN` | `vulnerabilities_nexus_iq_token` | unset | password, or the pass code of a user token, of at least 8 characters, sent only to that address; a shorter one is ignored with a warning. Masked like the API key above |
| `SHARPIT_VULNERABILITIES_NEXUS_IQ_APPLICATION_ID` | `vulnerabilities_nexus_iq_application_id` | unset | public id of an application in Nexus IQ; with it, the scan also asks for the versions that Nexus IQ suggests |
| `SHARPIT_VULNERABILITIES_NEXUS_IQ_STAGE_ID` | `vulnerabilities_nexus_iq_stage_id` | unset | policy stage for the suggested versions, such as `build`; unset leaves the choice to Nexus IQ |
| `SHARPIT_VULNERABILITIES_SNYK_BASE_URI` | `vulnerabilities_snyk_base_uri` | `https://api.snyk.io/rest` | address of the Snyk REST API in the region of the account, for the provider `snyk`, such as `https://api.eu.snyk.io/rest`; `/rest` is added to an address without a path. The same forms as for Dependency-Track. Invalid: scanning is disabled |
| `SHARPIT_VULNERABILITIES_SNYK_TOKEN` | `vulnerabilities_snyk_token` | unset | API token of at least 8 characters, sent only to that address; a shorter one is ignored with a warning. Snyk limits its API to Enterprise plans. Masked like the API key above |
| `SHARPIT_VULNERABILITIES_SNYK_ORG_ID` | `vulnerabilities_snyk_org_id` | unset | id of the Snyk organization, a UUID. Missing or invalid: scanning is disabled |
| `SHARPIT_VULNERABILITIES_SNYK_API_VERSION` | `vulnerabilities_snyk_api_version` | `2026-09-09` | version of the Snyk REST API: a date, with `~beta` after it for a beta version. Invalid: scanning is disabled |
| `SHARPIT_VULNERABILITIES_EPSS_ENABLED` | `vulnerabilities_epss_enabled` | unset | enrich findings with EPSS scores, which sends their CVE identifiers to FIRST. Unset follows the provider: on for `osv`, off for `nexus-iq` and `snyk`, and off for `dependency-track`, whose own EPSS values are shown. An invalid value turns it off. Before a scan runs, the Vulnerabilities panel does not indicate whether EPSS enrichment is switched on; check `SHARPIT_VULNERABILITIES_EPSS_ENABLED` (or `vulnerabilities_epss_enabled` in `install()`) and set it to `false` beforehand if CVE identifiers must not be sent to FIRST |
| `SHARPIT_VULNERABILITIES_EPSS_BASE_URI` | `vulnerabilities_epss_base_uri` | `https://api.first.org` | EPSS endpoint, with the same rules. An invalid value skips enrichment and never falls back to the public endpoint |
| `SHARPIT_VULNERABILITIES_REQUEST_TIMEOUT` | `vulnerabilities_request_timeout` | `10s` | per-request timeout |
| `SHARPIT_VULNERABILITIES_SCAN_TIMEOUT` | `vulnerabilities_scan_timeout` | `60s` | whole vulnerability scan deadline; durations accept `Ns`, `Nms` or bare seconds; invalid values use the fail-safe 60 s and record a warning. When it expires, the scan reports `PARTIAL` with results read so far |
| `SHARPIT_REST_API_NAMING_EXTRA_ACTION_WORDS` | `rest_api_naming_extra_action_words` | empty | comma-separated action words recognized by RAPI-NAME-001; invalid entries use the empty list and mark the scan partial |
| `SHARPIT_REST_API_NAMING_IGNORED_WORDS` | `rest_api_naming_ignored_words` | empty | comma-separated resource words that take precedence over action words; invalid entries use the empty list and mark the scan partial |
| `SHARPIT_VULNERABILITIES_MAX_PACKAGES` | `vulnerabilities_max_packages` | `500` | packages sent to OSV, Nexus IQ or Snyk, or compared with the Dependency-Track project; an upload to Dependency-Track always holds all packages. Snyk is asked at least once for each package and allows 180 requests per minute |
| `SHARPIT_VULNERABILITIES_MAX_ADVISORIES` | `vulnerabilities_max_advisories` | `200` | advisories kept per scan; the Nexus IQ provider keeps all of them and limits the advisories and the packages that it looks up |
| `SHARPIT_MCP_ENABLED` | `mcp_enabled` | `OFF` | `ON` enables the MCP endpoint |
| `SHARPIT_FREE_ON_IDLE_ENABLED` | `free_on_idle_enabled` | `true` | suspend capture hooks after API inactivity |
| `SHARPIT_FREE_ON_IDLE_TIMEOUT` | `free_on_idle_timeout` | `300` | idle seconds before suspending capture hooks |
| `SHARPIT_MCP_MAX_RESULTS` | `mcp_max_results` | `200` | cap on items per tool call |
| `SHARPIT_MCP_MAX_PAYLOAD_BYTES` | `mcp_max_payload_bytes` | `1048576` | largest request body |
| `SHARPIT_MCP_MAX_CONCURRENT_CALLS` | `mcp_max_concurrent_calls` | `20` | parallel tool calls |
| `SHARPIT_MCP_EXECUTION_TIMEOUT` | `mcp_execution_timeout` | `30s` | per tool call |
| `SHARPIT_MCP_MAX_RESPONSE_BYTES` | `mcp_max_response_bytes` | `4194304` | largest response body |
| `SHARPIT_CLI_ENABLED` | `cli_enabled` | `true` | enable the `/sharpit/api/cli` endpoint |
| `SHARPIT_CLI_MAX_RESULTS` | `cli_max_results` | `200` | cap on items per call |
| `SHARPIT_CLI_MAX_CONCURRENT_CALLS` | `cli_max_concurrent_calls` | `20` | parallel calls |
| `SHARPIT_CLI_EXECUTION_TIMEOUT` | `cli_execution_timeout` | `30s` | per call. A vulnerability scan that takes longer goes on, with its upload if one is configured |
| `SHARPIT_HTTP_EXCHANGES_MAX_EXCHANGES` | `http_exchanges_max_exchanges` | `200` | HTTP exchanges ring buffer size |
| `SHARPIT_HTTP_EXCHANGES_EXPOSE_REQUEST_ID_HEADER` | `http_exchanges_expose_request_id_header` | `true` | include the recorded request id in `X-Sharpit-Request-Id` on trusted application responses; invalid values turn it off with a warning |
| `SHARPIT_EXCEPTIONS_MAX_GROUPS` | `exceptions_max_groups` | `100` | max exception groups retained |
| `SHARPIT_EXCEPTIONS_MAX_OCCURRENCES_PER_GROUP` | `exceptions_max_occurrences_per_group` | `25` | occurrences kept per exception group |
| `SHARPIT_EXCEPTIONS_MAX_STACK_FRAMES` | `exceptions_max_stack_frames` | `50` | stack frames kept per exception |
| `SHARPIT_SQL_TRACE_ENABLED` | `sql_trace_enabled` | `true` | attach SQLAlchemy event listeners |
| `SHARPIT_SQL_TRACE_SQLITE3_ENABLED` | `sql_trace_sqlite3_enabled` | `true` | attach sqlite3 trace function in console (off keeps it detached; plugin always attaches with `--sharpit`) |
| `SHARPIT_SQL_TRACE_RECORDING` | `sql_trace_recording` | `true` | initial SQL trace recording state |
| `SHARPIT_SQL_TRACE_CAPTURE_PARAMETERS` | `sql_trace_capture_parameters` | `false` | capture SQL bind parameters |
| `SHARPIT_SQL_TRACE_CAPTURE_CALL_SITE` | `sql_trace_capture_call_site` | `true` | capture call-site stack frame |
| `SHARPIT_SQL_TRACE_MAX_ENTRIES` | `sql_trace_max_entries` | `200` | SQL trace buffer size |
| `SHARPIT_SQL_TRACE_RESERVED_SHARE_PERCENT` | `sql_trace_reserved_share_percent` | `25` | percentage of the SQL trace buffer reserved for the most recent failed and slow statements, and the same again for the most recent other statements of HTTP requests; the remaining statements are evicted first (0 evicts strictly oldest first). Above 50 the second share gets only what the first leaves, less one slot for the newest statement: of 200 slots, 75 reserves 150 and 49, and 100 reserves 199 and none |
| `SHARPIT_SQL_TRACE_SLOW_QUERY_THRESHOLD_MILLIS` | `sql_trace_slow_query_threshold_millis` | `100` | slow query threshold in milliseconds (0 disables) |
| `SHARPIT_SQL_TRACE_MAX_SQL_LENGTH` | `sql_trace_max_sql_length` | `2000` | max character length of captured SQL |
| `SHARPIT_SQL_TRACE_MAX_PARAMETER_LENGTH` | `sql_trace_max_parameter_length` | `200` | max character length of captured parameter values |
| `SHARPIT_SQL_TRACE_N_PLUS_ONE_THRESHOLD` | `sql_trace_n_plus_one_threshold` | `5` | duplicate query threshold for N+1 detection (min 2) |
| `SHARPIT_ACTIVITY_MAX_ENTRIES` | `activity_max_entries` | `200` | max entries returned by activity queries |
| `SHARPIT_ACTIVITY_REQUEST_SLOW_THRESHOLD_MS` | `activity_request_slow_threshold_ms` | `1000` | slow request threshold in milliseconds |
| `SHARPIT_ACTIVITY_N_PLUS_ONE_THRESHOLD` | `activity_n_plus_one_threshold` | `5` | per-request query threshold for N+1 detection (min 2) |
| `SHARPIT_ACTIVITY_UNBOUNDED_READ_FACTOR` | `activity_unbounded_read_factor` | `2` | the `sharpit.unbounded-read` test gate flags an ORM read that loads at least this many times the bound page size in a request to an endpoint with paging parameters (min 2) |
| `SHARPIT_LOG_TAIL_MAX_LINES` | `log_tail_max_lines` | `500` | max lines kept in log tail buffer |
| `SHARPIT_LOG_TAIL_MAX_BYTES` | `log_tail_max_bytes` | `1048576` | max memory in bytes for log tail buffer (must be > 0) |
| `SHARPIT_ALEMBIC_CONFIG` | `alembic_config` | `alembic.ini` | path to Alembic configuration file |
| `SHARPIT_ALEMBIC_TIMEOUT` | `alembic_timeout` | `5s` | timeout for Alembic database reads |
| `SHARPIT_HEALTH_TIMEOUT` | `health_timeout` | `5s` | timeout per health check |
| `SHARPIT_THREADS_MAX_STACK_FRAMES` | `threads_max_stack_frames` | `64` | max stack frames per thread or task |
| `SHARPIT_ADVISORS_MAX_RETAINED_VIOLATIONS` | `advisors_max_retained_violations` | `10000` | max retained violations per advisor scan |
| `SHARPIT_ADVISORS_REQUIRE_DISMISSAL_NOTE` | `advisors_require_dismissal_note` | `false` | refuse a finding dismissal without a note; whole-rule dismissal is unchanged, and the console cannot yet enter a note, so it cannot dismiss a single finding while this is on |
| `SHARPIT_STREAM_MAX_SECONDS` | `stream_max_seconds` | `3s` | duration before closing and rotating SSE streams |
| `SHARPIT_AI_TOKEN_SERIES_MINUTES` | `ai_token_series_minutes` | `60` | default AI token-series window in minutes |
| `SHARPIT_AI_MAX_RECENT_CHATS` | `ai_max_recent_chats` | `100` | maximum recent chats in the AI overview |
| `SHARPIT_AI_SHOW_CONTENT_CAPTURE_BANNER` | `ai_show_content_capture_banner` | `true` | show the AI prompt/completion capture banner |
| `SHARPIT_RUNTIME_JOURNAL_ENABLED` | `runtime_journal_enabled` | `true` | keep the in-memory runtime journal; `false` allocates nothing |
| `SHARPIT_RUNTIME_JOURNAL_MAX_EVENTS` | `runtime_journal_max_events` | `50000` | events the journal retains |
| `SHARPIT_RUNTIME_JOURNAL_MAX_BYTES` | `runtime_journal_max_bytes` | `32MB` | estimated bytes the retained events may use (`B`, `KB`, `MB`, `GB`) |
| `SHARPIT_RUNTIME_JOURNAL_QUEUE_CAPACITY` | `runtime_journal_queue_capacity` | `10000` | parsed for BootUI parity; unused, since sharpit records in the caller's thread with no queue |
| `SHARPIT_RUNTIME_JOURNAL_SOURCES` | `runtime_journal_sources` | every source | comma-separated BootUI journal sources to record (`http`, `sql`, `log`, ...); a list naming an unknown source is ignored whole (every source) with a warning |
| `SHARPIT_RUNTIME_JOURNAL_SAMPLING_ENABLED` | `runtime_journal_sampling_enabled` | `false` | record only some of the requests while more than the threshold arrive in a second. Off by default where BootUI's default is on: an unsampled 10-statement request still costs about 0.6 of a sampled one (measured 0.56 to 0.66 of total request time in best rounds, 0.48 to 0.74 in medians; 0.35 to 0.47 of capture overhead alone, 0.31 to 0.52 median), and above the threshold request-value checks (`SHARPIT_AGENT_SECURITY_SINKS_REQUEST_VALUES`) are skipped for left-out requests' outbound URLs, expressions, templates, and unrecorded SQL statements (file paths and commands are still checked). Every request still counts for its route, and one that failed or was slow is kept without its routine work; the panels say how many were left out. A test session of the pytest plugin records every request |
| `SHARPIT_RUNTIME_JOURNAL_SAMPLING_THRESHOLD_PER_SECOND` | `runtime_journal_sampling_threshold_per_second` | `100` | requests per second up to which every request is recorded; each worker process counts its own |
| `SHARPIT_RUNTIME_JOURNAL_SAMPLING_TARGET_PER_SECOND` | `runtime_journal_sampling_target_per_second` | `50` | requests per second recorded above the threshold; a value above the threshold is lowered to it |
| `SHARPIT_RUNTIME_JOURNAL_SAMPLING_PER_ROUTE_FLOOR_PER_SECOND` | `runtime_journal_sampling_per_route_floor_per_second` | `5` | requests per second recorded for each route above the threshold, so one busy route does not hide the others (`0` disables the floor); a value above the target is lowered to it |
| `SHARPIT_AGENT_SENSORS` | `agent_sensors` | none | comma-separated agent sensors to run: `processes`, `files` and `security-sinks` are built (BootUI's default set is on; sharpit's is off, because the audit hook this installs cannot be removed from the process); the other BootUI ids are accepted and not built yet; a list naming an unknown id is ignored whole (none) with a warning. Needs the runtime journal, which records their rows in Side Effects. A process row keeps the command's file name only; a file row keeps a path pattern only |
| `SHARPIT_AGENT_SECURITY_SINKS_REQUEST_VALUES` | `agent_security_sinks_request_values` | `false` | opt in to checking whether live request query or path values reach commands, file paths, observed outbound URLs or SQL statements unchanged (SQL only while SQL Trace is enabled); requires `security-sinks` in `SHARPIT_AGENT_SENSORS`; matched values are redacted and never stored in rows; `httpx` and `aiohttp` traffic is not observed |
| `SHARPIT_RUNTIME_INSIGHTS_AI_TOKEN_THRESHOLD` | `runtime_insights_ai_token_threshold` | `8000` | tokens of one model call above which Runtime Insights' AI usage by route reports the route from that call alone; must be positive |
| `SHARPIT_RESOURCES_JFR_MAX_DURATION` | `resources_jfr_max_duration` | `30s` | how long a Runtime Insights resource profile records once started, `1s` to `600s` (outside the range: the default, with a warning); sharpit has no sampler yet, so no profile starts |
| `SHARPIT_STARTUP_ENABLED` | `startup_enabled` | `true` | record the host's startup timeline for the Startup panel |
| `SHARPIT_STARTUP_CAPACITY` | `startup_capacity` | `4096` | startup steps the timeline retains |
| `SHARPIT_OVERRIDES_FILE` | `overrides_file` | `{state_dir}/overrides.env` | file the Configuration panel's runtime overrides persist to; never read by sharpit's own settings |
| `SHARPIT_ALEMBIC_CLEAN_ENABLED` | `alembic_clean_enabled` | `false` | allow the Alembic panel's clean action (`downgrade base`); an invalid value keeps it off. The command cleans the database that Alembic's `env.py` / `sqlalchemy.url` resolves, while the answer names the registered engine |
| `SHARPIT_DEV_SERVICES_RESTART_ENABLED` | `dev_services_restart_enabled` | `false` | allow restarting a dev-services container; an invalid value keeps it off |
| `SHARPIT_CACHE_CLEAR_ENABLED` | `cache_clear_enabled` | `false` | allow the Cache panel's clear action (read-only still refuses it); an invalid value turns it off |
| `SHARPIT_EMAIL_MAX_ENTRIES` | `email_max_entries` | `100` | captured emails kept; the oldest is dropped first |
| `SHARPIT_EMAIL_MAX_BODY_LENGTH` | `email_max_body_length` | `200000` | characters kept of each text or HTML body; a longer one is masked, then cut |
| `SHARPIT_EMAIL_DEV_TRAP` | `email_dev_trap` | `false` | capture outgoing mail and do not send it: a session opened under the trap never connects (`smtplib` and `aiosmtplib`). In a request only that app's trap decides; outside one (a plain thread, a websocket handler, startup) the trap holds only when every live app has it on, otherwise the mail is sent. An `LMTP` unix socket, or a subclass whose own `connect` opens its own socket, is not trapped. An `aiosmtplib` imported after startup is wrapped as it loads (or at the next host request start); with the trap on, one that cannot be wrapped is not imported |
| `SHARPIT_EMAIL_MASK_CONTENT` | `email_mask_content` | `false` | mask every address, subject and body unless `SHARPIT_EXPOSE_VALUES=FULL`; secret-shaped text is masked either way, unless `SHARPIT_EXPOSE_VALUES=FULL` |
| `SHARPIT_SECURITY_LOGS_MAX_LOGS` | `security_logs_max_logs` | `500` | authentication and authorization audit events kept by the Security Logs panel |
| `SHARPIT_TRANSACTIONS_ENABLED` | `transactions_enabled` | `true` | capture SQLAlchemy transactions for the Transactions panel |
| `SHARPIT_TRANSACTIONS_RECORDING` | `transactions_recording` | `true` | initial transaction recording state |
| `SHARPIT_TRANSACTIONS_MAX_ENTRIES` | `transactions_max_entries` | `200` | transactions ring buffer size |
| `SHARPIT_TRANSACTIONS_SLOW_TRANSACTION_THRESHOLD_MILLIS` | `transactions_slow_transaction_threshold_millis` | `200` | a transaction at least this long (milliseconds) is slow |
| `SHARPIT_TRANSACTIONS_CONNECTION_HOLD_THRESHOLD_MILLIS` | `transactions_connection_hold_threshold_millis` | `500` | a connection held at least this long (milliseconds) is flagged |
| `SHARPIT_POSTGRESQL_MAX_SESSIONS` | `postgresql_max_sessions` | `100` | sessions listed by one PostgreSQL read |
| `SHARPIT_POSTGRESQL_MAX_STATEMENTS` | `postgresql_max_statements` | `100` | top statements listed |
| `SHARPIT_POSTGRESQL_MAX_INDEXES` | `postgresql_max_indexes` | `500` | indexes listed |
| `SHARPIT_POSTGRESQL_MAX_TABLES` | `postgresql_max_tables` | `200` | tables listed |
| `SHARPIT_POSTGRESQL_MAX_VACUUM_TABLES` | `postgresql_max_vacuum_tables` | `200` | tables listed in the autovacuum section |
| `SHARPIT_POSTGRESQL_MAX_REPLICAS` | `postgresql_max_replicas` | `10` | replication standbys listed |
| `SHARPIT_POSTGRESQL_MAX_SETTINGS` | `postgresql_max_settings` | `40` | server settings listed |
| `SHARPIT_MYSQL_MAX_SESSIONS` | `mysql_max_sessions` | `100` | sessions listed by one MySQL read |
| `SHARPIT_MYSQL_MAX_STATEMENTS` | `mysql_max_statements` | `100` | top statements listed |
| `SHARPIT_MYSQL_MAX_INDEXES` | `mysql_max_indexes` | `500` | indexes listed |
| `SHARPIT_MYSQL_MAX_TABLES` | `mysql_max_tables` | `200` | tables listed |
| `SHARPIT_MYSQL_MAX_LOCK_WAITS` | `mysql_max_lock_waits` | `100` | lock waits listed |
| `SHARPIT_MYSQL_MAX_REPLICATION_CHANNELS` | `mysql_max_replication_channels` | `10` | replication channels listed |
| `SHARPIT_MYSQL_MAX_SETTINGS` | `mysql_max_settings` | `40` | server variables listed |
| `SHARPIT_ORACLE_MAX_SESSIONS` | `oracle_max_sessions` | `100` | sessions listed by one Oracle read; at most 10 more that block a listed one are added |
| `SHARPIT_ORACLE_MAX_STATEMENTS` | `oracle_max_statements` | `100` | top statements listed, by total elapsed time |
| `SHARPIT_ORACLE_MAX_WAITS` | `oracle_max_waits` | `50` | wait events listed |
| `SHARPIT_ORACLE_MAX_INDEXES` | `oracle_max_indexes` | `500` | indexes listed |
| `SHARPIT_ORACLE_MAX_TABLES` | `oracle_max_tables` | `200` | tables listed |
| `SHARPIT_ORACLE_MAX_TABLESPACES` | `oracle_max_tablespaces` | `50` | tablespaces, or quotas of the schema, listed |
| `SHARPIT_ORACLE_MAX_LOCKS` | `oracle_max_locks` | `100` | contending locks listed |
| `SHARPIT_ORACLE_MAX_SETTINGS` | `oracle_max_settings` | `40` | server parameters and NLS settings listed |
| `SHARPIT_DATABASE_ADVISOR_MAX_TABLES` | `database_advisor_max_tables` | `300` | tables the Database Advisor scan reads |
| `SHARPIT_DATABASE_ADVISOR_MAX_COLUMNS` | `database_advisor_max_columns` | `300` | columns read per table |
| `SHARPIT_DATABASE_ADVISOR_MAX_INDEXES_PER_TABLE` | `database_advisor_max_indexes_per_table` | `100` | indexes read per table |
| `SHARPIT_DATABASE_ADVISOR_MAX_VENDOR_ROWS` | `database_advisor_max_vendor_rows` | `500` | rows read from each vendor catalog query |
| `SHARPIT_ARCHITECTURE_MAX_FILES` | `architecture_max_files` | `2000` | source files the app-source index reads; also bounds the security and FastAPI advisor scans |
| `SHARPIT_ARCHITECTURE_MAX_FILE_BYTES` | `architecture_max_file_bytes` | `524288` | largest source file the index reads, in bytes |

The PostgreSQL, MySQL and Oracle limits take a whole number from 1 to 2147483646; the other sizes and thresholds take a whole
number above 0 (the N+1 thresholds and `SHARPIT_ACTIVITY_UNBOUNDED_READ_FACTOR` count anything below 2 as 2, and
`SHARPIT_SQL_TRACE_SLOW_QUERY_THRESHOLD_MILLIS` accepts 0 to switch the check off).

The first Config load scans your package's source for `os.getenv` keys and caches the result. On a large application
that one-time scan can take several seconds. Set `SHARPIT_CONFIG_SCAN=false` to skip it, or narrow it to the smaller
top-level packages that read settings (`SHARPIT_CONFIG_SCAN=billing_config,accounts`; a dotted name scans its whole
top-level package).

Time limits on sharpit's own database reads (`SHARPIT_HEALTH_TIMEOUT`, `SHARPIT_ALEMBIC_TIMEOUT`, and read-only scans
such as the Database Advisor) cannot stop a statement running on an asynchronous SQLite (`aiosqlite`) engine: SQLite has
no server-side statement timeout, and the read waits for `aiosqlite`'s worker thread to finish the statement before
reporting the timeout. Configure a finite SQLite busy timeout on the engine to bound lock waits, or disable the affected
panel (`SHARPIT_PANELS_<ID>_ENABLED` set to `false`) if reads contend with an `aiosqlite` database.

The 23 settings (`copilot_*`, `claude_code_*`, `github_*`), three panel ids (`copilot`, `claude-code`, `github`), and
corresponding `SHARPIT_*` environment variables removed in 0.13.0 are accepted with a startup warning and ignored so
applications upgrading from 0.12.0 continue to start.
