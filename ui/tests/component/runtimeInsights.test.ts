// @vitest-environment jsdom
import { expect, it } from 'vitest';
import shared from '../../../tests/fixtures/insights/default_list.json';
import insightsFixtures from '../../../tests/fixtures/insights/insights_ui_responses.json';
import samplingFixtures from '../../../tests/fixtures/sampling_ui_responses.json';
import type { RuntimeInsightObservation } from '../../src/lib/types';
import { harness, json, until } from './support';

const h = harness();
const report = { available: true, unavailableReason: null, window: { runId: 'run/1', firstEventAt: 1, lastEventAt: 2, retainedEvents: 5, requests: 2, evictedEvents: 0, droppedEvents: 0, unsampledRequests: 0 }, coverage: [{ source: 'sql', events: 2, byRequestId: 1, byExecutionId: 0, byTraceId: 0, unlinked: 1, dropped: 0 }], checks: [{ kind: 'sql', title: 'Slow queries', status: 'PARTIAL', eligibleRequests: 2, findings: 1, reason: 'Some requests were not sampled.' }, { kind: 'cache', title: 'Cache coverage', status: 'INSUFFICIENT', eligibleRequests: 0, findings: 0, reason: 'No cache events were captured.' }, { kind: 'exceptions', title: 'Exception patterns', status: 'UNAVAILABLE', eligibleRequests: 0, findings: 0, reason: 'Exception capture is unavailable.' }], observations: [{ id: 'obs/1', kind: 'sql', subject: 'query', status: 'PARTIAL', sentence: 'Query repeated', eligible: 2, affected: 1, minimumTier: 'standard', whatToCheck: ['Review query plan'], exemplarRequestIds: ['req/1'], evidenceRows: 1, limitations: ['Partial coverage'], listed: true, unlistedReason: null }], limitations: ['Only captured requests are analyzed.'], notExercised: ['POST /checkout'], notExercisedOmitted: 0 };

it('renders coverage and distinct check states, loads selected observation evidence, and opens with GET only', async () => {
  const views = import.meta.glob('../../src/views/*.svelte', { eager: true });
  const component = (views['../../src/views/RuntimeInsights.svelte'] as { default: Parameters<typeof h.mount>[0] }).default;
  h.route((url) => url === 'api/runtime-insights' ? json(200, report) : url.startsWith('api/runtime-insights/insights/') ? json(200, { available: true, unavailableReason: null, observation: report.observations[0], columns: ['sql', 'count'], rows: [{ cells: ['select 1', '2'] }], truncated: false }) : undefined);
  h.mount(component);
  await until(() => expect(h.text()).toContain('Query repeated'));
  expect(h.text()).toContain('INSUFFICIENT');
  expect(h.text()).toContain('UNAVAILABLE');
  expect(h.text()).toContain('Only captured requests are analyzed.');
  expect(h.text()).toContain('POST /checkout');
  expect(h.calls('POST')).toEqual([]);
  h.target.querySelector<HTMLButtonElement>('button[aria-label*="Query repeated"]')?.click();
  await until(() => expect(h.text()).toContain('select 1'));
  expect(h.calls('GET').some((url) => url.includes('api/runtime-insights/insights/obs%2F1'))).toBe(true);
});

it('states an unavailable report without presenting an empty list as a clean result', async () => {
  const views = import.meta.glob('../../src/views/*.svelte', { eager: true });
  const component = (views['../../src/views/RuntimeInsights.svelte'] as { default: Parameters<typeof h.mount>[0] }).default;
  h.route((url) => url === 'api/runtime-insights' ? json(200, { available: false, unavailableReason: 'Capture is disabled.', window: null, coverage: [], checks: [], observations: [], limitations: [], notExercised: [], notExercisedOmitted: 0 }) : undefined);
  h.mount(component);
  await until(() => expect(h.text()).toContain('Capture is disabled.'));
  expect(h.text()).not.toMatch(/no issues|no findings/i);
  expect(h.calls('GET')).toEqual(['api/runtime-insights']);
});

it('keeps the evidence of the observation selected last when an earlier answer arrives late', async () => {
  const views = import.meta.glob('../../src/views/*.svelte', { eager: true });
  const component = (views['../../src/views/RuntimeInsights.svelte'] as { default: Parameters<typeof h.mount>[0] }).default;
  const [base] = report.observations;
  const observations = [{ ...base, id: 'first', sentence: 'First observation' }, { ...base, id: 'second', sentence: 'Second observation' }];
  const evidence = (cell: string) => json(200, { available: true, unavailableReason: null, observation: base, columns: ['sql'], rows: [{ cells: [cell] }], truncated: false });
  let answerFirst!: (response: Response) => void;
  h.fetchMock.mockImplementation((input) => {
    const url = String(input);
    if (url.endsWith('insights/first')) return new Promise<Response>((resolve) => { answerFirst = resolve; });
    if (url.endsWith('insights/second')) return Promise.resolve(evidence('select second'));
    return Promise.resolve(json(200, { ...report, observations }));
  });
  h.mount(component);
  await until(() => expect(h.text()).toContain('Second observation'));
  h.target.querySelector<HTMLButtonElement>('button[aria-label*="First observation"]')!.click();
  h.target.querySelector<HTMLButtonElement>('button[aria-label*="Second observation"]')!.click();
  await until(() => expect(h.text()).toContain('select second'));
  answerFirst(evidence('select first'));
  await new Promise((resolve) => setTimeout(resolve, 20));
  expect(h.text()).toContain('select second');
  expect(h.text()).not.toContain('select first');
});

/** Mounts the panel over `observations` and returns the subjects and sentences its table shows, in order. */
async function shown(observations: RuntimeInsightObservation[]) {
  const views = import.meta.glob('../../src/views/*.svelte', { eager: true });
  const component = (views['../../src/views/RuntimeInsights.svelte'] as { default: Parameters<typeof h.mount>[0] }).default;
  h.route((url) => url === 'api/runtime-insights' ? json(200, { ...report, observations }) : json(200, { available: true, unavailableReason: null, observation: null, columns: [], rows: [], truncated: false }));
  h.mount(component);
  await until(() => expect(h.text()).toContain('Observations'));
  return () => [...h.target.querySelectorAll('button.select')].map((button) => `${button.nextElementSibling?.textContent}: ${button.textContent}`);
}
const line = (item: RuntimeInsightObservation) => `${item.subject}: ${item.sentence}`;
const toggle = () => [...h.target.querySelectorAll<HTMLButtonElement>('button')].find((button) => button.textContent?.startsWith('Show all observations'));

// The fixture is shared with tests/engine/insights/test_insights_listing.py, which expects the same ids of MCP and CLI.
// ported: RuntimeInsights.test.js "leads with review candidates by default and reveals unlisted observations via Show all observations"
it('shows the default list MCP and CLI show, and every observation on request', async () => {
  const rows = await shown(shared.observations);
  const total = shared.observations.length;
  expect(rows()).toEqual(shared.defaultIds.map((id) => line(shared.observations.find((item) => item.id === id)!)));
  expect(h.text()).toContain(`Showing ${shared.defaultIds.length} review candidates of ${total} observations.`);
  expect(toggle()?.textContent).toBe(`Show all observations (${total})`);
  expect(toggle()?.getAttribute('aria-pressed')).toBe('false');
  toggle()!.click();
  await until(() => expect(rows()).toEqual(shared.observations.map(line)));
  expect(toggle()?.getAttribute('aria-pressed')).toBe('true');
  expect(h.text()).toContain(`All ${total} observations. Nothing excluded.`);
});

// ported: runtimeInsights.test.js "leads with default review candidates while keeping unlisted observations reachable via all or search"
it('finds an unlisted observation by search and keeps it while it is open', async () => {
  const base = report.observations[0]!;
  const fast = { ...base, id: 'fast', subject: 'GET /fast', sentence: 'Warm median 3 ms', listed: false, unlistedReason: 'Short.' };
  const rows = await shown([base, fast]);
  const search = h.target.querySelector<HTMLInputElement>('#insights-q')!;
  const type = (value: string) => { search.value = value; search.dispatchEvent(new Event('input', { bubbles: true })); };
  expect(rows()).toEqual([line(base)]);
  type('/fast');
  await until(() => expect(rows()).toEqual([line(fast)]));
  h.target.querySelector<HTMLButtonElement>('button.select')!.click();
  type('');
  await until(() => expect(rows()).toEqual([line(base), line(fast)]));
});

it('says how many observations are left out when no review candidate is listed', async () => {
  const base = report.observations[0]!;
  const rows = await shown([{ ...base, listed: false, unlistedReason: 'Short.' }]);
  expect(rows()).toEqual([]);
  expect(h.text()).toContain('No review candidates in this window. 1 additional observation is recorded; select Show all observations above to inspect them.');
});

it('offers no toggle when every observation is a review candidate', async () => {
  const rows = await shown(report.observations);
  expect(rows()).toHaveLength(1);
  expect(toggle()).toBeUndefined();
});

// ported: RuntimeInsights.test.js "leads with review candidates by default and reveals unlisted observations via Show all observations"
it('renders all nine new kinds, machine columns, truncation count, exemplar links, and unlisted reasons from recorded answers', async () => {
  const views = import.meta.glob('../../src/views/*.svelte', { eager: true });
  const component = (views['../../src/views/RuntimeInsights.svelte'] as { default: Parameters<typeof h.mount>[0] }).default;
  const recorded = structuredClone(insightsFixtures.findings.report);
  const evidenceById = new Map(
    Object.values(insightsFixtures.findings.evidence).map((item) => [item.observation.id, item]),
  );
  h.route((url) => {
    if (url === 'api/runtime-insights') return json(200, recorded);
    const prefix = 'api/runtime-insights/insights/';
    if (url.startsWith(prefix)) {
      const id = decodeURIComponent(url.slice(prefix.length));
      const detail = evidenceById.get(id);
      if (detail) return json(200, structuredClone(detail));
    }
    return undefined;
  });
  h.mount(component);
  await until(() => expect(h.text()).toContain('Blocking on event loops'));

  // All 9 new kinds appear as EVALUATED in the Checks table; permanently inapplicable and insufficient checks show reasons.
  const checkRows = new Map(
    [...h.target.querySelectorAll('table')[1]!.querySelectorAll('tbody tr')].map((row) => [
      row.querySelector('th')?.textContent?.trim(),
      [...row.querySelectorAll('td')].map((cell) => cell.textContent?.trim() ?? ''),
    ]),
  );
  for (const title of [
    'Slow ORM flushes',
    'ORM auto-flushes',
    'Large ORM sessions',
    'Connections re-acquired in a session',
    'Read-write transactions that only read',
    'Work after the response',
    'Blocking on event loops',
    'Transactions open across remote calls',
    'Pauses during slow requests',
  ]) {
    expect(checkRows.get(title)?.[0]).toBe('EVALUATED');
  }
  expect(checkRows.get('Proxy bypass')?.[0]).toBe('NOT_APPLICABLE');
  expect(checkRows.get('Proxy bypass')?.[3]).toContain('Spring-style proxy');
  expect(checkRows.get('Large SQL result sets')?.[0]).toBe('INSUFFICIENT');

  // Default list shows only listed review candidates (9 across the new kinds) and hides unlisted observations.
  const listedButtons = () => [...h.target.querySelectorAll<HTMLButtonElement>('button.select')];
  expect(listedButtons()).toHaveLength(9);
  expect(h.text()).not.toContain('GET /api/gc-route');
  expect(h.text()).not.toContain('POST /api/commit-refresh');

  // Open event-loop-blocking SQL finding: machine columns use monospace, truncation count is shown, exemplars link to Live Activity.
  listedButtons().find((b) => b.textContent?.includes('GET /api/loop-sql'))!.click();
  await until(() => expect(h.text()).toContain('SELECT id FROM orders WHERE id = ?'));
  const evidence = h.target.querySelector('section[aria-label="Observation evidence"]')!;
  const stmtCell = [...evidence.querySelectorAll('tbody td')].find((td) =>
    td.textContent?.includes('SELECT id FROM orders WHERE id = ?'),
  );
  expect(stmtCell?.classList.contains('mono')).toBe(true);
  expect(evidence.textContent).toContain('1 more row not shown.');
  const exemplarLink = evidence.querySelector<HTMLAnchorElement>('a[href="#/activity?request=0000000000000017"]');
  expect(exemplarLink?.textContent).toBe('0000000000000017');

  // Open connection-reacquisition finding: call site column uses monospace.
  listedButtons().find((b) => b.textContent?.includes('POST /api/reacquire'))!.click();
  await until(() => expect(h.text()).toContain('app/orders.py:35'));
  const callSiteCell = [...h.target.querySelectorAll('section[aria-label="Observation evidence"] tbody td')].find((td) =>
    td.textContent?.includes('app/orders.py:35'),
  );
  expect(callSiteCell?.classList.contains('mono')).toBe(true);

  // Search by check title reveals unlisted gc-inflated-latency observations (OBSERVED and INSUFFICIENT) and shows unlistedReason.
  const search = h.target.querySelector<HTMLInputElement>('#insights-q')!;
  search.value = 'Pauses during slow requests';
  search.dispatchEvent(new Event('input', { bubbles: true }));
  await until(() => expect(listedButtons()).toHaveLength(2));
  expect(h.text()).toContain('GET /api/gc-route');
  expect(h.text()).toContain('GET /api/gc-few');
  listedButtons().find((b) => b.textContent?.includes('GET /api/gc-route'))!.click();
  await until(() =>
    expect(h.target.querySelector('section[aria-label="Observation evidence"]')?.textContent).toContain(
      'Garbage collection and heap rows are reached from the Memory panel rather than listed by default.',
    ),
  );
});

it('renders off and not-observed source reasons and omits the coverage warning when all checks are EVALUATED', async () => {
  const views = import.meta.glob('../../src/views/*.svelte', { eager: true });
  const component = (views['../../src/views/RuntimeInsights.svelte'] as { default: Parameters<typeof h.mount>[0] }).default;

  const cases = [
    [insightsFixtures.sources.restClientOff, 'Neither REST client nor AI calls are recorded and visible'],
    [insightsFixtures.sources.restClientDroppedNotObserved, 'The journal dropped 2 events this observation reads'],
    [insightsFixtures.sources.restClientUnarmed, 'whose listener is not armed here'],
    [insightsFixtures.sources.gcFreeThreaded, 'not assessed on a free-threaded Python build'],
    [insightsFixtures.sources.gcCallbackRemoved, 'gc.callbacks'],
    [insightsFixtures.sources.sqlTracePanelOff, 'The sql-trace panel, whose evidence this reads, is disabled.'],
    [samplingFixtures.underLoad.runtimeInsights, 'sqlalchemy.orm is not imported by this application.'],
  ] as const;

  for (const [fixture, expectedReason] of cases) {
    h.route((url) => (url === 'api/runtime-insights' ? json(200, structuredClone(fixture)) : undefined));
    const mounted = h.mount(component);
    await until(() => expect(h.text()).toContain(expectedReason));
    expect(h.text()).toContain('NOT_APPLICABLE');
    expect(h.target.querySelector('.notice.warn')).not.toBeNull();
    // Unmount between sub-cases inside the loop via harness remount cleanup.
    const { unmount } = await import('svelte');
    unmount(mounted);
    h.target.innerHTML = '';
  }

  // When every check is EVALUATED and observations is empty, no false insufficient-coverage warning is shown.
  const allEvaluated = structuredClone(insightsFixtures.findings.report);
  allEvaluated.observations = [];
  allEvaluated.checks = allEvaluated.checks.filter((check) => check.status === 'EVALUATED');
  h.route((url) => (url === 'api/runtime-insights' ? json(200, allEvaluated) : undefined));
  h.mount(component);
  await until(() => expect(h.text()).toContain('No observations match the current filters.'));
  expect(h.target.querySelector('.notice.warn')).toBeNull();
});

it('counts matching unlisted observations in resultCount when filtering by kind with Show all off', async () => {
  const base = report.observations[0]!;
  const observations: RuntimeInsightObservation[] = [
    { ...base, id: 's1', kind: 'sql', sentence: 'Listed SQL', listed: true },
    { ...base, id: 's2', kind: 'sql', sentence: 'Unlisted SQL', listed: false, unlistedReason: 'Short.' },
    { ...base, id: 'g1', kind: 'gc', sentence: 'Unlisted GC 1', listed: false, unlistedReason: 'Hidden.' },
    { ...base, id: 'g2', kind: 'gc', sentence: 'Unlisted GC 2', listed: false, unlistedReason: 'Hidden.' },
    { ...base, id: 'c1', kind: 'cache', sentence: 'Listed cache', listed: true },
  ];
  await shown(observations);

  const kindSelect = h.target.querySelector<HTMLSelectElement>('#insights-kind')!;
  const selectKind = (value: string) => {
    kindSelect.value = value;
    kindSelect.dispatchEvent(new Event('change', { bubbles: true }));
  };

  // All matching observations of kind "gc" are unlisted: count the 2 matches and state 2 are not shown until Show all.
  selectKind('gc');
  await until(() => expect(h.text()).toContain('2 of 5 observations match your filters (2 not shown until "Show all").'));
  expect(h.text()).not.toContain('0 of 5 observations match');

  // Mixed kind "sql": 1 listed + 1 unlisted -> 2 match, 1 not shown until Show all.
  selectKind('sql');
  await until(() => expect(h.text()).toContain('2 of 5 observations match your filters (1 not shown until "Show all").'));

  // Turning Show all on reveals every match and drops the hidden-count suffix.
  toggle()!.click();
  await until(() => expect(h.text()).toContain('2 of 5 observations match your filters.'));
  expect(h.text()).not.toContain('not shown until');
});

it('hides the insufficient-coverage empty-list notice when a filter hides observations', async () => {
  const base = report.observations[0]!;
  const observations: RuntimeInsightObservation[] = [
    { ...base, id: 's1', kind: 'sql', sentence: 'Listed SQL', listed: true },
    { ...base, id: 'g1', kind: 'gc', sentence: 'Unlisted GC', listed: false, unlistedReason: 'Hidden.' },
  ];
  await shown(observations);

  // With a search query that matches nothing, the insufficient-coverage notice must not appear.
  const search = h.target.querySelector<HTMLInputElement>('#insights-q')!;
  search.value = 'nothing-matches-this';
  search.dispatchEvent(new Event('input', { bubbles: true }));
  await until(() => expect(h.text()).toContain('No observations match the current filters.'));
  expect(h.target.querySelector('.notice.warn')).toBeNull();

  // Clear search and select a kind whose only observation is unlisted: still filtered, so no insufficient-coverage notice.
  search.value = '';
  search.dispatchEvent(new Event('input', { bubbles: true }));
  const kindSelect = h.target.querySelector<HTMLSelectElement>('#insights-kind')!;
  kindSelect.value = 'gc';
  kindSelect.dispatchEvent(new Event('change', { bubbles: true }));
  await until(() => expect(h.text()).toContain('No review candidates match this filter'));
  expect(h.target.querySelector('.notice.warn')).toBeNull();
});

it('mounts the Resource profile tab without starting a session and stops polling when switching back', async () => {
  const views = import.meta.glob('../../src/views/*.svelte', { eager: true });
  const component = (views['../../src/views/RuntimeInsights.svelte'] as { default: Parameters<typeof h.mount>[0] }).default;
  const unavailableFloor = {
    state: 'UNAVAILABLE',
    reason: 'sharpit has no resource sampler.',
    sampler: null,
    startedAt: null,
    endsAt: null,
    finishedAt: null,
    maxDurationSeconds: 30,
    cpuSamples: 0,
    outsideSamples: 0,
    requests: 0,
    virtualThreadPinningSupported: false,
    pinnedEvents: 0,
    outsidePinnedEvents: 0,
    pinnedDurationMicros: 0,
    routes: [],
    routesOmitted: 0,
    limitations: [],
    baselinePinned: false,
    baselineStartedAt: null,
    baselineFinishedAt: null,
    comparison: null,
  };
  h.route((url) => {
    if (url === 'api/runtime-insights') return json(200, report);
    if (url === 'api/runtime-insights/resource-profile') return json(200, unavailableFloor);
    return undefined;
  });
  h.mount(component);
  await until(() => expect(h.text()).toContain('Query repeated'));
  expect(h.calls('GET')).toEqual(['api/runtime-insights']);

  const profileTab = h.target.querySelector<HTMLButtonElement>('#insights-tab-profile')!;
  expect(profileTab.textContent?.trim()).toBe('Resource profile');
  profileTab.click();
  await until(() => expect(h.text()).toContain('sharpit has no resource sampler.'));
  expect(h.calls('GET')).toEqual(['api/runtime-insights', 'api/runtime-insights/resource-profile']);
  expect(h.calls('POST')).toEqual([]);

  // ArrowLeft on the tablist switches back to Observations.
  profileTab.dispatchEvent(new KeyboardEvent('keydown', { key: 'ArrowLeft', bubbles: true }));
  await until(() => expect(h.text()).toContain('Query repeated'));
});

it('forwards read-only panel state to the Resource profile tab and stops polling when leaving the tab', async () => {
  const { vi } = await import('vitest');
  const { readOnly } = await import('./support');
  vi.useFakeTimers({ now: 11_000 });
  try {
    const views = import.meta.glob('../../src/views/*.svelte', { eager: true });
    const component = (views['../../src/views/RuntimeInsights.svelte'] as { default: Parameters<typeof h.mount>[0] }).default;
    const running = {
      state: 'RUNNING',
      reason: null,
      sampler: null,
      startedAt: 1_000,
      endsAt: 31_000,
      finishedAt: null,
      maxDurationSeconds: 30,
      cpuSamples: 0,
      outsideSamples: 0,
      requests: 0,
      virtualThreadPinningSupported: false,
      pinnedEvents: null,
      outsidePinnedEvents: null,
      pinnedDurationMicros: null,
      routes: [],
      routesOmitted: 0,
      limitations: [],
      baselinePinned: false,
      baselineStartedAt: null,
      baselineFinishedAt: null,
      comparison: null,
    };
    const mkJson = (body: unknown) =>
      ({
        ok: true,
        status: 200,
        headers: new Headers({ 'content-type': 'application/json' }),
        json: () => Promise.resolve(body),
      }) as unknown as Response;
    h.fetchMock.mockImplementation((input) => {
      const url = String(input);
      if (url === 'api/runtime-insights') return Promise.resolve(mkJson(report));
      if (url === 'api/runtime-insights/resource-profile') return Promise.resolve(mkJson(running));
      return Promise.resolve(mkJson({ error: 'unrouted' }));
    });

    h.mount(component, { panel: readOnly('runtime-insights') });
    for (let i = 0; i < 10; i++) await Promise.resolve();
    const { flushSync } = await import('svelte');
    flushSync();

    h.target.querySelector<HTMLButtonElement>('#insights-tab-profile')!.click();
    for (let i = 0; i < 10; i++) await Promise.resolve();
    flushSync();

    const stopBtn = h.target.querySelector<HTMLButtonElement>('.insight-profile-stop')!;
    expect(stopBtn.disabled).toBe(true);
    expect(stopBtn.title).toContain('SHARPIT_READ_ONLY=true');
    expect(vi.getTimerCount()).toBeGreaterThan(0);

    // Leaving the Resource profile tab unmounts it and clears its poll and countdown timers.
    const callsBeforeLeave = h.fetchMock.mock.calls.length;
    h.target.querySelector<HTMLButtonElement>('#insights-tab-findings')!.click();
    flushSync();
    await vi.advanceTimersByTimeAsync(6000);
    expect(h.fetchMock).toHaveBeenCalledTimes(callsBeforeLeave);
    expect(vi.getTimerCount()).toBe(0);
  } finally {
    vi.useRealTimers();
  }
});
