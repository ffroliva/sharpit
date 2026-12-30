# Runtime recipes

## Read MySQL and PostgreSQL operational evidence

1. Start with `get_mysql_report` (`sharpit db mysql report --json`). It returns the last read and never connects;
   before any read its status is `NOT_READ` (`DISABLED` when the application does not use SQLAlchemy).
2. Only after an explicit request or approval, run `sharpit db mysql read --json` (the `mysql_read` action, which runs
   through the CLI or the CLI endpoint). It queries the database server, though read-only and bounded. It takes no arguments: never supply SQL, a schema or a
   server address. It answers with a summary; read the rows with `get_mysql_report`, which does not query again.
3. Read the report status and each section's `reason`. An `AVAILABLE` section can carry a reason when it was only
   partly read; `SKIPPED` and `FAILED` sections were not read; `truncated` means a row cap was reached. This is not an
   advisor: it grades nothing, and unknown or partial evidence is not a pass.
4. Keep the scope in mind: server-wide counters include other clients, no recorded index activity does not show that an
   index is safe to drop, and MariaDB has no replication channel table, so that section is skipped.
5. `null` means unknown, not zero.

Do not retry a busy, partial or failed read automatically, enable instrumentation, grant database privileges, ask for
raw session SQL, or relax the exposure or read-only settings. PostgreSQL follows the same steps with
`get_postgresql_report` and `postgresql_read` (`sharpit db postgres read --json`).

## Read Oracle operational evidence

The panel supports Oracle Database 19c and later through SQLAlchemy and python-oracledb (tested against Oracle Database
Free). It never queries the views of the Diagnostics Pack or the Tuning Pack, `GV$`, `V$OPEN_CURSOR` or `DBA_FREE_SPACE`.

1. Start with `get_oracle_report` (`sharpit db oracle report --json`). It returns the last read and never connects.
2. Only after an explicit request or approval, run `sharpit db oracle read --json` (the `oracle_read` action, through the
   CLI or the CLI endpoint). It takes no SQL, no schema and no server address, and answers with a summary.
3. Read the report status and each section's scope (`INSTANCE`, `CONTAINER`, `SELECTED_SCHEMA`, `SCHEMA_QUOTA`,
   `SESSION`), reason and hint. A missing grant on a `SYS.V_$*` or `SYS.DBA_*` view affects its own section only.
4. Keep counters, sizes and `FORCE_MATCHING_SIGNATURE` as the exact decimal strings they are; `null` means unknown, not
   zero. `DBA_INDEX_USAGE` is sampled: an index without a recorded use is not proved safe to drop.

Do not grant privileges, use an administrative account, or retry a partial read automatically.

## Read retained advisor violations

The Architecture, Database, FastAPI, REST API and Security advisors report the true `violationCount` but only up to ten
`sampleViolations`. Never treat the preview as the full list of affected targets. Read the cached report, then page one
rule:

```bash
scan_id=$(sharpit architecture report --json | jq -er '.violationDetails.scanId')
sharpit architecture violations <rule-id> --scan-id "$scan_id" --offset 0 --limit 100 --json
```

The MCP tools are `get_architecture_rule_violations`, `get_database_advisor_rule_violations`,
`get_fastapi_rule_violations`, `get_rest_api_rule_violations` and `get_security_rule_violations`, with `id`, `scanId`,
and optional `offset` and `limit` (default 100, capped at the smaller of 1000 and `SHARPIT_MCP_MAX_RESULTS`).

- Advance the offset by `page.returned` while `page.hasMore` is true.
- `truncated` means more violations were found than retained (`SHARPIT_ADVISORS_MAX_RETAINED_VIOLATIONS`, default
  10,000), so even the last page is incomplete.
- These reads never scan. On status 409 (no completed scan, or the scan was replaced), reread the cached report, not
  the scan tool, and restart the pages with its `scanId`.
- Status 404, "Advisor rule has no findings in the current scan.", does not say that the rule passed: check the report
  for a rule that was skipped or failed, and check the rule id.
- The CLI shows no status number: it prints the message (for example "Advisor scan has been replaced. ...") and
  exits 1.
- sharpit returns no structured source locations (`sampleLocations` is empty), though some violation texts name a module
  and line.
- After an approved fix and a new approved scan, read `violationDetails.changes`: the new, resolved, unchanged and
  unverified findings since the scan before, null after the first scan. An unverified finding is unknown, not fixed:
  its rule failed, was skipped or lacked evidence in one of the two scans, and `notes` says why.
- A dismissed finding is not a fixed one.
