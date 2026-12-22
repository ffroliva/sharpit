# Security checks

## Status

Implemented as the foundation of the `security-sinks` sensor's checks in 0.13.0. No check group is registered in this version, so the sensor reports "none run".

## Decision

The `security-sinks` sensor has two halves with one switch. Its security checks record what the application asks of a library, such as a weak algorithm, and need no request value. Its request-value matching is described in [Request values in memory](003-request-values-in-memory.md) and still requires `SHARPIT_AGENT_SECURITY_SINKS_REQUEST_VALUES=true` at startup. The sensor is therefore switchable without that setting; switching it on then never holds or matches a request value. The sensor remains off by default. While it is off, sharpit claims no `sys.monitoring` tool id and registers no callback for it.

A check names a Python function by module and qualified name, and the one argument its reader needs. One process-wide hub sets a local `PY_START` event on that function's code object and holds one tool id for every installed console. The id is claimed when the first function is found and released, with every local event, when nothing is left to watch. A module is looked up in `sys.modules` at install and at the start of a host request; it is never imported by sharpit, and a console read never claims an id.

A group that cannot be watched is off with a reason: a renamed function or argument, a function that is not Python code, both tool ids taken, or a coroutine or generator while another tool listens to handled exceptions. A group that fails 100 times is switched off alone. Request-value matching depends on no group.

## Rationale

A local event on named code objects costs nothing for any other call, and replaces no function of the host. Reading one named argument, of an exact built-in type, runs no host code. A separate state and reason per group keeps a check that did not run distinguishable from one that found nothing.

## Consequences

A row names the kind, the algorithm or parser, and the call site, never an argument's other content. Calls made by the standard library or by sharpit are counted, not listed; a call by an installed package is listed apart from the application's own. A function handed to a thread pool is listed without an application frame. A function implemented in C cannot be watched. The first request that imports a library is not covered by its check, and a module replaced while the application still holds the old function is watched again only after the next switch.

## Enforced by

- `src/sharpit/engine/sensors/sinks/watch.py` and `tests/engine/sensors/test_watch.py` cover the hub: the tool id, isolation from the host, and references.
- `src/sharpit/engine/sensors/sinks/checks.py` and `tests/engine/sensors/test_checks.py` cover attribution, the groups and the two halves.
- `tests/fastapi/test_security_checks.py` covers the installed console; `tests/engine/test_security_checks_overhead.py` holds the budgets.
