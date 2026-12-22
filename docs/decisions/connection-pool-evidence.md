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
- A data source counts as free of waits only when each pool that carried its name has no queue, or provably never had
  every slot taken while a recorded checkout can have waited. `Engine.dispose()` replaces the pool, and the new one says
  nothing about the old one. The first recorded checkout can have begun to wait one pool timeout before it was recorded.
  A pool without a timeout must have been followed from its first connection. Every other data source is undecided, and
  the report says so.
- A pool timeout is read from the captured exceptions and the errors raised from one, so its count is a minimum. It is
  always reported, whatever happened to its pool since.
- A timeout is attributed to a data source only by exclusion: every other pool that the process is known to have had,
  live or gone, of a registered engine or not, is excluded by evidence. Otherwise one finding reports the timeouts
  without an owner and lists the pools that are not excluded. The likeliest pool is never chosen.
- A pool is excluded when it provably had a free connection from its start until the timeout was recorded, when it
  cannot time out, or when it was collected more than a second before the timeout was recorded.
- The name is also withheld when the remaining pools do not account for the timeout: none of them can have been full
  while the caller waited, the timeout was recorded before the pool events were followed, or the record of a pool that
  counted then is lost.

## Rationale

A caller waits only while every slot is taken. `Pool.checkedout()` still counts a slot during `checkin`, so sampling it in
`checkout` and `checkin` sees each full interval that ends in a release. An interval that ends in a `detach` or in a
failed connect can go unseen, so either one makes the answer unknown. `detach` fires after the record went back to the
pool, when another caller can already hold it, so the lease that ends is matched by its connection.

`Pool.checkedout()` takes the lock that every caller of the pool shares. A pool that has not opened every connection it
may open cannot be full, so the lock is taken only once it has.

A pool that was full around the time of a timeout did not necessarily raise it: another pool can have been exhausted and
collected since. An exception can also be recorded long after it was raised, for example from a future, so a pool that
was full at any earlier time is not excluded. The slot of a connection that is still being opened is taken before any
event reports it. A pool therefore counts as possibly full from the last moment it was seen with a free connection.

A waiting caller keeps its pool alive, and so does the traceback of the exception it gets. A pool that was collected
before the wait did not raise the timeout.

An evaluator that reads the absent wait as zero reports a saturated pool as healthy.

## Consequences

- The queue-pressure trigger and the arrival replay of BootUI's `pool-demand` are not ported.
- `handle_error` reports only an error of the dialect's DBAPI `Error` class raised in `Engine.connect()`. A connect that
  fails in `Engine.raw_connection()`, or with an error of another class, fires no event. It is neither journaled nor able
  to make a pool undecided. A connection refused to asyncpg is such an error, as is a non-DBAPI error of a custom
  `creator`. asyncpg's own connect errors, such as a rejected password, are reported on SQLAlchemy 2.1.6, which
  translates them, and not on 2.0.38.
- A pool of an unregistered engine that fired no event since the capture began is not seen, and no public function lists
  the pools of a process. A pool that is full only while a connect fails without an event is not seen as full, and an
  error can come from a pool of another process. A timeout of such a pool can be attributed to the only pool that is not
  excluded. The limitations of the finding say so.
- In an application with several busy pools, each of which was full once, a timeout has no owner.
- A pool with a single connection is full whenever it is used, and one whose first connection was opened before it was
  observed is not followed from its start. Neither is excluded.
- A pool that is gone leaves a record only when a caller can have waited at it: numbers and names, which keep no pool,
  engine or connection alive. The last 64 are kept. When one is lost, the waits and the timeouts of its time are unknown.
- Pools and exceptions are dated with the system clock. A clock set back between the two can exclude a pool wrongly.
- Each checkout and release samples the pool's counters. The connection event charges its own size instead of being
  walked by the journal, which keeps the path within its unchanged 40 µs budget.

## Enforced by

- `src/sharpit/engine/sqla/leases.py` keeps the pool marks and the open leases;
  `src/sharpit/engine/sqla/connections.py` feeds them from the pool events. `tests/engine/sqla/test_leases.py` and
  `tests/engine/capture/test_connection_failures.py` cover both.
- `src/sharpit/engine/collectors/insights/pool_demand.py` reports the wait as unknown when it is not proven.
  `tests/engine/insights/test_insights_pool_demand.py`, `tests/fastapi/test_pool_demand_real_install.py` and
  `tests/fastapi/test_pool_demand_attribution.py` cover it.
- `tests/fastapi/test_connection_journal_overhead.py` holds the budget.
