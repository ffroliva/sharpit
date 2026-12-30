<script module lang="ts">
  import { get } from '../lib/api';
  import type { PoolSizingReport } from '../lib/types';

  // Building the report can take more than a second. It is shared while it loads, so opening the tab again or pressing
  // Refresh twice waits for the same answer.
  let pending: Promise<PoolSizingReport> | null = null;
  const ask = () =>
    (pending ??= get<PoolSizingReport>('database-connection-pools/sizing').finally(() => (pending = null)));
</script>

<script lang="ts">
  // The "Pool sizing" tab (BootUI 2.8.0 PoolSizingGuidance.vue): what the recorded checkouts say about each pool. It is
  // mounted only while its tab is open, because the report reads the whole recorded window.
  import { tick } from 'svelte';
  import AiExportPreview from './AiExportPreview.svelte';
  import { loader } from '../lib/load.svelte';
  import { figures, poolSizingMarkdown, statusOf } from '../lib/poolSizing';
  import { href } from '../lib/route';
  import type { PoolSizing } from '../lib/types';

  const report = loader(ask);
  let busy = $state(false);
  let preview = $state<{ index: number; markdown: string; omissions: string[] } | null>(null);
  let opener: HTMLElement | null = null;

  async function refresh() {
    busy = true;
    preview = null; // it shows the report that is being replaced
    await report.reload();
    busy = false;
  }
  $effect(() => {
    void refresh();
  });

  const positionOf = (index: number) => `${index + 1} of ${report.data!.pools.length}`;
  function openPreview(event: MouseEvent, pool: PoolSizing, index: number) {
    opener = event.currentTarget as HTMLElement;
    preview = { index, ...poolSizingMarkdown(pool, report.data!.framework, positionOf(index)) };
  }
  async function closePreview() {
    preview = null;
    await tick();
    opener?.focus();
  }
</script>

{#if report.error}
  <p class="notice danger" role="alert">
    {report.data ? 'This is the last loaded report; the refresh failed' : 'Could not load the pool sizing report'}: {report.error}
    <button aria-disabled={busy} onclick={refresh}>Retry</button>
  </p>
{/if}
{#if report.data}
  <!-- aria-disabled, not disabled: a disabled button would drop keyboard focus to <body> -->
  <p class="actions"><button aria-disabled={busy} aria-busy={busy} onclick={refresh}>Refresh</button></p>
  {#if !report.data.poolLibraryPresent}
    <div class="empty"><p class="lead">No pool library</p><p>SQLAlchemy 2.0 or later is not imported by this application.</p></div>
  {:else if report.data.pools.length === 0}
    <div class="empty"><p class="lead">No database engine registered</p><p>Pass your SQLAlchemy engines to sharpit, or let the app run a query first.</p></div>
  {/if}
  {#each report.data.pools as pool, i}
    {@const status = statusOf(pool)}
    <section class="block" aria-label={pool.poolName}>
      <header>
        <h2 class="mono">{pool.poolName}</h2>
        <span class="sm muted position">Pool {positionOf(i)}</span>
        <span class="tag {status.tone}">{status.label}</span>
        <button onclick={(event) => openPreview(event, pool, i)}>Copy for AI</button>
        {#if pool.runtimeInsightsObservationId}<a href={href('runtime-insights')}>See pool-demand in Runtime Insights</a>{/if}
      </header>
      {#if preview?.index === i}
        <AiExportPreview markdown={preview.markdown} omissions={preview.omissions} onclose={closePreview} />
      {:else}
        <p><strong>{pool.headline}</strong></p>
        {#if pool.explanation}<p>{pool.explanation}</p>{/if}
        <dl class="sm">
          {#each figures(pool) as [label, value]}<dt>{label}</dt><dd>{value}</dd>{/each}
        </dl>
        <p class="sm muted">{pool.configuration.mappingNote} {pool.configuration.reloadRequirement}</p>
        <h2 class="sub">Limitations</h2>
        <ul class="sm">{#each pool.limitations as limitation}<li>{limitation}</li>{/each}</ul>
        <h2 class="sub">Steps to verify</h2>
        <ol class="sm">{#each pool.validationSteps as step}<li>{step}</li>{/each}</ol>
      {/if}
    </section>
  {/each}
{:else if !report.error}
  <div class="empty" role="status"><p class="muted">Loading pool sizing…</p></div>
{/if}

<style>
  .actions { margin: 0; padding: var(--s2) var(--s4) 0; }
  .block { padding: var(--s3) var(--s4); }
  .block p { margin: var(--s2) 0; max-width: 100ch; }
  header { display: flex; flex-wrap: wrap; gap: var(--s2); align-items: center; }
  h2 { margin: 0; overflow-wrap: anywhere; }
  h2.sub { margin: var(--s3) 0 var(--s1); font-size: 13px; font-weight: 600; }
  dl { display: grid; grid-template-columns: auto 1fr; gap: 0 var(--s3); margin: var(--s2) 0; }
  dd { margin: 0; }
  ul, ol { margin: 0; padding-left: var(--s6); max-width: 100ch; }
</style>
