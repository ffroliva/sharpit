# Connection pool evidence

## Status

Accepted.

## Decision

sharpit observes connection pools through SQLAlchemy's public events only: `checkout`, `checkin`, `detach` and
`handle_error`. It does not patch `Pool.connect` or any other library function.

These events do not report how long a checkout waited, nor that one timed out. The missing facts stay unknown:

- A failed connect is journaled with a null `waitNanos`. Its exception class and SQLState are stored; its message is not.
- A pool counts as free of waits only when it has no queue, or when it is proven that it never had every slot taken
  since the first recorded checkout.
- A pool timeout is read from the captured exceptions, so its count is a minimum. It is attributed to a data source only
  when exactly one registered engine has a bounded queue pool.
- Every other pool is undecided, and the report says so.

## Rationale

A caller waits only while every slot is taken. `Pool.checkedout()` still counts a slot during `checkin`, so sampling it in
`checkout` and `checkin` sees each full interval that ends in a release. An interval that ends in a `detach` or in a
failed connect can go unseen, so either one makes the answer unknown.

An evaluator that reads the absent wait as zero reports a saturated pool as healthy.

## Consequences

- The queue-pressure trigger and the arrival replay of BootUI's `pool-demand` are not ported.
- A connect that fails in `Engine.raw_connection()`, or with a non-DBAPI error from a custom `creator`, fires no event.
  It is neither journaled nor able to make a pool undecided.
- Each checkout and release samples the pool's counters. The connection event charges its own size instead of being
  walked by the journal, which keeps the path within its unchanged 40 µs budget.
