# Start-up performance

## Goal and entry

Use when an application starts too slowly or when a start-up gain must be measured: slow local restarts, cold starts
of scale-to-zero services, serverless or on-demand container jobs, autoscaling bursts, or a request to "make start-up
faster". Load the [shared contract](README.md). For CPU, memory, threads, or event loop stalls after the application is
serving, use [Python performance and memory](python-performance-and-memory.md) instead.

Start-up work is **measure, change one thing, measure again, and prove behavior unchanged**. A faster start that serves
different behavior is a broken build, not a gain. By default this guide produces a ranked plan; applying an option
needs the contract's **Fix within scope** delegation, and a sharpit agent never applies one.

## Prerequisites

Confirm repository/runtime identity, framework and version, Python version and implementation, how the application is
packaged (source checkout, wheel, container image), and how it is launched (`fastapi run`, `uvicorn`, `gunicorn` with
uvicorn workers, `hypercorn`, a container entrypoint). Ask, or record as unknown:

| Question | Why it changes the ranking |
| --- | --- |
| Deployment target: local development, VM, containers, Kubernetes, scale-to-zero or serverless | Cold-start-sensitive targets justify more build-time work |
| Constraints: Python version, CPU and memory limits, server and worker model, build pipeline, who maintains the image | Preloading needs a pre-fork server; a Python upgrade needs every dependency to support it |
| Preference: lowest effort or largest gain | Decides how far down the option ladder to go |

When the answers cannot be obtained (for example when running as a subagent), state the assumptions, give a
provisional ranking, and return the questions with the plan.

## Investigation

### Start with sharpit evidence

| MCP tool | CLI equivalent | What it tells you |
| --- | --- | --- |
| `get_overview` | `sharpit overview --json` | Python version, active profiles, activation, and `startupTimeMillis`: from `sharpit.install()` to the end of the lifespan startup |
| `get_startup_timeline` | `sharpit startup --limit 25 --json` | The `asgi.lifespan.startup` step: how long the application's lifespan startup took, recorded once per process |
| `get_beans` | `sharpit beans --limit 50 --json` | The lifespan handler, dependency providers, and middleware the start-up wires |
| `get_sql_traces` | `sharpit sql traces --limit 50 --json` | Statements with `requestPhase` `STARTUP` ran during the lifespan startup |
| `get_database_connection_pools` | `sharpit db pools --json` | Each engine's pool settings and live counters (checked out, idle, total), read without borrowing a connection |
| `get_alembic_migrations` | `sharpit db alembic --json` | Migration history; with the source, whether the start-up runs migrations |
| `get_config` | `sharpit config --query <name> --json` | Effective, masked configuration such as debug, reload, or worker settings the application reads |
| `get_side_effects` | `sharpit side-effects --limit 20 --json` | Processes and files the start-up touched; advertised only while a side-effects sensor records |

The evidence describes the running process, which is usually a development launch: read how production starts from the
Dockerfile or deployment configuration, or record it as an open question, before ranking launch-level options.

The timeline is recorded by the FastAPI and Starlette adapter and holds one step: sharpit does not time individual
imports or dependency providers. `startupTimeMillis` starts at `sharpit.install()`, so the import time of the
application module before that call is not in either number; time to healthy (below) and `python -X importtime` cover
it. `SHARPIT_STARTUP_ENABLED=false` empties the timeline.

Paginated reads carry `page.hasMore`; narrow `--query` or raise `--limit` rather than concluding from the first page.

### Read the signals

| Observation | Likely cause | First option to evaluate |
| --- | --- | --- |
| Time to healthy far above `startupTimeMillis` | Import time and module-level work before `sharpit.install()`, or server start-up | `python -X importtime` on the application module |
| `asgi.lifespan.startup` dominates `startupTimeMillis` | Lifespan or startup hooks doing network calls, warm-ups, model loading, or migrations | Deferring or bounding that work |
| SQL rows with `requestPhase` `STARTUP` | Queries during the lifespan startup: migrations, schema checks, cache warm-up | Running migrations as a deployment step; lazy warm-up |
| Process or file rows attributed to start-up | Subprocesses or large file reads at start | Moving them out of the start path |
| `fastapi dev`, `uvicorn --reload`, or framework debug in the measured command | Reloader process and debug work | The production server command |
| Read-only image or `PYTHONDONTWRITEBYTECODE=1` without compiled bytecode in the image | Every start compiles the sources | Compiled bytecode in the image |
| Several workers, each importing the application | Start-up cost and memory multiplied per worker | Worker count, and preloading on a pre-fork server |
| Lifespan time mostly waiting rather than computing | A remote dependency (database, DNS, identity provider) | Connection and retry timeouts, not interpreter changes |

`python -X importtime -c "import <module>"` (or `PYTHONPROFILEIMPORTTIME=1`) prints each import's own and cumulative
time to stderr. It imports the application, which runs its module-level code: name it and obtain approval, run it in
the development environment with development configuration, and never against production settings.

For start-up CPU beyond imports, use Python's own profiler from the first instant, with approval:
`python -m cProfile -o <approved-path> -m uvicorn <module>:app`, stopped once the application is healthy. The profile
stays on the machine; it can contain function names and paths. A sharpit agent runs neither: both import and run the
application and write files, so it names them in the plan for the caller.

## Measurement protocol

No number counts without these conditions. Record them with every result. A sharpit agent does not run this protocol,
because it restarts the application: it writes the steps into the plan for the caller and interprets results the
caller supplies.

1. **Fix the environment.** Same host, the same CPU and memory limits as the target (for example
   `docker run --cpus=2 --memory=2g`), the same dependencies running, the same image. Timings on an unconstrained
   laptop do not transfer, and local CPU-limited timings do not transfer to a cloud vCPU: report the before/after
   relationship and confirm absolute numbers on the target platform.
2. **Measure without sharpit.** Production runs without sharpit, so measure start-up with sharpit inactive
   (`SHARPIT_ENABLED=OFF` or a profile in `SHARPIT_DISABLED_PROFILES`), without a reloading server, and without
   `SHARPIT_AGENT_SENSORS`. sharpit provides the diagnosis; the timing comes from a run that matches production.
3. **At least three runs per configuration.** Report the median and the range. Discard a first run that pulls images,
   builds a virtual environment, or warms a database.
4. **Record four numbers per run:** the server's own start-up line (uvicorn logs `Application startup complete.`),
   time to healthy (wall clock from process or container start to the health URL answering 200), resident memory of
   every worker, and whether behavior matched.
5. **Behavior A/B before any time counts.** For the same URLs, the optimized run must answer what the unmodified run
   answers: a public URL, a secured URL (the same status and redirect target), a rendered page or JSON response with
   real content, and the health endpoint. Any difference voids the timing.
6. **Prove the change is live.** Read the actual command line and environment inside the process or container, and
   for compiled bytecode check that `__pycache__` holds files for the running Python version; a change that never
   reached the process measures the unmodified build.
7. **One change per step,** named (`baseline`, `T1`, `T1+T2`), so the results show which change helped or broke.
8. **Measure first-request latency** of the key routes whenever an option can move work to the first request.

## Option ladder

Rank options cheapest first. Give every applicable rung its expected gain, cost, risk, prerequisites, and how sharpit
verifies it; when the report has to stay short, detail the leading options and name the rest. Gains depend on the
application: measure them with the protocol rather than quoting figures.

### 1. Configuration only

| Option | Expected gain | Cost and risk | Verify |
| --- | --- | --- | --- |
| Production server command: no `--reload`, framework debug off (`fastapi run`, or `uvicorn` without `--reload`) | Removes the reloader process and debug work | Low; debug-only behavior such as detailed error pages disappears | Behavior A/B; the command line inside the process |
| Worker count sized to the CPU limit | Less contention at start and steadier time to healthy | Too few workers moves the cost to request latency | Time to healthy and memory per worker |
| Preloading on a pre-fork server (`gunicorn --preload` with uvicorn workers) | The application is imported once and workers fork from it, sharing memory pages | Anything opened at import (connections, threads, clients) is shared across forked workers and breaks: open them in the lifespan instead. A code reload needs a full restart | Behavior A/B under concurrent requests; per-worker memory |
| Compiled bytecode in the image (`python -m compileall`, or the installer's bytecode-compile option), and no `PYTHONDONTWRITEBYTECODE=1` without it | Removes source compilation from every cold start | Bytecode is tied to the Python version, and by default to source timestamps: compile in the same image build, after the sources are final. `--invalidation-mode unchecked-hash` skips revalidation and suits only immutable images | `__pycache__` holds files for the running version; time to healthy |

For scale-to-zero, serverless, or on-demand targets, measure a cold start (a fresh container from a freshly pulled
image with a cold page cache) as well as a warm restart; a warm restart is not the cold path.

### 2. Application changes

| Option | Expected gain | Cost and risk | Verify |
| --- | --- | --- | --- |
| Defer heavy imports found with `python -X importtime` into the functions that use them, or behind a module `__getattr__` | Often the largest application-level gain | Moves the import cost to the first call that needs it; import errors surface later | `python -X importtime` totals; first-request latency of the affected routes |
| Move module-level work (file reads, large data loading, client construction) out of import time | Varies | The work must still happen once, before or at first use | Time to healthy; behavior A/B |
| Lazy clients: create SDK, HTTP, and cache clients on first use or in the lifespan, with connect timeouts | Removes network waits from start-up | First use pays the connection; concurrent first calls need one shared initialization | `get_startup_timeline`; first-request latency |
| Bound or defer network calls in lifespan and startup hooks; warm-ups after readiness | Removes stalls on unreachable dependencies | Only when the application tolerates a cold first request | `get_startup_timeline`; readiness timing |
| Migrations as a deployment step instead of at start | Removes migration time and its SQL from every start | Only when the deployment guarantees ordering | No `STARTUP` rows from migrations in `get_sql_traces`; `get_alembic_migrations` |
| Connection-pool sizing and timeouts | Removes stalls when the database is slow to answer | Too small a pool moves contention to requests | `get_database_connection_pools` |
| Remove unused routers, middleware, and integrations | Varies | Removing one the application needs fails at runtime; confirm against source | `get_beans` and `get_mappings`; behavior A/B |
| Caching: what to cache, where (in-process or shared), and how it is invalidated | Request latency more than start-up; avoid preloading large caches at start | Stale data; memory growth | Hit ratio under the agreed workload, from the application's own meters (`get_metrics`) |
| Thread and worker pools (the AnyIO thread limiter, database and client pools) | Throughput and request latency rather than start-up | Pool-size assumptions; blocking calls on the event loop | `get_threads` |

### 3. Platform changes

| Option | Expected gain | Cost and risk | Verify |
| --- | --- | --- | --- |
| Container image: a slim base that matches the dependencies' prebuilt wheels, a multi-stage build, and no dependency installation in the entrypoint | Smaller pulls for cold starts; no install or build work at start | A different base can change system libraries the dependencies load | Image size; cold-start time to healthy; behavior A/B |
| A newer Python version | Interpreter and import performance improve between releases | Every dependency must support the version; behavior changes need the full test suite | `get_overview` shows the version; the protocol's numbers per version |

## Safety

- Do not change launch flags, packaging, images, or configuration to take a measurement without approval; propose the
  change and its measurement instead.
- Never arm sharpit's sensors, or attach any instrumentation, in a production process.
- Do not enable sharpit in a production profile to diagnose start-up. Diagnose in development; measure without
  sharpit.
- Do not arm `SHARPIT_AGENT_SENSORS` to see start-up side effects without approval: the audit hook it installs cannot
  be removed from the process.
- `python -X importtime` runs the application's module-level code; it needs approval like any action.

## Fix and verify

The plan names, for each option: the change, its prerequisites, the measurement steps from the protocol, the behavior
A/B URLs, and the rollback. In review-first mode stop there. Under Fix within scope, apply one option per step, repeat
the protocol, and use [Verify my changes](verify-my-changes.md) for behavior. Report each step's median and range,
time to healthy, memory, first-request latency where relevant, and the environment they were measured in.

## Stop and report

Stop when the Python version, platform, or build cannot support the next option, when a behavior A/B fails, or when
the budget is spent. Report what was measured and under which conditions, which options were ruled out and why, and
which numbers still need confirmation on the target platform.
