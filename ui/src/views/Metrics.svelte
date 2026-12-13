<script lang="ts">
  import PanelShell from '../components/PanelShell.svelte';
  import { get } from '../lib/api';
  import { loader } from '../lib/load.svelte';
  import type { Panel } from '../lib/types';

  type Measurement = { statistic: string; value: number | null };
  type Tag = { key: string; values?: string[]; value?: string; truncated?: boolean };
  type Meter = { name: string; description: string | null; baseUnit: string | null; type: string; availableTags: Tag[]; provenance: unknown };
  type Group = { id: string; label: string; summary: string | null; meterCount: number; describedMeterCount: number };
  type MetricsReport = { metricsAvailable: boolean; total: number; meters: Meter[]; availableTypes: string[]; page: { matched: number; offset: number; limit: number; hasMore: boolean }; groups: Group[]; catalogueVersion: string | null };
  type Detail = { metricsAvailable: boolean; name: string; description: string | null; baseUnit: string | null; type: string; measurements: Measurement[]; availableTags: Tag[]; samples: { tags: {key: string; value: string}[]; measurements: Measurement[] }[]; totalSamples: number; samplePage: { offset: number; limit: number; returned: number; hasMore: boolean }; samplesTruncated: boolean; provenance: unknown };

  let { panel }: { panel?: Panel } = $props();
  let q = $state('');
  let type = $state('');
  let group = $state('');
  let provenance = $state('');
  let explanation = $state('');
  let selectedName = $state('');
  let tags = $state<string[]>([]);
  let detail = $state<Detail | null>(null);
  let detailError = $state<string | null>(null);
  let detailLoading = $state(false);
  let sampleOffset = $state(0);
  let additionalMeters = $state<Meter[]>([]);
  let report = loader<MetricsReport>(() => get('metrics', { q, type, group, provenance, explanation, offset: 0, limit: 200 }));
  $effect(() => { void report.reload(); });

  const meters = $derived([...(report.data?.meters ?? []), ...additionalMeters]);
  const clearSelection = () => { selectedName = ''; detail = null; tags = []; sampleOffset = 0; detailError = null; };
  async function loadDetail(offset = 0) {
    if (!selectedName) return;
    detailLoading = true; detailError = null;
    try {
      const params = new URLSearchParams({ name: selectedName, offset: String(offset), limit: '100' });
      for (const tag of tags) params.append('tag', tag);
      detail = await get<Detail>(`metrics/detail?${params}`);
      sampleOffset = detail.samplePage?.offset ?? offset;
    } catch (e) { detailError = e instanceof Error ? e.message : 'Unable to load metric details'; }
    finally { detailLoading = false; }
  }
  function selectMeter(meter: Meter) { selectedName = meter.name; tags = []; sampleOffset = 0; void loadDetail(); }
  async function loadMoreMeters() {
    try { const next = await get<MetricsReport>('metrics', { q, type, group, provenance, explanation, offset: meters.length, limit: 200 }); additionalMeters = [...additionalMeters, ...next.meters]; }
    catch (e) { detailError = e instanceof Error ? e.message : 'Unable to load more metrics'; }
  }
  function toggleTag(key: string, value: string) {
    const tag = `${key}:${value}`;
    tags = tags.includes(tag) ? tags.filter((item) => item !== tag) : [...tags.filter((item) => !item.startsWith(`${key}:`)), tag];
    void loadDetail(0);
  }
  const number = (value: number | null | undefined) => value == null || !Number.isFinite(value) ? 'Unavailable' : value.toLocaleString(undefined, { maximumFractionDigits: 4 });
</script>

<PanelShell title="Metrics" panel={panel} loading={report.loading} error={report.error} onretry={report.reload} count={report.data?.metricsAvailable ? `${report.data.page.matched} of ${report.data.total} meters` : null}>
  {#snippet controls()}
    <label class="visually-hidden" for="metrics-q">Search metrics</label>
    <input id="metrics-q" class="panel-filter" type="search" aria-label="Search metrics" placeholder="Search meters…" bind:value={q} />
    <label class="visually-hidden" for="metrics-type">Filter by type</label>
    <select id="metrics-type" aria-label="Filter by type" bind:value={type}><option value="">All types</option>{#each report.data?.availableTypes ?? [] as item}<option value={item}>{item}</option>{/each}</select>
    <button onclick={() => { clearSelection(); additionalMeters = []; void report.reload(); }}>Apply filters</button>
  {/snippet}
  {#if report.data && !report.data.metricsAvailable}
    <div class="empty" role="status"><p class="lead">Metrics are unavailable.</p><p>No metrics registry is currently available from the host application.</p></div>
  {:else if report.data}
    {#if report.data.groups.length}
      <section class="groups" aria-label="Meter groups">
        <h2>Meter groups</h2>
        {#each report.data.groups as item (item.id)}
          <button class:selected={group === item.id} aria-pressed={group === item.id} aria-label={`${item.label}, ${item.meterCount} meters`} onclick={() => { group = group === item.id ? '' : item.id; additionalMeters = []; clearSelection(); void report.reload(); }}>{item.label} <span>{item.meterCount}</span></button>
        {/each}
        {#if report.data.catalogueVersion}<p class="muted">Catalogue {report.data.catalogueVersion}</p>{/if}
      </section>
    {/if}
    <div class="filters">
      <label for="metrics-provenance">Provenance</label><input id="metrics-provenance" aria-label="Filter by provenance" bind:value={provenance} />
      <label for="metrics-explanation">Explanation</label><input id="metrics-explanation" aria-label="Filter by explanation" bind:value={explanation} />
      <button onclick={() => { q = ''; type = ''; group = ''; provenance = ''; explanation = ''; additionalMeters = []; clearSelection(); void report.reload(); }}>Clear filters</button>
    </div>
    {#if meters.length}
      <div class="layout">
        <div class="table-wrap"><table><thead><tr><th scope="col">Meter</th><th scope="col">Type</th><th scope="col">Unit</th><th scope="col">Tags</th></tr></thead><tbody>
          {#each meters as meter (meter.name)}<tr class:chosen={selectedName === meter.name}><td><button class="meter" aria-pressed={selectedName === meter.name} onclick={() => selectMeter(meter)}>{meter.name}</button>{#if meter.description}<div class="muted">{meter.description}</div>{/if}</td><td>{meter.type}</td><td>{meter.baseUnit ?? 'Unavailable'}</td><td>{meter.availableTags.length}</td></tr>{/each}
        </tbody></table>
          {#if report.data.page.hasMore}<button onclick={loadMoreMeters}>Load more meters</button>{/if}
        </div>
        {#if selectedName}<section class="detail" aria-label="Metric details" aria-busy={detailLoading}><h2>{selectedName}</h2>{#if detailError}<p role="alert" class="danger">{detailError}</p>{:else if detailLoading}<p role="status">Loading metric details…</p>{:else if detail}
          <p>{detail.description ?? 'No description available.'} · {detail.type} · {detail.baseUnit ?? 'Unit unavailable'}</p>
          <h3>Measurements</h3>{#if detail.measurements.length}<dl>{#each detail.measurements as measurement}<div><dt>{measurement.statistic}</dt><dd>{number(measurement.value)}</dd></div>{/each}</dl>{:else}<p>Measurements unavailable.</p>{/if}
          {#each detail.availableTags as tag (tag.key)}<fieldset><legend>{tag.key}</legend>{#each tag.values ?? [] as value}<button class:chosen={tags.includes(`${tag.key}:${value}`)} aria-pressed={tags.includes(`${tag.key}:${value}`)} onclick={() => toggleTag(tag.key, value)}>{value}</button>{/each}{#if tag.truncated}<span class="muted">Additional tag values omitted.</span>{/if}</fieldset>{/each}
          <h3>Samples ({detail.samplePage.returned} of {detail.totalSamples}{detail.samplesTruncated ? ', truncated' : ''})</h3>{#if detail.samples.length}<div class="table-wrap"><table><thead><tr><th scope="col">Tags</th><th scope="col">Measurements</th></tr></thead><tbody>{#each detail.samples as sample}<tr><td>{sample.tags.map((tag) => `${tag.key}=${tag.value}`).join(', ') || 'No tags'}</td><td>{sample.measurements.map((item) => `${item.statistic}: ${number(item.value)}`).join(', ') || 'Unavailable'}</td></tr>{/each}</tbody></table></div>{:else}<p>No samples are available for this tag selection.</p>{/if}
          <div class="paging"><button disabled={sampleOffset === 0 || detailLoading} onclick={() => void loadDetail(Math.max(0, sampleOffset - detail.samplePage.limit))}>Previous samples</button><span>{detail.samplePage.returned ? sampleOffset + 1 : 0}–{sampleOffset + detail.samplePage.returned} of {detail.totalSamples}</span><button disabled={!detail.samplePage.hasMore || detailLoading} onclick={() => void loadDetail(sampleOffset + detail.samplePage.limit)}>Next samples</button></div>
        {/if}</section>{/if}
      </div>
    {:else}<div class="empty" role="status"><p class="lead">No meters match these filters.</p><p>Clear a filter or check whether the host has registered a metrics registry.</p></div>{/if}
  {/if}
</PanelShell>

<style>
  .groups, .filters, .detail { padding: var(--s3) 0; border-bottom: 1px solid var(--line); }
  h2 { font-size: 14.5px; font-weight: 600; margin: 0 0 var(--s2); }
  h3 { font-size: 13px; font-weight: 600; margin: var(--s3) 0 var(--s1); }
  .groups button, fieldset button { margin: 0 var(--s1) var(--s1) 0; }
  .groups .selected, .chosen { background: var(--sel); }
  .groups p { margin: var(--s1) 0 0; }
  .filters { display: flex; flex-wrap: wrap; align-items: center; gap: var(--s2); }
  .layout { display: grid; grid-template-columns: minmax(260px, 1fr) minmax(300px, 1fr); gap: var(--s4); padding-top: var(--s3); }
  .table-wrap { overflow-x: auto; }
  table { width: 100%; border-collapse: collapse; }
  th { position: sticky; top: 0; z-index: var(--z-sticky); background: var(--rail); text-align: left; font-weight: 600; }
  th, td { padding: var(--s1) var(--s2); border-bottom: 1px solid var(--line); vertical-align: top; }
  tbody tr:hover { background: var(--sel); }
  .meter { border: 0; padding: 0; background: none; font: inherit; font-family: var(--mono); text-align: left; }
  .muted { color: var(--muted); font-size: 12px; }
  .detail { border-bottom: 0; min-width: 0; }
  dl { margin: 0; } dl div { display: flex; justify-content: space-between; border-bottom: 1px solid var(--line); padding: var(--s1); }
  dd { margin: 0; font-variant-numeric: tabular-nums; }
  fieldset { border: 0; border-top: 1px solid var(--line); padding: var(--s2) 0; } legend { font-weight: 600; }
  .paging { display: flex; justify-content: space-between; align-items: center; gap: var(--s2); padding-top: var(--s2); }
  .danger { color: var(--danger); }
  :global(button), :global(input), :global(select) { min-height: 24px; }
  :global(button:focus-visible), :global(input:focus-visible), :global(select:focus-visible) { outline: 2px solid var(--accent); outline-offset: 1px; }
  @media (max-width: 720px) { .layout { grid-template-columns: minmax(0, 1fr); } }
</style>
