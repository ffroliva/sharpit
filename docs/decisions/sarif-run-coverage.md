# SARIF run coverage

## Status

Implemented in the pytest SARIF writer (`--sharpit-sarif PATH`). Each of the following is a default taken that needs
the maintainer's word, and the names are also pending an agreed shape with BootUI (jdubois/boot-ui#1794):

- the property names `advisorsNotChecked`, `advisorsAssessedInPart` and `warnings`, and the notification ids;
- the notification level `note`;
- `executionSuccessful` always `true`;
- notifications only for advisors whose report entry is `UNKNOWN`, `SKIPPED` or assessed in part, none for warnings;
- the not-checked note following the not-checked list (an advisor that assessed one application gets none);
- no count of the routes and SQL the tests did not exercise.

BootUI 2.6.0 has no SARIF writer; its draft writer (jdubois/boot-ui#1666, unmerged) uses other names and the level
`warning`.

## Decision

A SARIF log carries what the run did not check, without adding a result or changing the gate:

- `runs[0].properties.advisorsNotChecked`: one `{advisor, status, reason}` entry per advisor the run did not check, in
  registry order. It is the list the terminal prints after "sharpit did not check". `status` and `reason` come from
  the advisor's entry in the report's `advisors`; an advisor with no entry there (for example `vulnerabilities`,
  `pentesting`, or an `http-security` that was not opted in) has `null` for both.
- `runs[0].properties.advisorsAssessedInPart`: the advisors, in report order, that assessed an application only in
  part (`PARTIAL`, or `FAILED` with an incomplete coverage and no unknown reason).
- `runs[0].properties.warnings`: the report's `warnings`, in report order.
- `runs[0].invocations`: one invocation with `executionSuccessful: true` and a `toolExecutionNotifications` list of
  `note`-level notifications:
  - `SHARPIT-ADVISOR-NOT-CHECKED` for each advisor not checked whose report entry is `UNKNOWN` or `SKIPPED`;
  - `SHARPIT-ADVISOR-PARTIAL` for each advisor assessed in part.

  Not-checked notes come first, in registry order, then partial notes, in report order. Warnings produce no
  notification. An advisor that assessed one application is checked, so it gets no not-checked note even when another
  application's entry is `UNKNOWN`.

Every new text that comes from the report (reasons and warnings) goes through the report masker given to the writer; a
notification message is fixed wording around an advisor id, a status and that masked reason. The warnings are the JSON
report's own, so a partial-run warning names the application and its limitations in the SARIF log as it does in the
report; no other application name or evidence is written.

## Rationale

A zero finding count from an advisor that did not run is not evidence that it passed, and a code host that reads only
the SARIF file has no other place to learn it. Notifications fire only for gaps this run shows, so a clean run carries
none: the advisors that never run under pytest and the standing source limitations are listed in the properties but
raise no note. One engine function (`unchecked_advisors` in `sharpit.engine.testsession.outcome`) feeds both the
terminal line and the SARIF list, so the two cannot drift. `note` matches #328 and jdubois/boot-ui#1794; the gate
outcome is unchanged, so these are not warnings or errors. `executionSuccessful` is always `true`: the run completed,
and its gaps are reported, not failed.

The routes and SQL the tests did not exercise are not carried: the test session does not compute them.

## Consequences

The names are sharpit-namespaced. When BootUI settles on a shape, renaming them is a change to the SARIF output that a
minor release records. The JSON report (`sharpit-report/1`) is unchanged: SARIF derives everything from it. How a code
host shows `toolExecutionNotifications` and run properties is not verified.

## Enforced by

- `src/sharpit/engine/testsession/sarif.py` writes the properties and the invocation;
  `src/sharpit/engine/testsession/outcome.py` (`unchecked_advisors`) is the one list.
- `tests/engine/testsession/test_sarif.py` pins the shape, the notification rules, the masking and schema validity;
  `tests/pytest_plugin/test_plugin_terminal.py` pins that the terminal and SARIF name the same advisors.
- `docs/reference/matrix-updates/0.11.0-sarif.tsv` records the deviation; `src/sharpit/cli/docs_catalog.py` includes
  this decision in the bundled documentation catalog.
