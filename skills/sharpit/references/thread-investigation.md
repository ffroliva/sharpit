# Investigate a hung or blocked request and verify the fix

Use this workflow for hung requests, lock contention, a suspected deadlock, a stalled event loop or stuck worker
threads. sharpit supplies the evidence; the coding agent inspects the application's source and makes only an approved
fix. A sharpit agent stops at the recommendation: [agent-core.md](agent-core.md) keeps it read-only.

## Read the evidence

`get_threads` (`sharpit threads --limit 25 --json`) returns the process's Python threads with their stacks, and the
asyncio tasks with their await chains and the request each one serves. `query` matches a thread's name, state or stack
text. Each read is one moment of one process: with several server workers, it reaches only the worker that answers.

- A thread's state is inferred from its innermost Python frame: `RUNNABLE` or `WAITING`. There is no `BLOCKED` state,
  and `WAITING` alone is not a defect: pools, queues and timers normally wait. Sleep, lock acquisition and C-driver
  I/O show `RUNNABLE`, so read the stacks and do not filter on `WAITING`.
- `deadlockDetected` is always false and lock names and owners are null, because CPython does not report them. Never
  read this as "no deadlock".
- Under `METADATA_ONLY` exposure the stacks are empty; say so and do not relax exposure. A free-threaded Python build
  gives names only, with the state `UNKNOWN`.
- CLI and MCP calls need both the event loop and a worker thread, so they hang when the loop is blocked and when the
  pool is exhausted. Then read `GET /sharpit/api/threads` (sharpit's own read-only route, not an application
  endpoint; under the configured API path) directly: an answer points to
  an exhausted pool, no answer to a blocked loop. The warning that the event loop did not answer and tasks are not
  shown also points to a blocked loop.

sharpit keeps no thread captures or observation sessions. To test whether a wait persists, read again after a few
seconds under the same workload, record both times, and compare the stacks. Do not poll in a tight loop.

## Trace the wait to source

1. Find the frames that the stuck requests or threads share.
2. Name the kind of wait:
   - **Blocked event loop:** synchronous work inside `async def` (`time.sleep`, a synchronous driver or HTTP client, a
     CPU loop).
   - **Exhausted worker pool:** synchronous `def` handlers or `run_in_threadpool` calls all blocked; AnyIO's default
     limit is 40 threads.
   - **Lock wait:** a `threading` or `asyncio` lock acquisition. The owner is not reported: read every acquisition of
     that lock in the source and look for a thread or task inside one of those critical sections.
   - **Connection pool wait:** read `get_database_connection_pools`.
   - **Database lock wait:** follow [the database recipe](runtime-recipes.md#read-mysql-and-postgresql-operational-evidence).
   - **Outbound call:** the stack is the evidence of a call in flight. The profile of a completed request has the calls
     it made with httpx, requests, urllib3, `urllib.request` or aiohttp.
3. Open the first application frames in the repository and read what they lock and call. Do not invent file names or
   line numbers for frames that are masked, omitted or truncated.
4. Correlate with the reproduction. A request still in flight shows in `tasks[].request` with its method, path and
   `ageMs`; `get_live_activity` and `get_request_profile` cover completed requests only. A thread name does not prove
   that a particular request caused the wait.
5. If sharpit cannot answer, propose repeated `py-spy dump` samples. They come from outside the process, are not part
   of sharpit, and need approval.

## Coverage is not a verdict

`page.hasMore`, a `taskCount` above the listed tasks and any `warnings` mean evidence is missing, not that there is no
contention. A wait inside a C extension shows only the Python frame that called it.

## Make and verify a source fix

State the hypothesis and the exact frames before proposing a change. Move blocking work out of `async def` (an async
client, `run_in_threadpool` or `asyncio.to_thread`) or give locks one acquisition order. Preserve atomicity, error
paths and cancellation. Do not remove a lock or enlarge a pool only because threads wait.

When the user approves the fix, make the change in the main conversation and add a bounded concurrency test: coordinate
workers with events or barriers, set a timeout, prove the required progress and always release them. Do not kill the
process, interrupt unrelated work or change lock state as a remedy. With approval, restart as the project does, repeat
the same workload and compare with the first reading. A restart removes the old threads, so their absence is not proof.

Report the evidence, the change, the test result and what was not verified, separately. An empty or partial reading, a
masked stack or a failed reproduction never becomes "fixed".
