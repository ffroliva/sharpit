# Security checks

## Status

Implemented in 0.13.0. The `security-sinks` sensor checks XML parsers.

## Decision

The `security-sinks` sensor has two halves with one switch. Its security checks record what the application asks of a library, such as a weak algorithm, and need no request value. Its request-value matching is described in [Request values in memory](003-request-values-in-memory.md) and still requires `SHARPIT_AGENT_SECURITY_SINKS_REQUEST_VALUES=true` at startup. The sensor is therefore switchable without that setting; switching it on then never holds or matches a request value. The sensor remains off by default. While it is off, sharpit claims no `sys.monitoring` tool id and registers no callback for it.

A check names a Python function by module and qualified name, and the arguments its reader needs: none, one or several. An argument is handed over only when its value is of an exact built-in type, or as the name of its type; it may be a key of the function's `**` parameter. A check can leave out the calls the watched package makes itself. A cipher's key, initialization vector and text are never named by a check. One process-wide hub sets a local `PY_START` event on that function's code object and holds one tool id for every installed console. The id is claimed when the first function is found and released, with every local event, when nothing is left to watch. A module is looked up in `sys.modules` at install and at the start of a host request; it is never imported by sharpit, and a console read never claims an id.

An XML parser is reported when `setFeature` turns external entity resolution on, for `xml.sax.expatreader.ExpatParser` or for an `xml.sax.saxutils.XMLFilterBase` over any reader. BootUI reports the opposite event, a parser factory whose external entities were left on, because the JDK resolves them by default. Python's parsers do not: the defaults of ElementTree, minidom, `xml.sax` and pulldom give no row. Only the feature's name and value are read, and the value only when it is exactly a `bool` or an `int`; a call with another value is counted as not read. The event is raised before the call takes effect, so a call that the parser refuses because it is already parsing gives a row too.

Each library has a group of its own, so a function renamed in one of them leaves the checks of the others on.

A group that cannot be watched is off with a reason: a renamed function or argument, a function that is not Python code, both tool ids taken, or a coroutine or generator while another tool listens to handled exceptions. A group that fails 100 times is switched off alone. When a watched function was replaced, by a reload or by a wrapper, while the earlier one is still in memory, the group's reason says that calls can be missing or listed as a library's. Request-value matching depends on no group.

The callback that sees a call takes no lock. It leaves the row in a bounded queue, from which rows move to the Side Effects rows and the runtime journal: all of them at a read, a clear or a stop, so that a reader sees a row at once, and at most 100 at the end of a request, so that a request with many rows does not delay its own end. A request end does not wait for a reader. The queue holds 10,000 rows; a row lost beyond that is counted once in each of the two places, in the journal's count from the next read on. A call in progress when the sensor is switched off records nothing. No error of a check reaches the application, and the callback discards only what is its own. An exit or an interrupt (a `BaseException` that is not an `Exception`) passes through unless a `raise` in a file of sharpit raised it. An `Exception` passes through when its traceback, after sharpit's last frame, names a file outside the standard library, as for a signal handler's `TimeoutError`.

## Rationale

A local event on named code objects costs nothing for any other call, and replaces no function of the host. Reading a named argument of an exact built-in type, or the name of a type, runs no host code. A separate state and reason per group keeps a check that did not run distinguishable from one that found nothing.

## Consequences

A row names the kind, the algorithm or parser, and the call site, never an argument's other content. Calls made by the standard library or by sharpit are counted, not listed; a call by an installed package is listed apart from the application's own. A call made by a thread pool, by anyio or by the event loop, for example a function passed to `run_in_threadpool` or a coroutine passed to `asyncio.gather`, is listed with an unknown origin, because its caller has left the stack. An event loop without Python frames that application code runs directly, without `asyncio.run`, is taken for the caller. A function implemented in C cannot be watched: `lxml` parsers with `resolve_entities=True` and handlers set on a raw `pyexpat` parser give no row, and the sensor's limitation says so. The first request that imports a library is not covered by its check, and a function replaced while the application still holds the earlier one is watched again only after the next switch.

Python 3.12 builds a dictionary of all the arguments of a watched call when a check reads one of them, and keeps it until the call returns. The callback empties it before it ends; Python fills it again for a debugger. From Python 3.13 on, only the named arguments are read. Coverage, a debugger, a profiler and a second monitoring tool report the same about the watched library with and without the watch; a trace or a profile of every file also shows the watch's own frames. An `Exception` without a frame of the application, thrown into the thread by another one or raised by a handler that belongs to the standard library, cannot be told from the check's own during the callback: it is counted as an error of the check and does not reach the application. At the recursion limit, a watched call needs one frame more than without the watch. A process forked while another thread moves rows can wait forever at its first read, as it can for the journal's own lock.

## Enforced by

- `src/sharpit/engine/sensors/sinks/watch.py` and `tests/engine/sensors/test_watch.py` cover the hub: the tool id, isolation from the host, and references; `tests/engine/sensors/test_watch_errors.py` covers which exceptions pass; `tests/engine/sensors/test_watch_neighbours.py` runs it beside the pytest plugin, coverage, a debugger, a profiler and a second monitoring tool.
- `src/sharpit/engine/sensors/sinks/libraries.py` names the watched functions and reads their arguments. `tests/engine/sensors/test_check_conditions.py` holds each of them to the conditions above, and `tests/engine/sensors/test_xxe_check.py` covers the XML parsers.
- `src/sharpit/engine/sensors/sinks/checks.py` and `tests/engine/sensors/test_checks.py` cover attribution, the groups and the two halves.
- `tests/fastapi/test_security_checks.py` covers the installed console; `tests/engine/test_security_checks_overhead.py` holds the budgets.
