"""``after-commit-writes``: BootUI ``E/insights/AfterCommitWrites.java:29-46``.

Not applicable: A SQLAlchemy Session raises InvalidRequestError on SQL inside after_commit, so a listener's write cannot
silently join the finished transaction as it can with Spring's thread-bound resources.
"""

KIND = "after-commit-writes"
TITLE = "Writes after commit"
MINIMUM_TIER = "REQUEST_ID"
READS: frozenset[str] = frozenset({"app-event", "sql", "transaction"})
OPTIONAL_READS: frozenset[str] = frozenset()
IMPLEMENTED = False

NOT_APPLICABLE_REASON = (
    "A SQLAlchemy Session raises InvalidRequestError on SQL inside after_commit, so a listener's write cannot "
    "silently join the finished transaction as it can with Spring's thread-bound resources."
)  # deviation: kind:after-commit-writes
