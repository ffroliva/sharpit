# SQL row-limit facts

Status: accepted.

## Decision

The `paged-without-order` insight reads a closed-set verdict, `rowLimits`, that the SQL trace recorder computes when a
statement is captured, from the statement text before masking. The verdict is stored on the `sql` journal event as one
key. Its value is `paged`, `set-operation`, `unreadable:<code>` or `null`; it never holds statement text.

## Rationale

The row-limit rules depend on the literal in a limit or offset, on a constant first projection, on quoted names and on
whether `#` starts a comment. Masking removes each of these from the journal text, so an analysis of the masked text
reports statements that BootUI does not report. Analysing at capture keeps BootUI's precision under default masking.

The verdict is computed once per distinct statement and dialect, only when a journal accepts `sql`, and only for a
statement that contains `limit`, `fetch`, `top` or `offset`. Statements of an unsupported dialect are not analysed.

## Consequences

- The verdict derives one bit about a masked literal, for example that a limit is not the literal 1. It is shown on no
  surface: the activity feed, request profile, journal views, runtime insights, MCP and CLI tools never carry the key or
  a code of the set (`tests/engine/capture/test_sql_row_limits_event.py`).
- A request-id-withholding exposure level makes the insight not applicable.
- The statement column of a finding is the masked text, so a sensitive predicate can hide part of the statement.
- The `sql` journal event gains one key, a documented deviation from BootUI's payload.

Enforced by `tests/engine/capture/test_sql_row_limits_event.py`, `tests/engine/sqltext/test_row_limits.py` and
`tests/engine/insights/test_insights_paged_without_order.py`.
