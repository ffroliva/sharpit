# Connection pool evidence

## Status

Accepted.

## Decision

sharpit observes connection pools through SQLAlchemy's public events only: `checkout`, `checkin`, `detach` and
`handle_error`. It does not patch `Pool.connect` or any other library function.

These events do not report how long a checkout waited, nor that one timed out. On Core, sync and async, `checkout` is the
first event of a request for a connection, so nothing marks when the request began. The missing facts stay unknown:

- Every connection event carries a null `waitNanos`. No text reads it as zero: the request timeline says "wait not
  measured", and `route-latency-outliers` names a wait for a connection as a possible cause of a gap it cannot explain.
- The number of statements of a connection is null when SQL Trace does not hold every row recorded since the checkout.
- A failed connect is journaled without a hold time. Its exception class and SQLState are stored; its message is
  not. The data source name holds the host, port and database of the engine's URL, never its user, password or query.
- sharpit does not decide which pool a timeout came from. The exception names no pool, and neither the events nor the
  counters of the pools prove one. The timeouts of the recorded window are one finding, which states that SQLAlchemy does
  not report the pool and lists the pools known in the process, each with its name, limit, pool timeout and the most
  connections sharpit saw checked out at once. That number is a lower bound and is worded "at least N seen". The list is
  ordered by name. No pool is presented as the source, also when only one is listed.
- The facts belong to one pool. `Engine.dispose()` replaces the pool, and an engine can be made again under the same
  name: the earlier pool is listed apart, as replaced or discarded. A connection event carries the number of its pool,
  which is never used again. `pool-demand` states hold times per data source name.
- A pool timeout is read from the captured exceptions and the errors raised from one, so its count is a minimum. It is
  always reported, whatever happened to its pool since.
- Every data source with a recorded connection or failed connect is eligible work, as in BootUI.
- A data source is undecided when a pool that carried its name was full at least once, had a failed connect or a detached
  connection, or was not observed from its first connections. It is also undecided when the recorded window holds a
  timeout or is not whole: a cleared journal, a dropped event, a suspended capture or a lost pool record. The report
  names the reason.
- For every other data source the report states what was recorded and nothing more: no checkout timeout was recorded, and
  no recorded checkout found every connection in use. It does not state that nobody waited, and adds that a wait while
  connection attempts were failing is not seen. The agent view therefore never lists the check as completely evaluated.
- The pool sizing report proposes no pool size: a value that is not observed is null, and a pool with a reason above is
  `INSUFFICIENT_EVIDENCE`. `SHORTEN_HOLD_TIME_FIRST` needs one of two facts. A connection of the pool was
  garbage-collected without `close()`, which names its pool. Or a checkout timed out, exactly one pool was observed in
  the process, that pool has more than one connection, and its connections were held outside SQL for longer than inside
  it, in a window without a cleared, dropped or suspended recording. That a pool was full is part of the explanation and
  never a reason to shorten hold times. With several pools a timeout leaves each of them undecided, and the report shows
  the number of timeouts. `NO_RESIZE_NEEDED` needs 20 completed checkouts and none of the reasons above, and applies to
  the observed traffic only. A row is about the pool the engine uses now: the checkouts, failed connects and leaks of an
  earlier pool of the same name are not counted for it. A leak of an earlier pool, or a reason above that an earlier
  pool has, is named as that pool's and leaves the row `INSUFFICIENT_EVIDENCE` until the application restarts, because
  the application that caused it is the same. The report says so. The `pool-demand` finding is unchanged and presents no
  pool as the source of a timeout.

## Rationale

A caller waits only while every slot is taken. A queue pool opens a connection only when none is idle, so the connections
it has open tell how many it had checked out at once. `Pool.size()` and `Pool.overflow()` give that number without the
lock that every caller of the pool shares. It is read at `checkout` and `checkin`, so it is a lower bound: a connection
that is still being opened counts only when another event fires meanwhile, and use before the capture began can be
missing, because overflow connections are closed on release. What a pool reached before a `detach` or a failed connect
can go unseen, so either one makes the answer unknown. `detach` fires after the record went back to the pool, when
another caller can already hold it, so the lease that ends is matched by its connection.

A pool that was full did not necessarily raise a timeout, and one that was not seen full may have: the slot of a
connection that is still being opened is taken before any event reports it, an exception can be recorded long after it
was raised, and a pool can be gone by then. Attributing a timeout by elimination therefore names a wrong pool in some
order of events. The listed facts leave that judgement to a reader who knows which engine the route uses.

A pool is judged over all the time it was observed, not only the recorded window, so no two clocks are compared.

With one observed pool there is no other candidate for a timeout, so the sizing report may relate it to the hold times
of that pool. The remaining error, a pool that fired no event, costs a wrong hint to shorten hold times and never a
larger pool.

An evaluator that reads the absent wait as zero reports a saturated pool as healthy.

## Consequences

- BootUI names the data source of each finding. sharpit lists the pools, because the driver layer does not say.
- The queue-pressure trigger and the arrival replay of BootUI's `pool-demand` are not ported.
- `handle_error` reports only an error of the dialect's DBAPI `Error` class raised in `Engine.connect()`. A connect that
  fails in `Engine.raw_connection()`, or with an error of another class, fires no event. It is neither journaled nor able
  to make a pool undecided. A connection refused to asyncpg is such an error, as is a non-DBAPI error of a custom
  `creator`. asyncpg's own connect errors, such as a rejected password, are reported on SQLAlchemy 2.1.6, which
  translates them, and not on 2.0.38.
- A pool that is full only while such a connect fails is not seen as full. A caller that waits meanwhile and then gets a
  connection leaves no trace, and neither does a timeout that the application handles without logging it. The data source
  is then not undecided, and the report says that such a wait is not seen.
- A pool of an unregistered engine that fired no event since the capture began is not listed, and no public function
  lists the pools of a process. An error can also come from a pool of another process.
- A data source whose pool was full once stays undecided until the application restarts, also after the pool is
  replaced. So does one whose pool has a single connection and was used, and one whose pool had opened all the
  connections it keeps before it was observed. Once the capture has been suspended or the recording cleared, every data
  source of that application stays undecided until it restarts.
- A pool that is gone leaves a record only when a caller can have waited at it or it leaked a connection: numbers and
  names, which keep no pool, engine or connection alive. The two kinds are kept apart, so that pools that leaked push out
  no pool at which a caller can have waited.
  - Of the pools at which a caller can have waited, the last 64 are kept. The finding says when pools are left out, and
    shows at most ten, by name; it counts the others and how many of them were seen at the limit.
  - Of the pools that leaked, the last 1,024 are kept. Past that the sizing report says that the oldest records were
    given up and gives the number of leaked connections as a minimum. It does not make other data sources undecided. A
    data source whose only reason was a leak among the records given up is no longer undecided.
- An engine made with `create_engine(pool=other.pool)` shares the pool under the data source name of the engine that was
  registered first. When that one is disposed, it gets a new pool under the same name. The other engine then has no row in
  the sizing report, and the pool it still uses is described as replaced or discarded. Engines made by
  `execution_options()` are not affected, because disposing one replaces the pool of both.
- Each checkout and release reads the pool's counters. The connection event charges its own size instead of being
  walked by the journal, which keeps the path within its unchanged 40 µs budget.

## Enforced by

- `src/sharpit/engine/sqla/leases.py` keeps the pool marks and the open leases;
  `src/sharpit/engine/sqla/connections.py` feeds them from the pool events. `tests/engine/sqla/test_leases.py` and
  `tests/engine/capture/test_connection_failures.py` cover both. `tests/engine/capture/test_connection_journal.py` holds
  the null wait and count.
- `src/sharpit/engine/collectors/insights/pool_demand.py` collects the reasons why a data source is undecided, and
  `src/sharpit/engine/collectors/insights/kinds/pool_demand.py` lists the pools beside the timeouts.
  `tests/engine/insights/test_insights_pool_demand.py` and `tests/fastapi/test_pool_demand_real_install.py` cover both.
- `src/sharpit/engine/collectors/insights/pool_sizing.py` decides the status of each pool.
  `tests/engine/insights/test_pool_sizing.py` and `tests/fastapi/test_pool_sizing_real_install.py` cover it.
- `tests/fastapi/test_connection_journal_overhead.py` holds the budget.
