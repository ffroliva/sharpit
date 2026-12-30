<script lang="ts">
  import PanelShell from '../components/PanelShell.svelte';
  import ResourceProfile from '../lib/ResourceProfile.svelte';
  import { get } from '../lib/api';
  import { loader } from '../lib/load.svelte';
  import { isDefaultObservation, isMachineColumn, isWindowSampled, windowSummaryLine } from '../lib/runtimeInsights';
  import type { Panel, RuntimeInsightEvidence, RuntimeInsightObservation, RuntimeInsightsReport } from '../lib/types';
  let { panel }: { panel?: Panel } = $props();
  let tab = $state<'findings' | 'profile'>('findings');
  let query = $state('');
  let kind = $state('');
  let showAll = $state(false);
  let selected = $state<RuntimeInsightObservation | null>(null);
  let detail = $state<RuntimeInsightEvidence | null>(null);
  let detailError = $state<string | null>(null);
  let detailLoading = $state(false);
  const report = loader<RuntimeInsightsReport>(() => get('runtime-insights'));
  $effect(() => { void report.reload(); });
  const observations = $derived(report.data?.observations ?? []);
  const checkTitles = $derived(new Map((report.data?.checks ?? []).map((check) => [check.kind, check.title])));
  const matching = $derived(
    observations.filter(
      (item) =>
        (!kind || item.kind === kind) &&
        (!query.trim() ||
          `${checkTitles.get(item.kind) ?? ''} ${item.kind} ${item.subject} ${item.sentence} ${item.status} ${item.limitations.join(' ')}`
            .toLowerCase()
            .includes(query.trim().toLowerCase())),
    ),
  );
  // BootUI `groupObservations`: a search reaches every observation, and the open one stays; a kind alone reveals none.
  const visible = $derived(showAll || query.trim() ? matching : matching.filter((item) => isDefaultObservation(item) || item.id === selected?.id));
  const unlisted = $derived(observations.filter((item) => !isDefaultObservation(item)).length);
  const kinds = $derived([...new Set(observations.map((item) => item.kind))].sort());
  const plural = (n: number, noun: string) => `${n.toLocaleString()} ${noun}${n === 1 ? '' : 's'}`;
  const filtered = $derived(Boolean(query.trim() || kind));
  const resultCount = $derived.by(() => {
    if (filtered) {
      const hidden = matching.length - visible.length;
      const suffix = hidden > 0 ? ` (${hidden.toLocaleString()} not shown until "Show all")` : '';
      return `${matching.length.toLocaleString()} of ${plural(observations.length, 'observation')} match your filters${suffix}.`;
    }
    if (!showAll && unlisted) return `Showing ${plural(visible.length, 'review candidate')} of ${plural(observations.length, 'observation')}.`;
    return `All ${plural(observations.length, 'observation')}. Nothing excluded.`;
  });
  const windowSampled = $derived(isWindowSampled(report.data?.window));
  const windowSummary = $derived(windowSummaryLine(report.data?.window));
  const count = (value: number | null | undefined) => value == null ? (windowSampled ? 'unknown' : 'Unavailable') : value.toLocaleString();
  function selectTab(next: 'findings' | 'profile') {
    tab = next;
  }
  function onTabKeydown(event: KeyboardEvent) {
    if (!['ArrowLeft', 'ArrowRight', 'Home', 'End'].includes(event.key)) return;
    event.preventDefault();
    const next: 'findings' | 'profile' =
      event.key === 'Home' ? 'findings' : event.key === 'End' ? 'profile' : tab === 'findings' ? 'profile' : 'findings';
    tab = next;
    document.getElementById(`insights-tab-${next}`)?.focus();
  }
  let selection = 0; // only the latest selection's answer may write
  async function select(item: RuntimeInsightObservation) {
    const mine = ++selection;
    selected = item; detail = null; detailError = null; detailLoading = true;
    try {
      const next = await get<RuntimeInsightEvidence>(`runtime-insights/insights/${encodeURIComponent(item.id)}`);
      if (mine === selection) detail = next;
    }
    catch (e) { if (mine === selection) detailError = e instanceof Error ? e.message : 'Unable to load observation evidence'; }
    finally { if (mine === selection) detailLoading = false; }
  }
</script>

<PanelShell title="Runtime Insights" panel={panel} loading={report.loading} error={report.error} onretry={report.reload} count={report.data?.available ? `${visible.length} observations` : null}>
  {#snippet controls()}
    {#if tab === 'findings'}
      <label class="visually-hidden" for="insights-q">Filter observations</label>
      <input id="insights-q" class="panel-filter" type="search" aria-label="Filter observations" placeholder="Filter observations…" bind:value={query} />
      <label class="visually-hidden" for="insights-kind">Filter by kind</label>
      <select id="insights-kind" aria-label="Filter by kind" bind:value={kind}><option value="">All kinds</option>{#each kinds as value}<option value={value}>{value}</option>{/each}</select>
      <button onclick={() => { query = ''; kind = ''; selected = null; detail = null; void report.reload(); }}>Refresh</button>
    {/if}
  {/snippet}
  {#if report.data}
    {#if !report.data.available}
      <section class="empty" role="status"><p class="lead">Runtime insights unavailable.</p><p>{report.data.unavailableReason ?? 'The application has no runtime insight data.'}</p></section>
    {:else}
      <div role="tablist" class="tabs" aria-label="Runtime Insights view">
        <button
          type="button"
          role="tab"
          id="insights-tab-findings"
          aria-controls="insights-panel"
          aria-selected={tab === 'findings'}
          tabindex={tab === 'findings' ? 0 : -1}
          onkeydown={onTabKeydown}
          onclick={() => selectTab('findings')}
        >
          Observations
        </button>
        <button
          type="button"
          role="tab"
          id="insights-tab-profile"
          aria-controls="insights-panel"
          aria-selected={tab === 'profile'}
          tabindex={tab === 'profile' ? 0 : -1}
          onkeydown={onTabKeydown}
          onclick={() => selectTab('profile')}
        >
          Resource profile
        </button>
      </div>
      <div id="insights-panel" role="tabpanel" aria-labelledby={`insights-tab-${tab}`}>
        {#if tab === 'profile'}
          <ResourceProfile {panel} />
        {:else}
          {#if report.data.window}<section aria-label="Capture window" class="summary"><h2>Capture window</h2>{#if windowSummary}<p class="window-line sm muted">{windowSummary}</p>{/if}<dl><div><dt>Run</dt><dd>{report.data.window.runId ?? (windowSampled ? 'unknown' : 'Unavailable')}</dd></div><div><dt>{windowSampled ? 'Recorded requests' : 'Requests'}</dt><dd>{count(report.data.window.requests)}</dd></div><div><dt>Retained events</dt><dd>{count(report.data.window.retainedEvents)}</dd></div><div><dt>Evicted</dt><dd>{count(report.data.window.evictedEvents)}</dd></div><div><dt>Dropped</dt><dd>{count(report.data.window.droppedEvents)}</dd></div>{#if windowSampled}<div><dt>Not selected</dt><dd>{count(report.data.window.unsampledRequests)}</dd></div>{/if}</dl></section>{/if}
          <section class="coverage"><h2>Coverage</h2>{#if report.data.coverage.length}<div class="table-wrap"><table><thead><tr><th scope="col">Source</th><th scope="col">Events</th><th scope="col">Request linked</th><th scope="col">Execution linked</th><th scope="col">Trace linked</th><th scope="col">Unlinked</th><th scope="col">Dropped</th></tr></thead><tbody>{#each report.data.coverage as item (item.source)}<tr><th scope="row">{item.source}</th><td>{count(item.events)}</td><td>{count(item.byRequestId)}</td><td>{count(item.byExecutionId)}</td><td>{count(item.byTraceId)}</td><td>{count(item.unlinked)}</td><td>{count(item.dropped)}</td></tr>{/each}</tbody></table></div>{:else}<p class="muted">No coverage rows were reported.</p>{/if}</section>
          {#if report.data.checks.length}<section><h2>Checks</h2><div class="table-wrap"><table><thead><tr><th scope="col">Check</th><th scope="col">Status</th><th scope="col">Eligible requests</th><th scope="col">Findings</th><th scope="col">Reason</th></tr></thead><tbody>{#each report.data.checks as check (check.kind)}<tr><th scope="row">{check.title}</th><td><span class="status" data-status={check.status}>{check.status}</span></td><td>{count(check.eligibleRequests)}</td><td>{count(check.findings)}</td><td>{check.reason ?? 'No additional reason reported.'}</td></tr>{/each}</tbody></table></div></section>{/if}
          {#if report.data.limitations.length}<section><h2>Limitations</h2><ul>{#each report.data.limitations as item}<li>{item}</li>{/each}</ul></section>{/if}
          <section><h2>Observations</h2>
            {#if observations.length}<p class="muted" role="status">{resultCount}</p>{/if}
            {#if unlisted}<button class="toggle-all" aria-pressed={showAll} onclick={() => { showAll = !showAll; }}>Show all observations ({count(observations.length)})</button>{/if}
            {#if visible.length}<div class="table-wrap"><table><thead><tr><th scope="col">Kind</th><th scope="col">Observation</th><th scope="col">Status</th><th scope="col">Affected</th><th scope="col">Eligible</th><th scope="col">Evidence</th></tr></thead><tbody>{#each visible as item (item.id)}<tr><td>{item.kind}</td><td><button class="select" aria-label={`View ${item.sentence}`} aria-pressed={selected?.id === item.id} onclick={() => void select(item)}>{item.sentence}</button><div class="muted">{item.subject}</div></td><td><span class="status" data-status={item.status}>{item.status}</span></td><td>{count(item.affected)}</td><td>{count(item.eligible)}</td><td>{count(item.evidenceRows)} rows</td></tr>{/each}</tbody></table></div>{:else if matching.length}<p class="muted">{#if kind}No review candidates match this filter; select <strong>Show all observations</strong> above to include {plural(matching.length, 'additional recorded observation')}.{:else}No review candidates in this window. {plural(unlisted, 'additional observation')} {unlisted === 1 ? 'is' : 'are'} recorded; select <strong>Show all observations</strong> above to inspect them.{/if}</p>{:else}<p class="muted">No observations match the current filters.</p>{/if}</section>
          {#if report.data.notExercised.length || report.data.notExercisedOmitted > 0}<section><h2>Not exercised in this capture</h2><ul>{#each report.data.notExercised as route}<li>{route}</li>{/each}</ul>{#if report.data.notExercisedOmitted}<p class="muted">{report.data.notExercisedOmitted} additional routes omitted.</p>{/if}</section>{/if}
          {#if selected}<section class="evidence" aria-label="Observation evidence" aria-busy={detailLoading}><h2>{selected.sentence}</h2>{#if !isDefaultObservation(selected) && selected.unlistedReason}<p class="muted">{selected.unlistedReason}</p>{/if}<p>{selected.whatToCheck.join(' ') || 'No recommended follow-up was reported.'}</p>{#if selected.exemplarRequestIds.length}<p>Example request ids: {#each selected.exemplarRequestIds as reqId, i}{#if i > 0}, {/if}<a class="mono" href={`#/activity?request=${encodeURIComponent(reqId)}`}>{reqId}</a>{/each}</p>{/if}{#if selected.limitations.length}<h2 class="sub">Observation limitations</h2><ul>{#each selected.limitations as item}<li>{item}</li>{/each}</ul>{/if}{#if detailLoading}<p role="status">Loading evidence…</p>{:else if detailError}<p class="danger" role="alert">{detailError}</p>{:else if detail && !detail.available}<p role="status">{detail.unavailableReason ?? 'Evidence unavailable.'}</p>{:else if detail}<h2 class="sub">Evidence rows{detail.truncated ? ' (truncated)' : ''}</h2>{#if detail.rows.length}<div class="table-wrap"><table><thead><tr>{#each detail.columns as column}<th scope="col">{column}</th>{/each}</tr></thead><tbody>{#each detail.rows as row}<tr>{#each row.cells as cell, colIndex}<td class={isMachineColumn(detail.columns[colIndex] ?? '') ? 'mono shrink' : undefined}>{cell}</td>{/each}</tr>{/each}</tbody></table></div>{#if typeof detail.truncated === 'number' && detail.truncated > 0}<p class="muted">{detail.truncated.toLocaleString()} more {detail.truncated === 1 ? 'row' : 'rows'} not shown.</p>{/if}{:else}<p>Evidence rows unavailable.</p>{/if}{/if}</section>{/if}
          {#if !filtered && visible.length === 0 && report.data.checks.some((check) => check.status !== 'OBSERVED' && check.status !== 'COMPLETE' && check.status !== 'EVALUATED')}<p class="notice warn" role="status">No observations are listed, and some checks have insufficient or unavailable coverage. This is not a finding-free result.</p>{/if}
        {/if}
      </div>
    {/if}
  {/if}
</PanelShell>

<style>
  .tabs { display: flex; gap: var(--s1); padding: var(--s2) var(--s4); border-bottom: 1px solid var(--line); }
  .tabs button[aria-selected='true'] { border-color: var(--accent); background: var(--sel); font-weight: 600; }
  section { padding: var(--s3) 0; border-bottom: 1px solid var(--line); }
  h2 { font-size: 14.5px; font-weight: 600; margin: 0 0 var(--s2); }
  h2.sub { font-size: 13px; font-weight: 600; margin: var(--s3) 0 var(--s1); }
  .window-line { margin: 0 0 var(--s2); }
  dl { display: flex; flex-wrap: wrap; gap: var(--s2) var(--s4); margin: 0; }
  dl div { display: flex; gap: var(--s1); } dd { margin: 0; font-family: var(--mono); }
  .table-wrap { overflow-x: auto; }
  table { width: 100%; border-collapse: collapse; }
  th { position: sticky; top: 0; z-index: var(--z-sticky); text-align: left; font-weight: 600; background: var(--rail); }
  tbody th { position: static; z-index: auto; background: transparent; color: var(--ink); font-weight: 400; white-space: normal; }
  th, td { padding: var(--s1) var(--s2); border-bottom: 1px solid var(--line); vertical-align: top; }
  tbody tr:hover { background: var(--sel); }
  .status { font-weight: 600; white-space: nowrap; }
  [data-status="OBSERVED"], [data-status="COMPLETE"], [data-status="EVALUATED"] { color: var(--ok); }
  [data-status="PARTIAL"], [data-status="INSUFFICIENT"] { color: var(--warn); }
  [data-status="UNAVAILABLE"], [data-status="NOT_APPLICABLE"] { color: var(--muted); }
  .toggle-all { margin: var(--s1) 0 var(--s2); }
  .toggle-all[aria-pressed='true'] { background: var(--sel); border-color: var(--accent); }
  .select { border: 0; padding: 0; background: transparent; color: var(--ink); text-align: left; font: inherit; text-decoration: underline; text-decoration-color: var(--accent); }
  .muted { color: var(--muted); font-size: 12px; }
  .danger { color: var(--danger); }
  :global(button), :global(input), :global(select) { min-height: 24px; }
  :global(button:focus-visible), :global(input:focus-visible), :global(select:focus-visible) { outline: 2px solid var(--accent); outline-offset: 1px; }
</style>
