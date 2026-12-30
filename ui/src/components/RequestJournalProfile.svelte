<script lang="ts">
  import { tick } from 'svelte';
  import {
    TIMELINE_PAGE_SIZE,
    emptyTimelineMessage,
    gcPauseLabel,
    gcPauseTiming,
    ormSummary,
    routeStanding,
    sliceTimeline,
    timelineBar,
    timelineCountText,
    timelineTiming,
    touchedGroups,
  } from '../lib/requestTimeline';
  import type { RequestSamplingState } from '../lib/sampling';
  import type { RequestJournalProfile } from '../lib/types';

  let {
    journal,
    loading = false,
    sampleState,
  }: {
    journal: RequestJournalProfile | null;
    loading?: boolean;
    sampleState: RequestSamplingState;
  } = $props();

  let visibleLimit = $state(TIMELINE_PAGE_SIZE);
  let list = $state<HTMLOListElement>();

  $effect(() => {
    void journal;
    visibleLimit = TIMELINE_PAGE_SIZE;
  });

  const orm = $derived(ormSummary(journal?.orm));
  const standing = $derived(routeStanding(journal?.routeComparison));
  const touched = $derived(touchedGroups(journal?.touched));
  const paged = $derived(sliceTimeline(journal?.timeline ?? [], journal?.gcPauses ?? [], visibleLimit));

  const barTone = (sev: string) => {
    const upper = sev.toUpperCase();
    if (upper === 'ERROR') return 'danger';
    if (upper === 'WARN' || upper === 'SLOW') return 'warn';
    return 'ok';
  };

  async function showMore(event: MouseEvent) {
    const button = event.currentTarget as HTMLButtonElement;
    const before = paged.shown;
    visibleLimit += TIMELINE_PAGE_SIZE;
    await tick();
    // Keep focus on the button while more remain; once it disappears, move focus to the first newly revealed row.
    if (!button.isConnected) {
      const row = list?.querySelectorAll<HTMLElement>('li')[before];
      if (row) {
        row.tabIndex = -1;
        row.focus();
      }
    }
  }
</script>

{#if loading && !journal}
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
      {#if paged.total === 0}
        <p class="sm muted journal-pad">{emptyTimelineMessage(sampleState)}</p>
      {:else}
        <ol bind:this={list} class="timeline sm">
          {#each paged.timeline as item}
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
          {#each paged.gcPauses as pause}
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
        {#if paged.remaining > 0}
          <div class="more sm timeline-more">
            <span class="muted">{timelineCountText(paged.shown, paged.total)}</span>
            <button type="button" onclick={showMore}>Show {paged.nextBatch.toLocaleString('en-US')} more</button>
          </div>
        {/if}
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

<style>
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
  .timeline-more { flex-wrap: wrap; border-top: 1px solid var(--line); }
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
    .timeline-more { padding: var(--s2); }
  }
</style>
