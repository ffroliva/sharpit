# Runtime gate

## Status

The evaluator is implemented for 0.13.0 as a function over the reports. No pytest option runs it yet.

## Decision

The runtime gate answers one question about a test session: did request input reach a sink. A pass means exactly this:

> During the session every watched sink stayed recording and free of errors, and no path or query value of a request
> reached one as it was sent.

It says nothing about the application as a whole, or about a route the session did not call.

**One ledger.** Each session of an application has one ledger, `requestValueGaps` in `get_side_effects`. A sink that
skipped, cut, dropped or failed a comparison, that was first watched during a request, or that was off while a request
ran, adds to a count under a reason. The sensors themselves report there: the audit hub, the watched functions, the SQL
sources, the holder of the values, and the processes, files, client and text sinks. The error handlers of a sensor
report there too. A count only rises. It outlives a detach of the capture, a wipe of the values and a second test client.

**One rule.** Any count above zero leaves the kind `NOT_ASSESSED` with `PARTIAL_CAPTURE`. A reason the gate does not know
blocks as the others do. The details of the result name each reason, its count and what to do about it.

**A violation stands.** A proven observation is a violation whatever else is missing, unknown or malformed beside it, in
one report and in the sum over several applications or worker processes. What else is wrong is told in the same result.

**A pass needs a comparison.** At least one SQL statement must have been compared with a value of the request that ran
it. An application without a database therefore cannot pass.

**What no session watches is a limit, not a gap.** Limits are stated in the limitations of `get_side_effects` and here,
not beside each pass:

- the name of a parameter, headers, bodies, form values and cookies;
- a value of fewer than 4 characters, and a value the application changed before it reached the sink;
- a path value before its route was found, as in a middleware;
- listing a directory, removing a tree, and a module the interpreter imports;
- SQL sent outside a request, through a driver sharpit does not know, or on a driver's own connection taken out of a
  SQLAlchemy one;
- work that runs without the context of its request;
- a call made in C that raises no audit event, and a template engine other than Jinja2;
- a watched function that was replaced and put back between two looks at it. One that stays replaced is a gap.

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
- `raw_connection()` of an engine is seen outside a request too, because the connection can be used inside one.
- A command that names no program, as one made only of `NAME=value`, gives no row and is counted.
- `sqlite3.connect` is compared with sharpit's own function when a report is made: another library may have replaced it.
- CPython drops a new audit hook without a word when an earlier hook raises an error. sharpit raises one event of its own
  after it added its hook, and counts every sensor when the hook does not hear it.
- A text that was cut is counted also when a credential, held for redaction only, is the only value of the request.
- A path under the prefixes of the interpreter is compared during a request, except where its import system opens a
  module. Python in a container image is installed in `/usr/local`, where an application may keep data.

## Consequences

An ordinary application passes when its session does all of this:

- It imports its database, HTTP and template libraries and creates its engine before the first request.
- It runs its SQL through SQLAlchemy or `sqlite3`, and takes no raw connection.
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
- `tests/fastapi/test_runtime_gate_pass_gaps.py` runs one application for each reason and for each stated limit, and an
  ordinary application that passes through the real sensors.
