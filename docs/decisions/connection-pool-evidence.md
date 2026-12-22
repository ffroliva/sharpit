# Connection pool evidence

## Status

Accepted.

## Decision

sharpit observes connection pools through SQLAlchemy's public events only: `checkout`, `checkin`, `detach` and
`handle_error`. It does not patch `Pool.connect` or any other library function.

These events do not report how long a checkout waited, nor that one timed out. The missing facts stay unknown, with one
exception, stated first:

- The event of a successful checkout carries `waitNanos: 0`, as it did before this decision, because its readers add the
  field up. The zero means "not observed", not "no wait". `pool-demand` does not read it.
- A failed connect is journaled with a null `waitNanos`. Its exception class and SQLState are stored; its message is
  not. The data source name holds the host, port and database of the engine's URL, never its user, password or query.
- sharpit does not decide which pool a timeout came from. The exception names no pool, and neither the events nor the
  counters of the pools prove one. The timeouts of the recorded window are one finding, which states that SQLAlchemy does
  not report the pool and lists the pools known in the process, each with its name, limit, pool timeout and the most
  connections it had checked out at once. No pool is presented as the source, also when only one is listed.
- The facts belong to one pool. `Engine.dispose()` replaces the pool, and an engine can be made again under the same
  name: the earlier pool is listed apart, as replaced or discarded. Hold times are recorded per data source name and are
  stated that way.
- A pool timeout is read from the captured exceptions and the errors raised from one, so its count is a minimum. It is
  always reported, whatever happened to its pool since.
- While the recorded window holds a timeout, no data source counts as free of waits.
- Without one, a data source counts as free of waits in the recorded window only when each pool that carried its name has
  no queue, or was followed from its first connections and always had a free one. The window must also be whole: a
  cleared journal, a dropped event, a suspended capture, a failed connect, a detached connection or a lost pool record
  leaves the answer unknown, and the report says so.

## Rationale

A caller waits only while every slot is taken. A queue pool opens a connection only when none is idle, so the most
connections it had open equal the most it had checked out at once. `Pool.size()` and `Pool.overflow()` give that number
without the lock that every caller of the pool shares. It is read at `checkout` and `checkin`. What a pool reached before
a `detach` or a failed connect can go unseen, so either one makes the answer unknown. `detach` fires after the record
went back to the pool, when another caller can already hold it, so the lease that ends is matched by its connection.

A pool that was full did not necessarily raise a timeout, and one that was not seen full may have: the slot of a
connection that is still being opened is taken before any event reports it, an exception can be recorded long after it
was raised, and a pool can be gone by then. Attributing a timeout by elimination therefore names a wrong pool in some
order of events. The listed facts leave that judgement to a reader who knows which engine the route uses.

The waits are judged over the whole life of a pool, so no two clocks are compared.

An evaluator that reads the absent wait as zero reports a saturated pool as healthy.

## Consequences

- BootUI names the data source of each finding. sharpit lists the pools, because the driver layer does not say.
- The queue-pressure trigger and the arrival replay of BootUI's `pool-demand` are not ported.
- `handle_error` reports only an error of the dialect's DBAPI `Error` class raised in `Engine.connect()`. A connect that
  fails in `Engine.raw_connection()`, or with an error of another class, fires no event. It is neither journaled nor able
  to make a pool undecided. A connection refused to asyncpg is such an error, as is a non-DBAPI error of a custom
  `creator`. asyncpg's own connect errors, such as a rejected password, are reported on SQLAlchemy 2.1.6, which
  translates them, and not on 2.0.38.
- A pool that is full only while such a connect fails is not seen as full. If the application also handles the timeout
  without logging it, the data source still counts as free of waits.
- A pool of an unregistered engine that fired no event since the capture began is not listed, and no public function
  lists the pools of a process. An error can also come from a pool of another process.
- A pool that was full once stays undecided until it is replaced. So does a pool with a single connection, and one that
  had opened all the connections it keeps before it was observed. Once the capture has been suspended or the recording
  cleared, every data source of that application stays undecided until it restarts.
- A pool that is gone leaves a record only when a caller can have waited at it: numbers and names, which keep no pool,
  engine or connection alive. The last 64 are kept. The finding says when pools are left out, and shows at most ten, those
  that reached their limit first.
- Each checkout and release reads the pool's counters. The connection event charges its own size instead of being
  walked by the journal, which keeps the path within its unchanged 40 µs budget.

## Enforced by

- `src/sharpit/engine/sqla/leases.py` keeps the pool marks and the open leases;
  `src/sharpit/engine/sqla/connections.py` feeds them from the pool events. `tests/engine/sqla/test_leases.py` and
  `tests/engine/capture/test_connection_failures.py` cover both.
- `src/sharpit/engine/collectors/insights/pool_demand.py` reports the wait as unknown when it is not ruled out, and
  `src/sharpit/engine/collectors/insights/kinds/pool_demand.py` lists the pools beside the timeouts.
  `tests/engine/insights/test_insights_pool_demand.py` and `tests/fastapi/test_pool_demand_real_install.py` cover both.
- `tests/fastapi/test_connection_journal_overhead.py` holds the budget.
