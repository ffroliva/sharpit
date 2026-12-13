<script lang="ts">
  import PanelShell from '../components/PanelShell.svelte';
  import { get } from '../lib/api';
  import { loader } from '../lib/load.svelte';
  import type { Panel } from '../lib/types';

  type Check = { kind: string; title: string; status: string; eligibleRequests: number; findings: number; reason: string | null };
  type Observation = { id: string; kind: string; subject: string; status: string; sentence: string; eligible: number; affected: number; minimumTier: string; whatToCheck: string[]; exemplarRequestIds: string[]; evidenceRows: number; limitations: string[]; listed: boolean; unlistedReason: string | null };
  type Report = { available: boolean; unavailableReason: string | null; window: { runId: string | null; firstEventAt: number | null; lastEventAt: number | null; retainedEvents: number; requests: number; evictedEvents: number; droppedEvents: number } | null; coverage: { source: string; events: number; byRequestId: number; byExecutionId: number; byTraceId: number; unlinked: number; dropped: number }[]; checks: Check[]; observations: Observation[]; limitations: string[]; notExercised: string[]; notExercisedOmitted: number };
  type Evidence = { available: boolean; unavailableReason: string | null; observation: Observation | null; columns: string[]; rows: { cells: string[] }[]; truncated: boolean };
  let { panel }: { panel?: Panel } = $props();
  let query = $state('');
  let kind = $state('');
  let selected = $state<Observation | null>(null);
  let detail = $state<Evidence | null>(null);
  let detailError = $state<string | null>(null);
  let detailLoading = $state(false);
  const report = loader<Report>(() => get('runtime-insights'));
  $effect(() => { void report.reload(); });
  const visible = $derived((report.data?.observations ?? []).filter((item) => (!kind || item.kind === kind) && (!query.trim() || `${item.kind} ${item.subject} ${item.sentence} ${item.status}`.toLowerCase().includes(query.trim().toLowerCase()))));
  const kinds = $derived([...new Set((report.data?.observations ?? []).map((item) => item.kind))].sort());
  const count = (value: number | null | undefined) => value == null ? 'Unavailable' : value.toLocaleString();
  async function select(item: Observation) {
    selected = item; detail = null; detailError = null; detailLoading = true;
    try { detail = await get<Evidence>(`runtime-insights/insights/${encodeURIComponent(item.id)}`); }
    catch (e) { detailError = e instanceof Error ? e.message : 'Unable to load observation evidence'; }
    finally { detailLoading = false; }
  }
</script>

<PanelShell title="Runtime Insights" panel={panel} loading={report.loading} error={report.error} onretry={report.reload} count={report.data?.available ? `${visible.length} observations` : null}>
  {#snippet controls()}
    <label class="visually-hidden" for="insights-q">Filter observations</label>
    <input id="insights-q" class="panel-filter" type="search" aria-label="Filter observations" placeholder="Filter observations…" bind:value={query} />
    <label class="visually-hidden" for="insights-kind">Filter by kind</label>
    <select id="insights-kind" aria-label="Filter by kind" bind:value={kind}><option value="">All kinds</option>{#each kinds as value}<option value={value}>{value}</option>{/each}</select>
    <button onclick={() => { query = ''; kind = ''; selected = null; detail = null; void report.reload(); }}>Refresh</button>
  {/snippet}
  {#if report.data}
    {#if !report.data.available}
      <section class="empty" role="status"><p class="lead">Runtime insights unavailable.</p><p>{report.data.unavailableReason ?? 'The application has no runtime insight data.'}</p></section>
    {:else}
      {#if report.data.window}<section aria-label="Capture window" class="summary"><h2>Capture window</h2><dl><div><dt>Run</dt><dd>{report.data.window.runId ?? 'Unavailable'}</dd></div><div><dt>Requests</dt><dd>{count(report.data.window.requests)}</dd></div><div><dt>Retained events</dt><dd>{count(report.data.window.retainedEvents)}</dd></div><div><dt>Evicted</dt><dd>{count(report.data.window.evictedEvents)}</dd></div><div><dt>Dropped</dt><dd>{count(report.data.window.droppedEvents)}</dd></div></dl></section>{/if}
      <section class="coverage"><h2>Coverage</h2>{#if report.data.coverage.length}<div class="table-wrap"><table><thead><tr><th scope="col">Source</th><th scope="col">Events</th><th scope="col">Request linked</th><th scope="col">Execution linked</th><th scope="col">Trace linked</th><th scope="col">Unlinked</th><th scope="col">Dropped</th></tr></thead><tbody>{#each report.data.coverage as item (item.source)}<tr><th scope="row">{item.source}</th><td>{count(item.events)}</td><td>{count(item.byRequestId)}</td><td>{count(item.byExecutionId)}</td><td>{count(item.byTraceId)}</td><td>{count(item.unlinked)}</td><td>{count(item.dropped)}</td></tr>{/each}</tbody></table></div>{:else}<p class="muted">No coverage rows were reported.</p>{/if}</section>
      {#if report.data.checks.length}<section><h2>Checks</h2><div class="table-wrap"><table><thead><tr><th scope="col">Check</th><th scope="col">Status</th><th scope="col">Eligible requests</th><th scope="col">Findings</th><th scope="col">Reason</th></tr></thead><tbody>{#each report.data.checks as check (check.kind)}<tr><th scope="row">{check.title}</th><td><span class="status" data-status={check.status}>{check.status}</span></td><td>{count(check.eligibleRequests)}</td><td>{count(check.findings)}</td><td>{check.reason ?? 'No additional reason reported.'}</td></tr>{/each}</tbody></table></div></section>{/if}
      {#if report.data.limitations.length}<section><h2>Limitations</h2><ul>{#each report.data.limitations as item}<li>{item}</li>{/each}</ul></section>{/if}
      <section><h2>Observations</h2>{#if visible.length}<div class="table-wrap"><table><thead><tr><th scope="col">Kind</th><th scope="col">Observation</th><th scope="col">Status</th><th scope="col">Affected</th><th scope="col">Eligible</th><th scope="col">Evidence</th></tr></thead><tbody>{#each visible as item (item.id)}<tr><td>{item.kind}</td><td><button class="select" aria-label={`View ${item.sentence}`} aria-pressed={selected?.id === item.id} onclick={() => void select(item)}>{item.sentence}</button><div class="muted">{item.subject}</div></td><td><span class="status" data-status={item.status}>{item.status}</span></td><td>{count(item.affected)}</td><td>{count(item.eligible)}</td><td>{count(item.evidenceRows)} rows</td></tr>{/each}</tbody></table></div>{:else}<p class="muted">No observations match the current filters.</p>{/if}</section>
      {#if report.data.notExercised.length || report.data.notExercisedOmitted > 0}<section><h2>Not exercised in this capture</h2><ul>{#each report.data.notExercised as route}<li>{route}</li>{/each}</ul>{#if report.data.notExercisedOmitted}<p class="muted">{report.data.notExercisedOmitted} additional routes omitted.</p>{/if}</section>{/if}
      {#if selected}<section class="evidence" aria-label="Observation evidence" aria-busy={detailLoading}><h2>{selected.sentence}</h2><p>{selected.whatToCheck.join(' ') || 'No recommended follow-up was reported.'}</p>{#if selected.exemplarRequestIds.length}<p>Example request ids: {selected.exemplarRequestIds.join(', ')}</p>{/if}{#if selected.limitations.length}<h3>Observation limitations</h3><ul>{#each selected.limitations as item}<li>{item}</li>{/each}</ul>{/if}{#if detailLoading}<p role="status">Loading evidence…</p>{:else if detailError}<p class="danger" role="alert">{detailError}</p>{:else if detail && !detail.available}<p role="status">{detail.unavailableReason ?? 'Evidence unavailable.'}</p>{:else if detail}<h3>Evidence rows{detail.truncated ? ' (truncated)' : ''}</h3>{#if detail.rows.length}<div class="table-wrap"><table><thead><tr>{#each detail.columns as column}<th scope="col">{column}</th>{/each}</tr></thead><tbody>{#each detail.rows as row}<tr>{#each row.cells as cell}<td>{cell}</td>{/each}</tr>{/each}</tbody></table></div>{:else}<p>Evidence rows unavailable.</p>{/if}{/if}</section>{/if}
      {#if visible.length === 0 && report.data.checks.some((check) => check.status !== 'OBSERVED' && check.status !== 'COMPLETE')}<p class="notice warn" role="status">No observations are listed, and some checks have insufficient or unavailable coverage. This is not a finding-free result.</p>{/if}
    {/if}
  {/if}
</PanelShell>

<style>
  section { padding: var(--s3) 0; border-bottom: 1px solid var(--line); }
  h2 { font-size: 14.5px; font-weight: 600; margin: 0 0 var(--s2); }
  h3 { font-size: 13px; font-weight: 600; margin: var(--s3) 0 var(--s1); }
  dl { display: flex; flex-wrap: wrap; gap: var(--s2) var(--s4); margin: 0; }
  dl div { display: flex; gap: var(--s1); } dd { margin: 0; font-family: var(--mono); }
  .table-wrap { overflow-x: auto; }
  table { width: 100%; border-collapse: collapse; }
  th { position: sticky; top: 0; z-index: var(--z-sticky); text-align: left; font-weight: 600; background: var(--rail); }
  th, td { padding: var(--s1) var(--s2); border-bottom: 1px solid var(--line); vertical-align: top; }
  tbody tr:hover { background: var(--sel); }
  .status { font-weight: 600; white-space: nowrap; }
  [data-status="OBSERVED"], [data-status="COMPLETE"] { color: var(--ok); }
  [data-status="PARTIAL"], [data-status="INSUFFICIENT"] { color: var(--warn); }
  [data-status="UNAVAILABLE"] { color: var(--muted); }
  .select { border: 0; padding: 0; background: transparent; color: var(--ink); text-align: left; font: inherit; text-decoration: underline; text-decoration-color: var(--accent); }
  .muted { color: var(--muted); font-size: 12px; }
  .danger { color: var(--danger); }
  :global(button), :global(input), :global(select) { min-height: 24px; }
  :global(button:focus-visible), :global(input:focus-visible), :global(select:focus-visible) { outline: 2px solid var(--accent); outline-offset: 1px; }
</style>
