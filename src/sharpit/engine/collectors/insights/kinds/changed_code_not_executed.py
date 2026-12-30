"""``changed-code-not-executed``: BootUI ``E/insights/ChangedCodeNotExecuted.java:52-69``.

Not applicable: sharpit keeps no changed-code inventory: nothing records which Python functions changed since the
previous run, so it cannot say which of them have not run.
"""

KIND = "changed-code-not-executed"
TITLE = "Changed code not executed"
MINIMUM_TIER = "REQUEST_ID"
READS: frozenset[str] = frozenset()
OPTIONAL_READS: frozenset[str] = frozenset()
IMPLEMENTED = False
USES_REQUESTS = False  # BootUI unitKinds() is empty: no request is examined

NOT_APPLICABLE_REASON = (
    "sharpit keeps no changed-code inventory: nothing records which Python functions changed since the "
    "previous run, so it cannot say which of them have not run."
)  # deviation: kind:changed-code-not-executed
