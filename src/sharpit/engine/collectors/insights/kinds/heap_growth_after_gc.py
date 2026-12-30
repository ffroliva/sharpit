"""``heap-growth-after-gc``: BootUI ``E/insights/HeapGrowthAfterGc.java:39-56``.

Not applicable: CPython reports no heap size after a garbage collection without tracemalloc, so there is no level left
after a collection to compare across the run.
"""

KIND = "heap-growth-after-gc"
TITLE = "Heap growth after GC"
MINIMUM_TIER = "REQUEST_ID"
READS: frozenset[str] = frozenset({"gc"})
OPTIONAL_READS: frozenset[str] = frozenset()
IMPLEMENTED = False
USES_REQUESTS = False  # BootUI unitKinds() is empty: no request is examined

NOT_APPLICABLE_REASON = (
    "CPython reports no heap size after a garbage collection without tracemalloc, so there is no level left "
    "after a collection to compare across the run."
)  # deviation: kind:heap-growth-after-gc
