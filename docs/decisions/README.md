# Design decisions

Each record states the decision, its status, and the code or tests that enforce it.

- [Activation signals](activation-signals.md) explains activation precedence and reloading development server recognition.
- [Baseline entry owner](baseline-owner.md) explains when a baselined test-runtime finding is reported fixed or inconclusive.
- [WSGI request target validation](wsgi-request-target.md) describes how the WSGI adapter checks the original request target and Host header.
- [Request values in memory](003-request-values-in-memory.md) records the bounded, request-lifetime matching used by the security-sinks sensor.
- [Security checks](security-checks.md) records the process-wide watch of named functions, its one monitoring tool id, and why the checks run without request-value matching.
- [Dependency audit tooling](004-dependency-audit-tooling.md) records the decision not to adopt OWASP Dependency-Check and the package and workflow audit coverage.
- [SARIF run coverage](sarif-run-coverage.md) records what a SARIF log carries about the advisors a pytest run did not check.
- [SQL row-limit facts](sql-row-limit-facts.md) records why the row-limit verdict is computed from the statement before masking, and that 0.11.0 does not wire it into capture because of the listener budget; `large-result-set` reads the row limit from the masked text instead.
- [Runtime gate](runtime-gate.md) records what a pass of the runtime gate claims, the one ledger of what was not compared, and the limits that are stated instead.
- [Garbage-collection pause callback](gc-pause-callback.md) records why one function stays in `gc.callbacks` while requests are recorded, what it may not do, and the one file that may register it.
- [Outbound HTTP capture](outbound-http-capture.md) records how the calls of the application's HTTP clients become journal events, what is never kept of an address, and which calls are not seen.
- [Connection pool evidence](connection-pool-evidence.md) records why pool waits stay unknown, why a timeout is reported with the known pools and given to none, and that no library function is patched.
