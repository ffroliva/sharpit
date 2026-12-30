# SARIF run coverage

## Status

Implemented in the pytest SARIF writer (`--sharpit-sarif PATH`). BootUI 2.8.0 has a SARIF writer (`CiSarif`) whose
notification ids start with `BOOTUI-`. sharpit keeps its own names, and the level `note` for a gap of a completed run: a code host tracks an alert by
its id, so a renamed id closes every open alert and opens it again.

The runtime counts (`SHARPIT-RUNTIME-COVERAGE` below) are part of the format. A pytest session does not measure them
yet, so each of the four is `null` in the log of every run.

## Decision

A SARIF log carries what the run did not check, without adding a result or changing the gate:

- `runs[0].properties.advisorsNotChecked`: one `{advisor, status, reason}` entry per advisor the run did not check, in
  registry order. It is the advisor list that the terminal prints first after "sharpit did not check", before
  `sharpit.secret-output` when that gate is off. The SARIF file does not say whether `sharpit.secret-output` ran.
  `status` and `reason` come from the advisor's entry in the report's `advisors`; an advisor with no entry there (for
  example `vulnerabilities`, `pentesting`, or an `http-security` that was not opted in) has `null` for both.
- `runs[0].properties.advisorsAssessedInPart`: the advisors, in report order, that assessed an application only in
  part (`PARTIAL`, or `FAILED` with an incomplete coverage and no unknown reason).
- `runs[0].properties.warnings`: the report's `warnings`, in report order.
- `runs[0].properties.routesNotExercised`, `checksNotRun`, `eventsDropped` and `requestsNotSampled`: the counts of the
  report's `runtimeCoverage`. A count that was not measured, or that is not a whole number of zero or more, is `null`,
  never `0`. The first three names are BootUI's.
- `runs[0].properties.baseline`, only when the run used a baseline: `baselineSha256` (the digest of the file read), and
  the counts `new`, `present`, `fixed` and `inconclusive`, with BootUI's names. A count the run cannot give is `null`:
  `fixed` and `inconclusive` in a partial run, `fixed` when an advisor did not assess the whole application.
- `runs[0].properties.runtimeGate`, only when the run asked for the runtime gate: the entries of the report's
  `runtimeGate`, with the whole text of a pass.
- `runs[0].invocations`: one invocation with `executionSuccessful` and a `toolExecutionNotifications` list.
  `executionSuccessful` is `false` when the run could not do what it was told to: a kind of the runtime gate was not
  assessed, or the baseline could not be read. It is `true` otherwise. Both are decided from what masking leaves alone,
  so a declared secret that holds the words of a reason or a status does not change them. The notifications are of level
  `note`, except the last two:
  - `SHARPIT-ADVISOR-NOT-CHECKED` for each advisor not checked whose report entry is `UNKNOWN` or `SKIPPED`;
  - `SHARPIT-ADVISOR-PARTIAL` for each advisor assessed in part;
  - `SHARPIT-RUNTIME-COVERAGE`, once, when the report has a `runtimeCoverage` and one of its counts is above zero or
    unknown. The note gives all four and writes `unknown` for a missing one;
  - `SHARPIT-BASELINE-INCONCLUSIVE`, once, when the comparison left entries inconclusive;
  - `SHARPIT-BASELINE-UNUSABLE`, level `error`, when the baseline could not be read, with the reason;
  - `SHARPIT-RUNTIME-GATE-NOT-ASSESSED`, level `warning`, for each kind that was not assessed, with the reason.

  Not-checked notes come first, in registry order, then partial notes, in report order, then the runtime coverage note,
  then the baseline notes, then those of the runtime gate.
  Warnings produce no notification. An advisor that assessed one application is checked, so it gets no not-checked note even when another
  application's entry is `UNKNOWN`.

A violation of the runtime gate is a result of level `error`, as in BootUI, with one logical location for each call site
and no file: a call site names a module and a function. It has no fingerprint, because no baseline accepts it.

The driver lists each rule once, by id, with BootUI's fields: `name`, `shortDescription`, `defaultConfiguration.level`
and the advisor as a tag. Each result points at its rule with `ruleIndex`. A rule takes the level of its most severe
finding in the run. Only a rule of the `security` advisor has a `security-severity` (9.5, 8.0, 5.5 or 2.0 for critical,
high, medium and low; none for info). CWE and OWASP labels follow BootUI, which gives them to runtime observations
only: `request-input-in-sink` carries CWE-74 and A03:2021, and no advisor rule carries any.

A finding's file becomes a URI relative to the source root. A file outside the root, on a Windows drive, or with a name
that is not valid text has no URI, and the finding keeps its logical location.

The log is written to a new file with a random name beside the output and renamed over it. An output path that is a
symbolic link, or that lies directly in a directory that is a symbolic link or a Windows junction, is refused: the run becomes `unknown` and the report
says why.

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
outcome is unchanged, so these are not warnings or errors, and they leave `executionSuccessful` at `true`: the run
completed, and its gaps are reported, not failed. A gate that was asked for and not assessed, and a named baseline that
could not be read, do change the outcome. A reader that sees only the results would take their absence for a pass.

A session that measured no runtime coverage raises no note for it, as the standing source limitations raise none: the
`null` counts in the properties say that nothing was measured.

## Consequences

The names are sharpit-namespaced and stay as they are. SARIF derives everything from it. How a code
host shows `toolExecutionNotifications` and run properties is not verified.

## Enforced by

- `src/sharpit/engine/testsession/sarif.py` writes the properties and the invocation;
  `src/sharpit/engine/testsession/sarif_rules.py` writes the rules; `src/sharpit/engine/testsession/files.py` writes the
  file;
  `src/sharpit/engine/testsession/outcome.py` (`unchecked_advisors`) is the one list.
- `tests/engine/testsession/test_sarif.py` pins the shape, the notification rules, the masking and schema validity;
  `tests/pytest_plugin/test_plugin_terminal.py` pins that the terminal and SARIF name the same advisors.
- `docs/reference/matrix-updates/0.11.0-sarif.tsv` and `0.13.0-ci-reports.tsv` record the deviations; `src/sharpit/cli/docs_catalog.py` includes
  this decision in the bundled documentation catalog.
