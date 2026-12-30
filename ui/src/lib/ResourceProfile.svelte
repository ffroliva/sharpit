<script lang="ts">
  // Runtime Insights' Profile resources screen (ported from BootUI `views/components/ResourceProfile.vue`).
  // Reads status on mount without starting a session; polls only while state === 'RUNNING' and stops on unmount.
  import { onDestroy, onMount } from 'svelte';
  import { ApiError, del, field, get, isPanelAccessError, post } from './api';
  import { describeLoadError } from './loadError';
  import { panelActionReason } from './panelState';
  import {
    durationLabel,
    elapsedPercent,
    formatBytes,
    formatDurationNanos,
    formatNumber,
    formatShare,
    formatSignedBytes,
    formatSignedCount,
    formatSignedMicros,
    formatSignedPoints,
    frameLabel,
    isValidResourceProfile,
    outsideShare,
    pinningSummary,
    profileDiffBadge,
    profileRows,
    remainingSeconds,
    requestShare,
    samplerLabel,
    stoppedEarly,
  } from './resourceProfile';
  import type { Panel, RuntimeResourceProfile } from './types';

  let {
    panel = undefined,
    readOnly = undefined,
    readOnlyReason = undefined,
  }: {
    panel?: Panel | Partial<Panel> | null;
    readOnly?: boolean;
    readOnlyReason?: string | null;
  } = $props();

  const PATH = 'runtime-insights/resource-profile';
  const POLL_MILLIS = 2000;
  const BASELINE_STORAGE_KEY = 'sharpit:resource-profile:pinned-baseline';

  let profile = $state<RuntimeResourceProfile | null>(null);
  let error = $state<string | null>(null);
  let busy = $state(false);
  let showComparison = $state(true);
  let baselineLost = $state(false);
  let now = $state(Date.now());

  let poll: ReturnType<typeof setTimeout> | null = null;
  let tick: ReturnType<typeof setInterval> | null = null;
  let disposed = false;
  let actionEpoch = 0;
  let readEpoch = 0;

  const isReadOnly = $derived.by(() => {
    if (readOnly !== undefined) return readOnly;
    if (panel !== undefined) return panelActionReason(panel) !== null;
    return false;
  });
  const effectiveReadOnlyReason = $derived.by(() => {
    if (readOnly !== undefined) return readOnly ? (readOnlyReason || 'This panel is read-only.') : null;
    if (panel !== undefined) return panelActionReason(panel);
    return null;
  });

  const state = $derived(profile?.state ?? null);
  const running = $derived(state === 'RUNNING');
  const rows = $derived(profileRows(profile));
  const share = $derived(requestShare(profile));
  const outsidePct = $derived(outsideShare(profile));
  const sampler = $derived(samplerLabel(profile?.sampler));
  const length = $derived(durationLabel(profile?.maxDurationSeconds ?? 30));
  const remaining = $derived(remainingSeconds(profile, now));
  const progress = $derived(elapsedPercent(profile, now));
  const finished = $derived(profile?.finishedAt ? new Date(profile.finishedAt).toLocaleTimeString() : null);
  const earlyDuration = $derived.by(() => {
    if (!profile || !stoppedEarly(profile) || profile.startedAt == null || profile.finishedAt == null) return null;
    const seconds = Math.round(Math.max(0, profile.finishedAt - profile.startedAt) / 1000);
    return seconds >= 1 ? `stopped early after ${seconds} s` : 'stopped early';
  });
  const routesHidden = $derived(
    (profile?.limitations ?? []).some((limitation) =>
      limitation.startsWith('The http-exchanges panel is disabled, so the samples are not listed by route'),
    ),
  );
  const framesHidden = $derived(
    (profile?.limitations ?? []).some((limitation) =>
      /METADATA_ONLY|frames? (?:are |were )?(?:hidden|omitted|withheld)/i.test(limitation),
    ),
  );
  const summary = $derived.by(() => {
    const p = profile;
    if (!p) return '';
    const sampleNoun = p.cpuSamples === 1 ? 'sample' : 'samples';
    const parts = [`${formatNumber(p.cpuSamples)} ${sampleNoun} of threads that were not waiting`];
    if (share != null) parts.push(`${share} % of them while a request ran`);
    let text = `${parts.join(', ')}, joined to ${formatNumber(p.requests)} ${p.requests === 1 ? 'request' : 'requests'}`;
    if (sampler) text += ` · ${sampler}`;
    if (earlyDuration) text += ` · ${earlyDuration}`;
    if (finished) text += ` · ended ${finished}`;
    return `${text}.`;
  });
  const outsideLine = $derived.by(() => {
    const p = profile;
    if (!p || p.outsideSamples <= 0) return null;
    const noun = p.outsideSamples === 1 ? 'sample' : 'samples';
    const pct = outsidePct != null ? ` (${outsidePct} % of total)` : '';
    return `Other (outside requests): ${formatNumber(p.outsideSamples)} ${noun}${pct}.`;
  });
  const pinning = $derived(pinningSummary(profile));
  const showPinning = $derived(profile?.virtualThreadPinningSupported === true);
  const hasAllocation = $derived(rows.some((row) => row.allocatedBytes !== null));
  const baselinePinned = $derived(profile?.baselinePinned === true);
  const hasBaseline = $derived(baselinePinned || profile?.baselineFinishedAt != null);
  const baselineEnded = $derived(
    profile?.baselineFinishedAt ? new Date(profile.baselineFinishedAt).toLocaleTimeString() : null,
  );
  const comparison = $derived(profile?.comparison ?? null);
  const comparisonEnded = $derived(
    comparison?.baselineFinishedAt ? new Date(comparison.baselineFinishedAt).toLocaleTimeString() : null,
  );
  const hasComparisonAllocation = $derived(
    (comparison?.routes ?? []).some(
      (row) => row.baselineAllocatedBytes !== null || row.currentAllocatedBytes !== null || row.deltaAllocatedBytes !== null,
    ),
  );

  function readStoredBaseline(): string | null {
    try {
      return sessionStorage.getItem(BASELINE_STORAGE_KEY);
    } catch {
      return null;
    }
  }

  function writeStoredBaseline(marker: string) {
    try {
      sessionStorage.setItem(BASELINE_STORAGE_KEY, marker);
    } catch {
      // storage may be unavailable
    }
  }

  function clearStoredBaseline() {
    try {
      sessionStorage.removeItem(BASELINE_STORAGE_KEY);
    } catch {
      // storage may be unavailable
    }
  }

  function readErrorMessage(e: unknown, context: string): string {
    if (isPanelAccessError(e)) return `${context}: ${e.message}`;
    if (e instanceof ApiError) {
      const detail = field(e.body, 'reason') ?? field(e.body, 'message') ?? field(e.body, 'error') ?? e.message;
      return `${context}: ${detail}`;
    }
    return `${context}: ${describeLoadError(e)}`;
  }

  function actionErrorMessage(e: unknown, context: string): string {
    if (isPanelAccessError(e)) return `${context}: ${e.message}`;
    if (e instanceof ApiError) {
      const detail = field(e.body, 'reason') ?? field(e.body, 'message') ?? field(e.body, 'error');
      return detail ?? `${context}: ${e.message}`;
    }
    return `${context}: ${describeLoadError(e)}`;
  }

  function show(result: unknown) {
    if (!isValidResourceProfile(result)) {
      throw new Error('Invalid resource profile response.');
    }
    if (disposed) return;
    if (result.baselinePinned === true) {
      writeStoredBaseline(String(result.baselineFinishedAt ?? result.finishedAt ?? 1));
      baselineLost = false;
    } else if (
      (result.state === 'IDLE' || result.state === 'COMPLETED') &&
      result.baselineFinishedAt == null &&
      readStoredBaseline() !== null
    ) {
      baselineLost = true;
      clearStoredBaseline();
    }
    profile = result;
  }

  function cancelSchedule() {
    if (poll !== null) clearTimeout(poll);
    if (tick !== null) clearInterval(tick);
    poll = null;
    tick = null;
  }

  function schedule() {
    cancelSchedule();
    if (disposed || busy || profile?.state !== 'RUNNING') return;
    now = Date.now();
    tick = setInterval(() => {
      if (!disposed && !busy) now = Date.now();
    }, 1000);
    poll = setTimeout(() => void load(), POLL_MILLIS);
  }

  export async function load({ preserveError = false }: { preserveError?: boolean } = {}): Promise<void> {
    if (disposed || (busy && !preserveError)) return;
    const action = actionEpoch;
    const read = ++readEpoch;
    const current = () => !disposed && action === actionEpoch && read === readEpoch;
    try {
      const result = await get<unknown>(PATH);
      if (!current()) return;
      show(result);
      if (!preserveError) error = null;
    } catch (e) {
      if (!current()) return;
      const failure = readErrorMessage(e, 'Unable to read the resource profile');
      error = preserveError && error ? `${error} ${failure}` : failure;
    } finally {
      if (current()) schedule();
    }
  }

  async function act(path: string, message: string, method: 'POST' | 'DELETE' = 'POST'): Promise<void> {
    if (disposed || busy || isReadOnly) return;
    const action = ++actionEpoch;
    ++readEpoch;
    cancelSchedule();
    busy = true;
    error = null;
    try {
      const result = method === 'DELETE' ? await del<unknown>(path) : await post<unknown>(path);
      if (disposed || action !== actionEpoch) return;
      if (method === 'DELETE') {
        clearStoredBaseline();
        baselineLost = false;
      }
      show(result);
    } catch (e) {
      if (disposed || action !== actionEpoch) return;
      error = actionErrorMessage(e, message);
      // Network errors, malformed/invalid 2xx answers, and 5xx failures leave the server outcome uncertain.
      const unknownOutcome = !(e instanceof ApiError) || e.status >= 500 || (e.status >= 200 && e.status < 300);
      if (unknownOutcome) {
        error += ' The action outcome is unknown; reading the current profile without retrying the action.';
        await load({ preserveError: true });
      }
    } finally {
      if (!disposed && action === actionEpoch) {
        busy = false;
        schedule();
      }
    }
  }

  export const start = () => act(PATH, 'Unable to start the resource profile', 'POST');
  export const stop = () => act(`${PATH}/stop`, 'Unable to stop the resource profile', 'POST');
  export const pinBaseline = () => act(`${PATH}/baseline`, 'Unable to pin the baseline recording', 'POST');
  export const clearBaseline = () => act(`${PATH}/baseline`, 'Unable to clear the baseline recording', 'DELETE');

  onMount(() => {
    void load();
  });

  onDestroy(() => {
    disposed = true;
    ++actionEpoch;
    ++readEpoch;
    cancelSchedule();
  });
</script>

<section class="insight-profile" aria-labelledby="insight-profile-title" aria-busy={busy}>
  <div class="profile-head">
    <div class="insight-profile-intro">
      <h2 id="insight-profile-title">Profile resources</h2>
      <p class="sm muted intro-copy">
        Records samples of threads that were not waiting for {length}, then splits them by route. Nothing records until
        you start it.
      </p>
      <ol class="insight-profile-steps sm muted">
        <li class:step-done={running || state === 'COMPLETED'}>Start the session</li>
        <li class:step-active={running} class:step-done={state === 'COMPLETED'}>
          Use the app for {length} — only requests you make now are sampled
        </li>
        <li class:step-active={state === 'COMPLETED'}>See which routes had the most samples</li>
      </ol>
    </div>

    <div class="profile-actions">
      {#if state === 'COMPLETED'}
        <button
          type="button"
          class="insight-profile-pin-baseline"
          disabled={busy || isReadOnly}
          title={effectiveReadOnlyReason ?? 'Pin this completed recording as the baseline for subsequent recordings'}
          onclick={() => void pinBaseline()}
        >
          {baselinePinned && !comparison ? 'Pinned as baseline' : 'Pin as baseline'}
        </button>
      {/if}
      {#if !running && hasBaseline}
        <button
          type="button"
          class="insight-profile-clear-baseline"
          disabled={busy || isReadOnly}
          title={effectiveReadOnlyReason ?? 'Clear the retained baseline recording'}
          onclick={() => void clearBaseline()}
        >
          Clear baseline
        </button>
      {/if}
      {#if running}
        <button
          type="button"
          class="insight-profile-stop"
          disabled={busy || isReadOnly}
          title={effectiveReadOnlyReason ?? undefined}
          onclick={() => void stop()}
        >
          Stop now
        </button>
      {:else}
        <button
          type="button"
          class="primary insight-profile-start"
          disabled={busy || isReadOnly || state === 'UNAVAILABLE' || !profile}
          title={effectiveReadOnlyReason ?? undefined}
          onclick={() => void start()}
        >
          {state === 'COMPLETED' ? 'Profile again' : 'Profile resources'}
        </button>
      {/if}
    </div>
  </div>

  <div aria-live="polite" class="profile-status">
    {#if error}
      <p class="notice danger sm" role="alert">{error}</p>
    {/if}
    {#if isReadOnly && effectiveReadOnlyReason}
      <p class="sm muted read-only-reason">{effectiveReadOnlyReason}</p>
    {/if}
    {#if baselineLost}
      <p class="notice warn sm" role="status" data-testid="resource-profile-baseline-lost">
        The previously pinned baseline is no longer held by the server (for example, after an application reload or
        restart). Run a new session and pin it again to compare.
      </p>
    {/if}

    {#if state === 'UNAVAILABLE' && profile}
      <p class="sm muted insight-profile-reason">{profile.reason}</p>
    {:else if state === 'FAILED' && profile}
      <p class="notice danger sm" role="alert">{profile.reason}</p>
    {:else if running}
      <div class="insight-profile-running">
        <div
          class="insight-profile-progress"
          role="progressbar"
          aria-label="Profile resources session"
          aria-valuenow={progress}
          aria-valuemin={0}
          aria-valuemax={100}
        >
          <div class="progress-fill" style:width={`${progress}%`}></div>
        </div>
        <p class="sm">
          Recording · {remaining} s left. Use the application now: only requests that run during the session are
          sampled.
        </p>
      </div>
    {:else if state === 'COMPLETED' && profile}
      <p class="sm insight-profile-summary">{summary}</p>
      {#if outsideLine}
        <p class="sm muted insight-profile-outside">{outsideLine}</p>
      {/if}
      {#if pinning}
        <p class="sm muted insight-profile-pinning">{pinning}</p>
      {/if}

      {#if !rows.length && !routesHidden}
        <p class="sm muted">
          No request samples were attributed to listed routes during the session. Click "Profile again" and use the
          application — click through the pages you want measured — while it records.
        </p>
      {/if}

      {#if rows.length}
        <div class="table-wrap">
          <table class="insight-profile-table">
            <thead>
              <tr>
                <th scope="col">Route</th>
                <th scope="col" class="num">Requests</th>
                <th scope="col">Samples</th>
                {#if hasAllocation}
                  <th scope="col" class="num">Allocated</th>
                {/if}
                {#if showPinning}
                  <th scope="col">Virtual-thread pinning</th>
                {/if}
                <th scope="col">Hottest sampled frame</th>
              </tr>
            </thead>
            <tbody>
              {#each rows as row, i (`${i}:${row.route}`)}
                <tr class:insight-profile-top={row.top}>
                  <td>
                    <code class="insight-profile-route">{row.route}</code>
                    {#if row.virtualThreads}
                      <span
                        class="tag muted vt-tag"
                        title="Sampled on a virtual thread, whose scope readings cannot measure it"
                      >
                        virtual threads
                      </span>
                    {/if}
                  </td>
                  <td class="num">{formatNumber(row.requests)}</td>
                  <td class="insight-profile-samples-col">
                    <span class="insight-share">
                      <span class="insight-share-track" aria-hidden="true">
                        <span
                          class="insight-share-bar"
                          class:insight-share-bar-top={row.top}
                          style:width={`${row.share}%`}
                        ></span>
                      </span>
                      <span class="num insight-profile-samples">
                        {formatNumber(row.cpuSamples)} · {row.shareLabel}
                      </span>
                    </span>
                  </td>
                  {#if hasAllocation}
                    <td class="num">{formatBytes(row.allocatedBytes)}</td>
                  {/if}
                  {#if showPinning}
                    <td class="insight-profile-pinned">
                      {#if (row.pinnedEvents ?? 0) > 0}
                        <span class="num">{formatNumber(row.pinnedEvents)} {row.pinnedEvents === 1 ? 'pin' : 'pins'} · {row.pinnedDurationMicros == null ? 'unknown' : formatDurationNanos(row.pinnedDurationMicros * 1000)}</span>
                        {#if row.pinnedFrames.length}
                          <div class="sm frame-list">
                            <code title={row.pinnedFrames[0]!.frame}>{frameLabel(row.pinnedFrames[0]!.frame)}</code>
                            {#if row.pinnedFrames.length > 1}
                              <details>
                                <summary class="muted">{row.pinnedFrames.length - 1} more</summary>
                                <ol class="sub-frames">
                                  {#each row.pinnedFrames.slice(1) as frame, fi (`${fi}:${frame.frame}`)}
                                    <li>
                                      <code title={frame.frame}>{frameLabel(frame.frame)}</code>
                                      <span class="muted"> · {formatNumber(frame.samples)}</span>
                                    </li>
                                  {/each}
                                </ol>
                              </details>
                            {/if}
                          </div>
                        {/if}
                      {:else}
                        <span class="muted sm">{row.pinnedEvents == null ? 'Unknown' : 'None'}</span>
                      {/if}
                    </td>
                  {/if}
                  <td class="insight-profile-frame">
                    {#if row.hotFrames.length}
                      <code title={row.hotFrames[0]!.frame}>{frameLabel(row.hotFrames[0]!.frame)}</code>
                      {#if row.hotFrames.length > 1}
                        <details class="sm">
                          <summary class="muted">{row.hotFrames.length - 1} more</summary>
                          <ol class="sub-frames">
                            {#each row.hotFrames.slice(1) as frame, fi (`${fi}:${frame.frame}`)}
                              <li>
                                <code title={frame.frame}>{frameLabel(frame.frame)}</code>
                                <span class="muted"> · {formatNumber(frame.samples)}</span>
                              </li>
                            {/each}
                          </ol>
                        </details>
                      {/if}
                    {:else}
                      <span class="muted sm">{framesHidden ? 'Hidden by exposure policy' : 'No frame sampled'}</span>
                    {/if}
                  </td>
                </tr>
              {/each}
            </tbody>
          </table>
        </div>
      {/if}

      {#if profile.routesOmitted > 0}
        <p class="sm muted">
          {formatNumber(profile.routesOmitted)} more {profile.routesOmitted === 1 ? 'route' : 'routes'} not listed.
        </p>
      {/if}

      {#if baselinePinned && !comparison}
        <p class="sm insight-profile-baseline-note" data-testid="resource-profile-baseline-pinned-note">
          <strong>Pinned as baseline recording</strong>{#if baselineEnded}{' '}(ended {baselineEnded}){/if}. Click
          "Profile again" and exercise the application to compare against this recording.
        </p>
      {/if}

      {#if comparison}
        <section
          class="insight-profile-diff"
          aria-labelledby="insight-profile-diff-title"
          data-testid="resource-profile-comparison"
        >
          <div class="diff-head">
            <div class="diff-title-group">
              <h2 id="insight-profile-diff-title" class="sub">Compared with baseline recording</h2>
              <span class="tag muted">
                {comparison.baselineSource === 'PINNED' ? 'Pinned baseline' : 'Previous recording'}{#if comparisonEnded}{' '}· ended {comparisonEnded}{/if}
              </span>
            </div>
            <label class="sm diff-switch" for="resource-profile-diff-toggle">
              <input
                id="resource-profile-diff-toggle"
                type="checkbox"
                role="switch"
                bind:checked={showComparison}
              />
              Show comparison
            </label>
          </div>

          {#if showComparison}
            <p class="sm muted diff-summary">
              Samples of threads that were not waiting:
              <strong class="ink">
                {formatNumber(comparison.baselineCpuSamples)} → {formatNumber(profile.cpuSamples)}
              </strong>
              ({formatSignedCount(comparison.deltaCpuSamples)}) · Joined requests:
              <strong class="ink">
                {formatNumber(comparison.baselineRequests)} → {formatNumber(profile.requests)}
              </strong>
              ({formatSignedCount(comparison.deltaRequests)}){#if showPinning && comparison.baselinePinnedEvents != null}{' '}· Virtual-thread pins:
                <strong class="ink">
                  {formatNumber(comparison.baselinePinnedEvents)} → {formatNumber(profile.pinnedEvents)}
                </strong>
                ({formatSignedCount(comparison.deltaPinnedEvents)}, {formatSignedMicros(comparison.deltaPinnedDurationMicros)}){/if}.
            </p>

            {#if !comparison.routes.length && !routesHidden}
              <p class="sm muted">Neither recording attributed samples to a listed route.</p>
            {:else if comparison.routes.length}
              <div class="table-wrap">
                <table class="insight-profile-diff-table">
                  <thead>
                    <tr>
                      <th scope="col">Route</th>
                      <th scope="col" class="num">Sample share</th>
                      {#if hasComparisonAllocation}
                        <th scope="col" class="num">Allocated</th>
                      {/if}
                      {#if showPinning}
                        <th scope="col" class="num">Virtual-thread pinning</th>
                      {/if}
                      <th scope="col">Hot frame changes</th>
                    </tr>
                  </thead>
                  <tbody>
                    {#each comparison.routes as diffRow, i (`${i}:${diffRow.route}`)}
                      {@const routeBadge = profileDiffBadge(diffRow.status)}
                      <tr>
                        <td>
                          <div class="route-cell">
                            <code class="insight-profile-route">{diffRow.route}</code>
                            {#if routeBadge}
                              <span class={`tag ${routeBadge.tone}`}>{routeBadge.label}</span>
                            {/if}
                          </div>
                        </td>
                        <td class="num">
                          <div class="diff-pair">
                            <span>{formatShare(diffRow.baselineCpuShare)} → {formatShare(diffRow.currentCpuShare)}</span>
                            <span
                              class="sm diff-sub"
                              class:danger={diffRow.deltaCpuShare > 0 && diffRow.status === 'GREW'}
                              class:ok={diffRow.deltaCpuShare < 0 && diffRow.status === 'SHRANK'}
                              class:muted={!(diffRow.deltaCpuShare > 0 && diffRow.status === 'GREW') && !(diffRow.deltaCpuShare < 0 && diffRow.status === 'SHRANK')}
                            >
                              {formatSignedPoints(diffRow.deltaCpuShare)} · {formatSignedCount(diffRow.deltaCpuSamples)} samples
                            </span>
                          </div>
                        </td>
                        {#if hasComparisonAllocation}
                          <td class="num">
                            {#if diffRow.baselineAllocatedBytes != null || diffRow.currentAllocatedBytes != null}
                              <div class="diff-pair">
                                <span>
                                  {formatBytes(diffRow.baselineAllocatedBytes)} → {formatBytes(diffRow.currentAllocatedBytes)}
                                </span>
                                <span
                                  class="sm diff-sub"
                                  class:danger={(diffRow.deltaAllocatedBytes ?? 0) > 0 && diffRow.status === 'GREW'}
                                  class:ok={(diffRow.deltaAllocatedBytes ?? 0) < 0 && diffRow.status === 'SHRANK'}
                                  class:muted={!((diffRow.deltaAllocatedBytes ?? 0) > 0 && diffRow.status === 'GREW') && !((diffRow.deltaAllocatedBytes ?? 0) < 0 && diffRow.status === 'SHRANK')}
                                >
                                  {formatSignedBytes(diffRow.deltaAllocatedBytes)}
                                </span>
                              </div>
                            {:else}
                              <span class="muted sm">—</span>
                            {/if}
                          </td>
                        {/if}
                        {#if showPinning}
                          <td class="num">
                            {#if (diffRow.baselinePinnedEvents ?? 0) > 0 || (diffRow.currentPinnedEvents ?? 0) > 0}
                              <div class="diff-pair">
                                <span>
                                  {formatNumber(diffRow.baselinePinnedEvents)} → {formatNumber(diffRow.currentPinnedEvents)} pins
                                </span>
                                <span
                                  class="sm diff-sub"
                                  class:danger={(diffRow.deltaPinnedEvents ?? 0) > 0 || (diffRow.deltaPinnedDurationMicros ?? 0) > 0}
                                  class:ok={(diffRow.deltaPinnedEvents ?? 0) < 0 && (diffRow.deltaPinnedDurationMicros ?? 0) <= 0}
                                  class:muted={!((diffRow.deltaPinnedEvents ?? 0) > 0 || (diffRow.deltaPinnedDurationMicros ?? 0) > 0) && !((diffRow.deltaPinnedEvents ?? 0) < 0 && (diffRow.deltaPinnedDurationMicros ?? 0) <= 0)}
                                >
                                  {formatSignedCount(diffRow.deltaPinnedEvents)} · {formatSignedMicros(diffRow.deltaPinnedDurationMicros)}
                                </span>
                              </div>
                            {:else}
                              <span class="muted sm">None</span>
                            {/if}
                          </td>
                        {/if}
                        <td class="insight-profile-frame">
                          {#if diffRow.frameChanges.length}
                            <ul class="frame-changes">
                              {#each diffRow.frameChanges as fc, fi (`${fi}:${fc.frame}`)}
                                {@const frameBadge = profileDiffBadge(fc.status)}
                                <li class="frame-change sm">
                                  {#if frameBadge}
                                    <span class={`tag ${frameBadge.tone}`}>{frameBadge.shortLabel}</span>
                                  {/if}
                                  <code title={fc.frame}>{frameLabel(fc.frame)}</code>
                                  <span class="muted num">
                                    {formatNumber(fc.baselineSamples)} → {formatNumber(fc.currentSamples)} ({formatSignedCount(fc.deltaSamples)})
                                  </span>
                                </li>
                              {/each}
                            </ul>
                          {:else}
                            <span class="muted sm">No hot frame change</span>
                          {/if}
                        </td>
                      </tr>
                    {/each}
                  </tbody>
                </table>
              </div>
            {/if}

            {#if comparison.routesOmitted > 0}
              <p class="sm muted">
                {formatNumber(comparison.routesOmitted)} more {comparison.routesOmitted === 1 ? 'route' : 'routes'} not
                listed in comparison.
              </p>
            {/if}
          {/if}
        </section>
      {/if}

      {#if profile.limitations.length}
        <ul class="sm muted insight-profile-limitations">
          {#each profile.limitations as limitation, i (`${i}:${limitation}`)}
            <li>{limitation}</li>
          {/each}
        </ul>
      {/if}
    {/if}
  </div>
</section>

<style>
  .insight-profile {
    padding: var(--s3) var(--s4);
  }
  .profile-head {
    display: flex;
    flex-wrap: wrap;
    justify-content: space-between;
    align-items: flex-start;
    gap: var(--s2) var(--s4);
  }
  .insight-profile-intro {
    max-width: 80ch;
  }
  .insight-profile-intro h2 {
    margin: 0 0 var(--s1);
    font-size: 14.5px;
    line-height: 20px;
    font-weight: 600;
  }
  .intro-copy {
    margin: 0 0 var(--s2);
  }
  .insight-profile-steps {
    display: flex;
    flex-wrap: wrap;
    gap: var(--s1) var(--s4);
    margin: 0;
    padding: 0;
    list-style: none;
    counter-reset: insight-profile-step;
  }
  .insight-profile-steps li {
    counter-increment: insight-profile-step;
  }
  .insight-profile-steps li::before {
    content: counter(insight-profile-step) '. ';
    font-weight: 600;
  }
  .step-active {
    color: var(--ink);
    font-weight: 600;
  }
  .step-done {
    text-decoration: line-through;
  }
  .profile-actions {
    display: flex;
    flex-wrap: wrap;
    align-items: center;
    gap: var(--s2);
  }
  .profile-status {
    margin-top: var(--s3);
  }
  .profile-status > p {
    margin: 0 0 var(--s2);
    max-width: 80ch;
  }
  .profile-status > p.notice {
    max-width: none;
    border: 1px solid var(--line);
    border-radius: var(--radius);
  }
  .insight-profile-running {
    margin: var(--s2) 0;
  }
  .insight-profile-progress {
    height: 8px;
    max-width: 32rem;
    background: var(--rail);
    border: 1px solid var(--line);
    border-radius: var(--radius);
    overflow: hidden;
    margin-bottom: var(--s2);
  }
  .progress-fill {
    height: 100%;
    background: var(--accent);
  }
  .table-wrap {
    overflow-x: auto;
    margin: var(--s2) 0;
  }
  .insight-profile-route {
    white-space: nowrap;
  }
  .vt-tag {
    margin-left: var(--s1);
  }
  .insight-profile-top td:first-child code,
  .insight-profile-top .insight-profile-samples {
    font-weight: 600;
  }
  .insight-profile-samples-col {
    min-width: 12rem;
    width: 30%;
  }
  .insight-profile-frame,
  .insight-profile-pinned {
    min-width: 12rem;
  }
  .insight-share {
    display: flex;
    align-items: center;
    gap: var(--s2);
  }
  .insight-share-track {
    position: relative;
    flex: 1 1 auto;
    height: 8px;
    background: var(--rail);
    border-radius: 2px;
    overflow: hidden;
  }
  .insight-share-bar {
    position: absolute;
    inset: 0 auto 0 0;
    min-width: 2px;
    background: var(--muted);
    border-radius: 2px;
  }
  .insight-share-bar-top {
    background: var(--accent);
  }
  .insight-profile-samples {
    flex: 0 0 auto;
    min-width: 5.5rem;
  }
  .frame-list {
    margin-top: var(--s1);
  }
  .sub-frames {
    list-style: none;
    margin: var(--s1) 0 0;
    padding: 0;
  }
  .insight-profile-baseline-note {
    padding: var(--s2) var(--s3);
    background: var(--rail);
    border: 1px solid var(--line);
    border-radius: var(--radius);
  }
  .insight-profile-diff {
    margin-top: var(--s4);
    padding-top: var(--s3);
    border-top: 1px solid var(--line);
  }
  .diff-head {
    display: flex;
    flex-wrap: wrap;
    align-items: center;
    justify-content: space-between;
    gap: var(--s2) var(--s4);
  }
  .diff-title-group {
    display: flex;
    flex-wrap: wrap;
    align-items: center;
    gap: var(--s2);
  }
  h2.sub {
    margin: 0;
    font-size: 13px;
    line-height: 20px;
    font-weight: 600;
  }
  .diff-switch {
    display: inline-flex;
    align-items: center;
    gap: var(--s1);
    min-height: 24px;
    cursor: pointer;
  }
  .diff-summary {
    margin: var(--s2) 0;
    max-width: 80ch;
  }
  .ink {
    color: var(--ink);
  }
  .route-cell {
    display: flex;
    flex-wrap: wrap;
    align-items: center;
    gap: var(--s2);
  }
  .diff-pair {
    display: flex;
    flex-direction: column;
    align-items: flex-end;
  }
  .diff-sub {
    font-weight: 600;
    white-space: nowrap;
  }
  .frame-changes {
    list-style: none;
    margin: 0;
    padding: 0;
    display: flex;
    flex-direction: column;
    gap: var(--s1);
  }
  .frame-change {
    display: flex;
    flex-wrap: wrap;
    align-items: center;
    gap: var(--s1);
  }
  .insight-profile-limitations {
    margin: var(--s2) 0 0;
    padding-left: var(--s4);
    max-width: 80ch;
  }
</style>
