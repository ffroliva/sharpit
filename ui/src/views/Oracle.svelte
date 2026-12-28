<script lang="ts">
  // BootUI 2.8.0 Oracle.vue. Opening the page shows the stored report; only the button starts a read, and nothing polls.
  import OracleSource from '../components/OracleSource.svelte';
  import PanelShell from '../components/PanelShell.svelte';
  import { ApiError, errorText, field, get, post } from '../lib/api';
  import { scannedWhen, sourceLabels } from '../lib/format';
  import { loader } from '../lib/load.svelte';
  import { incompleteReasons, onlyRowLimits, statusClass, statusLabel } from '../lib/oracle';
  import type { Report } from '../lib/oracle';
  import { panelActionReason } from '../lib/panelState';
  import { clock } from '../lib/status';
  import type { Panel } from '../lib/types';

  let { panel }: { panel: Panel } = $props();

  const stored = loader(() => get<Report>('oracle'));
  $effect(() => void stored.reload());

  const actionReason = $derived(panelActionReason(panel));
  let latest = $state<Report | null>(null); // the POST answers the report it read: no second GET
  let reading = $state(false);
  let busy = $state<string | null>(null);
  let failure = $state<string | null>(null);
  let announced = $state('');

  const report = $derived(latest ?? stored.data);
  const labels = $derived(sourceLabels(report?.dataSources ?? []));
  const limited = $derived(!!report && onlyRowLimits(report));
  const status = $derived(report ? (limited ? 'Limited results' : statusLabel(report.status)) : '');
  const incomplete = $derived(!limited && (report?.status === 'PARTIAL' || report?.status === 'ERROR'));

  /** The only call that connects to Oracle; GET serves the last read. */
  async function read() {
    if (reading || actionReason || stored.loading) return;
    reading = true;
    busy = failure = null;
    announced = 'Reading Oracle…';
    try {
      latest = await post<Report>('oracle/read');
      announced = `Oracle read finished: ${status}.`;
    } catch (e) {
      announced = '';
      if (e instanceof ApiError && e.status === 409) busy = field(e.body, 'message') ?? 'Another Oracle read is running.';
      else failure = errorText(e, 'Oracle could not be read.');
    } finally {
      reading = false;
    }
  }
</script>

<PanelShell {panel} title={panel.title} loading={stored.loading} error={latest ? null : stored.error} onretry={stored.reload}>
  {#snippet controls()}
    <!-- aria-disabled, not disabled, while it reads: a browser takes the focus from a disabled button -->
    <button
      class="primary" type="button" onclick={read} disabled={stored.loading || !!actionReason}
      title={actionReason ?? undefined} aria-disabled={reading || undefined} aria-busy={reading || undefined}
    >{reading ? 'Reading…' : 'Run Oracle read'}</button>
  {/snippet}
  <p class="visually-hidden" role="status">{announced}</p>
  {#if busy}<p class="notice warn" role="status">{busy}</p>{/if}
  {#if failure}<p class="notice danger" role="alert">{failure}</p>{/if}
  {#if report}
    {#if (busy || failure) && report.readAt}
      <p class="sm muted meta">The last completed report is still shown below. No retry runs automatically.</p>
    {/if}
    {#if report.status === 'DISABLED'}
      <div class="empty"><p class="lead">Oracle cannot be read</p><p>{report.message}</p></div>
    {:else}
      <p class="sm muted meta"><strong>Pack-free read-only observations, not an assessment.</strong> {report.disclaimer}</p>
      {#if report.status === 'NOT_READ'}
        <div class="empty">
          <p class="lead">No Oracle data yet</p>
          <p>
            Run the Oracle read to inspect the connected Oracle Database (19c and later; tested live on Oracle Database
            Free). sharpit never queries AWR (<code>DBA_HIST_*</code>), ASH (<code>V$ACTIVE_SESSION_HISTORY</code>), or SQL
            Monitor.
          </p>
          {#if report.message}<p class="muted">{report.message}</p>{/if}
        </div>
      {:else}
        <p class="sm muted meta">
          <span class={['tag', limited ? 'muted' : statusClass(report.status)]}>{status}</span>
          {#if report.readAt}last read {scannedWhen(report.readAt)} ·{' '}{/if}{#if report.readStartedAt}collection began {clock(report.readStartedAt)} ·{' '}{/if}{report.dataSourcesRead} datasource{report.dataSourcesRead === 1 ? '' : 's'} read
        </p>
        {#if incomplete}
          <div class="reasons">
            <strong class={statusClass(report.status)}>{report.status === 'ERROR' ? 'Read failed.' : 'Incomplete read.'}</strong>
            <ul class="sm">{#each incompleteReasons(report, labels) as reason}<li>{reason}</li>{/each}</ul>
          </div>
        {:else if !limited && report.limitations.length}
          <details class="reasons">
            <summary>What this read does not cover ({report.limitations.length})</summary>
            <ul class="sm">{#each report.limitations as reason}<li>{reason}</li>{/each}</ul>
          </details>
        {/if}
        {#each report.dataSources as source, index}<OracleSource {source} {index} label={labels[index]!} />{/each}
        {#if report.diagnostics.length}
          <section class="block" aria-label="Read diagnostics">
            <h2>Read diagnostics ({report.diagnostics.length})</h2>
            <ul class="sm">
              {#each report.diagnostics as item}
                <li><span class="tag">{item.level}</span> <span class="mono">{item.source}</span> {item.message ?? ''}</li>
              {/each}
            </ul>
          </section>
        {/if}
      {/if}
    {/if}
  {/if}
</PanelShell>

<style>
  .meta { margin: 0; padding: var(--s2) var(--s4) 0; }
  .reasons { padding: var(--s2) var(--s4) 0; }
  ul { margin: 0; padding: var(--s1) var(--s4) var(--s2) var(--s6); }
  li { overflow-wrap: anywhere; }
</style>
