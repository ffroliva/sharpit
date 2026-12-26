"""``proxy-bypass``: BootUI ``E/insights/ProxyBypass.java:36-58``.

Not applicable: Python has no Spring-style proxy: a decorator replaces the function it wraps, so a call from the same
class does not skip it, and there is no annotated proxy boundary to compare statements against.
"""

KIND = "proxy-bypass"
TITLE = "Proxy bypass"
MINIMUM_TIER = "REQUEST_ID"
READS: frozenset[str] = frozenset({"sql"})
OPTIONAL_READS: frozenset[str] = frozenset({"transaction", "cache"})
IMPLEMENTED = False

NOT_APPLICABLE_REASON = (
    "Python has no Spring-style proxy: a decorator replaces the function it wraps, so a call from the same "
    "class does not skip it, and there is no annotated proxy boundary to compare statements against."
)  # deviation: kind:proxy-bypass
