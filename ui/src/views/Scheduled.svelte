<script lang="ts">
  import PanelShell from '../components/PanelShell.svelte';
  import { get } from '../lib/api';
  import { loader } from '../lib/load.svelte';

  interface ScheduledTask { runnable: string; triggerType: string; expression: string | null; initialDelayMs: number | null; timeUnit: string | null }
  interface ScheduledReport { schedulingPresent: boolean; total: number; tasks: ScheduledTask[] }
  let query = $state('');
  const report = loader(() => get<ScheduledReport>('scheduled'));
  $effect(() => { void report.reload(); });

  const filtered = (tasks: ScheduledTask[]) => {
    const value = query.trim().toLowerCase();
    return tasks.filter((task) => [task.runnable, task.triggerType, task.expression ?? ''].some((field) => field.toLowerCase().includes(value)));
  };
  const formatDuration = (value: number | null, timeUnit: string | null) => {
    if (value === null) return '—';
    return timeUnit === 's' ? `${value / 1000} s` : `${value} ms`;
  };
  const formatExpression = (task: ScheduledTask) => {
    if (!task.expression) return '—';
    if (task.triggerType === 'CRON') return task.expression;
    const numeric = Number(task.expression);
    if (Number.isNaN(numeric)) return task.expression;
    return task.timeUnit === 's' ? `${numeric / 1000} s` : `${numeric} ms`;
  };
</script>

<PanelShell title="Scheduled Tasks" loading={report.loading} error={report.error} onretry={report.reload} count={report.data?.schedulingPresent ? `${filtered(report.data.tasks).length} / ${report.data.total} tasks` : null}>
  {#snippet controls()}
    <label class="visually-hidden" for="scheduled-q">Filter scheduled tasks</label>
    <input id="scheduled-q" class="panel-filter" type="search" aria-label="Filter scheduled tasks" placeholder="Filter by runnable name or expression…" bind:value={query} autocomplete="off" spellcheck="false" />
    <button onclick={report.reload}>Refresh</button>
  {/snippet}
  {#if report.data}
    {#if !report.data.schedulingPresent}
      <div class="empty" role="status"><p class="lead">No scheduling detected on the classpath.</p></div>
    {:else if report.data.total === 0}
      <div class="empty" role="status"><p class="lead">No scheduled tasks registered.</p></div>
    {:else if filtered(report.data.tasks).length === 0}
      <div class="empty" role="status"><p class="lead">No scheduled tasks match your filter.</p></div>
    {:else}
      <div class="table-wrap">
        <table>
          <thead><tr><th scope="col">Runnable</th><th scope="col">Trigger Type</th><th scope="col">Expression/Interval</th><th scope="col">Initial Delay</th></tr></thead>
          <tbody>
            {#each filtered(report.data.tasks) as task, index (`${task.runnable}-${task.triggerType}-${task.expression}-${index}`)}
              <tr><td class="mono">{task.runnable}</td><td>{task.triggerType}</td><td>{formatExpression(task)}</td><td>{formatDuration(task.initialDelayMs, task.timeUnit)}</td></tr>
            {/each}
          </tbody>
        </table>
      </div>
    {/if}
  {/if}
</PanelShell>

<style>
  .table-wrap { overflow-x: auto; }
  table { width: 100%; border-collapse: collapse; }
  th { position: sticky; top: 0; background: var(--rail); z-index: var(--z-sticky); text-align: left; font-weight: 600; }
  th, td { padding: var(--s1) var(--s2); border-bottom: 1px solid var(--line); vertical-align: top; }
  tbody tr:hover { background: var(--sel); }
</style>
