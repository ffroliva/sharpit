<script lang="ts">
  import { untrack } from 'svelte';
  import PanelShell from '../components/PanelShell.svelte';
  import { errorText, get } from '../lib/api';
  import { hideDialog, showDialog } from '../lib/dialog';
  import { trapTab } from '../lib/focusTrap';
  import { loader } from '../lib/load.svelte';
  import {
    emptyTimelineMessage,
    extraJournalNotes,
    gcPauseLabel,
    gcPauseTiming,
    isJournalProfile,
    ormSummary,
    routeStanding,
    timelineBar,
    timelineTiming,
    touchedGroups,
  } from '../lib/requestTimeline';
  import {
    NOT_SELECTED_PROFILE_WARNING,
    UNKNOWN_SAMPLED_PROFILE_WARNING,
    encodeRequestIdPath,
    hasNotSelectedRequests,
    isRequestIdCandidate,
    requestSamplingState,
    samplingBanner,
  } from '../lib/sampling';
  import { scrollable } from '../lib/scrollable';
  import { openStream } from '../lib/sse';
  import { clock } from '../lib/status';
  import type { ActivityEntry, ActivityReport, RequestJournalProfile, RequestProfile } from '../lib/types';

  let { q = '', request = '' }: { q?: string; request?: string } = $props();

  // svelte-ignore state_referenced_locally (the view is remounted when the route's q changes)
  let query = $state(q);
  let type = $state('');
  let severity = $state('');
  let profile = $state<RequestProfile | null>(null);
  let profileError = $state<string | null>(null);
  let profileId = $state<string | null>(null);
  let profileLoading = $state(false);
  let journal = $state<RequestJournalProfile | null>(null);
  let journalLoading = $state(false);
  let drawer = $state<HTMLDialogElement>();
  let opener: HTMLElement | null = null;
  let pointerStartedOnBackdrop = false;
  let profileSeq = 0;

  const report = loader(() => get<ActivityReport>('activity', { type, severity, q: query }));
  $effect(() => {
    void report.reload();
  });
  $effect(() => {
    const stream = openStream('api/activity/stream', { onUpdate: () => void report.reload() });
    return () => {
      stream.close();
      profileSeq++;
    };
  });
  $effect(() => {
    const id = request.trim();
    if (id) untrack(() => void loadProfileById(id, null));
  });

  function onDialogKeydown(event: KeyboardEvent) {
    if (event.key === 'Escape') {
      event.preventDefault();
      close();
    }
  }

  function onWindowKeydown(event: KeyboardEvent) {
    if (event.key === 'Tab' && drawer) trapTab(drawer, event);
  }

  async function loadProfileById(id: string, openerEl?: HTMLElement | null) {
    const seq = ++profileSeq;
    if (openerEl !== undefined) opener = openerEl;
    const wasOpen = profileId !== null;
    profileId = id;
    profileLoading = true;
    profile = null;
    profileError = null;
    journal = null;
    journalLoading = false;
    if (!wasOpen && drawer) {
      showDialog(drawer);
      drawer.focus();
    }
    try {
      const next = await get<RequestProfile>(`activity/request/${encodeRequestIdPath(id)}`);
      if (seq !== profileSeq || profileId === null) return;
      profile = next;
      if (next.available) void loadJournal(next.request?.requestId ?? id, seq);
    } catch (e) {
      if (seq !== profileSeq || profileId === null) return;
      profileError = errorText(e);
    } finally {
      if (seq === profileSeq && profileId !== null) {
        profileLoading = false;
        drawer?.focus(); // BootUI's focusDrawer(): focus moves to the drawer after every load, stepping included
      }
    }
  }

  async function loadJournal(id: string, seq: number) {
    journalLoading = true;
    try {
      const loaded = await get<unknown>(`activity/request/${encodeRequestIdPath(id)}/journal`);
      if (seq !== profileSeq || profileId === null) return;
      if (isJournalProfile(loaded)) journal = loaded;
    } catch {
      // Older or journal-disabled servers degrade cleanly: the base request profile remains visible.
    } finally {
      if (seq === profileSeq && profileId !== null) journalLoading = false;
    }
  }

  function loadProfile(entry: ActivityEntry, openerEl?: HTMLElement | null) {
    void loadProfileById(entry.id, openerEl);
  }

  function open(entry: ActivityEntry, event: MouseEvent) {
    loadProfile(entry, event.currentTarget as HTMLElement);
  }

  function close() {
    if (profileId === null) return;
    profileSeq++;
    profileId = null;
    profileLoading = false;
    profile = null;
    profileError = null;
    journal = null;
    journalLoading = false;
    if (drawer) hideDialog(drawer);
    const target = opener;
    opener = null;
    target?.focus?.(); // BootUI's closeProfile(): no fallback when the opener is gone
  }

  const profileableEntries = $derived(report.data?.entries.filter((entry) => entry.type === 'REQUEST' && entry.profileable) ?? []);
  const profileIndex = $derived(profileId ? profileableEntries.findIndex((entry) => entry.id === profileId) : -1);
  function stepProfile(direction: -1 | 1) {
    const entry = profileableEntries[profileIndex + direction];
    if (entry) loadProfile(entry);
  }
  const kpi = (v: number | string | null | undefined, unit = '') => (v === null || v === undefined ? '—' : `${v}${unit}`);
  const sevClass = { ERROR: 'danger', WARN: 'warn', SLOW: 'warn', OK: 'muted' } as const;
  const groups = $derived([...(profile?.sqlGroups ?? [])].sort((a, b) => Number(b.potentialNPlusOne) - Number(a.potentialNPlusOne)));
  const banner = $derived(report.data && samplingBanner(report.data.sampling));
  // The live region is outside the shell, which drops its content on an error, and stays empty until the state changes.
  let announcement = $state('');
  let lastState: string | undefined;
  $effect(() => {
    if (!banner) return;
    if (lastState && lastState !== banner.state) announcement = `Adaptive sampling ${banner.state}`;
    lastState = banner.state;
  });
  const notSelected = $derived(report.data !== null && hasNotSelectedRequests(report.data.sampling));
  const lookupId = $derived(isRequestIdCandidate(query) ? query.trim() : null);
  const sampleState = $derived(requestSamplingState(profile));
  const orm = $derived(ormSummary(journal?.orm));
  const standing = $derived(routeStanding(journal?.routeComparison));
  const touched = $derived(touchedGroups(journal?.touched));
  const extraNotes = $derived(extraJournalNotes(profile?.notes ?? [], journal?.notes ?? []));
  const barTone = (sev: string) => {
    const upper = sev.toUpperCase();
    if (upper === 'ERROR') return 'danger';
    if (upper === 'WARN' || upper === 'SLOW') return 'warn';
    return 'ok';
  };
</script>

<svelte:window onkeydown={profileId !== null ? onWindowKeydown : undefined} />

<PanelShell title="Live Activity" loading={report.loading} error={report.error} onretry={report.reload} count={report.data ? `${report.data.entries.length} entries` : null}>
  {#snippet controls()}
    <div class="grow">
      <label class="visually-hidden" for="activity-q">Filter activity</label>
      <input id="activity-q" class="panel-filter" type="search" placeholder="Filter by path, SQL or request id" bind:value={query} autocomplete="off" spellcheck="false" />
    </div>
    <select aria-label="Type" bind:value={type}>
      <option value="">All types</option><option>REQUEST</option><option>SQL</option><option>EXCEPTION</option>
    </select>
    <select aria-label="Severity" bind:value={severity}>
      <option value="">All severities</option><option>OK</option><option>WARN</option><option>SLOW</option><option>ERROR</option>
    </select>
  {/snippet}
  {#if report.data}
    {@const r = report.data}
    {#if banner}
      <p class="sampling-status sm muted">
        <span class="tag" class:warn={banner.state !== 'quiet'}>{banner.state}</span>
        <span>{banner.summary}</span>
      </p>
    {/if}
    <p class="kpis sm muted">
      {#if notSelected}
        {r.kpis.requestsPerMinute == null ? 'unknown' : r.kpis.requestsPerMinute} requests/min ·
        {r.kpis.errorRatePercent == null ? 'unknown errors' : `${r.kpis.errorRatePercent}% errors (sampled)`} ·
        p50 {r.kpis.p50LatencyMs == null ? 'unknown' : `${r.kpis.p50LatencyMs} ms`} · p95
        {r.kpis.p95LatencyMs == null ? 'unknown' : `${r.kpis.p95LatencyMs} ms`}{#if typeof r.kpis.latencySampleCount === 'number' && r.kpis.latencySampleCount > 0}{' '}over {r.kpis.latencySampleCount.toLocaleString()} sampled {r.kpis.latencySampleCount === 1 ? 'request' : 'requests'}{:else if r.kpis.p50LatencyMs != null || r.kpis.p95LatencyMs != null}{' '}(sampled){/if} ·
        slowest {kpi(r.kpis.slowestEndpoint)} {kpi(r.kpis.slowestEndpointMs, ' ms')}
      {:else}
        {kpi(r.kpis.requestsPerMinute)} requests/min · {kpi(r.kpis.errorRatePercent, '%')} errors · p50 {kpi(r.kpis.p50LatencyMs, ' ms')} · p95
        {kpi(r.kpis.p95LatencyMs, ' ms')} · slowest {kpi(r.kpis.slowestEndpoint)} {kpi(r.kpis.slowestEndpointMs, ' ms')}
      {/if}
      {#if r.sources.length}· sources: {r.sources.join(', ')}{/if}
    </p>
    {#each r.warnings as w}<p class="notice warn">{w}</p>{/each}
    {#if r.entries.length === 0}
      {#if notSelected}
        <div class="empty">
          <p class="lead">No recorded entries in this feed</p>
          <p>
            Adaptive sampling does not record every request. None was recorded yet, or no recorded entry matches the
            current filter.
          </p>
          {#if lookupId}
            <p>
              <button
                type="button"
                onclick={(event) => void loadProfileById(lookupId, event.currentTarget as HTMLElement)}
              >
                Look up request {lookupId}
              </button>
            </p>
          {/if}
        </div>
      {:else}
        <div class="empty"><p class="lead">No requests captured yet</p><p>Call your app, then come back. This feed updates by itself.</p></div>
      {/if}
    {:else}
      <table aria-label="Activity">
        <thead><tr><th>Time</th><th>Type</th><th>Severity</th><th>Summary</th><th class="num">Duration</th></tr></thead>
        <tbody>
          {#each r.entries as e (e.id)}
            <tr>
              <td class="mono">{clock(e.timestamp)}</td>
              <td>{e.type}</td>
              <td class={sevClass[e.severity]}>{e.severity.toLowerCase()}</td>
              <td class="mono shrink">
                {#if e.profileable}<button class="link" onclick={(event) => open(e, event)}>{e.summary}</button>{:else}{e.summary}{/if}
                {#if e.sqlNPlusOneSuspected}<span class="tag warn">N+1</span>{/if}
              </td>
              <td class="num">{e.durationMs === null ? '' : `${e.durationMs} ms`}</td>
            </tr>
          {/each}
        </tbody>
      </table>
    {/if}
  {/if}
</PanelShell>
{#if banner}<p class="visually-hidden" role="status">{announcement}</p>{/if}

<dialog
  bind:this={drawer}
  class="drawer profile"
  tabindex="-1"
  aria-modal="true"
  aria-label="Request profile"
  onkeydown={onDialogKeydown}
  onpointerdown={(event) => (pointerStartedOnBackdrop = event.target === drawer)}
  onclick={(event) => {
    if (event.target === drawer && pointerStartedOnBackdrop) close();
    pointerStartedOnBackdrop = false;
  }}
  onclose={() => {
    if (profileId !== null) close();
  }}
>
  {#if profileId !== null}
    <div class="drawer-body">
    <header class="panel-head">
      <h2>{profile?.request?.summary ?? 'Request profile'}</h2>
      {#if profileIndex >= 0 && profileableEntries.length > 1}
        <span class="profile-nav" role="group" aria-label="Step between profileable entries">
          <button class="link" aria-label="Previous profileable entry" disabled={profileIndex <= 0} onclick={() => stepProfile(-1)}>Previous</button>
          <button class="link" aria-label="Next profileable entry" disabled={profileIndex >= profileableEntries.length - 1} onclick={() => stepProfile(1)}>Next</button>
        </span>
      {/if}
      <button class="link" onclick={close}>Close</button>
    </header>
    {#if profileError}<p class="danger" role="alert">{profileError}</p>
    {:else if profileLoading || !profile}<p class="muted" role="status">Loading…</p>
    {:else if !profile.available}
      {#if profile.childrenSampled === false}
        <p class="notice warn" role="status">{profile.unavailableReason ?? 'Request was not recorded because adaptive sampling left it out'}</p>
      {:else}
        <p class="muted">{profile.unavailableReason ?? 'No profile available'}</p>
      {/if}
    {:else}
      {#if sampleState !== 'sampled'}
        <p class="notice warn sm" role="status">
          {sampleState === 'not-selected' ? NOT_SELECTED_PROFILE_WARNING : UNKNOWN_SAMPLED_PROFILE_WARNING}
        </p>
      {/if}
      {#if profile.timing}
        {@const t = profile.timing}
        {#if sampleState !== 'sampled'}
          {#if (t.sqlCount ?? 0) > 0}
            <p class="sm">
              {sampleState === 'not-selected' ? 'Recorded failed or slow SQL' : 'Recorded SQL'}:
              {t.sqlMs == null ? 'unknown' : `${t.sqlMs} ms`} of
              {t.totalMs == null ? 'unknown' : `${t.totalMs} ms`} ({t.sqlCount}
              {t.sqlCount === 1 ? 'statement' : 'statements'}, share unknown)
            </p>
          {:else}
            <p class="sm muted">
              Request duration {t.totalMs == null ? 'unknown' : `${t.totalMs} ms`} · SQL share unknown
            </p>
          {/if}
        {:else}
          <p class="sm">SQL {t.sqlMs} ms of {t.totalMs} ms ({t.sqlCount} statements{t.sqlPercent === null ? '' : `, ${t.sqlPercent}%`})</p>
          <div class="bar" role="img" aria-label="SQL {t.sqlMs} ms of {t.totalMs} ms"><span style:width="{Math.min(100, t.sqlPercent ?? 0)}%"></span></div>
        {/if}
      {/if}
      {#if groups.length}
        <div class="groups" use:scrollable role="region" aria-label="SQL statements">
          {#each groups as g}
            <div class="group">
              <code class="sql">{g.sql}</code>
              <span class="sm muted">{g.executions} executions · {g.totalDurationMillis} ms total · max {g.maxDurationMillis} ms</span>
              {#if g.potentialNPlusOne}<span class="tag warn">potential N+1</span>{/if}
              {#each g.callSites as site}<span class="sm muted mono">{site}</span>{/each}
            </div>
          {/each}
        </div>
      {/if}
      {#each profile.exceptions as x}<p class="danger sm">{x.exceptionClassName}: {x.message}</p>{/each}
      {#if journalLoading && !journal}
        <p class="sm muted" role="status">Loading timeline…</p>
      {:else if journal}
        {#if !journal.available}
          <p class="sm muted">{journal.unavailableReason ?? 'Runtime journal timeline unavailable.'}</p>
        {:else}
          {#if standing || orm}
            <dl class="facts sm journal-facts">
              {#if standing}
                <dt>Against its route</dt>
                <dd><span class:warn={standing.slow}>{standing.standing}</span> <span class="muted">· {standing.figures}</span></dd>
              {/if}
              {#if orm}
                <dt>ORM</dt>
                <dd><span class:warn={orm.warn}>{orm.sessions}</span> <span class="muted">· {orm.details}</span></dd>
              {/if}
            </dl>
          {/if}
          <section class="journal-section" aria-label="Request timeline">
            <h2>Timeline</h2>
            {#if journal.timeline.length === 0 && journal.gcPauses.length === 0}
              <p class="sm muted journal-pad">{emptyTimelineMessage(sampleState)}</p>
            {:else}
              <ol class="timeline sm">
                {#each journal.timeline as item}
                  {@const bar = timelineBar(item.offsetMillis, item.durationMicros, journal.durationMicros)}
                  <li class="timeline-row">
                    <span class="tag mono timeline-source">{item.source}</span>
                    <span class="timeline-work">
                      <code class="timeline-label">{item.label}</code>
                      {#if item.detail}<span class="muted"> · {item.detail}</span>{/if}
                    </span>
                    <span class="timeline-track" aria-hidden="true">
                      {#if bar}
                        <span
                          class={`timeline-bar ${barTone(item.severity)}`}
                          class:instant={bar.width === null}
                          style:left={`${bar.left}%`}
                          style:width={bar.width === null ? undefined : `${bar.width}%`}
                        ></span>
                      {/if}
                    </span>
                    <span class="timeline-when num muted">{timelineTiming(item)}</span>
                  </li>
                {/each}
                {#each journal.gcPauses as pause}
                  {@const bar = pause.retained ? timelineBar(pause.offsetMillis, pause.pauseMillis == null ? null : pause.pauseMillis * 1_000, journal.durationMicros) : null}
                  <li class="timeline-row">
                    <span class="tag mono timeline-source">gc</span>
                    <span class="timeline-work">
                      <span class="timeline-label">{gcPauseLabel(pause)}</span>
                      {#if pause.cause}<span class="muted"> · {pause.cause}</span>{/if}
                    </span>
                    <span class="timeline-track" aria-hidden="true">
                      {#if bar}
                        <span
                          class="timeline-bar gc"
                          class:instant={bar.width === null}
                          style:left={`${bar.left}%`}
                          style:width={bar.width === null ? undefined : `${bar.width}%`}
                        ></span>
                      {/if}
                    </span>
                    <span class="timeline-when num muted">{gcPauseTiming(pause)}</span>
                  </li>
                {/each}
              </ol>
            {/if}
          </section>
          {#if touched.length}
            <section class="journal-section" aria-label="Touched resources">
              <h2>Touched</h2>
              <dl class="facts sm journal-facts">
                {#each touched as group}
                  <dt>{group.label}</dt>
                  <dd class="touched-values">
                    {#each group.values as val}<code class="touched-item">{val}</code>{/each}
                  </dd>
                {/each}
              </dl>
            </section>
          {/if}
        {/if}
      {/if}
      {#each profile.notes as n}<p class="sm muted">{n}</p>{/each}
      {#each extraNotes as n}<p class="sm muted">{n}</p>{/each}
    {/if}
    </div>
  {/if}
</dialog>

<style>
  .sampling-status {
    display: flex;
    flex-wrap: wrap;
    align-items: center;
    gap: var(--s2);
    margin: 0;
    padding: var(--s2) var(--s4);
    border-bottom: 1px solid var(--line);
  }
  .kpis, .group { padding: var(--s2) var(--s4); margin: 0; }
  .groups { overflow-x: auto; }
  .group { display: flex; flex-wrap: wrap; gap: var(--s2); align-items: baseline; border-top: 1px solid var(--line); }
  .sql { overflow-wrap: anywhere; flex-basis: 100%; }
  .bar { height: 6px; margin: 0 var(--s4) var(--s2); background: var(--line); border-radius: 2px; overflow: hidden; }
  .bar span { display: block; height: 100%; background: var(--accent); }
  .profile-nav { display: inline-flex; gap: var(--s2); }
  .journal-section { border-top: 1px solid var(--line); padding-bottom: var(--s2); }
  .journal-facts { padding: var(--s2) var(--s4); }
  .journal-pad { margin: 0; padding: 0 var(--s4) var(--s2); }
  .timeline { list-style: none; margin: 0; padding: 0; }
  .timeline-row {
    display: grid;
    grid-template-columns: 6.5rem minmax(0, 1.4fr) minmax(80px, 1fr) auto;
    gap: var(--s2);
    align-items: center;
    padding: var(--s1) var(--s4);
    border-top: 1px solid var(--line);
  }
  .timeline-source { justify-self: start; color: var(--muted); }
  .timeline-work { min-width: 0; overflow-wrap: anywhere; }
  .timeline-label { overflow-wrap: anywhere; }
  .timeline-track { position: relative; height: 12px; background: var(--rail); border-radius: 2px; }
  .timeline-bar { position: absolute; top: 2px; bottom: 2px; min-width: 2px; border-radius: 2px; } /* optical inset inside track */
  .timeline-bar.ok { background: var(--ok); }
  .timeline-bar.warn { background: var(--warn); }
  .timeline-bar.danger { background: var(--danger); }
  .timeline-bar.gc { background: var(--muted); }
  .timeline-bar.instant { width: 2px; }
  .timeline-when { white-space: nowrap; }
  .touched-values { display: flex; flex-wrap: wrap; gap: var(--s1) var(--s2); }
  .touched-item { overflow-wrap: anywhere; }
  @media (max-width: 720px) {
    .journal-facts { padding: var(--s2); grid-template-columns: 1fr; gap: var(--s1); }
    .journal-pad { padding: 0 var(--s2) var(--s2); }
    .timeline-row {
      grid-template-columns: auto 1fr;
      padding: var(--s2);
      gap: var(--s1) var(--s2);
    }
    .timeline-when { grid-row: 1; grid-column: 2; justify-self: end; }
    .timeline-work { grid-column: 1 / -1; }
    .timeline-track { grid-column: 1 / -1; }
  }
</style>
