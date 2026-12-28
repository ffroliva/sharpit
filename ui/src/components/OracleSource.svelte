<script lang="ts">
  // One data source of the Oracle report (BootUI 2.8.0 Oracle.vue, the article of a datasource).
  import { clock } from '../lib/status';
  import {
    changeDelta, changeOf, metricValue, rowLimitMessage, sectionStatus, sessionCohort, sourceStatus, statusClass,
    statusLabel, vitalMetrics,
  } from '../lib/oracle';
  import type { Metric, Section, Source } from '../lib/oracle';
  import { oracleColumns, scopeOf } from '../lib/oracleColumns';
  import type { Column, Row } from '../lib/oracleColumns';
  import ObservationTable from './ObservationTable.svelte';

  // Two data sources can share a (masked) name, so ids and the open section go by `index`, never by the name, and
  // the name that is shown and announced is `label`.
  let { source, index, label }: { source: Source; index: number; label: string } = $props();

  let chosen = $state('sessions');
  let copied = $state<string | null>(null);
  let copyFailed = $state<string | null>(null);

  const vital = $derived(source.sections.find((part) => part.id === 'vital-signs'));
  const parts = $derived(source.sections.filter((part) => part.id !== 'vital-signs'));
  const open = $derived(parts.find((part) => part.id === chosen) ?? parts[0]);
  const [first, others] = $derived(vitalMetrics(source));
  const cohort = $derived(sessionCohort(source));
  const numbered = (name: string | null, number: string | null) => (name && number ? `${name} (#${number})` : name);
  const facts = $derived<[string, string | null][]>([
    ['Version', source.serverVersion],
    ['Container', numbered(source.containerName, source.containerId)],
    ['Instance', numbered(source.instanceName, source.instanceNumber)],
    ['Schema', source.schemaName],
    ['Session user', source.sessionUser],
    ['Role', source.databaseRole],
    ['Service', source.serviceName],
  ]);

  const TABLES: Record<string, [columns: Column[], rows: (source: Source) => Row[], explanation: string]> = {
    sessions: [oracleColumns.sessions, (s) => s.sessions,
      'Live V$SESSION, V$TRANSACTION, and V$SESSTAT open-cursor counts. sharpit flags its own probe SID rather than hiding it so totals reconcile with connection pools.'],
    statements: [oracleColumns.statements, (s) => s.statements,
      'Pack-free V$SQLSTATS cursors with mandatory literal redaction. Rows/fetch shows the driver’s fetch-size behavior; Force signature variants highlight unparameterized SQL. A text is withheld under METADATA_ONLY exposure, when the read covers the whole container, or when its literals cannot be removed.'],
    waits: [oracleColumns.waits, (s) => s.waitEvents,
      'Foreground non-idle waits from V$CON_SYSTEM_EVENT / V$SYSTEM_EVENT, with interval deltas between reads and zero ASH / DBA_HIST_* queries.'],
    tables: [oracleColumns.tables, (s) => s.tables,
      'ALL_TABLES optimizer estimates, ALL_TAB_MODIFICATIONS DML counts since last analyze, and table + LOB segment bytes without COUNT(*).'],
    indexes: [oracleColumns.indexes, (s) => s.indexes,
      'Catalog structure, partition usability, foreign-key backing, and sampled DBA_INDEX_USAGE counters. Absent sampled reads never mean safe to drop.'],
    storage: [oracleColumns.storage, (s) => s.tablespaces,
      'Tablespace capacity from DBA_TABLESPACE_USAGE_METRICS (or schema quotas) plus 10-minute V$UNDOSTAT ORA-01555 intervals, without scanning DBA_FREE_SPACE.'],
    settings: [oracleColumns.settings, (s) => s.settings,
      'Fixed safe allow-list from V$PARAMETER alongside session-versus-database NLS parameters.'],
  };
  const empty = $derived(
    open?.reason
      ? 'No rows were retained; this incomplete read does not establish absence.'
      : 'No rows were observed within this read’s scope.',
  );

  function move(event: KeyboardEvent, at: number) {
    const last = parts.length - 1;
    const to = { ArrowRight: at === last ? 0 : at + 1, ArrowLeft: at === 0 ? last : at - 1, Home: 0, End: last }[event.key];
    if (to === undefined) return;
    event.preventDefault();
    chosen = parts[to]!.id;
    (event.currentTarget as HTMLElement).parentElement?.querySelectorAll<HTMLElement>('[role="tab"]')[to]?.focus();
  }

  async function copy(part: Section) {
    copied = copyFailed = null;
    try {
      await navigator.clipboard.writeText(part.hint ?? '');
      copied = part.id;
    } catch {
      copyFailed = part.id;
    }
  }
</script>

{#snippet guidance(part: Section)}
  {#if part.reason}<p class="sm">{part.reason}</p>{/if}
  {#if part.hint}
    <p class="sm muted">
      {part.hint}
      {#if part.hint.includes('GRANT READ ON')}
        <button type="button" onclick={() => copy(part)}>{copied === part.id ? 'Copied' : 'Copy grant guidance'}</button>
      {/if}
    </p>
    {#if copyFailed === part.id}<p class="sm danger" role="alert">The browser blocked the clipboard, so nothing was copied. Select the text above.</p>{/if}
  {/if}
{/snippet}

{#snippet metrics(list: Metric[])}
  <dl class="metrics">
    {#each list as metric}
      {@const change = changeOf(source, metric)}
      <div>
        <dt class="sm muted">{metric.label}</dt>
        <dd class="mono">{metricValue(metric)}{#if change}{' '}<span class="muted">({changeDelta(change)})</span>{/if}</dd>
        {#if metric.scope !== 'CONTAINER' && metric.scope !== 'INSTANCE'}<dd class="sm muted">{scopeOf(metric.scope)}</dd>{/if}
      </div>
    {/each}
  </dl>
{/snippet}

<section class="block source" aria-label={`${label} datasource`}>
  <h2 class="mono">{label}</h2>
  <p>
    <span class={['tag', statusClass(sourceStatus(source))]}>{statusLabel(sourceStatus(source))}</span>
    {#if source.racCluster}<span class="tag warn" title="sharpit queries V$ on the connected instance only, never cross-instance GV$.">RAC · single-instance view</span>{/if}
    {#if source.statisticsLevel === 'BASIC'}<span class="tag warn">STATISTICS_LEVEL=BASIC</span>{/if}
    {#if source.readAt}<span class="sm muted">observed {clock(source.readAt)}</span>{/if}
  </p>
  {#if source.message}<p class="sm">{source.message}</p>{/if}

  {#if source.sections.length}
    <dl class="metrics">
      {#each facts as [name, value]}
        <div><dt class="sm muted">{name}</dt><dd class={value ? 'mono' : 'muted'}>{value ?? 'not known'}</dd></div>
      {/each}
    </dl>

    <h2>Vital signs</h2>
    <p class="sm muted">
      {#if vital}<span class={['tag', statusClass(sectionStatus(vital))]}>{statusLabel(sectionStatus(vital))}</span>{/if}
      Container and instance counters include other clients · do not sum across pools
    </p>
    {#if vital}{@render guidance(vital)}{/if}
    {@render metrics(first)}
    <p class="sm muted">— means unknown or unavailable, not zero. V$ views are live memory structures, not a read-consistent snapshot.</p>
  {/if}

  {#if open}
    <div role="tablist" class="tabs" aria-label={`${label} sections`}>
      {#each parts as part, at}
        <button
          role="tab" type="button" id={`oracle-${index}-tab-${part.id}`} aria-controls={`oracle-${index}-panel`}
          aria-selected={part === open} tabindex={part === open ? 0 : -1}
          onclick={() => (chosen = part.id)} onkeydown={(event) => move(event, at)}
        >
          {part.title}
          {#if part.status === 'AVAILABLE'}<span class="muted" title="Retained rows">{part.rowCount}</span>{/if}
          {#if sectionStatus(part) !== 'AVAILABLE'}<span class={['sm', statusClass(sectionStatus(part))]}>{statusLabel(sectionStatus(part))}</span>{/if}
        </button>
      {/each}
    </div>
    <div id={`oracle-${index}-panel`} role="tabpanel" aria-labelledby={`oracle-${index}-tab-${open.id}`}>
      <p class="sm muted">
        <span class={['tag', statusClass(sectionStatus(open))]}>{statusLabel(sectionStatus(open))}</span>
        {scopeOf(open.scope)}
      </p>
      {@render guidance(open)}
      {#if open.truncated}<p class="sm muted">{rowLimitMessage(open)}</p>{/if}
      {#if open.status !== 'AVAILABLE'}
        <p class="sm muted">This section was not read. Missing observations do not establish absence.</p>
      {:else if TABLES[open.id]}
        {@const [columns, rows, explanation] = TABLES[open.id]!}
        <p class="sm muted">{explanation}</p>
        {#if open.id === 'sessions'}
          <p class="sm">
            Retained cohort: {cohort.active} active · {cohort.inactive} inactive{#if cohort.other}{' '}· {cohort.other} in another or unknown state{/if}
            · {cohort.openTransactions} with open transaction · {cohort.blocked} blocked{#if source.probeSid}{' '}· sharpit probe SID <span class="mono">{source.probeSid}</span>{/if}
          </p>
        {/if}
        {#key open.id}
          <ObservationTable rows={rows(source)} {columns} label={`${label} ${open.title.toLowerCase()}`} {empty} />
        {/key}
        {#if open.id === 'sessions'}
          <h2>Contending enqueue locks (TX / TM)</h2>
          <p class="sm muted">
            Bounded V$LOCK rows where a session holds a blocking lock or waits on a lock request. No V$LOCK self-joins or
            row payloads are queried.
          </p>
          <ObservationTable rows={source.lockWaits} columns={oracleColumns.lockWaits} label={`${label} contending enqueue locks`} {empty} />
        {:else if open.id === 'storage'}
          <h2>Recent 10-minute undo intervals (V$UNDOSTAT)</h2>
          <p class="sm muted">
            Independent 10-minute buckets showing undo consumption, longest query length, and ORA-01555 snapshot-too-old
            or space errors without touching AWR history.
          </p>
          <ObservationTable rows={source.undoIntervals} columns={oracleColumns.undoIntervals} label={`${label} undo intervals`} {empty} />
        {/if}
      {/if}
    </div>
  {/if}

  {#if others.length}
    <details>
      <summary>Extended vital signs and DB time ({others.length})</summary>
      {@render metrics(others)}
    </details>
  {/if}
  {#if source.capabilities.length}
    <details>
      <summary>Collection capabilities and provenance ({source.capabilities.length})</summary>
      <ObservationTable rows={source.capabilities} columns={oracleColumns.capabilities} label={`${label} capabilities`} />
    </details>
  {/if}
  {#if source.changes.length}
    <details>
      <summary>Changes between compatible observations ({source.changes.length})</summary>
      <ul class="sm">
        {#each source.changes as change}
          <li>
            <span class="mono">{change.metric}: {changeDelta(change)}</span> · {scopeOf(change.scope)} ·
            {clock(change.previousReadAt)}–{clock(change.readAt)}{#if change.qualification}<span class="muted"> · {change.qualification}</span>{/if}
          </li>
        {/each}
      </ul>
    </details>
  {/if}
</section>

<style>
  h2 { overflow-wrap: anywhere; }
  p { margin: 0; padding: 0 var(--s4) var(--s2); overflow-wrap: anywhere; }
  .metrics {
    display: grid; grid-template-columns: repeat(auto-fill, minmax(11rem, 1fr)); gap: var(--s2) var(--s4);
    margin: 0; padding: 0 var(--s4) var(--s2);
  }
  .metrics dd { margin: 0; overflow-wrap: anywhere; }
  .tabs { display: flex; flex-wrap: wrap; gap: var(--s1); padding: var(--s2) var(--s4); }
  .tabs button[aria-selected='true'] { border-color: var(--accent); }
  details { padding: 0 0 var(--s2); }
  summary { padding: var(--s1) var(--s4); cursor: pointer; }
  ul { margin: 0; padding: 0 var(--s4) var(--s2) var(--s6); }
</style>
