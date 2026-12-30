<script lang="ts">
  import { onDestroy, tick } from 'svelte';
  import AdvisorPanel from '../components/AdvisorPanel.svelte';
  import { ApiError, del, errorText, field, get, post } from '../lib/api';
  import { scannedWhen, upgradeHint } from '../lib/format';
  import { linkable } from '../lib/links';
  import { panelActionReason } from '../lib/panelState';
  import { dependencyEvidenceComplete, dependencyRisk } from '../lib/score';
  import type { Dependency, DependencyLicenseEntry, Panel, Vulnerability, VulnReport } from '../lib/types';

  let { panel }: { panel: Panel } = $props();

  const actionReason = $derived(panelActionReason(panel));

  let report = $state<VulnReport | null>(null);
  /** The last result, kept while the report is a failed scan: the server keeps the failed scan only. */
  let previous = $state<VulnReport | null>(null);
  const shown = $derived(report?.scan.status === 'ERROR' && previous ? previous : report);
  const triageReason = $derived(
    actionReason ?? (shown !== report ? 'The server keeps the failed scan only. Scan again to triage.' : null));
  const triageDisabled = $derived(panel.readOnly || !!triageReason);
  /** The last request for a scan got no report, so the panel shows that error instead of the server's message. */
  let requestFailed = $state(false);
  /** What the page has to say about the last press of Scan or the last decision, beyond the report itself. */
  let notice = $state('');
  /** What a press of Scan does now: nothing is sent while it reads, and `following` waits for a scan started elsewhere. */
  let step = $state<'reading' | 'scanning' | 'following'>('reading');
  const FOLLOWING = 'Another scan is already running. Its result appears here when it ends.';
  const FOLLOW_EVERY_MS = 2_000;
  const FOLLOW_MINUTES = 10;
  let elapsed = $state(0);
  let clock: ReturnType<typeof setInterval> | undefined;
  let wait: ReturnType<typeof setTimeout> | undefined;
  let left = false;
  onDestroy(() => {
    left = true;
    clearInterval(clock);
    clearTimeout(wait);
  });

  const scanner = $derived(report?.scan.scanner || 'the configured scanner');
  const scannerShort = $derived(scanner === 'OSV.dev' ? 'OSV' : scanner);
  // Dependency-Track reads a project and gets no package list; when it does, the server's own message says so.
  const receivesPackages = $derived(scanner !== 'OWASP Dependency-Track');
  let loadError = $state<string | null>(null);
  let licenseFilter = $state('ALL');
  let triageEditor = $state<{ key: string; row: string; state: string; justification: string; error: string | null } | null>(null);
  let triageSaving = $state(false);
  let triageTrigger: HTMLButtonElement | null = null;
  let search = $state('');
  let announcement = $state('');

  const licenseCategories = [
    { value: 'PERMISSIVE', label: 'Permissive' },
    { value: 'WEAK_COPYLEFT', label: 'Weak copyleft' },
    { value: 'STRONG_COPYLEFT', label: 'Strong copyleft' },
    { value: 'NETWORK_COPYLEFT', label: 'Network copyleft' },
    { value: 'OTHER_UNKNOWN', label: 'Other / unknown' },
  ];
  const licenseEntries = (dep: Dependency): DependencyLicenseEntry[] =>
    Array.isArray(dep?.license?.entries) ? dep.license.entries.filter((entry) => entry && typeof entry.value === 'string') : [];
  const licenseCategory = (category: string | null | undefined) =>
    licenseCategories.find((item) => item.value === category)?.label ?? 'Other / unknown';
  const dependencyLicenseCategories = (dep: Dependency) => {
    const entries = licenseEntries(dep);
    const categories = new Set(entries.map((entry) =>
      licenseCategories.some((item) => item.value === entry.category) ? entry.category : 'OTHER_UNKNOWN'));
    if (!entries.length || dep.license?.incomplete) categories.add('OTHER_UNKNOWN');
    return categories;
  };
  const visibleDependencies = $derived((shown?.dependencies ?? []).filter((dep) => {
    const query = search.trim().toLowerCase();
    const matchesSearch = !query || [dep.packageName, dep.version,
      ...licenseEntries(dep).flatMap((entry) => [entry.value, entry.spdxId, licenseCategory(entry.category)]),
      ...unassessedIds(dep)].some((value) => value?.toLowerCase().includes(query));
    return matchesSearch && (licenseFilter === 'ALL' || dependencyLicenseCategories(dep).has(licenseFilter));
  }));

  function normalizeReport(value: unknown): VulnReport {
    const raw = value && typeof value === 'object' ? value as Record<string, any> : {};
    const scan = raw.scan && typeof raw.scan === 'object' ? raw.scan as Record<string, any> : {};
    const status = typeof scan.status === 'string' ? scan.status : 'UNKNOWN';
    return {
      ...raw,
      scan: {
        ...scan,
        scanner: typeof scan.scanner === 'string' ? scan.scanner.trim() : '',
        status,
        message: typeof scan.message === 'string' ? scan.message.trim() : '',
        scannedAt: typeof scan.scannedAt === 'number' ? scan.scannedAt : null,
        packagesScanned: typeof scan.packagesScanned === 'number' ? scan.packagesScanned : null,
        packagesSkipped: typeof scan.packagesSkipped === 'number' ? scan.packagesSkipped : null,
        vulnerabilitiesFound: typeof scan.vulnerabilitiesFound === 'number' ? scan.vulnerabilitiesFound : null,
      },
      severityCounts: Array.isArray(raw.severityCounts)
        ? raw.severityCounts.filter((item: unknown) => item && typeof item === 'object' && typeof (item as any).severity === 'string' && typeof (item as any).count === 'number')
        : [],
      dependencies: Array.isArray(raw.dependencies)
        ? raw.dependencies.filter((dep: unknown) => dep && typeof dep === 'object').map((dep: any) => ({
          ...dep,
          vulnerabilities: Array.isArray(dep.vulnerabilities) ? dep.vulnerabilities.filter(Boolean) : dep.vulnerabilities,
        }))
        : [],
    } as VulnReport;
  }

  const NO_MESSAGE = 'Scan status is unavailable.';
  const SEVERITY = ['CRITICAL', 'HIGH', 'MEDIUM', 'LOW', 'UNKNOWN', 'NONE'];
  const rank = (severity: string) => (SEVERITY.indexOf(severity) + 7) % 7; // unknown words sort last
  const compareText = (left: unknown, right: unknown) => {
    const a = String(left ?? '');
    const b = String(right ?? '');
    const normalizedA = a.toLowerCase();
    const normalizedB = b.toLowerCase();
    if (normalizedA < normalizedB) return -1;
    if (normalizedA > normalizedB) return 1;
    if (a < b) return -1;
    if (a > b) return 1;
    return 0;
  };
  // worst first, so the finding to fix next is at the top
  const findings = $derived(
    (shown?.dependencies ?? [])
      .flatMap((dep) => (Array.isArray(dep?.vulnerabilities) ? dep.vulnerabilities : []).filter(Boolean).map((v) => ({ dep, v })))
      .sort((a, b) => Number(a.v.dismissed) - Number(b.v.dismissed) || rank(a.v.severity) - rank(b.v.severity) || compareText(a.v.id, b.v.id)),
  );
  const active = $derived(typeof shown?.scan?.vulnerabilitiesFound === 'number' ? shown.scan.vulnerabilitiesFound : null);
  const unassessedCount = (dep: Dependency) => dep.assessment?.unassessedAdvisoryCount ?? 0;
  const fixedVersions = (v: Vulnerability) => Array.isArray(v?.fixedVersions) ? v.fixedVersions : [];
  const hasFixedVersionEvidence = (v: Vulnerability) => Array.isArray(v?.fixedVersions);
  const hasFindingIdentity = (dep: Dependency, v: Vulnerability) =>
    typeof dep?.packageName === 'string' && !!dep.packageName && typeof v?.id === 'string' && !!v.id;
  const totalUnassessedCandidates = $derived(
    (shown?.dependencies ?? []).reduce((sum, dep) => sum + unassessedCount(dep), 0),
  );
  const limitations = $derived(
    Array.isArray(shown?.evidence?.limitations) ? shown.evidence.limitations.filter((item) => typeof item === 'string' && item.trim()) : []);
  /** The scan covered everything it was given; without this nothing on the page may read as clean. */
  const evidenceComplete = $derived(dependencyEvidenceComplete(shown));
  const assessmentComplete = $derived(
    evidenceComplete && !!shown && typeof shown.scan.packagesScanned === 'number' &&
      shown.scan.vulnerabilitiesFound === 0 && typeof shown.total === 'number' && typeof shown.vulnerable === 'number' &&
      shown.evidence?.usable === true && shown.total === shown.dependencies.length && shown.severityCounts.length > 0 &&
      shown.dependencies.every((dep) => typeof dep.vulnerabilityCount === 'number' && typeof dep.highestSeverity === 'string' &&
        Array.isArray(dep.vulnerabilities) && dep.vulnerabilities.every((v) => typeof v?.id === 'string' && !!v.id &&
          typeof v.severity === 'string' && typeof v.dismissed === 'boolean') &&
        dep.assessment?.queryComplete === true && dep.assessment?.detailAssessmentComplete === true &&
        Array.isArray(dep.assessment.unassessedAdvisoryIds) && typeof dep.assessment.unassessedAdvisoryCount === 'number' &&
        unassessedCount(dep) === 0),
  );

  // sharpit's rule id (dismissals.py): `<vulnId>::pypi:<name>`
  const ruleId = (dep: Dependency, v: Vulnerability) => `${v.id}::pypi:${dep.packageName}`;
  const triageRow = (dep: Dependency, v: Vulnerability) => `${ruleId(dep, v)}::${dep.version}`;
  const triageLabel = (v: Vulnerability) => {
    const state = v.triage?.state || (v.dismissed ? 'DISMISSED' : null);
    if (!state) return null;
    return ({
      NOT_AFFECTED: 'Not affected', FALSE_POSITIVE: 'False positive', ACCEPTED_RISK: 'Accepted risk',
      CONFIRMED: 'Confirmed', DISMISSED: 'Dismissed',
    }[state] ?? state);
  };
  /** osv.dev knows the ids of OSV.dev only; every other scanner sends the address of its advisory. */
  const advisoryUrl = (v: Vulnerability) =>
    scanner === 'OSV.dev' ? `https://osv.dev/vulnerability/${encodeURIComponent(v.id)}`
      : (Array.isArray(v.references) ? v.references : []).find((url) => typeof url === 'string' && linkable(url));
  const nothingOpen = (dep: Dependency) =>
    evidenceComplete ? (dep.vulnerabilities.length ? 'No open vulnerabilities' : 'None found in the assessed evidence')
      : `${dep.vulnerabilities.length ? 'None open' : 'None reported'}; evidence incomplete`;
  const unassessedIds = (dep: Dependency) => dep.assessment?.unassessedAdvisoryIds ?? [];
  const licenseSourceDetail = (source: string) => ({
    'License-Expression': 'Declared in installed distribution metadata under License-Expression.',
    License: 'Declared in installed distribution metadata under License.',
    'License ::': 'Declared in installed distribution metadata under a License :: classifier.',
  }[source] ?? 'Further source details are unavailable.');

  const isResult = (value: VulnReport | null) => !!value && value.scan.scannedAt !== null && value.scan.status !== 'ERROR';

  /** `sameServer`: `next` follows from what is on the page, so a result that is there stays below a failure. */
  function setReport(next: VulnReport, sameServer = false) {
    const keep = sameServer && next.scan.status === 'ERROR' && isResult(shown) && shown!.scan.scanner === next.scan.scanner;
    previous = keep ? shown : null;
    report = next;
  }

  const read = async () => normalizeReport(await get<unknown>('vulnerabilities'));

  /** The report as it is now, or an error that says that nothing was started. */
  async function readBeforeScan(): Promise<VulnReport> {
    try {
      return await read();
    } catch (e) {
      const error = `No scan was started, because the current settings could not be read: ${errorText(e)}`;
      throw new ApiError(e instanceof ApiError ? e.status : 0, { error });
    }
  }

  /** The message names what a scan sends and replaces, so another scanner or message needs another press of Scan. */
  const differs = (next: VulnReport, seen: VulnReport | null) =>
    next.scan.scanner !== seen?.scan.scanner || next.scan.message !== seen.scan.message;

  function showChange(next: VulnReport) {
    setReport(next);
    notice = announcement =
      'No scan was started: the application was restarted, its scan settings were changed, or another scan ended. ' +
      `The page now shows the current state.${next.scanningEnabled ? ' Press the button again to scan.' : ''}`;
  }

  function showResult(next: VulnReport) {
    setReport(next, true);
    announcement = next.scan.status === 'ERROR' ? '' : next.scan.message; // a failure is an alert already
  }

  /** Waits for a scan that another page or client started; the report is the only sign of its end. */
  async function follow(seen: VulnReport) {
    const begin = Date.now();
    while (!left) {
      await new Promise((resolve) => (wait = setTimeout(resolve, FOLLOW_EVERY_MS)));
      const next = await read();
      if (next.scan.scannedAt !== null && next.scan.scannedAt !== seen.scan.scannedAt) return showResult(next);
      if (differs(next, seen)) return showChange(next); // restarted: that scan has no result
      if (Date.now() - begin > FOLLOW_MINUTES * 60_000) {
        const error = `The scan that was already running did not end within ${FOLLOW_MINUTES} minutes.`;
        throw new ApiError(0, { error });
      }
    }
  }

  async function scan() {
    announcement = '';
    notice = '';
    requestFailed = false;
    step = 'reading';
    elapsed = 0;
    try {
      const now = await readBeforeScan();
      if (left) return;
      if (differs(now, report)) return showChange(now);
      setReport(now, true);
      const begin = Date.now();
      clock = setInterval(() => (elapsed = Math.floor((Date.now() - begin) / 1000)), 1000);
      step = 'scanning';
      announcement = `Scanning ${now.total} packages with ${scanner}.`;
      try {
        showResult(normalizeReport(await post<unknown>('vulnerabilities/scan')));
      } catch (e) {
        // every advisor shares the server's lock: only a scan of the dependencies ends with a report for this page
        if (!(e instanceof ApiError && e.status === 409 && field(e.body, 'activeOperation') === 'vulnerabilities-scan')) throw e;
        step = 'following';
        announcement = FOLLOWING;
        await follow(now);
      }
    } catch (e) {
      requestFailed = !(e instanceof ApiError && e.status === 409); // busy: the panel keeps showing the report
      announcement = '';
      throw e;
    } finally {
      clearInterval(clock);
    }
  }

  async function load() {
    try {
      setReport(await read());
      loadError = null;
    } catch (e) {
      loadError = errorText(e);
    }
  }

  const tone = (severity: string) =>
    severity === 'CRITICAL' || severity === 'HIGH' ? 'danger' : severity === 'MEDIUM' ? 'warn' : 'muted';
  const cvssTooltip = (v: Vulnerability) => {
    if (typeof v?.score !== 'number' || !Number.isFinite(v.score) || typeof v.cvssVersion !== 'string' || !v.cvssVersion) return undefined;
    const versionLabel = `CVSS v${v.cvssVersion}`;
    const scoreSource = v.cvssVersion === '4.0' ? 'vector' : 'Base vector';
    return `Scored from ${versionLabel} ${scoreSource} (${v.score.toFixed(1)}).`;
  };

  async function openTriage(dep: Dependency, v: Vulnerability, event: MouseEvent) {
    if (triageDisabled || triageSaving || !hasFindingIdentity(dep, v)) return;
    const row = triageRow(dep, v);
    if (triageEditor?.row === row) {
      await closeTriage();
      return;
    }
    triageTrigger = event.currentTarget as HTMLButtonElement;
    triageEditor = {
      key: ruleId(dep, v), row, state: v.triage?.state === 'DISMISSED' ? '' : v.triage?.state ?? '',
      justification: v.triage?.justification ?? '', error: null,
    };
    await tick();
    document.getElementById(`triage-${encodeURIComponent(row)}`)?.querySelector('select')?.focus();
  }

  async function closeTriage() {
    triageEditor = null;
    await tick();
    if (triageTrigger?.isConnected) triageTrigger.focus();
    triageTrigger = null;
  }

  async function mutateTriage(method: 'POST' | 'DELETE') {
    const editor = triageEditor;
    if (!editor || triageSaving || triageDisabled) return;
    triageSaving = true;
    editor.error = null;
    notice = '';
    try {
      if (method === 'POST') {
        await post('vulnerabilities/triage', {
          key: editor.key, state: editor.state,
          justification: editor.state === 'NOT_AFFECTED' ? editor.justification : null,
        });
      } else {
        await del('vulnerabilities/triage', undefined, { key: editor.key });
      }
      setReport(await read());
      announcement = method === 'DELETE' ? 'Triage cleared; the finding is active.' : 'Triage saved.';
      if (!isResult(report)) {
        notice = announcement =
          'The decision was saved. The server no longer holds the result it was made on, because a newer scan failed or ' +
          'the application was restarted. Scan again to see it.';
      }
      triageSaving = false; // the trigger is disabled while saving, and a disabled button cannot take focus back
      await closeTriage();
    } catch (error) {
      editor.error = `${method === 'DELETE' ? 'Unable to clear triage' : 'Unable to save triage'}: ${errorText(error)}`;
    } finally {
      triageSaving = false;
    }
  }

  load();
</script>

<AdvisorPanel
  title="Dependencies"
  {panel}
  {report}
  {loadError}
  vulnerabilities
  onretry={load}
  scanDisabledReason={report && !report.scanningEnabled ? report.scan.message || NO_MESSAGE : null}
  scanReady={!!report?.scan.message}
  scanLabel={(phase) => (phase === 'scanning' ? 'Scanning…' : `${phase === 'results' || phase === 'failed' ? 'Scan again' : 'Scan'} with ${scanner}`)}
  onScan={scan}
>
  {#snippet before()}
    {#if notice}<p class="notice warn">{notice}</p>{/if}
  {/snippet}
  {#snippet status(phase)}
    {#if phase === 'scanning'}
      Scanning {report?.total ?? ''} packages with {scanner}…
    {:else if phase === 'results' && report}
      {report.scan.packagesScanned} packages scanned with {scanner} {scannedWhen(report.scan.scannedAt!)}
    {:else if report}
      {report.total} packages
    {/if}
  {/snippet}
  {#snippet children({ phase })}
    {#if phase === 'never-scanned' || phase === 'scanning'}
      <div class="empty">
        <p class="lead">{phase === 'scanning' ? 'Scanning…' : 'Not scanned yet'}</p>
        {#if phase === 'scanning' && step === 'reading'}
          <p class="muted">Reading the current settings…</p>
        {:else if phase === 'scanning'}
          {#if step === 'following'}<p>{FOLLOWING}</p>
          {:else if receivesPackages}<p class="muted">Sending the names and versions of {report?.total} packages to {scanner}…</p>{/if}
          {#if !receivesPackages}<p>Before this scan the server said: {report?.scan.message}</p>{/if}
          <p class="muted" role="timer">{step === 'following' ? 'Waiting' : 'Running'} for {elapsed} s.</p>
        {:else}
          {#if report?.scanningEnabled || actionReason}<p>{report?.scan.message || NO_MESSAGE}</p>{/if}
          {#if report?.scanningEnabled}
            <p class="muted">
              {#if receivesPackages}Scanning sends the names and versions of the {report.total} installed packages to {scanner}.{/if}
              Nothing leaves this machine until you press Scan.
            </p>
          {/if}
        {/if}
      </div>
      {@render inventory()}
    {:else if phase === 'failed'}
      <!-- The present target of an upload is in this text; the alert or the result below shows it otherwise. -->
      {#if (requestFailed && !(shown === report && isResult(report))) || !report?.scan.message}
        <p class="notice">{report?.scan.message || NO_MESSAGE}</p>
      {/if}
      {#if isResult(shown)}
        <h2>Previous result of {shown!.scan.scanner || 'the configured scanner'}, scanned {scannedWhen(shown!.scan.scannedAt!)}</h2>
        {@render result()}
      {:else}
        {@render inventory()}
      {/if}
    {:else if phase === 'results'}
      {@render result()}
    {/if}
  {/snippet}
</AdvisorPanel>

<p class="visually-hidden" role="status" aria-live="polite">{announcement}</p>

{#snippet result()}
  <section class="block summary">
    <p>
      {#if active === 0 && totalUnassessedCandidates === 0 && assessmentComplete}
        <span class="ok">{findings.length > 0 ? 'No open vulnerabilities' : 'No known vulnerabilities'}</span> in {shown!.scan.packagesScanned} packages.
      {:else if active === 0 || active === null}
        <span class="warn">Assessment incomplete</span> in {shown!.scan.packagesScanned} packages.
      {:else}
        <strong>{shown!.vulnerable}</strong> of {shown!.total} packages have {active} known
        {active === 1 ? 'vulnerability' : 'vulnerabilities'}.
        {#if !evidenceComplete}<span class="warn">Assessment incomplete</span>: there can be more.{/if}
      {/if}
    </p>
    <p>{shown!.scan.message || NO_MESSAGE}</p>
    {#if limitations.length > 0}
      <ul class="warn" aria-label="Limitations of this result">{#each limitations as limitation}<li>{limitation}</li>{/each}</ul>
    {/if}
    {#if totalUnassessedCandidates > 0}
      <p class="muted sm">
        Unassessed candidates: {totalUnassessedCandidates}. Query-returned advisory associations without assessed
        details. Not included in vulnerability counts.
      </p>
    {/if}
    {#if shown!.scan.packagesSkipped > 0}
      <p class="warn">{shown!.scan.packagesSkipped} packages were not scanned (package limit reached).</p>
    {/if}
  </section>
  <details class="vex-help"><summary>What is VEX?</summary><p>VEX (Vulnerability Exploitability eXchange) describes whether a known vulnerability affects a product and why.</p></details>
  {#if findings.length > 0}
    <table>
      <thead>
        <tr><th>Package</th><th>Advisory</th><th>Severity</th><th>Fix</th><th><span class="visually-hidden">Triage</span></th></tr>
      </thead>
      <tbody>
        {#each findings as { dep, v } (triageRow(dep, v))}
          {@const label = triageLabel(v)}
          {@const row = triageRow(dep, v)}
          {@const open = triageEditor?.row === row}
          {@const url = v.id ? advisoryUrl(v) : undefined}
          <tr class:dismissed={v.dismissed}>
            <td class="mono">{dep.packageName || 'Unknown package'} {dep.version || 'Unknown version'}</td>
            <td>
              {#if url}<a class="mono" href={url} target="_blank" rel="noreferrer">{v.id}</a>
              {:else if v.id}<span class="mono">{v.id}</span>
              {:else}<span class="muted">Advisory ID unavailable</span>{/if}
              {#if Array.isArray(v.aliases) && v.aliases.length}<span class="mono muted sm"> {v.aliases.join(', ')}</span>{/if}
              {#if v.summary}<span class="line muted">{v.summary}</span>{/if}
            </td>
            <td>
              <span class={v.dismissed ? 'muted' : tone(v.severity)} title={cvssTooltip(v)}>
                {v.severity}
                {#if typeof v.score === 'number' && Number.isFinite(v.score)}
                  <span class="muted"> · {v.score.toFixed(1)}</span>
                  {#if v.cvssVersion}<span class="tag muted"> · CVSS v{v.cvssVersion}</span>{/if}
                {/if}
              </span>
            </td>
            <td>
              {#if upgradeHint(dep.packageName, fixedVersions(v))}
                <code class="hint">{upgradeHint(dep.packageName, fixedVersions(v))}</code>
              {:else if !hasFixedVersionEvidence(v)}<span class="muted">Fix information unavailable</span>
              {:else if fixedVersions(v).length > 0}<span class="muted">No fix listed above your version</span>
              {:else}<span class="muted">No fixed version reported by {scannerShort}</span>{/if}
            </td>
            <td class="num">
              {#if label}<span class="tag {v.triage?.state === 'CONFIRMED' ? 'danger' : 'muted'}">{label}</span>{/if}
              <button
                type="button"
                aria-label="{label ? 'Edit triage' : 'Triage'} {v.id || 'advisory'} in {dep.packageName || 'unknown package'}"
                aria-expanded={open}
                aria-controls={open ? `triage-${encodeURIComponent(row)}` : undefined}
                disabled={triageSaving || triageDisabled || !hasFindingIdentity(dep, v)}
                title={triageReason ?? undefined}
                onclick={(event) => void openTriage(dep, v, event)}
              >{label ? 'Edit triage' : 'Triage'}</button>
            </td>
          </tr>
          {#if open && triageEditor}
            <tr>
              <td colspan="5">
                <form id="triage-{encodeURIComponent(row)}" aria-label="Vulnerability triage" onsubmit={(event) => { event.preventDefault(); void mutateTriage('POST'); }}>
                  {#if triageEditor.error}<p role="alert">{triageEditor.error}. Your draft is unchanged; try again.</p>{/if}
                  <label>Decision
                    <select required value={triageEditor.state} disabled={triageSaving || triageDisabled} onchange={(event) => { if (triageEditor) triageEditor.state = event.currentTarget.value; }}>
                      <option value="" disabled>Choose a decision</option>
                      <option value="NOT_AFFECTED">Not affected</option>
                      <option value="FALSE_POSITIVE">False positive</option>
                      <option value="ACCEPTED_RISK">Accepted risk</option>
                      <option value="CONFIRMED">Confirmed</option>
                    </select>
                  </label>
                  {#if triageEditor.state === 'NOT_AFFECTED'}
                    <label>VEX justification
                      <select required value={triageEditor.justification} disabled={triageSaving || triageDisabled} onchange={(event) => { if (triageEditor) triageEditor.justification = event.currentTarget.value; }}>
                        <option value="" disabled>Choose a justification</option>
                        <option value="code_not_present">Code not present (code_not_present)</option>
                        <option value="code_not_reachable">Code not reachable (code_not_reachable)</option>
                        <option value="requires_configuration">Requires configuration (requires_configuration)</option>
                        <option value="requires_dependency">Requires dependency (requires_dependency)</option>
                        <option value="requires_environment">Requires environment (requires_environment)</option>
                        <option value="protected_by_compiler">Protected by compiler (protected_by_compiler)</option>
                        <option value="protected_at_runtime">Protected at runtime (protected_at_runtime)</option>
                        <option value="protected_at_perimeter">Protected at perimeter (protected_at_perimeter)</option>
                        <option value="protected_by_mitigating_control">Protected by mitigating control (protected_by_mitigating_control)</option>
                      </select>
                    </label>
                    <details><summary>What is VEX?</summary><p>VEX (Vulnerability Exploitability eXchange) describes whether a known vulnerability affects a product and why.</p></details>
                  {/if}
                  <button type="submit" disabled={triageSaving || triageDisabled || !triageEditor.state || (triageEditor.state === 'NOT_AFFECTED' && !triageEditor.justification)}>Save decision</button>
                  {#if label}<button type="button" disabled={triageSaving || triageDisabled} onclick={() => void mutateTriage('DELETE')}>Clear triage</button>{/if}
                  <button type="button" disabled={triageSaving} onclick={() => void closeTriage()}>Cancel</button>
                </form>
              </td>
            </tr>
          {/if}
        {/each}
      </tbody>
    </table>
  {/if}
  <section class="block"><h2>Scanned packages</h2></section>
  {@render inventory(true)}
{/snippet}

{#snippet inventory(scanned = false)}
  {#if shown && shown.dependencies.length > 0}
    <section class="block">
      <h2>Licence evidence</h2>
      <p class="muted sm">Categories are informational, not legal advice. Evidence comes from installed distribution metadata and may be incomplete. Dependencies with multiple or incomplete entries can appear in more than one category. Other / unknown includes unrecognized licences and missing or unreadable installed distribution metadata.</p>
      <dl>{#each licenseCategories as category}<div><dt>{category.label}</dt><dd>{(shown.dependencies.filter((dep) => dependencyLicenseCategories(dep).has(category.value))).length}</dd></div>{/each}</dl>
    </section>
    <p><strong>Triage storage.</strong> Saved decisions are stored in the CycloneDX 1.6 VEX file <code>sharpit-vex.cdx.json</code> by default. Set <code>SHARPIT_VULNERABILITIES_VEX_FILE</code> to choose another path; commit the file to share these decisions.</p>
    <label>Filter runtime dependencies <input aria-label="Filter runtime dependencies" bind:value={search} /></label>
    <p class="muted sm">{visibleDependencies.length} of {shown.total} dependencies</p>
    <label>Filter by licence category
      <select aria-label="Filter by licence category" value={licenseFilter} onchange={(event) => (licenseFilter = event.currentTarget.value)}>
        <option value="ALL">Any licence category</option>
        {#each licenseCategories as category}<option value={category.value}>{category.label}</option>{/each}
      </select>
    </label>
    <table>
      <thead><tr><th>Package</th><th>Version</th><th>Licence</th>{#if scanned}<th>Result</th>{/if}</tr></thead>
      <tbody>
        {#each visibleDependencies as dep (JSON.stringify([dep.packageName, dep.version]))}
          {@const open = dep.vulnerabilityCount}
          <tr>
            <td class="mono">{dep.packageName}</td><td class="mono">{dep.version}</td>
            <td>
              {#if licenseEntries(dep).length}
                {#each licenseEntries(dep) as entry}<div><span title={licenseSourceDetail(entry.source)}>{entry.value}</span>{#if entry.spdxId && entry.spdxId !== entry.value} ({entry.spdxId}){/if}<div class="muted sm">{licenseCategory(entry.category)} · <span title={licenseSourceDetail(entry.source)}>{entry.source || 'Source unavailable'}</span></div></div>{/each}
              {:else}<span class="muted">Unknown</span>{/if}
              {#if dep.license?.incomplete}<div class="muted sm">Evidence incomplete</div>{/if}
            </td>
            {#if scanned}
              {@const risk = dependencyRisk(dep, shown.scan.status)}
              {@const candidates = unassessedIds(dep)}
              {@const candidateCount = unassessedCount(dep)}
              <td class={open ? tone(dep.highestSeverity) : 'muted'}>
                {#if open}
                  {open} known {open === 1 ? 'vulnerability' : 'vulnerabilities'}
                {:else if risk === 'Not assessed'}
                  Not assessed
                {:else if dep.highestSeverity === 'NONE' && dep.assessment?.queryComplete === true && dep.assessment.detailAssessmentComplete === true && Array.isArray(dep.vulnerabilities) && dep.vulnerabilities.every((v) => v?.dismissed === true)}
                  {nothingOpen(dep)}
                {:else}
                  Not assessed
                {/if}
                {#if candidateCount > 0}
                  <div class="sm unassessed-candidates">
                    <span class="tag muted">Unassessed candidates: {candidateCount}</span>
                    <span class="line muted">
                      {scannerShort} returned these IDs, but their details were not assessed. Not counted as vulnerabilities.
                    </span>
                    {#if candidates.length > 0}
                      <span class="mono sm">{candidates.join(', ')}</span>
                    {/if}
                    {#if candidates.length < candidateCount}
                      <span class="line muted">{candidates.length} of {candidateCount} candidate IDs shown.</span>
                    {/if}
                  </div>
                {/if}
              </td>
            {/if}
          </tr>
        {/each}
      </tbody>
    </table>
  {/if}
{/snippet}

<style>
  .summary p { margin: 0; padding: var(--s3) var(--s4) 0; }
  .summary p:last-child, .summary ul:last-child { padding-bottom: var(--s3); }
  .summary ul { margin: 0; padding: var(--s1) var(--s4) 0 var(--s6); }
  tr.dismissed td { color: var(--muted); }
  tr.dismissed .mono { text-decoration: line-through; }
  .line { display: block; }
  .vex-help { padding: var(--s2) var(--s4); }
  .hint { user-select: all; white-space: nowrap; } /* one click selects the whole command */
</style>
