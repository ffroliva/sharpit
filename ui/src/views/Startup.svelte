<script lang="ts">
  import PanelShell from '../components/PanelShell.svelte';
  import { get } from '../lib/api';
  import { loader } from '../lib/load.svelte';

  interface StartupStep { id: number; parentId: number | null; name: string; durationMs: number; tags: { key: string; value: string }[] }
  const bands = [
    { id: 'fastest', label: 'Fastest' }, { id: 'fast', label: 'Fast' }, { id: 'medium', label: 'Medium' },
    { id: 'slow', label: 'Slow' }, { id: 'slowest', label: 'Slowest' },
  ];
  let query = $state('');
  let selectedBand = $state('all');
  const report = loader(() => get<{ steps: StartupStep[] }>('startup'));
  $effect(() => { void report.reload(); });

  const duration = (value: number) => (Number.isFinite(Number(value)) ? Math.max(0, Number(value)) : 0);
  const bandFor = (value: number, steps: StartupStep[]) => {
    const values = steps.map((step) => duration(step.durationMs));
    const min = Math.min(...values);
    const max = Math.max(...values);
    const minLog = Math.log1p(min);
    const span = Math.log1p(max) - minLog;
    if (span <= 0) return bands[0]!;
    const ratio = (Math.log1p(duration(value)) - minLog) / span;
    return bands[Math.min(bands.length - 1, Math.max(0, Math.floor(ratio * bands.length)))]!;
  };
  const visible = (steps: StartupStep[]) => [...steps].sort((a, b) => a.id - b.id).filter((step) =>
    step.name.toLowerCase().includes(query.trim().toLowerCase()) && (selectedBand === 'all' || bandFor(step.durationMs, steps).id === selectedBand));
</script>

<PanelShell title="Startup timeline" loading={report.loading} error={report.error} onretry={report.reload} count={report.data ? `${report.data.steps.length} steps` : null}>
  {#snippet controls()}
    <label class="visually-hidden" for="startup-q">Filter startup steps</label>
    <input id="startup-q" class="panel-filter" type="search" placeholder="Filter by step name…" bind:value={query} autocomplete="off" spellcheck="false" />
    <button onclick={report.reload}>Refresh</button>
  {/snippet}
  {#if report.data}
    {@const steps = report.data.steps}
    {#if steps.length === 0}
      <div class="empty" role="status"><p class="lead">No startup data available</p></div>
    {:else}
      <div class="bands" role="group" aria-label="Filter startup steps by duration band">
        <button aria-pressed={selectedBand === 'all'} onclick={() => (selectedBand = 'all')}>All ({steps.length})</button>
        {#each bands as band}
          <button aria-pressed={selectedBand === band.id} title={`Show ${band.label.toLowerCase()} startup steps`} onclick={() => (selectedBand = band.id)}>
            {band.label} ({steps.filter((step) => bandFor(step.durationMs, steps).id === band.id).length})
          </button>
        {/each}
      </div>
      {#if visible(steps).length === 0}
        <div class="empty" role="status"><p class="lead">No startup steps match the current filters</p></div>
      {:else}
        <ol class="rows" aria-label="Startup steps">
          {#each visible(steps) as step (step.id)}
            <li data-startup-step>
              <div class="step">
                <span class="name">{step.name}</span>
                <span class="mono sm muted">#{step.id}</span>
                <span class="duration {bandFor(step.durationMs, steps).id}" title={`${bandFor(step.durationMs, steps).label} startup step`}>{step.durationMs} ms</span>
              </div>
              {#if step.tags.length}<ul class="tags" aria-label="Step tags">{#each step.tags as tag (`${step.id}-${tag.key}-${tag.value}`)}<li>{tag.key}={tag.value}</li>{/each}</ul>{/if}
            </li>
          {/each}
        </ol>
      {/if}
    {/if}
  {/if}
</PanelShell>

<style>
  .bands { display: flex; flex-wrap: wrap; gap: var(--s1); padding: var(--s2) var(--s4); }
  .bands button[aria-pressed='true'] { border-color: var(--accent); background: var(--sel); }
  .rows { list-style: none; margin: 0; padding: 0; }
  .rows > li { padding: var(--s2) var(--s4); border-bottom: 1px solid var(--line); }
  .step { display: flex; align-items: baseline; gap: var(--s2); }
  .name { overflow-wrap: anywhere; }
  .duration { margin-left: auto; font-variant-numeric: tabular-nums; white-space: nowrap; }
  .duration.fastest { color: var(--ok); } .duration.fast { color: var(--muted); }
  .duration.medium { color: var(--warn); } .duration.slow, .duration.slowest { color: var(--danger); }
  .tags { display: flex; flex-wrap: wrap; gap: var(--s1); margin: var(--s1) 0 0; padding: 0; list-style: none; }
  .tags li { color: var(--muted); font: 12px var(--mono); }
</style>
