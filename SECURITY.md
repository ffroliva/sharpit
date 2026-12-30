# Security Policy

sharpit takes security and procurement hygiene seriously. As an embedded developer console and automated test gate, sharpit is designed to fail closed and keep application runtime and data local.

## Supported Versions

Security updates are provided only for the latest release on PyPI:

| Version | Supported | Notes |
|---|---|---|
| Latest release on PyPI (0.13.x) | Yes | Verifiable support boundary |
| Prior versions | No | Unsupported |

## Reporting a Vulnerability

Please report suspected security vulnerabilities privately. **Do not post vulnerability details in public issues or discussions.**

- Report privately using GitHub's "Report a vulnerability" button under the **Security** tab. The maintainer acknowledges reports within 7 days.

## Network Egress and Trust Boundaries

sharpit enforces strict safety invariants:

- **Local read surface**: HTTP GET routes (under `/sharpit` and `/sharpit/api`) and Model Context Protocol (MCP) read tools open no sockets of their own. Reading the metrics calls the Prometheus collectors that the application registered; what such a collector does is the application's.
- **Stacks of running threads**: Profile resources (Runtime Insights) reads the stacks of the application's threads every 50 ms, only while a session runs, and less often once that takes more than 3 % of one processor. A session starts only with its action (`POST`), behind the same checks as every action, and lasts `SHARPIT_RESOURCES_JFR_MAX_DURATION` at most (30 seconds by default, 600 at most).
  - It keeps the module, the function, the line and the base name of the file of one frame of each stack that runs a request. Of a stack that runs no request it keeps no frame. It keeps no frame object, argument, local value or source text, and the names are masked like other output. `SHARPIT_EXPOSE_VALUES=METADATA_ONLY` leaves the frames out.
  - It reads one local variable, `context` of AnyIO's worker thread, to learn which request a worker thread serves.
- **Database panels and health checks**:
  - The health check (POST) pings configured database engines and runs user health callables.
  - Database panels run read-only SQL through the app's own engines.
  - The PostgreSQL panel, the MySQL panel (MySQL and MariaDB) and the Database Advisor (these three and SQLite) run their queries only after the database confirmed that the session or transaction is read-only. On any other database sharpit sends no query for these three.
  - The Alembic panel makes no such check. When it is refreshed, it uses the application's engine on any database, unless the engine's pool shares one connection with the application, which sharpit refuses: SQLAlchemy looks up whether the version table exists, and then sharpit sends one `SELECT version_num` on that table, whose name comes from the Alembic configuration. On PostgreSQL, MySQL and MariaDB sharpit first sets a statement timeout for the session or transaction, and on MySQL and MariaDB it puts the previous value back; a server without that setting, such as MySQL before 5.7.8, gets no statement timeout.
  - The Oracle panel reads only after an explicit request (`POST` or the CLI, never MCP). Its fixed statements read `V$` and dictionary views, never a table of the application and never a view that needs the Diagnostics Pack or the Tuning Pack. Oracle has no query that returns the read-only state, so a read needs all of these: `SET TRANSACTION READ ONLY` succeeded, driver autocommit is off, the account is neither SYS, SYSDBA nor another administrative account, and the read sends only SELECT statements inside that transaction. Limits: sharpit checks that its own statement is a SELECT, not what a function called by it does, and it checks before the application's event listeners run: a listener that replaces the statement or runs its own on the same connection is not stopped.
- **Vulnerability scan network egress**: Outbound network requests occur only during an explicit vulnerability scan (POST), which sends installed package names and versions (up to `SHARPIT_VULNERABILITIES_MAX_PACKAGES`, 500 by default) to OSV, the default provider, or to the configured Sonatype Nexus IQ server or Snyk API, or reads a project from the configured OWASP Dependency-Track server, to which it uploads the package list only when that is switched on, and, when EPSS is enabled, sends CVE IDs to FIRST EPSS:
  - The OSV client in `src/sharpit/engine/collectors/vulns/osv.py` queries OSV;
  - The EPSS client in `src/sharpit/engine/collectors/vulns/epss.py` queries FIRST EPSS;
  - The Dependency-Track provider in `src/sharpit/engine/collectors/vulns/dependency_track.py` only reads by default: it asks for one project, its components and its findings. It sends the API key and the configured project name and version or UUID, and no package name or version.
  - With `SHARPIT_VULNERABILITIES_DEPENDENCY_TRACK_UPLOAD_BOM=true` (default `false`), each scan first uploads a CycloneDX bill of materials to that project (`src/sharpit/engine/collectors/vulns/dependency_track_upload.py`). No other request of a vulnerability scan changes data on a server: Dependency-Track replaces the project's component list. With `SHARPIT_VULNERABILITIES_DEPENDENCY_TRACK_AUTO_CREATE=true` as well (default `false`), a project named by name and version is created when it does not exist.
    - The bill of materials holds the name, version and package URL of every package in the inventory of the scan, also beyond `SHARPIT_VULNERABILITIES_MAX_PACKAGES`, and no path, address, license, environment variable or user name. The inventory is every distribution that Python finds on `sys.path`: stale copies and packages of another environment on that path are included, and so are the names of private packages and of the application itself when it is installed. sharpit is left out, so an upload removes it from the project.
    - It is the whole list or nothing: when the list is empty (the scan then sends no request at all), or an installed distribution has no readable name or version, or one that is not a valid name or version of a Python package, or a folder on `sys.path` exists and cannot be listed, nothing is uploaded and the scan says so.
    - Only the scan action uploads, behind the same checks as every action: a disabled or read-only panel sends no request, and no read uploads. The scan is not available over MCP. The report before the scan, the command-line tool list (`sharpit tools`) and the result of the scan name the server and the project, also with `SHARPIT_EXPOSE_VALUES=METADATA_ONLY`; in these texts the API key, the access token and the identity key of sharpit, also percent-encoded, and every value with a known secret form are masked in the project name and version. The Configuration panel shows these two settings like any other setting, so an API key typed into one of them can be read there.
    - The upload is sent once and never repeated. When no complete answer arrives, or the connection breaks while the list is being sent, the result says that the server may have received the list, and after a refusal or a redirect that the list was sent. A command-line call waits for `SHARPIT_CLI_EXECUTION_TIMEOUT` (30 seconds by default), less than `SHARPIT_VULNERABILITIES_SCAN_TIMEOUT` (60 seconds): the scan and its upload go on after the call was refused, and a scan started after that uploads again.
    - Limit: sharpit cannot confirm that the analysis on the server has ended, because Dependency-Track 4.13.6 gives the same answer for a finished and for an unknown upload. The message and the evidence of the result say so, and the scan is `PARTIAL`: findings may be missing. `--fail-on` still passes such a scan when no finding reaches the threshold, with a note.
    - Limit: the lock that allows one scan at a time is per process. With several workers, two scans can upload to the same project at the same time.
  - The Nexus IQ provider in `src/sharpit/engine/collectors/vulns/nexus_iq.py` sends the package names and versions, and the identifier of each reported advisory, to the configured server only, and the configured application and stage when an application is set. It reads and changes nothing there.
  - The Snyk provider in `src/sharpit/engine/collectors/vulns/snyk.py` sends the package names and versions and the organization id to the configured address only. A link to a next page is followed only when it leads to the same issues on that address. It reads and changes nothing there.
  - Destinations are configurable via `SHARPIT_VULNERABILITIES_OSV_BASE_URI`, `SHARPIT_VULNERABILITIES_EPSS_BASE_URI`, `SHARPIT_VULNERABILITIES_NEXUS_IQ_BASE_URI`, `SHARPIT_VULNERABILITIES_SNYK_BASE_URI` and `SHARPIT_VULNERABILITIES_DEPENDENCY_TRACK_BASE_URI`.
  - `SHARPIT_VULNERABILITIES_PROVIDER` selects the provider. `osv`, `nexus-iq`, `dependency-track` and `snyk` are available; any other value disables scanning and never falls back to OSV.
  - `SHARPIT_VULNERABILITIES_ENABLED=false` disables scans for every provider, `SHARPIT_VULNERABILITIES_OSV_ENABLED=false` disables OSV scans, and `SHARPIT_VULNERABILITIES_EPSS_ENABLED=false` disables EPSS enrichment. An invalid value of any of the three disables what it controls. An unset EPSS setting enables enrichment for OSV only.
- **Requests with a credential**: The Dependency-Track provider sends the API key of `SHARPIT_VULNERABILITIES_DEPENDENCY_TRACK_API_KEY`, which needs the permissions `VIEW_PORTFOLIO` and `VIEW_VULNERABILITY` only; an upload also needs `BOM_UPLOAD`, and creating the project `PROJECT_CREATION_UPLOAD`. The key appears in no report, error or log. The Configuration panel masks it; `SHARPIT_EXPOSE_VALUES=FULL` or `SHARPIT_MASK_SECRETS=false` shows it there, like every other environment variable. The same two settings show a login written into `SHARPIT_VULNERABILITIES_DEPENDENCY_TRACK_BASE_URI`, although an address with a login is rejected and never used. The Nexus IQ provider sends `SHARPIT_VULNERABILITIES_NEXUS_IQ_USERNAME` and `SHARPIT_VULNERABILITIES_NEXUS_IQ_TOKEN` as a Basic login; what is said here about the API key and the base URI applies to the token and to `SHARPIT_VULNERABILITIES_NEXUS_IQ_BASE_URI`. The Configuration panel masks the settings of the user name, which may be the user code of a user token, and of the token, and `SHARPIT_EXPOSE_VALUES=FULL` or `SHARPIT_MASK_SECRETS=false` shows both. The token and the encoded pair of user name and token are replaced in every text the server sends back. The user name is not: when an answer of the server contains it, the report shows that text as sent. The Snyk provider sends `SHARPIT_VULNERABILITIES_SNYK_TOKEN`; what is said here about the API key and the base URI applies to it and to `SHARPIT_VULNERABILITIES_SNYK_BASE_URI`. The organization id is not treated as a credential. The transport, `src/sharpit/engine/collectors/vulns/provider_transport.py`, applies these rules:
  - The credential is sent only to the configured base URI: over `https` to any host, or over `http` to `127.0.0.0/8`, `[::1]` or `localhost`. A base URI with user info, a query or a fragment is refused. When `http://localhost` leads to an address that is not a loopback address, the connection is closed before anything is sent.
  - No redirect is followed.
  - TLS certificates and host names are always verified, also when the application has switched off Python's default checks. There is no setting that disables this. A private certificate authority is trusted through `SSL_CERT_FILE`.
  - `HTTPS_PROXY`, `ALL_PROXY` and `NO_PROXY` are ignored. Limit: a provider that can be reached only through a proxy cannot be used.
  - A failure message contains no address, header or part of the response. These requests print nothing when the application has switched on the debug output of `http.client`.
  - In a successful response, each configured credential is replaced whole, raw or in standard percent-encoding; a fragment, another encoding (such as base64, except the Basic login pair), or a value with every character percent-encoded is not recognized.
  - Limit: Python's audit events for HTTP requests include the request headers, so an audit hook in the same process can read the credential. sharpit's own sensors skip these requests.
- Whole scans have a 60-second default deadline (`SHARPIT_VULNERABILITIES_SCAN_TIMEOUT`); each network request as a whole, from connecting to the last byte of the answer and including its redirects, takes no longer than the request timeout (`SHARPIT_VULNERABILITIES_REQUEST_TIMEOUT`) or the remaining scan time, whichever is shorter. A scan returns only when its fetch threads have ended. Limit: two steps are outside this bound, because sharpit imports `socket` nowhere. A host name lookup takes as long as the operating system allows, and when a name has several addresses, each is tried in turn with the time that was left when connecting began; until then the scan does not return and another scan is refused.
- **Fails closed**: If network requests to OSV or EPSS fail or time out, the scan reports the failure gracefully without compromising security or crashing the host application.
- **Client address**: The trusted-source decision rests on the ASGI client address and the request's forwarding and client-address headers; the ASGI client address must be the real peer.
- **Cross-site requests**: An `Origin` header must be a serialized `http` or `https` origin (`scheme://host[:port]`, no path, trailing slash, query, fragment or userinfo, no surrounding whitespace, port at most 65535), and its host must be the request's `Host`; an unreadable, empty or `null` origin is refused on every method. On an API path the origin must equal the request's own scheme, host and port. A write that carries `Sec-Fetch-Site` must send `same-origin` or `none`; `same-site`, `cross-site`, an empty value and any unknown value are refused. Every refusal is a 403 with the cross-site message, and a request whose own origin cannot be formed never passes the API-path comparison.

### Oracle connect strings

The user and password in `jdbc:oracle:<driver>:user/password@host` and `oracle[+driver]://user/password@host` are masked. A connect string without a scheme, `user/password@host[:port]/service`, is not: paths, package versions and image names share its shape, so sharpit shows it wherever an application logs it or stores it under a name that does not look secret. The masked forms are still shown in a Side Effects row, inside a file path or the path of a URL, and wherever the login holds a space outside closed quotes, where the address is percent-encoded twice, where a URL password starts with digits and a slash (`user:12/34@host` reads as a host and a port) and where `?name=` stands before the `@` of `oracle://user/password@host` (it reads as a query). In SQL text they are also shown where the whole address is percent-encoded or only the `@` is, outside a literal and a comment, and where a double quote that is not closed stands in the login inside a quoted identifier. A statement is cut at 20,000 characters, and at 16,384 in a Side Effects row: a login that crosses the cut is shown up to it, because the `@` that marks it as a login is gone. Pass the user and password to the driver separately, or keep the connect string in a setting with a name such as `ORACLE_PASSWORD_DSN`.

### Request paths and URLs

Database addresses with a password do not belong in a request path, and no percent-encoded form is safe. ASGI servers such as uvicorn percent-decode the request path once before handing `scope["path"]` to the application, while access logs (`uvicorn.access`) record the raw wire target:

- A password with an unencoded `/` (for example `/proxy/postgresql://user:example/pass@db.example/app`) stays visible in HTTP Exchanges, the runtime journal and Log Tail.
- Encoding `/` once as `%2F` (for example `/proxy/postgresql://user:example%2Fpass@db.example/x`) is decoded by the server to a literal `/` in `scope["path"]`, so HTTP Exchanges and the runtime journal show `user:example/pass@`; the same applies to `%3F` (`?`) and `%23` (`#`), and when the whole address is percent-encoded in one pass (`/proxy/postgresql%3A%2F%2Fuser%3Aexample%2Fpass%40db.example%2Fapp`). Encoding `/` once more (`%252F`) is decoded to `%2F` and hidden in sharpit's outputs, but is not a recommended workaround.
- Percent-encoding the whole address twice (for example `/proxy/postgresql%253A%252F%252Fuser%253Aexample-pass%2540db.example%252Fapp`) is decoded once to a single-encoded address in `scope["path"]`, which HTTP Exchanges and the runtime journal hide (`/proxy/postgresql%3A%2F%2F******%40db.example%2Fapp`), while raw-path surfaces such as `uvicorn.access` in Log Tail still see the double-encoded path and leave `user%253Aexample-pass%2540` visible. Encoding the whole address three times leaves credentials visible in HTTP Exchanges and the runtime journal as well.

Request paths, traces and the runtime journal's path entries hide `;jsessionid=example-session-id`, whereas free text such as log lines and exception messages leaves it visible. Carry session identifiers in cookies or headers rather than URLs and avoid logging URLs that contain them, or set `SHARPIT_EXPOSE_VALUES=METADATA_ONLY` to withhold free text.

While value capture is off, an error that a column type, a bind processor or a `default=` callable of the application raises is shown by its class names once SQLAlchemy has wrapped it in a `StatementError`, because its message can hold a bound value. The value stays visible where nothing marks the text as such an error: the inner error logged by itself (`exc.orig`) or copied into another message, a traceback cut before its `StatementError` line, an unquoted value in the text of an error class named like a DB-API one (`DataError`), and an error raised by `process_result_value`, which SQLAlchemy does not wrap. Raise such errors without the value in their message.

### API keys without a telling name

A value is masked for its name (`api_key=...`, a setting such as `OPENAI_API_KEY`, an `Authorization` header) or for its shape. The shapes of `sk-ant-` and `sk-proj-` keys, Google API keys, GitHub, GitLab, Slack and Stripe tokens and AWS access key ids are recognized where they stand alone and, as the last step of an output, where they are joined to a name, such as `prod_<key>` or `worker-<key>-1`. sharpit shows these cases in log messages, error texts, names, request paths and settings with an ordinary name:

- a key that starts with a bare `sk-` and no vendor word after it, because identifiers share that shape;
- a key directly after a letter or a digit (`worker<key>`) that could be the end of an ordinary name such as `task_test_suite_for_payments`. It is hidden when a part of it between `_` and `-` holds a capital letter and a small letter that stands alone between capitals or digits, and an AWS access key id after a capital letter when it holds a digit. About 3 % of random keys of 24 letters and digits, and 0.5 % of those of 36, have no such part;
- a key with fewer than 16 characters after its prefix, such as one that a length limit has cut;
- a joined key in one of the fields listed under *What the last step leaves out*.

Keep such a key in a setting whose name ends in `_API_KEY`, `_TOKEN` or `_SECRET`, and do not log it.

An ordinary name is hidden as well when it holds a vendor prefix, at its start or after a character that is no letter or digit, and 16 or more letters, digits, `_` or `-` after it: `orders_pk_live_customer_accounts` is shown as `orders_******`.

In free text such as log lines and exception messages, a recognized key joined without spaces to a sensitive label followed by a space (for example `<AWS access key ID>?f=password: example-pass`) can mask the key and label as one token and leave the following value visible (`******: example-pass`). Separate fields with whitespace and keep secrets out of logs and error messages, or set `SHARPIT_EXPOSE_VALUES=METADATA_ONLY` to withhold free text.

### Private keys

A text that holds `BEGIN ... PRIVATE KEY` is cut there: everything from the marker to the end of the text is hidden, ordinary words after the key included, also where a line break or a tab stands inside the marker or where another rule has hidden its start. Where another rule has hidden the whole marker, the lines after it are recognized only by their `-----END ... PRIVATE KEY-----`. Without that line, or behind a `/` in a path or a Side Effects row, the rest of the key is shown.

### What the last step leaves out

The last step hides a joined key and a private key in the answers and streams of the console, the results of its MCP server and of its command-line tools, a downloaded email, and the reports, terminal lines and stderr lines of the pytest plugin. It is off at `FULL` exposure, and at `MASKED` exposure when secret masking is switched off. The pytest plugin always applies it. These texts leave without it, as the other rules show them:

- A field that a caller sends back to an action or a lookup, which finds nothing by a hidden name. Only the listings named here keep it; a copy of the value in another answer is hidden:

  | Listing | Field |
  |---|---|
  | Loggers, Log Tail | the name of the logger |
  | Dismissed findings, Database Advisor | the identity of a dismissed finding |
  | Dismissed rules | the rule id |
  | Configuration | the name of a setting, its source and the list of sources |
  | Mappings | the pattern of a route |
  | HTTP Exchanges | the path of a request, without its query |
  | HTTP route summary | the route and its id |
  | Metrics | the name of a metric and the keys and values of its tags |
  | Data | the names of a repository |
  | Connection Pools | the name of a pool and of its database |
  | Alembic | the name of a database |
  | Security Logs | the principal and the type of an event |
  | Vulnerabilities | the name of a package |
  | Cache, answer to clearing | the names of the cleared caches |

- The baseline file of the pytest plugin (`--sharpit-write-baseline`). It keeps the identity of each finding (its fingerprint, rule and target) and its message without this step, because a later run compares with them. Read it before it is committed.
- What sharpit writes to the log of the application: its configuration warnings, and the traceback of a failure of its own.
- The `id` of a JSON-RPC call, which the answer repeats as the caller sent it.

### Request input reaching commands, file paths, SQL and outbound URLs

The `security-sinks` sensor is off by default and has two halves. Its security checks need no request value: a row names what was asked for and its call site, never a document, digested data, a key or a text to encrypt. In this version they see MD5, MD2 or SHA-1 asked of `hashlib.new`, unless the call says `usedforsecurity=False`; DES, Triple DES or RC4 in any mode, and AES, Blowfish or RC2 in ECB mode, asked of `Cipher` in `cryptography` or of `new` in PyCryptodome; and external entity resolution turned on for an `xml.sax` parser or filter. A direct `hashlib.md5()` or `hashlib.sha1()`, `hashlib.file_digest()`, `hmac`, the digests of other libraries, another cipher in ECB mode, a constructor written in C or Rust such as `AESGCM`, what these libraries ask of themselves, the ciphers of other libraries, `lxml`, another SAX reader and a handler set on a `pyexpat` parser are not observed, so no row is not a clean result. The other half, request-value matching, needs a further setting:

The opt-in security-sinks sensor (`SHARPIT_AGENT_SECURITY_SINKS_REQUEST_VALUES=true`) holds eligible query and path parameter values in memory only while their request is live, for at most 60 seconds. It compares sink text verbatim, except that `/` and `\` are the same character in a file path; it does not track taint or transformations. A match redacts the value from the row and can produce a Side Effects row of its own. A “no finding” result does not mean the application is safe.

What is checked, besides commands and file paths:

- **SQL**: statement text is checked when SQL Trace captures it (SQLAlchemy and `sqlite3`); with SQL Trace or its panel disabled, SQL is not checked.
- **Outbound URLs**: outbound traffic is observed through `urllib`, `http.client` (including urllib3 and requests, once connected), `httpx`, `httpx2` and `aiohttp`; the user name and password of a URL are left out before it is compared.
- **Expressions and templates**: a text given to `eval`, `exec` or `compile`, or to Jinja2 as a template's source (from the first request after Jinja2 is imported, not in the request that imports it), is checked too. Its row holds the parameter names only, never the text around them, and a parameter named like a credential (`new_password`, `apiKey`) gives no such row.

What is held and redacted:

- **Credentials**: the value of a parameter named exactly `password`, `passwd`, `secret`, `token`, `apikey`, `api-key`, `api_key`, `authorization`, `proxy-authorization` or `cookie`, in any case, is held for redaction only: it gives no row and no hash, whatever text it reaches.
- **Limits**: only a held value can be redacted: one of 4 to 256 characters, among the first 32 values of the request over all its parameters, read from the first 8 KB of the query and the first 64 parameters.
- **Outside the limits**: A process, file, SQL or outbound URL row can show a credential's value that was not held, such as a `token` of 300 characters or one that follows 32 other values. With `q=wordword` and such a `token`, the outbound URL row of `q` is `https://host/{q}/` followed by the token as it is. The masking rules still hide a value they recognize, such as a JWT, in a file path or a URL; secrets are not looked for in the program name of a process or command row. In a SQL row, a value inside a literal or a comment is not shown, and one that the statement uses as a name is.
- **What the limitations count**: the Side Effects limitations state how many credential values were not held because they were shorter than 4 characters, longer than 256 or past the 32nd value. That number leaves out a value that was not read at all: one after the 64th parameter, past the first 8 KB, or not decodable (`token=plain%zzword`). Only the general line on query strings or parameters that were not read, and `pairsSkipped` in `requestValueGaps`, tell of it.
- **Rewritten URLs**: only an unchanged value is redacted, and an HTTP client that resolves dot segments, encodes a URL or changes its case writes another text. With `q=report` and `token=../Geheim`, `httpx` sends a call to `/files/{token}/{q}` as `/Geheim/report`, and the outbound URL row of `q` shows `/Geheim/{q}`, whether the URL was given as text or as an `httpx.URL` object. In `/files/{q}/{token}` the `..` removes `q`: a URL given as text then gives the row `/files/{q}/{token}`, and an `httpx.URL` object gives none.

Which work belongs to a request:

- Redaction applies only to checks made while the request is live. Work after the endpoint returns, such as a `FileResponse` opening a file in a worker thread, is not owned by the request.
- Work handed to `loop.run_in_executor` or to a raw thread carries no request context, so its rows are recorded without request-value matching.
- With two sharpit installs in one process, each install's matcher redacts only the requests of its own install.

What a row holds:

- Side Effects rows hold no matched request value; hashes remain in memory inside the store and never leave it in output.
- Secret-looking parameter names and path segments are masked at every exposure.
- When a request has no route template, its attribution uses the path already reduced by capture (for example, `/static/{value}`), then masks it per segment.
