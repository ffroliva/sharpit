# Application checkup

## Goal and entry

Use when the user asks "what should I fix first?" or wants a general application assessment. Triage into one focused
investigation rather than scanning every panel. Load the [shared contract](README.md) before collecting evidence.

## Prerequisites

Confirm the user's goal (otherwise general application health), application/repository identity, catalog, permissions,
and collection budget. Source code and representative traffic are needed to turn runtime findings into verified fixes.
Do not assume a production audit, dependency upgrades, or major framework refactors are the goal.

## Investigation

Start with existing evidence and permitted reads. `get_health` returns a cached health tree and never runs checks; `UNKNOWN` means a check has not run yet. Name and obtain approval for any fresh scan action.

| MCP tool | CLI equivalent | Read for |
| --- | --- | --- |
| `get_overview` | `sharpit overview --json` | Application identity, Python version, FastAPI runtime, and activation status |
| `get_health` | `sharpit health --json` | Cached health tree; UNKNOWN means not run yet |
| `get_runtime_insights` | `sharpit insights list --json` | Coverage, checks not run, limitations, observations, and suggested next calls |
| `get_architecture_report` | `sharpit architecture report --json` | Existing architecture structure findings |
| `get_fastapi_report` | `sharpit fastapi report --json` | FastAPI application advisor (routes, dependencies, middleware) |
| `get_database_advisor_report` | `sharpit db report --json` | Existing database/SQL advisor findings when available |
| `get_startup_timeline` | `sharpit startup --limit 10 --json` | How long the lifespan startup took (`asgi.lifespan.startup`) |

1. Select relevant cached reports from the catalog; do not call all of them. Inspect report timestamps,
   `evidence.usable`, `evidence.coverageComplete`, limitations, and scan status. Missing reports are not clean reports.
2. Read Runtime Insights coverage before observations. `requests` counts completed HTTP exchanges, not every background
   task or event-loop worker. Follow non-HTTP evidence and eviction caveats. An idle application needs an approved
   representative workload.
3. If the default observations do not explain the symptom, use query `all`, a route, or a named kind. The default list
   leads with review candidates and omits routine rows such as time breakdowns, 4xx exception summaries, non-growing
   AI totals, and garbage collection and heap rows; a missing default row is not proof of absence.
4. Check start-up as part of every checkup: compare `startupTimeMillis` from `get_overview` with the lifespan step,
   and read the start command for a reloading server or debug mode. A slow lifespan startup, SQL with `requestPhase`
   `STARTUP`, or a production command that still reloads is a candidate for the start-up playbook.
5. Rank a few candidates by impact on the goal and confidence, checking source/configuration and dismissed findings.
   An unavailable capability is a coverage gap, not an installation defect to work around.
6. Hand off conditionally, preserving budget, authorization, and baseline:

| Evidence | Follow |
| --- | --- |
| Repeated SQL, transaction symptoms, database findings | [Database efficiency](database-efficiency.md) |
| One reproducibly slow route | [Slow endpoint](slow-endpoint.md) |
| Exceptions or an error behind a successful response | [Errors and hidden failures](errors-and-hidden-failures.md) |
| Memory growth, thread contention, or event loop stalls | [Python performance and memory](python-performance-and-memory.md) |
| Slow start-up, cold starts, or a start-up signal from step 4 | [Start-up performance](startup-performance.md) |
| Security findings, exposed routes, request input reaching a sink, or vulnerable dependencies | [Security review](security-review.md) |

Name any proposed fresh scans (`sharpit architecture scan` (CLI only, after the user's approval), `sharpit fastapi scan` (CLI only, after the user's approval), `sharpit db scan` (CLI only, after the user's approval), `sharpit security scan` (CLI only, after the user's approval),
`sharpit vulnerabilities scan` (CLI only, after the user's approval)) and obtain the required approval first. Do not run memory, pentest, vulnerability, or
database metadata actions as an implicit "check everything" step.

## Fix and verify

Produce the shared Context/Coverage/Actions/Approval plan. Distinguish confirmed fixes, investigations, and optional
improvements. In review-first mode stop here. Under explicit bounded delegation, execute only covered actions through
the focused guide, then [verify the changes](verify-my-changes.md). A higher score is not acceptance criteria.

## Stop and report

Stop if identity or source code is unknown, traffic is insufficient, the budget expires, or a focused branch requires
new permission. Report the highest-impact supported actions and coverage gaps, not "healthy" because cached reports
are empty. An intentionally absent database or unconfigured advisor is a documented status, not a failed check.
