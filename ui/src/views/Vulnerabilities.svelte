<script lang="ts">
  import { tick } from 'svelte';
  import AdvisorPanel from '../components/AdvisorPanel.svelte';
  import { del, errorText, get, post } from '../lib/api';
  import { scannedWhen, upgradeHint } from '../lib/format';
  import { panelActionReason } from '../lib/panelState';
  import { dependencyRisk } from '../lib/score';
  import type { Dependency, DependencyLicenseEntry, Panel, Vulnerability, VulnReport } from '../lib/types';

  let { panel }: { panel: Panel } = $props();

  const actionReason = $derived(panelActionReason(panel));

  let report = $state<VulnReport | null>(null);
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
  const visibleDependencies = $derived((report?.dependencies ?? []).filter((dep) => {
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
        scanner: typeof scan.scanner === 'string' ? scan.scanner : 'Unknown',
        status,
        message: typeof scan.message === 'string' ? scan.message : 'Scan status is unavailable.',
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
    (report?.dependencies ?? [])
      .flatMap((dep) => (Array.isArray(dep?.vulnerabilities) ? dep.vulnerabilities : []).filter(Boolean).map((v) => ({ dep, v })))
      .sort((a, b) => Number(a.v.dismissed) - Number(b.v.dismissed) || rank(a.v.severity) - rank(b.v.severity) || compareText(a.v.id, b.v.id)),
  );
  const active = $derived(typeof report?.scan?.vulnerabilitiesFound === 'number' ? report.scan.vulnerabilitiesFound : null);
  const unassessedCount = (dep: Dependency) => dep.assessment?.unassessedAdvisoryCount ?? 0;
  const fixedVersions = (v: Vulnerability) => Array.isArray(v?.fixedVersions) ? v.fixedVersions : [];
  const hasFixedVersionEvidence = (v: Vulnerability) => Array.isArray(v?.fixedVersions);
  const hasFindingIdentity = (dep: Dependency, v: Vulnerability) =>
    typeof dep?.packageName === 'string' && !!dep.packageName && typeof v?.id === 'string' && !!v.id;
  const totalUnassessedCandidates = $derived(
    (report?.dependencies ?? []).reduce((sum, dep) => sum + unassessedCount(dep), 0),
  );
  const assessmentComplete = $derived(
    report?.scan?.status === 'SCANNED' && report.scan.packagesSkipped === 0 && typeof report.scan.packagesScanned === 'number' &&
      report.scan.vulnerabilitiesFound === 0 && typeof report.total === 'number' && typeof report.vulnerable === 'number' &&
      report.evidence?.usable === true && report.evidence.coverageComplete === true && Array.isArray(report.evidence.limitations) &&
      report.evidence.limitations.length === 0 && report.coverage?.status === 'COMPLETE' && Array.isArray(report.dependencies) &&
      report.total === report.dependencies.length && report.severityCounts.length > 0 &&
      report.dependencies.every((dep) => typeof dep.vulnerabilityCount === 'number' && typeof dep.highestSeverity === 'string' &&
        Array.isArray(dep.vulnerabilities) && dep.vulnerabilities.every((v) => typeof v?.id === 'string' && !!v.id &&
          typeof v.severity === 'string' && typeof v.dismissed === 'boolean') &&
        dep.assessment?.queryComplete === true && dep.assessment?.detailAssessmentComplete === true &&
        Array.isArray(dep.assessment.unassessedAdvisoryIds) && typeof dep.assessment.unassessedAdvisoryCount === 'number' &&
        unassessedCount(dep) === 0),
  );

  // sharpit's rule id (dismissals.py): `<vulnId>::pypi:<name>`
  const ruleId = (dep: Dependency, v: Vulnerability) => `${v.id}::pypi:${dep.packageName}`;
  const triageRow = (dep: Dependency, v: Vulnerability) => `${ruleId(dep, v)}::${dep.version}`;
  const triageLabel = (state: string) => ({
    NOT_AFFECTED: 'Not affected', FALSE_POSITIVE: 'False positive', ACCEPTED_RISK: 'Accepted risk',
    CONFIRMED: 'Confirmed', DISMISSED: 'Dismissed',
  }[state] ?? state);
  const unassessedIds = (dep: Dependency) => dep.assessment?.unassessedAdvisoryIds ?? [];
  const licenseSourceDetail = (source: string) => ({
    'License-Expression': 'Declared in installed distribution metadata under License-Expression.',
    License: 'Declared in installed distribution metadata under License.',
    'License ::': 'Declared in installed distribution metadata under a License :: classifier.',
  }[source] ?? 'Further source details are unavailable.');
  const path = (rule: string) => `dismissed-rules/${encodeURIComponent(rule)}`;

  async function load() {
    try {
      report = normalizeReport(await get<unknown>('vulnerabilities'));
      loadError = null;
    } catch (e) {
      loadError = errorText(e);
    }
  }
  const reload = async () => void (report = normalizeReport(await get<unknown>('vulnerabilities'))); // a failed reload keeps the old report

  const tone = (severity: string) =>
    severity === 'CRITICAL' || severity === 'HIGH' ? 'danger' : severity === 'MEDIUM' ? 'warn' : 'muted';
  const cvssTooltip = (v: Vulnerability) => {
    if (typeof v?.score !== 'number' || !Number.isFinite(v.score) || typeof v.cvssVersion !== 'string' || !v.cvssVersion) return undefined;
    const versionLabel = `CVSS v${v.cvssVersion}`;
    const scoreSource = v.cvssVersion === '4.0' ? 'vector' : 'Base vector';
    return `Scored from ${versionLabel} ${scoreSource} (${v.score.toFixed(1)}).`;
  };

  async function openTriage(dep: Dependency, v: Vulnerability, event: MouseEvent) {
    if (panel.readOnly || triageSaving || !hasFindingIdentity(dep, v)) return;
    const row = triageRow(dep, v);
    if (triageEditor?.row === row) {
      triageEditor = null;
      await tick();
      if (triageTrigger?.isConnected) triageTrigger.focus();
      triageTrigger = null;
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
    if (!editor || triageSaving || panel.readOnly) return;
    triageSaving = true;
    editor.error = null;
    try {
      if (method === 'POST') {
        await post('vulnerabilities/triage', {
          key: editor.key, state: editor.state,
          justification: editor.state === 'NOT_AFFECTED' ? editor.justification : null,
        });
      } else {
        await del('vulnerabilities/triage', undefined, { key: editor.key });
      }
      report = normalizeReport(await get<unknown>('vulnerabilities'));
      announcement = method === 'DELETE' ? 'Triage cleared; the finding is active.' : 'Triage saved.';
      await closeTriage();
    } catch (error) {
      editor.error = `${method === 'DELETE' ? 'Unable to clear triage' : 'Unable to save triage'}: ${errorText(error)}`;
    } finally {
      triageSaving = false;
    }
  }

  load();
</script>

{#if announcement}<p class="visually-hidden" role="status" aria-live="polite">{announcement}</p>{/if}

<AdvisorPanel
  title="Dependencies"
  {panel}
  {report}
  {loadError}
  vulnerabilities
  onretry={load}
  scanDisabledReason={report && !report.scanningEnabled ? report.scan.message : null}
  scanLabel={(phase) => (phase === 'scanning' ? 'Scanning…' : phase === 'results' || phase === 'failed' ? 'Scan again' : 'Scan with OSV.dev')}
  onScan={async () => void (report = normalizeReport(await post<unknown>('vulnerabilities/scan')))}
  onDismiss={async (rule) => { await post(path(rule)); await reload(); }}
  onRestore={async (rule) => { await del(path(rule)); await reload(); }}
>
  {#snippet status(phase)}
    {#if phase === 'scanning'}
      Scanning {report?.total ?? ''} packages with OSV.dev…
    {:else if phase === 'results' && report}
      {report.scan.packagesScanned} packages scanned {scannedWhen(report.scan.scannedAt!)}
    {:else if report}
      {report.total} packages
    {/if}
  {/snippet}
  {#snippet children({ phase, pending, toggle })}
    {#if phase === 'never-scanned' || phase === 'scanning'}
      <div class="empty">
        <p class="lead">{phase === 'scanning' ? 'Scanning…' : 'Not scanned yet'}</p>
        <p class="muted">
          {#if phase === 'scanning'}
            Sending the names and versions of {report?.total} packages to OSV.dev…
          {:else}
            Scanning sends the names and versions of the {report?.total} installed packages to OSV.dev. Nothing leaves this
            machine until you press Scan.
          {/if}
        </p>
      </div>
      {@render inventory()}
    {:else if phase === 'failed'}
      <p class="notice muted">Check the network connection to api.osv.dev, then scan again.</p>
      {@render inventory()}
    {:else if phase === 'results' && report}
      <section class="block summary">
        <p>
          {#if active === 0 && totalUnassessedCandidates === 0 && assessmentComplete}
            <span class="ok">No known vulnerabilities</span> in {report.scan.packagesScanned} packages.
          {:else if active === 0 || active === null}
            <span class="warn">Assessment incomplete</span> in {report.scan.packagesScanned} packages.
          {:else}
            <strong>{report.vulnerable}</strong> of {report.total} packages have {active} known
            {active === 1 ? 'vulnerability' : 'vulnerabilities'}.
          {/if}
        </p>
        {#if totalUnassessedCandidates > 0}
          <p class="muted sm">
            Unassessed candidates: {totalUnassessedCandidates}. Query-returned advisory associations without assessed
            details. Not included in vulnerability counts.
          </p>
        {/if}
        {#if report.scan.packagesSkipped > 0}
          <p class="warn">{report.scan.packagesSkipped} packages were not scanned (package limit reached).</p>
        {/if}
        {#if report.scan.status === 'PARTIAL'}<p class="warn">{report.scan.message}</p>{/if}
      </section>
      <details class="vex-help"><summary>What is VEX?</summary><p>VEX (Vulnerability Exploitability eXchange) describes whether a known vulnerability affects a product and why.</p></details>
      {#if findings.length > 0}
        <table>
          <thead>
            <tr><th>Package</th><th>Advisory</th><th>Severity</th><th>Fix</th><th><span class="visually-hidden">Action</span></th></tr>
          </thead>
          <tbody>
            {#each findings as { dep, v } (triageRow(dep, v))}
              <tr class:dismissed={v.dismissed}>
                <td class="mono">{dep.packageName || 'Unknown package'} {dep.version || 'Unknown version'}</td>
                <td>
                  {#if typeof v.id === 'string' && v.id}<a class="mono" href="https://osv.dev/vulnerability/{encodeURIComponent(v.id)}" target="_blank" rel="noreferrer">{v.id}</a>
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
                  {#if v.dismissed}<span class="tag muted">dismissed</span>{/if}
                </td>
                <td>
                  {#if upgradeHint(dep.packageName, fixedVersions(v))}
                    <code class="hint">{upgradeHint(dep.packageName, fixedVersions(v))}</code>
                  {:else if !hasFixedVersionEvidence(v)}<span class="muted">Fix information unavailable</span>
                  {:else if fixedVersions(v).length > 0}<span class="muted">No fix listed above your version</span>
                  {:else}<span class="muted">No fixed version yet</span>{/if}
                </td>
                <td class="num">
                  <button
                    onclick={() => toggle(ruleId(dep, v), v.dismissed)}
                    disabled={!!pending || !!actionReason || !hasFindingIdentity(dep, v)}
                    title={actionReason ?? undefined}
                    aria-label="{v.dismissed ? 'Restore' : 'Dismiss'} {v.id} in {dep.packageName}"
                  >
                    {v.dismissed ? 'Restore' : 'Dismiss'}
                  </button>
                </td>
              </tr>
              <tr>
                <td colspan="5">
                  {#if v.triage}<span class="tag muted">{triageLabel(v.triage.state)}</span>{/if}
                  <button type="button" aria-label="{v.triage ? 'Edit triage' : 'Triage'} {v.id || 'advisory'} in {dep.packageName || 'unknown package'}" disabled={triageSaving || panel.readOnly || !!actionReason || !hasFindingIdentity(dep, v)} title={actionReason ?? undefined} onclick={(event) => void openTriage(dep, v, event)}>
                    {v.triage ? 'Edit triage' : 'Triage'}
                  </button>
                  {#if triageEditor?.row === triageRow(dep, v)}
                    <form id="triage-{encodeURIComponent(triageRow(dep, v))}" aria-label="Vulnerability triage" onsubmit={(event) => { event.preventDefault(); void mutateTriage('POST'); }}>
                      {#if triageEditor.error}<p role="alert">{triageEditor.error}. Your draft is unchanged; try again.</p>{/if}
                      <label>Decision
                        <select required value={triageEditor.state} disabled={triageSaving || panel.readOnly} onchange={(event) => { if (triageEditor) triageEditor.state = event.currentTarget.value; }}>
                          <option value="" disabled>Choose a decision</option>
                          <option value="NOT_AFFECTED">Not affected</option>
                          <option value="FALSE_POSITIVE">False positive</option>
                          <option value="ACCEPTED_RISK">Accepted risk</option>
                          <option value="CONFIRMED">Confirmed</option>
                        </select>
                      </label>
                      {#if triageEditor.state === 'NOT_AFFECTED'}
                        <label>VEX justification
                          <select required value={triageEditor.justification} disabled={triageSaving || panel.readOnly} onchange={(event) => { if (triageEditor) triageEditor.justification = event.currentTarget.value; }}>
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
                      <button type="submit" disabled={triageSaving || panel.readOnly || !triageEditor.state || (triageEditor.state === 'NOT_AFFECTED' && !triageEditor.justification)}>Save decision</button>
                      {#if v.triage}<button type="button" disabled={triageSaving || panel.readOnly} onclick={() => void mutateTriage('DELETE')}>Clear triage</button>{/if}
                      <button type="button" disabled={triageSaving} onclick={() => void closeTriage()}>Cancel</button>
                    </form>
                  {/if}
                </td>
              </tr>
            {/each}
          </tbody>
        </table>
      {/if}
      <section class="block"><h2>Scanned packages</h2></section>
      {@render inventory(true)}
    {/if}
  {/snippet}
</AdvisorPanel>

{#snippet inventory(scanned = false)}
  {#if report && Array.isArray(report.dependencies) && report.dependencies.length > 0}
    <section class="block">
      <h2>Licence evidence</h2>
      <p class="muted sm">Categories are informational, not legal advice. Evidence comes from installed distribution metadata and may be incomplete. Dependencies with multiple or incomplete entries can appear in more than one category. Other / unknown includes unrecognized licences and missing or unreadable installed distribution metadata.</p>
      <dl>{#each licenseCategories as category}<div><dt>{category.label}</dt><dd>{(report.dependencies.filter((dep) => dependencyLicenseCategories(dep).has(category.value))).length}</dd></div>{/each}</dl>
    </section>
    <p><strong>Triage storage.</strong> Saved decisions are stored in the CycloneDX 1.6 VEX file <code>sharpit-vex.cdx.json</code> by default. Set <code>SHARPIT_VULNERABILITIES_VEX_FILE</code> to choose another path; commit the file to share these decisions.</p>
    <label>Filter runtime dependencies <input aria-label="Filter runtime dependencies" bind:value={search} /></label>
    <p class="muted sm">{visibleDependencies.length} of {report.total} dependencies</p>
    <label>Filter by licence category
      <select aria-label="Filter by licence category" value={licenseFilter} onchange={(event) => (licenseFilter = event.currentTarget.value)}>
        <option value="ALL">Any licence category</option>
        {#each licenseCategories as category}<option value={category.value}>{category.label}</option>{/each}
      </select>
    </label>
    <table>
      <thead><tr><th>Package</th><th>Version</th><th>Licence</th>{#if scanned}<th>Result</th>{/if}</tr></thead>
      <tbody>
        {#each visibleDependencies as dep (dep.packageName + dep.version)}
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
              {@const risk = dependencyRisk(dep, report.scan.status)}
              {@const candidates = unassessedIds(dep)}
              {@const candidateCount = unassessedCount(dep)}
              <td class={open ? tone(dep.highestSeverity) : 'muted'}>
                {#if open}
                  {open} known {open === 1 ? 'vulnerability' : 'vulnerabilities'}
                {:else if risk === 'Not assessed'}
                  Not assessed
                {:else if dep.highestSeverity === 'NONE' && dep.assessment?.queryComplete === true && dep.assessment.detailAssessmentComplete === true && Array.isArray(dep.vulnerabilities) && dep.vulnerabilities.length === 0}
                  None found in the assessed evidence
                {:else}
                  Not assessed
                {/if}
                {#if candidateCount > 0}
                  <div class="sm unassessed-candidates">
                    <span class="tag muted">Unassessed candidates: {candidateCount}</span>
                    <span class="line muted">
                      OSV returned these IDs, but their details were not assessed. Not counted as vulnerabilities.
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
  .summary p:last-child { padding-bottom: var(--s3); }
  tr.dismissed td { color: var(--muted); }
  tr.dismissed .mono { text-decoration: line-through; }
  .line { display: block; }
  .vex-help { padding: var(--s2) var(--s4); }
  .hint { user-select: all; white-space: nowrap; } /* one click selects the whole command */
</style>
