# Runtime gate

## Status

Implemented in 0.13.0. `--sharpit-runtime-gate request-input-in-sink` runs it in a pytest session.

## Decision

The runtime gate answers one question about a test session: did request input reach a sink. A pass claims only what the
watched calls showed, and it says so in one sentence:

> V held values (4 to 256 characters) of R requests were compared with C texts of their own request, S of them SQL
> statements; none of the compared texts contained one as it was sent. N shorter values were not compared. Watched: the
> calls. Calls that are not listed or were not made are not judged. Limits: this document.

It says nothing about the application as a whole, or about a route the session did not call.

**The calls are named.** Each sink that compares a text declares the name of its call beside the code that compares it,
and the sentence lists them all. A call that is watched without a comparison, as that of a driver or of a security
check, has no name there. `os.spawn*` and `os.posix_spawn` are named only on a platform where the calling process raises
their event.

**The limits stand beside every pass.** They are one fixed list with stable ids, printed whole whether or not the
application uses what a limit speaks of. The list is the table below.

**One ledger.** Each session of an application has one ledger, `requestValueGaps` in `get_side_effects`. A sink that
skipped, cut, dropped or failed a comparison, that was first watched during a request, or that was off while a request
ran, adds to a count under a reason. The sensors themselves report there: the audit hub, the watched functions, the SQL
sources, the holder of the values, and the processes, files, client and text sinks. The error handlers of a sensor
report there too. A count only rises. It outlives a detach of the capture, a wipe of the values and a second test client.

**One rule.** Any count above zero leaves the kind `NOT_ASSESSED` with `PARTIAL_CAPTURE`. A reason the gate does not know
blocks as the others do. The details of the result name each reason, its count and what to do about it.
`requestsNotSampled` of `get_side_effects` blocks in the same way when it is above zero or not known (`null`): the
details then name `SHARPIT_RUNTIME_JOURNAL_SAMPLING_ENABLED`.

**A violation stands.** A proven observation is a violation whatever else is missing, unknown or malformed beside it, in
one report and in the sum over several applications or worker processes. What else is wrong is told in the same result.

**A pass needs a comparison.** At least one SQL statement must have been compared with a value of the request that ran
it. An application without a database therefore cannot pass.

**What no session watches is a limit, not a gap.** What the ledger counts is no limit.

**One judgment for a session.** The pytest plugin reads the two reports of every application the session installs,
directly and with up to 500 rows, just before the application's lifespan detaches the capture. An application without a
lifespan is read when the session ends. Each installation is registered, whatever is switched on in it, so an
application that was installed before the plugin attached, as by a module that `-p` names, is judged too. The register
keeps no application in memory. One whose capture had already ended blocks the pass unless it starts again in the
session. One that another thread installs while the gate starts blocks the pass too: the number of installations is compared at
the end with those the gate was told of. What the ledger counts after a reading is added at the end. The readings of one application are cumulative and
never added to each other; the higher count stands, so a violation outlives a clear of the recording. The counts of all
applications and all xdist workers are added first and judged once. One violation is enough, and one application that
cannot be assessed blocks the pass. A worker that sent nothing is an `ERROR`.

**What is not assessed fails.** A kind that was not assessed fails the exit code and the JUnit report, also in a
report-only run. A gate that cannot start is a usage error, and in an xdist worker an `ERROR`. `--sharpit-allow-unknown`
does not cover it, neither as an option nor as an ini setting. No application, an application in which sharpit is off, a
sensor or request-value matching that is off, a capture that was uninstalled before the end, and a recording that was
cleared or that began before the session are all not assessed. The result names the setting to change; the gate changes
none itself. A session records every request, whatever the application's request sampling says.

**No baseline accepts a violation.** A result names up to five call sites and does not tell how many rows had none, so an
accepted entry could hide a new violation behind a known one.

### Limits

| Id | Limit | Reason |
|---|---|---|
| `short-values` | a value of 1 to 3 characters is not compared | Such a value, as the `7` of `/owners/7`, stands in many texts by chance. The pass tells how many there were. |
| `parameter-names` | the name of a parameter is not compared | A name is held to label a row, and is no value. |
| `headers-and-bodies` | headers, cookies, bodies and form values are not compared | Only the query string and the path values are read from the request. |
| `changed-values` | a value that the application or a library changed before the call is not recognized | Values are compared verbatim, and nothing follows a value through the application. An HTTP client that resolves `../` changes a value too. |
| `stored-values` | a value that was stored and is used by a later request is not recognized | The values of a request are dropped when its response ends. |
| `early-path-values` | a path value is not compared before its route is found, as in a middleware | The router sets the path values when it finds the route. |
| `copied-scope` | a path value is not read when a middleware gives the router a copy of the ASGI scope | The router writes the path values into the copy, and the capture holds the original. |
| `websockets` | the values of a WebSocket are not compared | The capture follows HTTP requests: values are held until the response ends, and a WebSocket has no response. |
| `no-request-context` | work without the context of its request, or after the application was shut down, is not compared | A text is compared with the values of the request in whose context it is used, and only while the sensors are attached. |
| `mounted-applications` | a mounted application with a sharpit of its own is judged by its own reports only | Each console holds the values of the requests it captured itself. |
| `applications-without-sharpit` | an application without sharpit is not seen, whatever its requests do | Only `sharpit.install(app)` tells sharpit of an application. The session cannot tell that a test called another one. |
| `other-arguments` | the environment, working directory and input of a command, and the headers and body of an outbound call, are not compared | The sensors compare the arguments of a command and the URL of a call. |
| `file-calls` | a file call that is not listed, as one that lists, creates, links or removes a directory, and a file that C code opens, as a database file, are not compared | The files sensor listens to the events of the listed calls. C code that opens a file raises none of them. |
| `imports` | the path of a module that is imported from the interpreter's own folders is not compared, except the temporary name, which ends in a number, under which a first import writes its bytecode file | An import opens many files, which would use up the checks of the request. A first import without cached bytecode writes `x.pyc.<number>` and renames it to `x.pyc`: the first name is compared in both calls, the second in neither. |
| `spawned-child` | on POSIX, a command that os.spawn* starts, or os.exec* after os.fork, is not compared: it starts in the child | The event is raised in the child process, and what the child counts ends with it. On Windows `os.spawn*` is compared. |
| `sqlite3-connections` | a connection of sqlite3.dbapi2.connect or sqlite3.Connection, a cursor made by sqlite3.Cursor, and a method called by the name of these classes, as sqlite3.Connection.execute(connection, sql), are not recorded | sharpit replaces `sqlite3.connect` only. SQLAlchemy opens SQLite through `sqlite3.dbapi2.connect`, and its statements would be counted twice. A call that names a class of `sqlite3` goes to its C code and past the class that records. |
| `drivers-inside-sqlalchemy` | a driver called in a listener of SQLAlchemy, and a sqlite3, psycopg2 or pyodbc cursor taken out of one of its connections, are not recorded | A call below the pool, the engine or the events of SQLAlchemy is taken for its own. A cursor of these drivers is written in C and cannot be watched. |
| `drivers-beside-an-engine` | while an engine of the same driver is in memory, also a closed one, a pyodbc connection beside it, and a psycopg2 connection opened before the driver was first watched, are not recorded | Of psycopg2 only `connect` can be watched, and of pyodbc nothing. Such a driver is a gap when it is imported and no engine in memory uses it. |
| `other-drivers` | a database driver that sharpit does not know is not recorded | The list of known drivers is closed; the ledger has a reason for each. |
| `other-templates` | a template engine other than Jinja2, a template that a loader returns, and a text compiled under a file name of its own are not compared | Every import raises the `compile` event too, so only the file name `<string>` is compared, and of the template engines only Jinja2 is watched. |
| `replaced-functions` | a watched function that is replaced and put back between two looks is not noticed | The functions are looked up when a request starts and when a report is made. One that stays replaced is a gap. |

## Rationale

A list of known causes, kept beside the sensors, is complete only until the next cause is found: a comparison that is
left out without a word turns into a pass. A sensor knows at the moment it leaves something out that it does, so the
report belongs there, and an unknown name has to block. A bypass that leaves no trace needs a sensor that sees it, or it
is stated as a limit. BootUI's `CiRuntimeGate` follows the same rule for the counters of its holder: a skipped check or a
dropped row is `PARTIAL_CAPTURE`.

A signal is added where a sink could be passed by without one:

- A library first imported during a request is looked for again when that request ends, and SQLAlchemy when the capture
  is detached.
- The path values of a request are read again when a mounted application's route replaces them.
- A scope or `path_params` that is not a plain `dict`, a `query_string` that is not `bytes`, and a path value or its
  name of a type of the application are not read, because reading them could run code of the application. They are
  counted as `pairsSkipped`, the path parameters of another type once in a request.
- `raw_connection()` of an engine is seen outside a request too, because the connection can be used inside one.
- A command that names no program, as one made only of `NAME=value`, gives no row and is counted.
- `sqlite3.connect` is compared with sharpit's own function when a report is made: another library may have replaced it.
- An untraced `sqlite3` connection that exists when the capture starts is counted, also one that is still being opened,
  unless SQLAlchemy, coverage, pytest or aiosqlite holds it. A closed one is not counted, because it runs no statement,
  but one of a class of the application is, since a question to it could run code of the application.
- A connection or cursor class of the application stands in front of the class that records, and that one just before the
  class of `sqlite3`. So the methods of the application run as written, and a statement is recorded as they send it
  through `super()`, once. In the other order the text from before a rewrite was compared, and a method of the
  application was skipped. `type(connection)` is a generated subclass with the names of the class of the application. A
  class that runs code when it is subclassed, by `__init_subclass__` or a metaclass, gets no such subclass: its
  connections work, are not recorded, and are a `sqlite3` gap.
- A `connect` that something kept from before the capture is a `sqlite3` gap: a name in a module, and an object such as a
  `functools.partial`, a class or a container. The walk of the memory that counts the connections finds the object. One
  that only a variable of a running function holds is not found. A `functools.partial` of `connect` that
  is the `creator` of an engine is a gap as well, although SQLAlchemy's statements are recorded: the application may call
  it too. A function that calls `sqlite3.connect(...)` holds nothing and is no gap. The names of a module are read without loading a lazy
  one, and an error while they are read is a gap too.
- A connection that the application opened with `sqlite3.connect` and hands to an engine, as with a `StaticPool`, is
  recorded by both sources: its statements are compared twice and never missed.
- `sqlite3.connect` is replaced before these connections are counted, so one that it opens during the count is traced.
- The count needs a walk of the memory, and a later capture takes it over for 60 seconds while the number of references
  to the connection classes and to `connect` stays the same. That number does not tell of a closed connection that is
  opened again, nor of one that comes while one of SQLAlchemy, coverage, pytest or aiosqlite goes. With request-value
  matching on, a capture therefore never takes over a count whose walk left such a connection out: it makes a new one.
  Beside a capture that is attached it shares the count made for that one, because `sqlite3.connect` has been replaced
  since. The pytest plugin attaches when the session begins, so the applications of a session share one count.
  A closed connection that is opened again after that falls under the limit `sqlite3-connections`.
  A connection that comes while another reference to its class goes, such as a name bound to the class, is not noticed.
- No walk of the memory sees what existed when `gc.freeze()` was called. A count made after that, with `sqlite3`
  imported before it, is a `sqlite3` gap. The sign is the tuple of the ancestors of `sqlite3.Connection`, which is as
  old as the class and is hidden with the connections. `gc.get_freeze_count()` is no sign: it is not 0 in a new process
  of Python 3.12. A freeze hides nothing from a count made before it.
- With request-value matching off the gate cannot pass, and a capture takes over that count too. Otherwise a suite that
  installs an application for each test would walk the memory each time. When a capture with request-value matching
  joins such a one, a new count is made; a count taken over in this way is a `sqlite3` gap for as long as it is in force.
- CPython drops a new audit hook without a word when an earlier hook raises an error. sharpit raises one event of its own
  after it added its hook, and counts every sensor when the hook does not hear it.
- A text that was cut is counted also when a credential, held for redaction only, is the only value of the request.
- A path under the prefixes of the interpreter is compared during a request, except where its import system opens a
  module. The temporary name of the bytecode file that a first import writes is compared: a request value that names the
  module is seen there. Python in a container image is installed in `/usr/local`, where an application may keep data.
  A credential that is an ordinary word stands in many paths of the libraries: it adds to the ledger and gives no row.

**A session that imports aiohttp cannot pass.** The sensor does not watch a coroutine beside a tool that listens to
handled exceptions, because CPython 3.12 to 3.14 can stall there. The `sharpit.swallowed-exception` gate of the pytest
plugin is such a tool. For the coroutine `httpx.AsyncClient.send` a plain function that each `send` calls is watched
instead, so a session with Starlette's `TestClient` can pass. The coroutine `BaseConnector.connect` of aiohttp has no
such function ([decision 003](003-request-values-in-memory.md)). The kind is then not assessed, with `sinksOff` in the
details, and a violation is still found. Leaving out either the sink or the other gate without a word would weaken one of
them, so the session says what it could not watch.

**No name of the gate is exempt from masking.** A declared secret that holds a name of the gate masks it in every output,
except the keys `runtimeGate`, `callSites` and `affected` of the report. An xdist worker sends its reasons as positions in
closed lists, which nothing masks, and a position that names nothing is an `ERROR`. The exit code, JUnit and SARIF follow
the number of affected rows, so a masked `VIOLATION` or `NOT_ASSESSED` still fails.

## Consequences

An ordinary application passes when its session does all of this:

- It imports its database, HTTP and template libraries and creates its engine before the first request.
- It runs its SQL through SQLAlchemy or `sqlite3`, and takes no raw connection.
- It calls `gc.freeze()`, if at all, after the pytest plugin attached, as a hook of a `conftest.py` does.
- It keeps the sensors `processes`, `files` and `security-sinks`, request-value matching and SQL Trace on, and request
  sampling off, for the whole session.
- It sends at least one path or query value of 4 to 256 characters to a route that runs a statement.
- It finishes its work before the response, or gives the work no context of the request.

A comparison that takes place adds nothing to the ledger, and the ledger takes no lock on a request or a statement. Two
threads that count one reason at the same moment can lose one count and never the reason.

## Enforced by

- `src/sharpit/engine/sensors/gaps.py` holds the ledger and its reasons.
- `src/sharpit/engine/testsession/runtime_gate.py` judges the reports; `tests/engine/testsession/test_runtime_gate.py`
  breaks every value it reads and covers the merge.
- `src/sharpit/engine/testsession/gate_apps.py` reads the applications of a session and judges the sum;
  `tests/pytest_plugin/test_runtime_gate_apps.py` covers each state, and `tests/pytest_plugin/test_plugin_runtime_gate.py`
  the option, the exit code and every report, serially, with workers and with a worker that crashes.
- `tests/fastapi/test_runtime_gate_pass_gaps.py` and `tests/fastapi/test_runtime_gate_not_compared.py` run one
  application for each reason, and an ordinary application that passes through the real sensors.
- `tests/fastapi/test_runtime_gate_labels.py` plants a value in each call a pass names, and finds the violation.
- `tests/fastapi/test_runtime_gate_limits.py` has one test for each limit: the value reaches its sink, the session passes
  and the pass names the limit. `tests/docs/test_runtime_gate_document.py` compares the table with the list of the gate.
