<script lang="ts" module>
  export type Phase = 'loading' | 'load-failed' | 'never-scanned' | 'scanning' | 'failed' | 'results';
</script>

<script lang="ts">
  import { tick, type Snippet } from 'svelte';
  import { ApiError, errorText, field } from '../lib/api';
  import { matchesAdvisorRule } from '../lib/advisor';
  import { panelActionReason } from '../lib/panelState';
  import { advisorAssessment, dependencyEvidenceComplete, scoreBandTone } from '../lib/score';
  import { focusRegion, scrollable } from '../lib/scrollable';
  import type { AdvisorReport, AdvisorRule, Panel, ViolationsPage } from '../lib/types';
  import { advisorFindingsMarkdown, type ExportEntry } from '../lib/advisorExport';
  import AiExportPreview from './AiExportPreview.svelte';

  /**
   * The shared advisor layout (spec 8): scan button with busy and failed states, score ring, severity counts, and a rule
   * list with samples, paged violations and dismiss/restore. A view whose findings are not rules (Vulnerabilities)
   * renders its own body through `children` and reuses the rest.
   */
  let {
    title, panel = null, report, loadError = null, onScan, onDismiss, onRestore, onDismissFinding, loadViolations,
    scanDisabledReason = null, scanReady = true, vulnerabilities = false, loadDismissed, scanLabel, status, onretry, children, before, after,
  }: {
    title: string;
    panel?: Panel | Partial<Panel> | null;
    report: AdvisorReport | null;
    loadError?: string | null;
    /** Runs the scan and stores the new report; a thrown 409 shows as busy, anything else as a failed scan. */
    onScan: () => Promise<void>;
    /** Dismiss or restore and reload the report; a throw keeps the old report and shows the action error. */
    onDismiss?: (ruleId: string) => Promise<void>;
    onRestore?: (ruleId: string) => Promise<void>;
    /** Dismiss one finding by its fingerprint and reload the report; offered on a violation row that has one. */
    onDismissFinding?: (fingerprint: string) => Promise<void>;
    loadViolations?: (ruleId: string, offset: number) => Promise<ViolationsPage>;
    /** The dismissed ids; read when a drawer opens so its rows remember earlier dismissals. */
    loadDismissed?: () => Promise<string[]>;
    /** Disables Scan only (e.g. scanning switched off by configuration). */
    scanDisabledReason?: string | null;
    /** False while the page does not yet show what a scan does: Scan stays disabled, without a reason of its own. */
    scanReady?: boolean;
    onretry?: () => void | Promise<unknown>;
    vulnerabilities?: boolean;
    scanLabel?: (phase: Phase) => string;
    status?: Snippet<[Phase]>;
    before?: Snippet;
    after?: Snippet;
    children?: Snippet<[{ phase: Phase; pending: string | null; toggle: (ruleId: string, dismissed: boolean) => void }]>;
  } = $props();

  let scanning = $state(false);
  /** The 409 body's own text, shown next to the Scan button. */
  let busy = $state<string | null>(null);
  let scanError = $state<string | null>(null);
  let actionError = $state<string | null>(null);
  let pending = $state<string | null>(null);
  let retrying = $state(false);
  let search = $state('');
  let severity = $state('');
  let scanButton = $state<HTMLButtonElement>();
  const uid = $props.id();

  async function retry(event: MouseEvent) {
    if (!onretry || retrying) return;
    retrying = true;
    focusRegion(event);
    try {
      await onretry();
    } finally {
      retrying = false;
    }
  }

  const why = $derived(panel ? panelActionReason(panel) : null);
  const phase: Phase = $derived(
    scanning
      ? 'scanning'
      : scanError || report?.scan.status === 'ERROR'
        ? 'failed'
        : loadError
          ? 'load-failed'
          : !report
            ? 'loading'
            : report.scan.scannedAt === null
              ? 'never-scanned'
              : 'results',
  );
  const scanBlocked = $derived(why ?? scanDisabledReason);
  const assessment = $derived(report ? advisorAssessment(report, { vulnerabilities }) : null);
  const incomplete = $derived(
    vulnerabilities && !!report?.evidence && !dependencyEvidenceComplete(report) && (assessment?.incomplete || assessment?.score != null));
  // the green of a full score means "scan clean" (DESIGN.md), which an incomplete dependency scan cannot say
  const scoreTone = $derived.by(() => {
    const band = scoreBandTone(assessment?.score);
    return incomplete && band === 'ok' ? 'warn' : band;
  });
  const allRules = $derived(report?.results ?? []);
  const activeRules = $derived(allRules.filter((r) => !r.dismissed));
  const dismissedRules = $derived(allRules.filter((r) => r.dismissed));
  const rowEvidence = (r: AdvisorRule) => (openRule === r.id ? violations : undefined);
  const matchingActive = $derived(activeRules.filter((r) => matchesAdvisorRule(r, search, severity, rowEvidence(r))));
  const exportable = $derived(matchingActive.filter((r) => r.violationCount > 0));
  const activeFindingsCount = $derived(matchingActive.reduce((sum, r) => sum + r.violationCount, 0));
  const label = $derived(
    scanLabel?.(phase) ?? (phase === 'scanning' ? 'Scanning…' : phase === 'results' || phase === 'failed' ? 'Scan again' : 'Scan'),
  );

  async function scan(event: MouseEvent) {
    // the second click of a double click must not confirm a text that the first one brought to the page
    if (event.detail > 1 || scanning || scanBlocked || !scanReady) return;
    const focused = document.activeElement === scanButton;
    scanning = true;
    closeViolations(); // the open rule's rows belong to the old scan
    preview = null;
    busy = null;
    scanError = null;
    try {
      await onScan();
    } catch (e) {
      if (e instanceof ApiError && e.status === 409) busy = field(e.body, 'message') ?? field(e.body, 'error') ?? 'Another scan is running.';
      else scanError = errorText(e);
    } finally {
      scanning = false;
      await tick();
      // a browser drops the focus of a button that is disabled; it goes back unless the user moved on
      if (focused && document.activeElement === document.body) scanButton?.focus();
    }
  }

  async function toggle(ruleId: string, dismissed: boolean) {
    const handler = dismissed ? onRestore : onDismiss;
    if (pending || why || !handler) return;
    pending = ruleId;
    actionError = null;
    try {
      await handler(ruleId);
    } catch (e) {
      actionError = `${dismissed ? 'Restore' : 'Dismiss'} failed: ${errorText(e)}`;
    } finally {
      pending = null;
    }
  }

  // "View violations": one rule open at a time, pages appended
  let openRule = $state<string | null>(null);
  let violations = $state<string[]>([]);
  let fingerprints = $state<(string | null)[]>([]); // parallel to `violations`
  let dismissedFindings = $state<string[]>([]);
  let hasMore = $state(false);
  let violationError = $state<string | null>(null);
  let paging = $state(false);
  let lastPage = $state<ViolationsPage | null>(null);
  let seq = 0; // a page whose request is no longer the latest (closed, reopened, rescanned) is dropped
  async function more(ruleId: string, offset: number) {
    if (!loadViolations || paging) return;
    const mine = seq;
    violationError = null;
    paging = true;
    try {
      const page = await loadViolations(ruleId, offset);
      if (mine !== seq) return;
      // Appended rows keep the first page's scan: a later scan's rows mixed into them must still read as stale.
      lastPage = offset ? { ...page, scanId: lastPage?.scanId } : page;
      violations = [...violations, ...page.violations];
      const added = page.violations.map((_, i) => page.fingerprints?.[i] ?? null);
      fingerprints = [...fingerprints, ...added];
      if (loadDismissed && added.some(Boolean)) {
        const known = new Set(await loadDismissed().catch(() => [] as string[]));
        if (mine !== seq) return;
        dismissedFindings = [...dismissedFindings, ...added.filter((f): f is string => !!f && known.has(f) && !dismissedFindings.includes(f))];
      }
      hasMore = page.page.hasMore;
    } catch (e) {
      if (mine === seq) violationError = errorText(e);
    } finally {
      if (mine === seq) paging = false;
    }
  }
  function closeViolations() {
    seq++;
    openRule = null;
    violations = [];
    fingerprints = [];
    dismissedFindings = [];
    hasMore = false;
    paging = false;
    lastPage = null;
    violationError = null;
  }
  function view(ruleId: string) {
    const opening = openRule !== ruleId;
    closeViolations();
    if (opening) {
      openRule = ruleId;
      void more(ruleId, 0);
    }
  }

  async function dismissFinding(fingerprint: string) {
    if (!onDismissFinding || pending || why) return;
    pending = fingerprint;
    actionError = null;
    try {
      await onDismissFinding(fingerprint);
      dismissedFindings = [...dismissedFindings, fingerprint];
    } catch (e) {
      actionError = `Dismiss failed: ${errorText(e)}`;
    } finally {
      pending = null;
    }
  }

  async function restoreFinding(fingerprint: string) {
    if (!onRestore || pending || why) return;
    pending = fingerprint;
    actionError = null;
    try {
      await onRestore(fingerprint);
      dismissedFindings = dismissedFindings.filter((f) => f !== fingerprint);
    } catch (e) {
      actionError = `Restore failed: ${errorText(e)}`;
    } finally {
      pending = null;
    }
  }

  // "Copy for AI" (BootUI AdvisorRuleResults.showExport): a snapshot of the rules and the rows already on screen.
  let preview = $state<{ markdown: string; omissions: string[] } | null>(null);
  let returnFocus: HTMLElement | null = null;

  function exportEntry(r: AdvisorRule): ExportEntry {
    const open = openRule === r.id;
    const state = { rule: r, expanded: open, error: open ? violationError : null, loading: open && paging };
    if (!open || !lastPage) return { ...state, rows: r.sampleViolations.map((text) => ({ text })), page: null };
    const dismissed = (fingerprint: string | null | undefined) => !!fingerprint && dismissedFindings.includes(fingerprint);
    const rows = violations.map((text, i) => ({ text, dismissed: dismissed(fingerprints[i]) }));
    const page = { ...lastPage, page: { ...lastPage.page, offset: 0, returned: violations.length } };
    return { ...state, rows, page, stale: lastPage.scanId !== report?.violationDetails?.scanId };
  }
  function showExport(rules: AdvisorRule[], event: Event) {
    returnFocus = event.currentTarget as HTMLElement;
    const panelError = actionError ?? busy ?? scanError ?? loadError;
    const matching = { matchingRules: matchingActive.length, availableRules: activeRules.length };
    preview = advisorFindingsMarkdown(report, rules.map(exportEntry), {
      panel: title, search, severity, ...matching, scanInProgress: scanning, panelError,
    });
  }
  // BootUI closePreview: back to the button that opened it, else (gone or disabled) to the search field.
  function closeExport() {
    preview = null;
    if (returnFocus?.isConnected && !returnFocus.matches(':disabled')) returnFocus.focus();
    else document.getElementById(`${uid}-search`)?.focus();
  }

  const tone = (severity: string) =>
    severity === 'CRITICAL' || severity === 'HIGH' ? 'danger' : severity === 'MEDIUM' ? 'warn' : 'muted';
</script>

<div class="panel" data-phase={phase}>
  <header class="panel-head">
    <h1>{title}</h1>
    <!-- the Dependencies page announces its scans itself, once -->
    <span class="grow muted" aria-live={vulnerabilities ? undefined : 'polite'}>{@render status?.(phase)}</span>
    {#if busy}<span class="warn" role="status">{busy}</span>{/if}
    <button class="primary" bind:this={scanButton} onclick={scan} disabled={scanning || !!scanBlocked || !scanReady} aria-busy={scanning}>{label}</button>
  </header>

  <div class="panel-body" use:scrollable role="region" aria-label={title}>
    {#if scanBlocked}<p class="notice warn">{scanBlocked}</p>{/if}
    {#if actionError}<p class="notice danger" role="alert">{actionError}</p>{/if}

    {#if phase === 'loading'}
      <table aria-hidden="true"><tbody>{#each { length: 6 } as _}<tr class="skeleton"><td></td><td></td></tr>{/each}</tbody></table>
    {:else if phase === 'load-failed'}
      <div class="empty" role="alert"><p class="lead danger">Could not load {title}</p><p>{loadError}</p>{#if onretry}<button disabled={retrying} aria-busy={retrying || undefined} onclick={retry}>Retry</button>{/if}</div>
    {:else}
      {#if phase === 'failed'}
        <div class="empty" role="alert">
          <p class="lead danger">Scan failed</p>
          <p>{scanError ?? report?.scan.message}</p>
        </div>
      {:else if phase === 'results' && report && assessment}
        <section class="block score" aria-label="Score">
          <svg viewBox="0 0 36 36" aria-hidden="true" class={scoreTone}>
            <circle cx="18" cy="18" r="15.5" pathLength="100" class="track" />
            {#if assessment.score !== null}
              <circle cx="18" cy="18" r="15.5" pathLength="100" class="arc" stroke-dasharray="{assessment.score} 100" />
            {/if}
          </svg>
          <div>
            <p>
              <strong class="value" data-score={assessment.score ?? ''}>{assessment.score ?? '—'}</strong>
              <span class="muted">{assessment.score === null ? assessment.label : 'of 100'}</span>
            </p>
            {#if incomplete || assessment.reason}
              <p class="sm muted">{incomplete ? 'The evidence of this scan is incomplete; see below.' : assessment.reason}</p>
            {/if}
            <p class="counts">
              {#each report.severityCounts as c (c.severity)}
                <span class="tag {c.count ? tone(c.severity) : 'muted'}">{c.severity} {c.count}</span>
              {/each}
            </p>
          </div>
        </section>
      {/if}

      {@render before?.()}
      {#if children}
        {@render children({ phase, pending, toggle })}
      {:else if phase === 'never-scanned' || phase === 'scanning'}
        <div class="empty">
          <p class="lead">{phase === 'scanning' ? 'Scanning…' : 'Not scanned yet'}</p>
          <p class="muted">{report?.scan.message}</p>
        </div>
      {:else if phase === 'results' && report}
        <div class="filters">
          <div class="filter-row">
            <div class="filter-search">
              <label class="sm" for="{uid}-search">Search rules and loaded evidence</label>
              <input id="{uid}-search" type="search" bind:value={search} autocomplete="off" spellcheck="false" />
            </div>
            <div class="filter-severity">
              <label class="sm" for="{uid}-severity">Severity</label>
              <select id="{uid}-severity" bind:value={severity}>
                <option value="">All severities</option>
                {#each ['CRITICAL', 'HIGH', 'MEDIUM', 'LOW', 'INFO'] as level}<option>{level}</option>{/each}
              </select>
            </div>
            <button disabled={exportable.length === 0} onclick={(e) => showExport(exportable, e)}>Copy visible findings</button>
          </div>
          <p class="sm muted filter-note">
            {matchingActive.length} of {activeRules.length} active rules match · {activeFindingsCount} active findings.
            Search covers rule text and loaded samples/current pages only, not unloaded violations. Filters select rules,
            not individual occurrences. Copy includes these rules and their cached samples or current loaded page.
          </p>
        </div>
        {#if preview}
          {#key preview}<AiExportPreview markdown={preview.markdown} omissions={preview.omissions} onclose={closeExport} />{/key}
        {/if}
        {#if activeRules.length === 0}
          <div class="empty"><p class="lead ok">No active findings</p><p class="muted">{report.scan.message}</p></div>
        {:else if matchingActive.length === 0}
          <p class="empty sm">No rules match these filters.</p>
        {/if}
        {#each matchingActive as r (r.id)}
          {@render rule(r)}
        {/each}
        {#if dismissedRules.length > 0}
          <section aria-label="Dismissed rules">
            <p class="sm muted dismissed-head">Dismissed rules ({dismissedRules.length}) — not counted in score</p>
            {#each dismissedRules as r (r.id)}
              {@render rule(r)}
            {/each}
          </section>
        {/if}
      {/if}
    {/if}
    {@render after?.()}
  </div>
</div>

{#snippet rule(r: AdvisorRule)}
  <article class="rule" class:dismissed={r.dismissed}>
    <header>
      <span class="tag {r.dismissed ? 'muted' : tone(r.severity)}">{r.severity}</span>
      <span class="mono">{r.id}</span>
      <strong>{r.name}</strong>
      <span class="muted sm">{r.violationCount} {r.violationCount === 1 ? 'violation' : 'violations'}</span>
      {#if r.dismissed}<span class="tag muted">dismissed</span>{/if}
      <span class="actions">
        {#if loadViolations}
          <button class="link" aria-expanded={openRule === r.id} aria-label="View violations for {r.id}" onclick={() => view(r.id)}>View violations</button>
        {/if}
        {#if !r.dismissed && r.violationCount > 0}<button aria-label="Copy for AI: {r.id}" onclick={(e) => showExport([r], e)}>Copy for AI</button>{/if}
        <button
          onclick={() => toggle(r.id, r.dismissed)}
          disabled={!!pending || !!why}
          title={why ?? undefined}
          aria-label="{r.dismissed ? 'Restore' : 'Dismiss'} {r.id}"
        >{r.dismissed ? 'Restore' : 'Dismiss'}</button>
      </span>
    </header>
    <p>{r.description}</p>
    {#if r.sampleViolations.length}
      <ul class="mono sm samples">{#each r.sampleViolations as s}<li>{s}</li>{/each}</ul>
    {/if}
    {#if r.recommendation}<p class="sm"><span class="muted">Fix:</span> {r.recommendation}</p>{/if}
    {#if r.learnMoreUrl}<p class="sm"><a href={r.learnMoreUrl} target="_blank" rel="noreferrer">Learn more</a></p>{/if}
    {#if openRule === r.id}
      <div class="violations">
        {#if violationError}<p class="danger sm" role="alert">{violationError}</p>{/if}
        <ol class="mono sm">
          {#each violations as v, i}
            {@const fingerprint = fingerprints[i]}
            <li>
              {v}
              {#if onDismissFinding && fingerprint}
                {#if dismissedFindings.includes(fingerprint)}
                  <span class="tag muted">dismissed</span>
                  <button
                    class="link"
                    onclick={() => restoreFinding(fingerprint)}
                    disabled={!!pending || !!why}
                    title={why ?? undefined}
                    aria-label="Restore finding {fingerprint}"
                  >Restore this finding</button>
                {:else}
                  <button
                    class="link"
                    onclick={() => dismissFinding(fingerprint)}
                    disabled={!!pending || !!why}
                    title={why ?? undefined}
                    aria-label="Dismiss finding {fingerprint}"
                  >Dismiss this finding</button>
                {/if}
              {/if}
            </li>
          {/each}
        </ol>
        {#if hasMore}<button disabled={paging} onclick={() => more(r.id, violations.length)}>Load more</button>{/if}
      </div>
    {/if}
  </article>
{/snippet}

<style>
  .score { display: flex; gap: var(--s4); align-items: center; padding: var(--s3) var(--s4); border-bottom: 1px solid var(--line); }
  .score svg { width: 56px; height: 56px; flex: none; transform: rotate(-90deg); }
  .score circle { fill: none; stroke-width: 3.5; }
  .score .track { stroke: var(--line); }
  .score .arc { stroke: currentColor; stroke-linecap: round; }
  .score p { margin: 0 0 var(--s1); }
  .score .value { font-size: 20px; line-height: 24px; color: var(--ink); }
  .counts { display: flex; flex-wrap: wrap; gap: var(--s2); }
  .filters { padding: var(--s3) var(--s4); border-bottom: 1px solid var(--line); }
  .filter-row { display: flex; flex-wrap: wrap; gap: var(--s3); align-items: end; }
  .filter-search { flex: 1 1 16rem; min-width: 12rem; }
  .filter-search label, .filter-severity label { display: block; margin-bottom: var(--s1); color: var(--muted); }
  .filter-search input { width: 100%; }
  .filter-note { margin: var(--s2) 0 0; }
  .dismissed-head { margin: 0; padding: var(--s2) var(--s4); border-top: 1px solid var(--line); border-bottom: 1px solid var(--line); background: var(--rail); }
  .rule { padding: var(--s2) var(--s4); border-bottom: 1px solid var(--line); }
  .rule header { display: flex; flex-wrap: wrap; gap: var(--s2); align-items: baseline; }
  .rule p { margin: var(--s1) 0; }
  .rule.dismissed { color: var(--muted); }
  .actions { margin-left: auto; display: flex; gap: var(--s2); }
  .samples, .violations ol { margin: var(--s1) 0; padding-left: var(--s6); overflow-wrap: anywhere; }
  .violations { padding: var(--s1) 0 var(--s2); }
</style>
