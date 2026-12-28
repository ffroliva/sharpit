# Garbage-collection pause callback

## Status

Accepted.

## Decision

While an application records requests, sharpit keeps one function in `gc.callbacks`. It measures how long each garbage
collection held the process, so that `gc-inflated-latency` can compare the slowest requests of a route with its others.

- Only `engine/sensors/gc_pauses.py` registers it, with `gc.callbacks.append` and `gc.callbacks.remove`. It changes no
  other setting of the collector, and the collector settings of the host stay the host's.
- The function takes no lock, writes no journal event, creates no object that the collector tracks and never raises. It
  writes four integers into a ring of 256 pauses. The end of a recorded request reads the ring only when a pause is new
  or ended after the request began.
- A collection of 1 ms or more is a pause. A shorter one is only counted.
- A pause is charged to every request it overlapped, with the time of the overlap. The `http` event of a request has
  `gcPauses`, and with at least one pause also `gcPauseNanos` and `gcOldestGeneration`. `gcPausesTruncated` is there
  when more pauses may have run than the ring holds. The `gc` event of a pause has its start, its length, its generation
  and the number of shorter collections before it.
- One function serves every application of the process. It is registered with the first application that records
  requests and removed when recording is suspended or the last application is uninstalled. An application whose recording
  is suspended or that is uninstalled writes no further `gc` event, also while another application keeps the function.
- An application records requests once its capture middleware is in place. The function is not registered while every
  capture panel is off, nor when the middleware is refused because the installation came too late. It is registered while
  the Runtime Insights panel is off, because the journal records its sources whether or not that panel reads them.
- A request that began before the function was registered has none of these keys, which means "not measured".
- On a free-threaded interpreter the function is not registered, and the check says that pauses are not assessed there.

## Rationale

The interpreter runs these functions inside the collection, at any point of the host's code. The thread that collects can
hold the lock of the journal or a lock of the host, so a function that waits for a lock could stop the process. An object
that the collector tracks would count toward the next collection. A raised error is printed by the interpreter in the
middle of the host's output.

Most collections of the young generation take well under 0.1 ms and there are hundreds of them. A full collection of a
large object graph can take more than 100 ms. The threshold keeps the second kind and leaves the first kind cheap.

## Consequences

- The text of the check says that a pause completed during a request, never that it caused the latency.
- A finalizer that the collection runs can let another thread run. A request can then overlap a pause without having
  stood still for all of it.
- An error that a signal handler raises exactly at the start of the function is reported by the interpreter as
  unraisable, as for every function in `gc.callbacks`.
- A fork waits until another thread has finished registering or removing the function, so that the child can do both.
- The pauses after the last request reach the journal with the next request.

## Enforced by

- `src/sharpit/engine/sensors/gc_pauses.py` holds the function and the ring; `src/sharpit/fastapi/capture.py` registers
  it with the other hooks and charges each finished request.
- `tests/engine/test_import_boundary.py` permits the two calls in that one file and nothing else.
- `tests/engine/sensors/test_gc_pauses.py` covers the threshold, the ring, held locks, tracked objects and errors.
- `tests/fastapi/test_gc_pauses_capture.py` covers registration, suspension and removal.
- `tests/engine/sensors/test_gc_pause_overhead.py` holds the cost of the function and of a request's end to a budget.
