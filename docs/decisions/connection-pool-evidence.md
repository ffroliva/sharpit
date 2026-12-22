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
- A pool counts as free of waits only when it has no queue, or when it is proven that it never had every slot taken
  while a recorded checkout can have waited. The first of them can have begun to wait one pool timeout before it was
  recorded. A pool without a timeout must have been followed from its first connection.
- A pool timeout is read from the captured exceptions and the errors raised from one, so its count is a minimum. It is
  attributed to a data source only when exactly one registered engine has a pool that can time out, that pool was full
  while the caller can have waited, and no pool of an unregistered engine was.
- Every other pool is undecided, and the report says so.

## Rationale

A caller waits only while every slot is taken. `Pool.checkedout()` still counts a slot during `checkin`, so sampling it in
`checkout` and `checkin` sees each full interval that ends in a release. An interval that ends in a `detach` or in a
failed connect can go unseen, so either one makes the answer unknown. `detach` fires after the record went back to the
pool, when another caller can already hold it, so the lease that ends is matched by its connection.

`Pool.checkedout()` takes the lock that every caller of the pool shares. A pool that has not opened every connection it
may open cannot be full, so the lock is taken only once it has.

An evaluator that reads the absent wait as zero reports a saturated pool as healthy.

## Consequences

- The queue-pressure trigger and the arrival replay of BootUI's `pool-demand` are not ported.
- `handle_error` reports only an error of the dialect's DBAPI `Error` class raised in `Engine.connect()`. A connect that
  fails in `Engine.raw_connection()`, or with an error of another class, fires no event. It is neither journaled nor able
  to make a pool undecided. A connection refused to asyncpg is such an error, as is a non-DBAPI error of a custom
  `creator`. asyncpg's own connect errors, such as a rejected password, are reported on SQLAlchemy 2.1.6, which
  translates them, and not on 2.0.38.
- A pool of an unregistered engine that fired no event since the capture began is not seen. A timeout of such a pool is
  attributed to a registered pool if that one was full at the same time.
- Each checkout and release samples the pool's counters. The connection event charges its own size instead of being
  walked by the journal, which keeps the path within its unchanged 40 µs budget.

## Enforced by

- `src/sharpit/engine/sqla/leases.py` keeps the pool marks and the open leases;
  `src/sharpit/engine/sqla/connections.py` feeds them from the pool events. `tests/engine/sqla/test_leases.py` and
  `tests/engine/capture/test_connection_failures.py` cover both.
- `src/sharpit/engine/collectors/insights/pool_demand.py` reports the wait as unknown when it is not proven.
  `tests/engine/insights/test_insights_pool_demand.py` and `tests/fastapi/test_pool_demand_real_install.py` cover it.
- `tests/fastapi/test_connection_journal_overhead.py` holds the budget.
