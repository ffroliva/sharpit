# SQL row-limit facts

## Status

Accepted. The capture-time verdict is not wired. `large-result-set` (0.13.0) reads the facts from the masked text.

## Decision

The `paged-without-order` insight reads a closed-set verdict, `rowLimits`, derived from the text of a statement before
masking. Its value is `paged`, `set-operation`, `unreadable:<code>` or `null`; it never holds statement text.

0.11.0 ships the row-limit reader (`sharpit.engine.sqltext.row_limits`) and the insight's evaluator
(`evaluate_requests`), and does not compute the verdict. The SQL trace recorder and the SQL source dispatcher are
unchanged: the `sql` journal event carries no `rowLimits` key, and the capture path performs no row-limit work. The
insight sets `IMPLEMENTED = False`, so the registry reports the check as not implemented and no snapshot reads as
checked and clean without a verdict.

The `large-result-set` insight uses the same reader on the masked journal text, only when a report is read.
A plain SELECT is analysed only when it is reported, or when the same request holds a read of 100 rows or more whose
text has no limit word. In that case each page-sized read with a limit word is analysed, whatever its table, and so is
the large read once it is compared with a page of its table. A statement that does not start with SELECT, such as
`WITH`, is always analysed. Each analysis is cached by text.

An eager load by keys is not taken for the unlimited companion of a page. SQLAlchemy's `selectinload` can read a table
that the page read too: a page that joins or filters on the child table, or a self-referential relationship. The text
identifies such a read when all of these hold in the outermost query block:

- its own `WHERE` starts with a column, or a list of columns, `IN` a list whose first element is a value;
- those columns are the first ones selected, in the same order and with the same text;
- `AND`, or the end of the `WHERE`, follows the list, and no `OR` stands beside it outside parentheses;
- the statement is not a `UNION`, `INTERSECT` or `EXCEPT`.

A key list inside a CTE or a subquery says nothing about the outer read and is ignored. `selectinload` writes the
identified shape for one-to-many, many-to-many, many-to-one, self-referential, composite-key and enum-key
relationships, with loader criteria, and for a joined-table inheritance target.

The rule has two limits:

- It does not see who wrote the statement. An unlimited read that the application wrote in the same shape, such as
  `SELECT id, name FROM t WHERE id IN (?, ?)` or `SELECT status, id FROM t WHERE status IN (?, ?)`, is not compared with
  a page. The check still reports it from 500 rows. MySQL's `||` and `XOR` beside the list are not read as `OR`.
- It does not recognise every eager load, and compares the others with a page: `selectin_polymorphic`, which selects the
  subclass key and filters on the base class key; a key column with a quoted name, because masking hides the name; and a
  key that is cast with `CAST(? AS type)` inside the list.

The parsed statements, the analyses, the table names and the quoted texts are each cached for up to 8,192 texts, in the
process, until newer texts replace them; an entry outlives its event. The four caches together hold at most about 70 MiB
at the default `SHARPIT_SQL_TRACE_MAX_SQL_LENGTH` of 2,000 characters, or 134 MiB when every text is cut, because the
ellipsis that marks a cut text doubles its size in memory. A length of 20,000 raises these bounds to about 634 and
1,259 MiB. They need 8,192 distinct texts of full length: 2,000 texts of 800 characters hold about 4 MiB. The parsed
statements keep no whitespace-normalised copy, which would double their text.

Capture adds one value to the `sql` event, `rowCount`: the rows a SELECT returned, for drivers that
hold the whole result when the statement ends (psycopg 3, asyncpg, PyMySQL). It is `null` for every other driver, for a
streamed result and for a failed statement, because such a driver can report 0 before the first fetch.

## Rationale

The row-limit rules depend on the literal in a limit or offset, on a constant first projection, on quoted names and on
whether `#` starts a comment. Masking removes each of these from the journal text, so an analysis of the masked text
reports statements that BootUI does not report. The verdict therefore has to be computed from the statement at capture,
before masking.

For `large-result-set` the row count is the finding and the row limit only qualifies it, so the masked text is enough.
A statement that holds a masked value may have lost its limit with it; the check then says nothing about its limit. A
limit that masking removed without leaving a marker is not seen, which the check states as a limitation. A limit inside
a subquery or CTE, which SQLAlchemy's eager loaders emit, also leaves the statement's limit unknown. A limited result of
0 or 1 row is not taken for a page, because masking hides the literal that tells `LIMIT 1` from a page.

At capture the verdict costs 565 to 671 microseconds per distinct paged statement, against a listener budget of 300
microseconds per distinct statement. The budget is not raised, and the verdict is not computed until a capture path
fits it.

## Consequences

- The check reads as not implemented, with the same status and reason as before the reader and evaluator were added.
- A later release that wires the verdict must keep the listener within its budget and must keep the key out of every
  output surface.
- When wired, the `sql` journal event gains one key, a documented deviation from BootUI's payload.

## Known limitations of the reader

These apply once the verdict is wired and are resolved first:

- On SQLite, SQLAlchemy renders `.first()` as `LIMIT ? OFFSET ?` with a bound zero, and any bound offset counts as
  skipping rows, so a primary-key lookup is judged paged.
- A multi-word or parameterised cast (`::TIMESTAMP WITHOUT TIME ZONE`, `::VARCHAR(10)`) is not skipped, so a key
  lookup that carries one is judged paged.
- `LIMIT 1::int` is read as a multi-row limit.

## Enforced by

- `tests/engine/sqltext/test_row_limits.py` covers the row-limit reader.
- `tests/engine/insights/test_insights_paged_without_order.py` covers the evaluator.
- `tests/engine/insights/test_insights_paged_without_order_deferred.py` covers the not-implemented report.
- `tests/engine/insights/test_insights_large_result_set.py` covers the masked-text reading.
- `tests/engine/insights/test_insights_large_result_set_eager.py` covers the reads by keys, on statements that SQLAlchemy
  compiled, and the memory of the parsed statements.
- `tests/engine/capture/test_sql_journal.py` covers `rowCount`, and `tests/live/test_row_count.py` checks it against a
  real server.
- `tests/fastapi/test_sql_trace_overhead.py` covers the listener budget for row-limited statements.
