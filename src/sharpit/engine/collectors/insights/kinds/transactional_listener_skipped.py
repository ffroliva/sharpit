"""``transactional-listener-skipped``: BootUI ``E/insights/TransactionalListenerSkipped.java:24-41``.

Not applicable: Neither FastAPI nor SQLAlchemy delivers application events to listeners bound to a transaction phase, so
no listener is silently skipped for an event published outside a transaction.
"""

KIND = "transactional-listener-skipped"
TITLE = "Transactional listeners skipped"
MINIMUM_TIER = "REQUEST_ID"
READS: frozenset[str] = frozenset({"app-event"})
OPTIONAL_READS: frozenset[str] = frozenset()
IMPLEMENTED = False

NOT_APPLICABLE_REASON = (
    "Neither FastAPI nor SQLAlchemy delivers application events to listeners bound to a transaction phase, so "
    "no listener is silently skipped for an event published outside a transaction."
)  # deviation: kind:transactional-listener-skipped
