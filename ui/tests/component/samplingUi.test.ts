// @vitest-environment jsdom
import { flushSync } from 'svelte';
import { describe, expect, it } from 'vitest';
import App from '../../src/App.svelte';
import { clock } from '../../src/lib/status';
import Activity from '../../src/views/Activity.svelte';
import RuntimeInsights from '../../src/views/RuntimeInsights.svelte';
import SideEffects from '../../src/views/SideEffects.svelte';
import { FakeEventSource, harness, json, panel, until } from './support';

const h = harness();

const NOT_SAMPLED_NOTE =
  'Request sampling did not select this request: only its failed and slow work and its evidence were recorded, so the timeline and the touched resources are incomplete.';
const LEFT_OUT_PROFILE = 'Request was not recorded because adaptive sampling left it out';
const JOURNAL_LEFT_OUT_REASON =
  'The runtime journal did not record request req-left-out because adaptive sampling left it out.';
const EVICTED_PROFILE = 'Request is no longer in the buffer';

const isFeed = (url: string) => url === 'api/activity' || url.startsWith('api/activity?');

const baseEntry = {
  id: 'r1',
  type: 'REQUEST',
  timestamp: 1_700_000_000_000,
  severity: 'SLOW',
  summary: 'GET /owners',
  detail: null,
  durationMs: 1500,
  correlationId: 'r1',
  method: 'GET',
  path: '/owners',
  status: 200,
  thread: null,
  profileable: true,
  parentId: null,
  securedPrincipal: null,
  sqlNPlusOneSuspected: false,
};

const baseKpis = {
  requestsPerMinute: 12,
  errorRatePercent: 0,
  p50LatencyMs: 3,
  p95LatencyMs: 40,
  slowestEndpoint: '/owners',
  slowestEndpointMs: 1500,
  latencySampleCount: 1,
};

const activityReport = (overrides: Record<string, unknown> = {}) => ({
  available: true,
  entries: [baseEntry],
  typeCounts: { REQUEST: 1 },
  kpis: baseKpis,
  sources: ['Runtime journal'],
  warnings: [],
  pageInfo: null,
  persistenceOption: null,
  origins: [],
  ...overrides,
});

const journalStatus = (overrides: Record<string, unknown> = {}) => ({
  enabled: true,
  runId: '1a2b3c4d',
  retainedEvents: 10,
  retainedBytes: 1024,
  maxEvents: 50000,
  maxBytes: 33554432,
  reservedEvents: 0,
  reservedCapacity: 5000,
  evictedEvents: 0,
  bindingBound: null,
  oldestRetainedAt: 1_700_000_000_000,
  queueDepth: 0,
  queueCapacity: 10000,
  recorded: { http: 10 },
  dropped: {},
  droppedEvents: 0,
  previousRuns: [],
  previousRunsUnavailable: null,
  agentEvidence: null,
  adaptiveSamplingActive: false,
  samplingThresholdPerSecond: 0,
  sampledRequests: 0,
  unsampledRequests: 0,
  ...overrides,
});

const sampledProfile = {
  available: true,
  unavailableReason: null,
  request: { ...baseEntry },
  sql: [],
  sqlGroups: [
    {
      sql: 'SELECT * FROM pet WHERE owner_id = ?',
      category: 'SELECT',
      executions: 2,
      totalDurationMillis: 12,
      maxDurationMillis: 7,
      potentialNPlusOne: false,
      callSites: ['app.py:30'],
    },
  ],
  sqlCorrelationApproximate: false,
  exceptions: [],
  security: [],
  trace: null,
  timing: { totalMs: 1500, sqlMs: 12, sqlCount: 2, sqlPercent: 0.8 },
  notes: [],
};

const insightsReport = (overrides: Record<string, unknown> = {}) => ({
  available: true,
  unavailableReason: null,
  window: {
    runId: 'run-1',
    firstEventAt: 1_700_000_000_000,
    lastEventAt: 1_700_000_060_000,
    retainedEvents: 120,
    requests: 20,
    evictedEvents: 0,
    droppedEvents: 0,
    recordingClears: 0,
    captureInterrupted: false,
    unsampledRequests: 0,
  },
  coverage: [{ source: 'http', events: 20, byRequestId: 20, byExecutionId: 0, byTraceId: 0, unlinked: 0, dropped: 0 }],
  checks: [
    {
      kind: 'repeated-selects',
      title: 'Repeated SELECTs',
      status: 'EVALUATED',
      eligibleRequests: 20,
      findings: 1,
      reason: null,
    },
  ],
  observations: [
    {
      id: 'repeated-selects:1',
      kind: 'repeated-selects',
      subject: 'GET /owners',
      status: 'OBSERVED',
      sentence: 'Repeated SELECT on GET /owners',
      eligible: 20,
      affected: 5,
      minimumTier: 'REQUEST_ID',
      whatToCheck: ['Batch queries.'],
      exemplarRequestIds: ['r1'],
      evidenceRows: 1,
      limitations: [],
      listed: true,
      unlistedReason: null,
    },
  ],
  limitations: [],
  notExercised: [],
  notExercisedOmitted: 0,
  ...overrides,
});

const sideEffectsSummary = (limitations: string[]) => ({
  available: true,
  unavailableReason: null,
  sensors: [
    {
      id: 'network',
      group: 'Network',
      label: 'Network',
      state: 'not-available',
      reason: 'Not available in this version.',
      rows: 0,
      occurrences: 0,
      dropped: 0,
      hooks: [],
      toggle: null,
    },
    {
      id: 'security-sinks',
      group: 'Security sinks',
      label: 'Security sinks',
      state: 'recording',
      reason: null,
      rows: 0,
      occurrences: 0,
      dropped: 0,
      hooks: [],
      toggle: null,
    },
  ],
  limitations,
});

const securitySinksEmptyReport = (limitations: string[] = []) => ({
  available: true,
  unavailableReason: null,
  sensor: {
    id: 'security-sinks',
    group: 'Security sinks',
    label: 'Security sinks',
    state: 'recording',
    reason: null,
    rows: 0,
    occurrences: 0,
    dropped: 0,
    hooks: [],
    toggle: null,
  },
  rows: [],
  page: { total: 0, matched: 0, offset: 0, limit: 50, returned: 0, hasMore: false },
  limitations,
});

const norm = (text: string) => text.replace(/\s+/g, ' ').trim();

describe('sampling off changes no page by one character', () => {
  it('Live Activity and its sampled request detail keep exact text when sampling is off', async () => {
    h.route((url) => {
      if (url === 'api/activity/journal') return json(200, journalStatus());
      if (url === 'api/activity/request/r1') return json(200, sampledProfile);
      return isFeed(url) ? json(200, activityReport()) : undefined;
    });
    h.mount(Activity);
    await until(() => expect(h.text()).toContain('GET /owners'));
    expect(h.target.querySelector('.sampling-status')).toBeNull();
    expect(norm(h.text())).toBe(
      `Live Activity Filter activity All typesREQUESTSQLEXCEPTION All severitiesOKWARNSLOWERROR 1 entries 12 requests/min · 0% errors · p50 3 ms · p95 40 ms · slowest /owners 1500 ms · sources: Runtime journal TimeTypeSeveritySummaryDuration${clock(baseEntry.timestamp)}REQUESTslowGET /owners 1500 ms`,
    );

    [...h.target.querySelectorAll<HTMLButtonElement>('button.link')]
      .find((b) => b.textContent?.includes('GET /owners'))!
      .click();
    await until(() => expect(h.target.querySelector('dialog[open]')?.textContent).toContain('2 executions'));
    const dialogText = norm(h.target.querySelector('dialog[open]')!.textContent ?? '');
    expect(dialogText).toBe(
      'GET /owners Close SQL 12 ms of 1500 ms (2 statements, 0.8%) SELECT * FROM pet WHERE owner_id = ? 2 executions · 12 ms total · max 7 ms app.py:30',
    );
  });

  it('Runtime Insights keeps exact text when sampling is off (unsampledRequests 0)', async () => {
    h.route((url) => (url === 'api/runtime-insights' ? json(200, insightsReport()) : undefined));
    h.mount(RuntimeInsights);
    await until(() => expect(h.text()).toContain('Repeated SELECT on GET /owners'));
    expect(h.target.querySelector('.window-line')).toBeNull();
    expect(norm(h.text())).toBe(
      'Runtime Insights Filter observations Filter by kind All kindsrepeated-selects Refresh 1 observations Capture windowRunrun-1Requests20Retained events120Evicted0Dropped0 CoverageSourceEventsRequest linkedExecution linkedTrace linkedUnlinkedDroppedhttp20200000 ChecksCheckStatusEligible requestsFindingsReasonRepeated SELECTsEVALUATED201No additional reason reported. Observations All 1 observation. Nothing excluded. KindObservationStatusAffectedEligibleEvidencerepeated-selectsRepeated SELECT on GET /ownersGET /ownersOBSERVED5201 rows',
    );
  });

  it('Side Effects keeps exact text when sampling is off', async () => {
    const baseLimits = [
      'Only operations that pass through installed hooks are visible.',
      'Request-value matching: 5 requests held values, 10 sink checks ran.',
    ];
    h.route((url) => {
      if (url === 'api/side-effects') return json(200, sideEffectsSummary(baseLimits));
      if (url.startsWith('api/side-effects/sensor')) return json(200, securitySinksEmptyReport(baseLimits));
      return undefined;
    });
    h.mount(SideEffects, { panel: panel('side-effects', { title: 'Side Effects' }) });
    await until(() => expect(norm(h.text())).toContain('1 sensor is recording side effects'));
    expect(h.target.querySelector('.side-effects-not-checked')).toBeNull();
    expect(norm(h.text())).toBe(
      'Side Effects 1 sensor is recording side effects sharpit groups observations by route, thread family, target, and call site. Process rows show only the executable name, network rows a host and port, file rows a path pattern, and environment rows a name: arguments, bytes sent or received, file contents, and values are never recorded. Blocking rows show calls that blocked an event loop, reported, never refused. Thread activity rows show the threads and executors a route started, and those still running when its request ended; never what a thread holds. What these sensors cannot see (2) Only operations that pass through installed hooks are visible.Request-value matching: 5 requests held values, 10 sink checks ran. NetworkFiles and processesEnvironmentThreads and leaksBlockingSecurity sinks Network Not available Not available in this version.',
    );
  });
});

describe('Live Activity sampling status', () => {
  // ported: RuntimeJournalStatus.test.js "states when adaptive sampling kept a subset of routine requests above threshold" (adapted to Live Activity status bar and sharpit whole-run counts)
  it('shows quiet state with whole-run counts since application started when sampling is on and below threshold', async () => {
    h.route((url) => {
      if (url === 'api/activity/journal') {
        return json(
          200,
          journalStatus({
            adaptiveSamplingActive: false,
            samplingThresholdPerSecond: 100,
            sampledRequests: 42,
            unsampledRequests: 0,
          }),
        );
      }
      return isFeed(url) ? json(200, activityReport()) : undefined;
    });
    h.mount(Activity);
    await until(() => expect(h.target.querySelector('.sampling-status')).not.toBeNull());
    const status = h.target.querySelector('.sampling-status')!;
    expect(status.getAttribute('role')).toBe('status');
    expect(status.querySelector('.tag')?.textContent).toBe('quiet');
    expect(norm(status.textContent ?? '')).toContain('Sampling: 42 of 42 requests recorded since the application started');
    expect(norm(status.textContent ?? '')).toContain('threshold 100 requests/s');
    expect(status.textContent).not.toContain('since clear');
  });

  it('shows active state before any request is left out', async () => {
    h.route((url) => {
      if (url === 'api/activity/journal') {
        return json(
          200,
          journalStatus({
            adaptiveSamplingActive: true,
            samplingThresholdPerSecond: 100,
            sampledRequests: 105,
            unsampledRequests: 0,
          }),
        );
      }
      return isFeed(url) ? json(200, activityReport()) : undefined;
    });
    h.mount(Activity);
    await until(() => expect(h.target.querySelector('.sampling-status')).not.toBeNull());
    const status = h.target.querySelector('.sampling-status')!;
    expect(status.querySelector('.tag.warn')?.textContent).toBe('active');
    expect(norm(status.textContent ?? '')).toContain('Sampling: 105 of 105 requests recorded since the application started');
    expect(norm(status.textContent ?? '')).toContain('above 100 requests/s');
  });

  it('shows whole-run counts since application started after a clear, server warning, and unknown null KPIs', async () => {
    const serverWarning =
      'Adaptive sampling kept 150 of 3000 requests since the application started; of the others routine requests and their work are not listed, and the rates per minute are not known.';
    h.route((url) => {
      if (url === 'api/activity/journal') {
        return json(
          200,
          journalStatus({
            retainedEvents: 0,
            adaptiveSamplingActive: true,
            samplingThresholdPerSecond: 100,
            sampledRequests: 150,
            unsampledRequests: 2850,
          }),
        );
      }
      return isFeed(url)
        ? json(
            200,
            activityReport({
              entries: [],
              warnings: [serverWarning],
              kpis: {
                requestsPerMinute: null,
                errorRatePercent: null,
                p50LatencyMs: null,
                p95LatencyMs: null,
                slowestEndpoint: null,
                slowestEndpointMs: null,
                latencySampleCount: 0,
              },
            }),
          )
        : undefined;
    });
    h.mount(Activity);
    await until(() => expect(h.target.querySelector('.sampling-status')).not.toBeNull());
    const status = h.target.querySelector('.sampling-status')!;
    expect(status.querySelector('.tag.warn')?.textContent).toBe('active');
    expect(norm(status.textContent ?? '')).toContain('Sampling: 150 of 3,000 requests recorded since the application started');
    expect(norm(status.textContent ?? '')).toContain('2,850 left out');
    expect(h.text()).toContain(serverWarning);
    expect(h.text()).not.toContain('since clear');
    expect(h.text()).toContain('unknown requests/min');
    expect(h.text()).toContain('unknown errors');
    expect(h.text()).not.toContain('No requests captured yet');
    expect(h.text()).toContain('No recorded entries in this feed');
  });

  it('labels sampled KPIs as sampled instead of whole-traffic totals and refreshes counts on stream update', async () => {
    let unsampled = 2850;
    h.route((url) => {
      if (url === 'api/activity/journal') {
        return json(
          200,
          journalStatus({
            adaptiveSamplingActive: true,
            samplingThresholdPerSecond: 100,
            sampledRequests: 150,
            unsampledRequests: unsampled,
          }),
        );
      }
      return isFeed(url)
        ? json(
            200,
            activityReport({
              warnings: [
                `Adaptive sampling kept 150 of ${150 + unsampled} requests since the application started; of the others routine requests and their work are not listed, and the rates per minute are not known.`,
              ],
              kpis: {
                requestsPerMinute: null,
                errorRatePercent: 5,
                p50LatencyMs: 12,
                p95LatencyMs: 80,
                slowestEndpoint: '/owners',
                slowestEndpointMs: 1500,
                latencySampleCount: 10,
              },
            }),
          )
        : undefined;
    });
    h.mount(Activity);
    await until(() => expect(h.target.querySelector('.sampling-status')).not.toBeNull());
    const kpiLine = norm(h.target.querySelector('.kpis')!.textContent ?? '');
    expect(kpiLine).toContain('unknown requests/min');
    expect(kpiLine).toContain('5% errors (sampled)');
    expect(kpiLine).toContain('over 10 sampled requests');

    unsampled = 3000;
    FakeEventSource.last.emit('update');
    await until(() => expect(h.target.querySelector('.sampling-status')?.textContent).toContain('3,000 left out'));
  });

  it('renders missing journal sampling counts as unknown, never as 0', async () => {
    h.route((url) => {
      if (url === 'api/activity/journal') {
        return json(
          200,
          journalStatus({
            adaptiveSamplingActive: true,
            samplingThresholdPerSecond: 100,
            sampledRequests: null,
            unsampledRequests: null,
          }),
        );
      }
      return isFeed(url) ? json(200, activityReport()) : undefined;
    });
    h.mount(Activity);
    await until(() => expect(h.target.querySelector('.sampling-status')).not.toBeNull());
    const text = norm(h.target.querySelector('.sampling-status')!.textContent ?? '');
    expect(text).toContain('Sampling: unknown of unknown requests recorded since the application started');
    expect(text).toContain('left-out count unknown');
    expect(text).not.toContain('0 of 0');
  });
});

describe('Request detail for unsampled and left-out requests', () => {
  it('shows the server sampling note instead of an empty 0-SQL bar for a rescued unsampled request', async () => {
    const unsampledRescued = {
      ...sampledProfile,
      sqlGroups: [],
      timing: { totalMs: 1500, sqlMs: 0, sqlCount: 0, sqlPercent: null },
      notes: [NOT_SAMPLED_NOTE],
    };
    h.route((url) => {
      if (url === 'api/activity/journal') return json(200, journalStatus());
      if (url === 'api/activity/request/r1') return json(200, unsampledRescued);
      return isFeed(url) ? json(200, activityReport()) : undefined;
    });
    h.mount(Activity);
    await until(() => expect(h.text()).toContain('GET /owners'));
    [...h.target.querySelectorAll<HTMLButtonElement>('button.link')]
      .find((b) => b.textContent?.includes('GET /owners'))!
      .click();
    await until(() => expect(h.target.querySelector('dialog[open]')?.textContent).toContain(NOT_SAMPLED_NOTE));
    const dialog = h.target.querySelector('dialog[open]')!;
    expect(dialog.querySelector('.bar')).toBeNull();
    expect(dialog.textContent).not.toContain('SQL 0 ms of 1500 ms');
    expect(dialog.textContent).not.toContain('0 statements');
    expect(dialog.textContent).toContain('SQL share unknown');
    expect(dialog.textContent!.split(NOT_SAMPLED_NOTE)).toHaveLength(2); // shown once, not duplicated
  });

  it('shows rescued slow or failed SQL without presenting it as total SQL or drawing a 0% bar', async () => {
    const rescuedWithSlowSql = {
      ...sampledProfile,
      sqlGroups: [
        {
          sql: 'SELECT * FROM orders',
          category: 'SELECT',
          executions: 1,
          totalDurationMillis: 450,
          maxDurationMillis: 450,
          potentialNPlusOne: false,
          callSites: ['orders.py:12'],
        },
      ],
      timing: { totalMs: 1500, sqlMs: 450, sqlCount: 1, sqlPercent: null },
      notes: [NOT_SAMPLED_NOTE],
    };
    h.route((url) => {
      if (url === 'api/activity/journal') return json(200, journalStatus());
      if (url === 'api/activity/request/r1') return json(200, rescuedWithSlowSql);
      return isFeed(url) ? json(200, activityReport()) : undefined;
    });
    h.mount(Activity);
    await until(() => expect(h.text()).toContain('GET /owners'));
    [...h.target.querySelectorAll<HTMLButtonElement>('button.link')]
      .find((b) => b.textContent?.includes('GET /owners'))!
      .click();
    await until(() => expect(h.target.querySelector('dialog[open]')?.textContent).toContain('SELECT * FROM orders'));
    const dialog = h.target.querySelector('dialog[open]')!;
    expect(dialog.querySelector('.bar')).toBeNull();
    expect(dialog.textContent).toContain(NOT_SAMPLED_NOTE);
    expect(dialog.textContent).toContain('Recorded failed or slow SQL');
    expect(dialog.textContent).toContain('share unknown');
  });

  it('shows the server text for a looked-up request that sampling left out via request prop', async () => {
    h.route((url) => {
      if (url === 'api/activity/journal') return json(200, journalStatus());
      if (url === 'api/activity/request/req-left-out') {
        return json(200, {
          ...sampledProfile,
          available: false,
          unavailableReason: LEFT_OUT_PROFILE,
          request: null,
          sqlGroups: [],
          timing: null,
        });
      }
      return isFeed(url) ? json(200, activityReport()) : undefined;
    });
    h.mount(Activity, { request: 'req-left-out' });
    await until(() => expect(h.target.querySelector('dialog[open]')?.textContent ?? '').toContain(LEFT_OUT_PROFILE));
    const dialog = h.target.querySelector('dialog[open]')!;
    expect(dialog.querySelector('.notice.warn[role="status"]')?.textContent).toBe(LEFT_OUT_PROFILE);
    [...dialog.querySelectorAll<HTMLButtonElement>('button')].find((b) => b.textContent?.trim() === 'Close')!.click();
    flushSync();
    expect(h.target.querySelector('dialog[open]')).toBeNull();
  });

  it('opens a looked-up left-out request from the hash route #/activity?request=...', async () => {
    Object.defineProperty(HTMLElement.prototype, 'scrollIntoView', { configurable: true, value: () => {} });
    h.route((url) => {
      if (url === 'api/panels') return json(200, { panels: [panel('activity', { title: 'Live Activity' })] });
      if (url === 'api/activity/journal') return json(200, journalStatus());
      if (url === 'api/activity/request/req-left-out') {
        return json(200, {
          ...sampledProfile,
          available: false,
          unavailableReason: LEFT_OUT_PROFILE,
          request: null,
          sqlGroups: [],
          timing: null,
        });
      }
      return isFeed(url) ? json(200, activityReport()) : undefined;
    });
    location.hash = '#/activity?request=req-left-out';
    h.mount(App);
    await until(() => expect(h.target.querySelector('dialog[open]')?.textContent ?? '').toContain(LEFT_OUT_PROFILE));
    expect(h.target.querySelector('dialog[open] .notice.warn[role="status"]')?.textContent).toBe(LEFT_OUT_PROFILE);
    location.hash = '';
  });

  it('falls back to a clear note when childrenSampled is false without a server note and formats method + path headings', async () => {
    const flagOnlyProfile = {
      ...sampledProfile,
      request: { id: 'r1', method: 'POST', path: '/checkout', childrenSampled: false },
      sqlGroups: [],
      timing: { totalMs: 900, sqlMs: 0, sqlCount: 0, sqlPercent: null },
      notes: [],
    };
    h.route((url) => {
      if (url === 'api/activity/journal') return json(200, journalStatus());
      if (url === 'api/activity/request/r1') return json(200, flagOnlyProfile);
      return isFeed(url) ? json(200, activityReport()) : undefined;
    });
    h.mount(Activity, { request: 'r1' });
    await until(() => expect(h.target.querySelector('dialog[open] h2')?.textContent ?? '').toBe('POST /checkout'));
    const dialog = h.target.querySelector('dialog[open]')!;
    expect(dialog.querySelector('.bar')).toBeNull();
    expect(dialog.querySelector('.notice.warn[role="status"]')?.textContent).toBe(
      'Kept because it failed or was slow. Its SQL was not recorded.',
    );
  });

  it('shows the journal server text when unavailableReason comes from the journal profile', async () => {
    h.route((url) => {
      if (url === 'api/activity/journal') return json(200, journalStatus());
      if (url === 'api/activity/request/req-left-out') {
        return json(200, {
          ...sampledProfile,
          available: false,
          unavailableReason: JOURNAL_LEFT_OUT_REASON,
          request: null,
          sqlGroups: [],
          timing: null,
        });
      }
      return isFeed(url) ? json(200, activityReport()) : undefined;
    });
    h.mount(Activity, { request: 'req-left-out' });
    await until(() =>
      expect(h.target.querySelector('dialog[open]')?.textContent ?? '').toContain(JOURNAL_LEFT_OUT_REASON),
    );
    expect(h.target.querySelector('dialog[open] .notice.warn[role="status"]')?.textContent).toBe(JOURNAL_LEFT_OUT_REASON);
  });

  it('lets a user look up a left-out request id from the filtered empty state while sampling is on and restores focus on close', async () => {
    h.route((url) => {
      if (url === 'api/activity/journal') {
        return json(
          200,
          journalStatus({
            adaptiveSamplingActive: true,
            samplingThresholdPerSecond: 100,
            sampledRequests: 10,
            unsampledRequests: 90,
          }),
        );
      }
      if (url === 'api/activity/request/req-left-out') {
        return json(200, {
          ...sampledProfile,
          available: false,
          unavailableReason: LEFT_OUT_PROFILE,
          request: null,
          sqlGroups: [],
          timing: null,
        });
      }
      return isFeed(url) ? json(200, activityReport({ entries: [] })) : undefined;
    });
    h.mount(Activity, { q: 'req-left-out' });
    await until(() => expect(h.target.querySelector('.sampling-status')).not.toBeNull());
    const lookup = [...h.target.querySelectorAll<HTMLButtonElement>('button')].find((b) =>
      b.textContent?.includes('Look up request'),
    );
    expect(lookup).toBeDefined();
    lookup!.focus();
    lookup!.click();
    await until(() => expect(h.target.querySelector('dialog[open]')?.textContent).toContain(LEFT_OUT_PROFILE));
    const dialog = h.target.querySelector<HTMLDialogElement>('dialog[open]')!;
    dialog.dispatchEvent(new KeyboardEvent('keydown', { key: 'Escape', bubbles: true }));
    await until(() => expect(h.target.querySelector('dialog[open]')).toBeNull());
    expect(document.activeElement).toBe(lookup);
  });

  it('keeps the evicted reason plain rather than styling it as a sampling refusal', async () => {
    h.route((url) => {
      if (url === 'api/activity/journal') return json(200, journalStatus());
      if (url === 'api/activity/request/old-req') {
        return json(200, {
          ...sampledProfile,
          available: false,
          unavailableReason: EVICTED_PROFILE,
          request: null,
          sqlGroups: [],
          timing: null,
        });
      }
      return isFeed(url) ? json(200, activityReport()) : undefined;
    });
    h.mount(Activity, { request: 'old-req' });
    await until(() => expect(h.target.querySelector('dialog[open]')?.textContent ?? '').toContain(EVICTED_PROFILE));
    expect(h.target.querySelector('dialog[open] .notice.warn')).toBeNull();
  });
});

describe('Runtime Insights sampled window states', () => {
  // ported: RuntimeInsights.test.js "surfaces unsampled request count in the window summary when adaptive sampling was active"
  it('shows sampled window line, Recorded requests label, Unsampled count, and server limitation', async () => {
    const serverLimit =
      'Request sampling did not select 480 of 500 requests: one that failed, was slow or was cancelled, or that has a recorded failed or slow statement, transaction, connection or AI call, a started process or a security finding, keeps its event and is in `requests`, any other only counts for its route, so the observations may lack their evidence.';
    h.route((url) =>
      url === 'api/runtime-insights'
        ? json(
            200,
            insightsReport({
              window: { ...insightsReport().window, requests: 20, retainedEvents: 120, evictedEvents: 0, unsampledRequests: 480 },
              observations: [{ ...insightsReport().observations[0], eligible: null }],
              limitations: [serverLimit],
            }),
          )
        : undefined,
    );
    h.mount(RuntimeInsights);
    await until(() => expect(h.target.querySelector('.window-line')).not.toBeNull());
    const windowSection = h.target.querySelector('section[aria-label="Capture window"]')!;
    expect(norm(windowSection.querySelector('.window-line')!.textContent ?? '')).toBe(
      'Sampled window: 20 recorded requests · 120 retained events · 480 unsampled',
    );
    expect(windowSection.textContent).toContain('Recorded requests');
    expect(windowSection.textContent).toContain('Unsampled');
    expect(windowSection.textContent).toContain('480');
    expect(h.text()).toContain(serverLimit);
    expect(h.text()).toContain('unknown'); // eligible: null in sampled window
  });

  it('shows sampled and evicted window state with both server limitations', async () => {
    const evictedLimit =
      'The journal evicted 15 older events, so requests before the oldest retained event are not projected.';
    const sampledLimit =
      'Request sampling did not select 480 of 500 requests: one that failed, was slow or was cancelled, or that has a recorded failed or slow statement, transaction, connection or AI call, a started process or a security finding, keeps its event and is in `requests`, any other only counts for its route, so the observations may lack their evidence.';
    h.route((url) =>
      url === 'api/runtime-insights'
        ? json(
            200,
            insightsReport({
              window: { ...insightsReport().window, requests: 20, retainedEvents: 120, evictedEvents: 15, unsampledRequests: 480 },
              limitations: [evictedLimit, sampledLimit],
            }),
          )
        : undefined,
    );
    h.mount(RuntimeInsights);
    await until(() => expect(h.target.querySelector('.window-line')).not.toBeNull());
    expect(norm(h.target.querySelector('.window-line')!.textContent ?? '')).toBe(
      'Sampled and evicted window: 20 recorded requests · 120 retained events · 15 evicted · 480 unsampled',
    );
    expect(h.text()).toContain(evictedLimit);
    expect(h.text()).toContain(sampledLimit);
  });

  it('renders null unsampledRequests as unknown, never as 0, and shows the server unknown limitation', async () => {
    const unknownLimit =
      'How many requests the request sampling did not select is not known: the observations may lack the evidence of some.';
    h.route((url) =>
      url === 'api/runtime-insights'
        ? json(
            200,
            insightsReport({
              window: { ...insightsReport().window, requests: 20, retainedEvents: 120, evictedEvents: 0, unsampledRequests: null },
              limitations: [unknownLimit],
            }),
          )
        : undefined,
    );
    h.mount(RuntimeInsights);
    await until(() => expect(h.target.querySelector('.window-line')).not.toBeNull());
    expect(norm(h.target.querySelector('.window-line')!.textContent ?? '')).toBe(
      'Sampled window: 20 recorded requests · 120 retained events · unsampled count unknown',
    );
    const dts = [...h.target.querySelectorAll('section[aria-label="Capture window"] dt')];
    const unsampledDd = dts.find((dt) => dt.textContent?.trim() === 'Unsampled')?.nextElementSibling;
    expect(unsampledDd?.textContent?.trim()).toBe('unknown');
    expect(h.text()).toContain(unknownLimit);
  });
});

describe('Side Effects requests not checked', () => {
  it('hides the notice when 0 requests were not checked', async () => {
    const limits = [
      'Request-value matching: 5 requests held values, 10 sink checks ran. 0 requests that the request sampling did not select were not checked in full.',
    ];
    h.route((url) => (url === 'api/side-effects' ? json(200, sideEffectsSummary(limits)) : undefined));
    h.mount(SideEffects, { panel: panel('side-effects', { title: 'Side Effects' }) });
    await until(() => expect(norm(h.text())).toContain('1 sensor is recording side effects'));
    expect(h.target.querySelector('.side-effects-not-checked')).toBeNull();
  });

  it('surfaces the server sentence prominently and on the Security sinks empty state when requests were not checked', async () => {
    const sentence = '7 requests that the request sampling did not select were not checked in full.';
    const limits = [
      'Only operations that pass through installed hooks are visible.',
      `Request-value matching: 4 requests held values, 9 sink checks ran. ${sentence}`,
    ];
    h.route((url) => {
      if (url === 'api/side-effects') return json(200, sideEffectsSummary(limits));
      if (url.startsWith('api/side-effects/sensor') && url.includes('sensor=security-sinks')) {
        return json(200, securitySinksEmptyReport(limits));
      }
      return undefined;
    });
    h.mount(SideEffects, { panel: panel('side-effects', { title: 'Side Effects' }) });
    await until(() => expect(h.target.querySelector('.side-effects-not-checked')).not.toBeNull());
    const notice = h.target.querySelector('.side-effects-not-checked')!;
    expect(notice.getAttribute('role')).toBe('status');
    expect(notice.textContent?.trim()).toBe(sentence);
    // Visible outside the collapsed <details>
    expect(notice.closest('details')).toBeNull();

    const securityTab = [...h.target.querySelectorAll<HTMLElement>('[role="tab"]')].find(
      (t) => t.textContent?.trim() === 'Security sinks',
    )!;
    securityTab.click();
    flushSync();
    await until(() => expect(h.target.querySelector('.side-effects-empty-not-checked')).not.toBeNull());
    expect(h.target.querySelector('.side-effects-empty-not-checked')?.textContent?.trim()).toBe(sentence);
  });
});
