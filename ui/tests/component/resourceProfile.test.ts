// @vitest-environment jsdom
import { flushSync, mount, unmount } from 'svelte';
import { afterEach, describe, expect, it, vi } from 'vitest';
import ResourceProfile from '../../src/lib/ResourceProfile.svelte';
import type { RuntimeResourceProfile } from '../../src/lib/types';
import { harness, json, panel, readOnly, until } from './support';

const h = harness();
const norm = (text: string | null | undefined) => (text ?? '').replace(/\s+/g, ' ').trim();

const idle: RuntimeResourceProfile = {
  state: 'IDLE',
  reason: null,
  sampler: null,
  startedAt: null,
  endsAt: null,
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

const unavailableFloor: RuntimeResourceProfile = {
  ...idle,
  state: 'UNAVAILABLE',
  reason: 'sharpit has no resource sampler.',
  pinnedEvents: 0,
  outsidePinnedEvents: 0,
  pinnedDurationMicros: 0,
};

const completedPython: RuntimeResourceProfile = {
  ...idle,
  state: 'COMPLETED',
  sampler: 'sys._current_frames',
  startedAt: 1_000,
  endsAt: 31_000,
  finishedAt: 31_100,
  cpuSamples: 400,
  outsideSamples: 100,
  requests: 12,
  routes: [
    {
      route: 'GET /api/report/{id}',
      requests: 10,
      cpuSamples: 270,
      allocatedBytes: null,
      virtualThreads: false,
      hotFrames: [
        { frame: 'app.reports.service.render (service.py:42)', samples: 200 },
        { frame: 'app.reports.service.load (service.py:17)', samples: 50 },
      ],
      pinnedEvents: null,
      pinnedDurationMicros: null,
      pinnedFrames: [],
    },
    {
      route: 'GET /api/health',
      requests: 2,
      cpuSamples: 30,
      allocatedBytes: null,
      virtualThreads: false,
      hotFrames: [],
      pinnedEvents: null,
      pinnedDurationMicros: null,
      pinnedFrames: [],
    },
  ],
  limitations: [
    'Samples of threads that were not waiting are collected every 10 ms, not measured execution time.',
  ],
};

const completedBootUi: RuntimeResourceProfile = {
  ...idle,
  state: 'COMPLETED',
  sampler: 'jdk.ExecutionSample',
  startedAt: 1_000,
  endsAt: 31_000,
  finishedAt: 20_000,
  cpuSamples: 400,
  outsideSamples: 100,
  requests: 12,
  virtualThreadPinningSupported: true,
  pinnedEvents: 3,
  outsidePinnedEvents: 1,
  pinnedDurationMicros: 14_500,
  routes: [
    {
      route: 'GET /api/report/{id}',
      requests: 10,
      cpuSamples: 270,
      allocatedBytes: 5 * 1024 * 1024,
      virtualThreads: true,
      hotFrames: [
        { frame: 'com.example.ReportService.render:42', samples: 200 },
        { frame: 'com.example.ReportService.load:17', samples: 50 },
      ],
      pinnedEvents: 2,
      pinnedDurationMicros: 12_000,
      pinnedFrames: [
        { frame: 'com.example.ReportService.legacySync:84', samples: 1 },
        { frame: 'com.example.ReportService.jniExport:109', samples: 1 },
      ],
    },
    {
      route: 'GET /api/health',
      requests: 2,
      cpuSamples: 30,
      allocatedBytes: 2048,
      virtualThreads: false,
      hotFrames: [],
      pinnedEvents: 0,
      pinnedDurationMicros: 0,
      pinnedFrames: [],
    },
  ],
  limitations: [
    'Samples of running threads every 10 ms (jdk.ExecutionSample), not as a measured time.',
  ],
};

const running: RuntimeResourceProfile = { ...idle, state: 'RUNNING', startedAt: 1_000, endsAt: 31_000 };
const routesHidden =
  "The http-exchanges panel is disabled, so the samples are not listed by route; the session's totals still count every sampled request.";

function deferred<T>() {
  let resolve!: (value: T) => void;
  let reject!: (reason?: unknown) => void;
  const promise = new Promise<T>((yes, no) => {
    resolve = yes;
    reject = no;
  });
  return { promise, resolve, reject };
}

function jsonResponse(body: unknown, status = 200): Response {
  return {
    ok: status >= 200 && status < 300,
    status,
    headers: new Headers({ 'content-type': 'application/json' }),
    json: () => Promise.resolve(body),
  } as unknown as Response;
}

async function flushMicrotasks() {
  for (let i = 0; i < 10; i++) await Promise.resolve();
  flushSync();
}

function respond(...bodies: unknown[]) {
  const queue = [...bodies];
  h.fetchMock.mockImplementation(() => {
    const body = queue.length > 1 ? queue.shift() : queue[0];
    return Promise.resolve(jsonResponse(body));
  });
  return h.fetchMock;
}

describe('ResourceProfile', () => {
  afterEach(() => {
    vi.useRealTimers();
  });

  // ported: ResourceProfile.test.js "reads the state on mount without starting a session"
  it('reads the state on mount without starting a session', async () => {
    const fetchMock = respond(idle);
    h.mount(ResourceProfile);
    await until(() => expect(h.target.querySelector<HTMLButtonElement>('.insight-profile-start')?.disabled).toBe(false));

    expect(fetchMock).toHaveBeenCalledTimes(1);
    expect(h.calls('GET')).toEqual(['api/runtime-insights/resource-profile']);
    expect(h.calls('POST')).toEqual([]);
    expect(h.text()).toContain('for 30 seconds');
    expect(h.text()).not.toMatch(/cpu time/i);
  });

  // ported: ResourceProfile.test.js "shows a failed read as its message, never as an object"
  it('shows a failed read as its message, never as an object', async () => {
    h.fetchMock.mockRejectedValue(new Error('Request failed with status 500'));
    h.mount(ResourceProfile);
    await until(() => expect(h.target.querySelector('[role="alert"]')).not.toBeNull());

    const alert = h.target.querySelector('[role="alert"]')!;
    expect(norm(alert.textContent)).toBe('Unable to read the resource profile: Request failed with status 500');
    expect(alert.textContent).not.toContain('{');
  });

  // ported: ResourceProfile.test.js "starts a session only when asked, counts it down, and offers to stop it"
  it('starts a session only when asked without a request body, counts it down, and offers to stop it', async () => {
    vi.useFakeTimers({ now: 11_000 });
    const fetchMock = respond(idle, running);
    h.mount(ResourceProfile);
    await flushMicrotasks();

    h.target.querySelector<HTMLButtonElement>('.insight-profile-start')!.click();
    await flushMicrotasks();

    const postCall = fetchMock.mock.calls.find(([, options]) => options?.method === 'POST')!;
    expect(String(postCall[0])).toBe('api/runtime-insights/resource-profile');
    expect(postCall[1]?.body).toBeUndefined();
    expect(h.target.querySelector('[role="progressbar"]')?.getAttribute('aria-valuenow')).toBe('33');
    expect(h.text()).toContain('20 s left');
    expect(h.target.querySelector('.insight-profile-stop')).not.toBeNull();
  });

  it('renders a Python completed session with samples of threads that were not waiting, outside share, and no null-coerced allocation or pinning columns', async () => {
    respond(completedPython);
    h.mount(ResourceProfile);
    await until(() => expect(h.target.querySelector('.insight-profile-summary')).not.toBeNull());

    const summary = norm(h.target.querySelector('.insight-profile-summary')?.textContent);
    expect(summary).toContain('400 samples of threads that were not waiting');
    expect(summary).toContain('75 % of them while a request ran');
    expect(summary).toContain('joined to 12 requests');
    expect(summary).toContain('sys._current_frames');
    expect(summary).not.toContain('stopped early');
    expect(h.text()).not.toMatch(/cpu time/i);
    expect(h.text()).toContain('Other (outside requests): 100 samples (25 % of total).');

    // Allocation and pinning are null/unsupported in Python: columns and summary stay absent, never 0 B or 0 pins.
    expect(h.target.querySelector('.insight-profile-pinning')).toBeNull();
    expect(h.target.querySelector('.insight-profile-pinned')).toBeNull();
    const headers = [...h.target.querySelectorAll('thead th')].map((th) => norm(th.textContent));
    expect(headers).not.toContain('Allocated');
    expect(headers).not.toContain('Virtual-thread pinning');
    expect(h.text()).not.toContain('0 B');
    expect(h.text()).not.toContain('0 pins');

    const rows = [...h.target.querySelectorAll('tbody tr')];
    expect(rows).toHaveLength(2);
    expect(rows[0]!.classList.contains('insight-profile-top')).toBe(true);
    expect(norm(rows[0]!.textContent)).toContain('270 · 90 %');
    expect(rows[0]!.querySelector('.insight-share-bar')?.getAttribute('style')).toContain('width: 90%');
    expect(norm(rows[0]!.textContent)).toContain('service.render (service.py:42)');
    expect(rows[0]!.querySelector('.insight-profile-frame code')?.getAttribute('title')).toBe(
      'app.reports.service.render (service.py:42)',
    );
    expect(rows[0]!.querySelector('.insight-profile-frame details summary')?.textContent?.trim()).toBe('1 more');
    expect(norm(rows[1]!.textContent)).toContain('No frame sampled');
    expect(h.target.querySelector('.insight-profile-start')?.textContent?.trim()).toBe('Profile again');
  });

  // ported: ResourceProfile.test.js "lists the routes by CPU samples with their bars, allocation, virtual threads, and hottest frames"
  it('renders stopped-early sessions and optional allocation and pinning columns when the DTO supplies them', async () => {
    respond(completedBootUi);
    h.mount(ResourceProfile);
    await until(() => expect(h.target.querySelector('.insight-profile-summary')).not.toBeNull());

    const summary = norm(h.target.querySelector('.insight-profile-summary')?.textContent);
    expect(summary).toContain('400 samples of threads that were not waiting');
    expect(summary).toContain('execution sampler');
    expect(summary).toContain('stopped early after 19 s');
    expect(norm(h.target.querySelector('.insight-profile-pinning')?.textContent)).toBe(
      '3 virtual-thread pinned events (14.5 ms total, 1 outside requests).',
    );
    const rows = [...h.target.querySelectorAll('tbody tr')];
    expect(rows).toHaveLength(2);
    expect(rows[0]!.textContent).toContain('virtual threads');
    expect(rows[0]!.textContent).toContain('5.0 MB');
    expect(rows[0]!.querySelector('.insight-profile-pinned')?.textContent).toContain('2 pins · 12.0 ms');
    expect(rows[0]!.querySelector('.insight-profile-pinned')?.textContent).toContain('ReportService.legacySync:84');
    expect(rows[0]!.querySelector('.insight-profile-pinned code')?.getAttribute('title')).toBe(
      'com.example.ReportService.legacySync:84',
    );
    expect(rows[0]!.textContent).toContain('ReportService.render:42');
    expect(rows[1]!.querySelector('.insight-profile-pinned')?.textContent?.trim()).toBe('None');
  });

  it('keeps the server UNAVAILABLE floor readable and disables starting a session', async () => {
    respond(unavailableFloor);
    h.mount(ResourceProfile);
    await until(() => expect(h.text()).toContain('sharpit has no resource sampler.'));

    expect(h.target.querySelector<HTMLButtonElement>('.insight-profile-start')!.disabled).toBe(true);
    expect(h.target.querySelector('[role="alert"]')).toBeNull();
  });

  it('explains hidden frames when exposure is METADATA_ONLY', async () => {
    respond({
      ...completedPython,
      routes: [
        { ...completedPython.routes[0]!, hotFrames: [] },
      ],
      limitations: ['Stack frames are hidden while SHARPIT_EXPOSE_VALUES is METADATA_ONLY.'],
    });
    h.mount(ResourceProfile);
    await until(() => expect(h.text()).toContain('METADATA_ONLY'));

    expect(h.text()).toContain('Hidden by exposure policy');
    expect(h.text()).not.toContain('No frame sampled');
  });

  // ported: ResourceProfile.test.js "hides virtual-thread pinning column and summary when the runtime does not support jdk.VirtualThreadPinned"
  it('hides virtual-thread pinning column and summary when virtualThreadPinningSupported is false', async () => {
    respond({ ...completedBootUi, virtualThreadPinningSupported: false, pinnedEvents: 0, outsidePinnedEvents: 0 });
    h.mount(ResourceProfile);
    await until(() => expect(h.target.querySelector('.insight-profile-summary')).not.toBeNull());

    expect(h.target.querySelector('.insight-profile-pinning')).toBeNull();
    expect(h.target.querySelector('.insight-profile-pinned')).toBeNull();
  });

  it('shows a missing pinned event count of a route as unknown, not as none', async () => {
    const routes = completedBootUi.routes.map((route, i) => (i === 0 ? { ...route, pinnedEvents: null } : route));
    respond({ ...completedBootUi, routes });
    h.mount(ResourceProfile);
    await until(() => expect(h.target.querySelector('.insight-profile-pinned')).not.toBeNull());

    const cells = [...h.target.querySelectorAll('.insight-profile-pinned')].map((cell) => cell.textContent?.trim());
    expect(cells).toContain('Unknown');
  });

  // ported: ResourceProfile.test.js "cannot start a session when the panel is read-only or the runtime has no JFR"
  it('cannot start a session when the panel is read-only (via panel or readOnly prop)', async () => {
    respond(idle);
    const first = h.mount(ResourceProfile, { panel: readOnly('runtime-insights') });
    await until(() => expect(h.text()).toContain('SHARPIT_READ_ONLY=true'));
    const startBtn = h.target.querySelector<HTMLButtonElement>('.insight-profile-start')!;
    expect(startBtn.disabled).toBe(true);
    expect(startBtn.title).toContain('SHARPIT_READ_ONLY=true');
    unmount(first);
    h.target.innerHTML = '';

    respond(idle);
    h.mount(ResourceProfile, { readOnly: true, readOnlyReason: 'Read-only by configuration.' });
    await until(() => expect(h.text()).toContain('Read-only by configuration.'));
    const secondBtn = h.target.querySelector<HTMLButtonElement>('.insight-profile-start')!;
    expect(secondBtn.disabled).toBe(true);
    expect(secondBtn.title).toBe('Read-only by configuration.');
  });

  // ported: ResourceProfile.test.js "does not let a pending poll %s replace an accepted stop result"
  it.each(['response', 'error'] as const)(
    'does not let a pending poll %s replace an accepted stop result and stops polling after completion',
    async (outcome) => {
      vi.useFakeTimers({ now: 11_000 });
      const poll = deferred<Response>();
      h.fetchMock
        .mockResolvedValueOnce(jsonResponse(running))
        .mockReturnValueOnce(poll.promise)
        .mockResolvedValueOnce(jsonResponse(completedPython));

      h.mount(ResourceProfile);
      await flushMicrotasks();
      await vi.advanceTimersByTimeAsync(2000);

      h.target.querySelector<HTMLButtonElement>('.insight-profile-stop')!.click();
      await flushMicrotasks();
      expect(h.target.querySelector('.insight-profile-summary')?.textContent).toContain('12 requests');

      if (outcome === 'response') poll.resolve(jsonResponse(running));
      else poll.reject(new Error('Stale poll failure'));
      await flushMicrotasks();
      await vi.advanceTimersByTimeAsync(6000);

      expect(h.target.querySelector('.insight-profile-stop')).toBeNull();
      expect(h.target.querySelector('.insight-profile-summary')?.textContent).toContain('12 requests');
      expect(h.target.querySelector('[role="alert"]')).toBeNull();
      expect(h.fetchMock).toHaveBeenCalledTimes(3);
      expect(vi.getTimerCount()).toBe(0);
    },
  );

  // ported: ResourceProfile.test.js "ignores an older read in the same action generation"
  it('ignores an older read in the same action generation', async () => {
    const older = deferred<Response>();
    const newer = deferred<Response>();
    h.fetchMock.mockReturnValueOnce(older.promise).mockReturnValueOnce(newer.promise);
    const view = h.mount<{ load: () => Promise<void> }>(ResourceProfile);
    const nextRead = view.load();
    newer.resolve(json(200, completedPython));
    await nextRead;
    await flushMicrotasks();
    older.resolve(json(200, idle));
    await flushMicrotasks();

    expect(h.target.querySelector('.insight-profile-summary')?.textContent).toContain('12 requests');
  });

  // ported: ResourceProfile.test.js "does not restart timers after unmount with a pending %s response"
  it.each(['initial', 'poll', 'action'] as const)(
    'does not restart timers after unmount with a pending %s response',
    async (phase) => {
      vi.useFakeTimers({ now: 11_000 });
      const pending = deferred<Response>();
      if (phase !== 'initial') h.fetchMock.mockResolvedValueOnce(jsonResponse(running));
      h.fetchMock.mockReturnValueOnce(pending.promise);

      const target = document.createElement('div');
      document.body.append(target);
      const comp = mount(ResourceProfile, { target });
      await flushMicrotasks();
      if (phase === 'poll') await vi.advanceTimersByTimeAsync(2000);
      if (phase === 'action') {
        target.querySelector<HTMLButtonElement>('.insight-profile-stop')!.click();
        await flushMicrotasks();
      }
      const calls = h.fetchMock.mock.calls.length;
      unmount(comp);
      target.remove();

      pending.resolve(jsonResponse(running));
      await flushMicrotasks();
      await vi.advanceTimersByTimeAsync(6000);

      expect(h.fetchMock).toHaveBeenCalledTimes(calls);
      expect(vi.getTimerCount()).toBe(0);
    },
  );

  // ported: ResourceProfile.test.js "does not reconcile or create timers after an action fails following unmount"
  it('does not reconcile or create timers after an action fails following unmount', async () => {
    vi.useFakeTimers({ now: 11_000 });
    const pending = deferred<Response>();
    h.fetchMock.mockResolvedValueOnce(jsonResponse(running)).mockReturnValueOnce(pending.promise);
    const target = document.createElement('div');
    document.body.append(target);
    const comp = mount(ResourceProfile, { target });
    await flushMicrotasks();

    target.querySelector<HTMLButtonElement>('.insight-profile-stop')!.click();
    await flushMicrotasks();
    unmount(comp);
    target.remove();

    pending.reject(new TypeError('Failed to fetch'));
    await flushMicrotasks();
    await vi.advanceTimersByTimeAsync(6000);

    expect(h.fetchMock).toHaveBeenCalledTimes(2);
    expect(vi.getTimerCount()).toBe(0);
  });

  // ported: ResourceProfile.test.js "admits one mutation while an action is pending"
  it('admits one mutation while an action is pending', async () => {
    const pending = deferred<Response>();
    h.fetchMock.mockResolvedValueOnce(json(200, idle)).mockReturnValueOnce(pending.promise);
    const view = h.mount<{ start: () => Promise<void> }>(ResourceProfile);
    await flushMicrotasks();

    const first = view.start();
    const second = view.start();
    await flushMicrotasks();
    expect(h.calls('POST')).toHaveLength(1);
    pending.resolve(json(200, running));
    await Promise.all([first, second]);
  });

  // ported: ResourceProfile.test.js "keeps accepted results and reconciles once after a %s"
  it.each([
    ['lost response', () => Promise.reject(new TypeError('Failed to fetch'))],
    [
      'malformed JSON',
      () => Promise.resolve(new Response('{bad json', { status: 200, headers: { 'content-type': 'application/json' } })),
    ],
    ['error body', () => Promise.resolve(json(200, { error: 'Recorder reply unavailable' }))],
    ['unrecognized state', () => Promise.resolve(json(200, { ...idle, state: 'SURPRISE' }))],
    ['incomplete route', () => Promise.resolve(json(200, { ...completedPython, routes: [{ route: 'GET /incomplete' }] }))],
  ] as const)('keeps accepted results and reconciles once after a %s', async (_, actionResponse) => {
    const fresh = deferred<Response>();
    h.fetchMock
      .mockResolvedValueOnce(json(200, completedPython))
      .mockImplementationOnce(actionResponse)
      .mockReturnValueOnce(fresh.promise);

    h.mount(ResourceProfile);
    await until(() => expect(h.target.querySelector('.insight-profile-summary')).not.toBeNull());

    h.target.querySelector<HTMLButtonElement>('.insight-profile-start')!.click();
    await until(() => expect(h.target.querySelector('[role="alert"]')).not.toBeNull());

    expect(h.target.querySelector('.insight-profile-summary')?.textContent).toContain('12 requests');
    expect(h.target.querySelector('[role="alert"]')?.textContent).toMatch(/outcome is unknown/i);
    expect(h.fetchMock).toHaveBeenCalledTimes(3);
    expect(h.calls('POST')).toHaveLength(1);

    fresh.resolve(json(200, idle));
    await until(() => expect(h.target.querySelector('.insight-profile-start')?.textContent?.trim()).toBe('Profile resources'));
    expect(h.target.querySelector('[role="alert"]')?.textContent).toMatch(/outcome is unknown/i);
  });

  // ported: ResourceProfile.test.js "keeps accepted data if unknown-outcome reconciliation fails"
  it('keeps accepted data if unknown-outcome reconciliation fails', async () => {
    h.fetchMock
      .mockResolvedValueOnce(json(200, completedPython))
      .mockRejectedValueOnce(new TypeError('Failed to fetch'))
      .mockRejectedValueOnce(new Error('Reconciliation unavailable'));
    h.mount(ResourceProfile);
    await until(() => expect(h.target.querySelector('.insight-profile-summary')).not.toBeNull());

    h.target.querySelector<HTMLButtonElement>('.insight-profile-start')!.click();
    await until(() => expect(h.target.querySelector('[role="alert"]')?.textContent).toContain('Reconciliation unavailable'));

    expect(h.target.querySelector('.insight-profile-summary')?.textContent).toContain('12 requests');
    expect(h.target.querySelector('[role="alert"]')?.textContent).toMatch(/outcome is unknown/i);
    expect(h.fetchMock).toHaveBeenCalledTimes(3);
  });

  // ported: ResourceProfile.test.js "reconciles an uncertain server failure without retrying the mutation"
  it('reconciles an uncertain server failure without retrying the mutation', async () => {
    h.fetchMock
      .mockResolvedValueOnce(json(200, completedPython))
      .mockResolvedValueOnce(json(500, { error: 'Recorder response failed' }))
      .mockResolvedValueOnce(json(200, idle));
    h.mount(ResourceProfile);
    await until(() => expect(h.target.querySelector('.insight-profile-summary')).not.toBeNull());

    h.target.querySelector<HTMLButtonElement>('.insight-profile-start')!.click();
    await until(() => expect(h.target.querySelector('.insight-profile-start')?.textContent?.trim()).toBe('Profile resources'));

    const alert = h.target.querySelector('[role="alert"]')?.textContent ?? '';
    expect(alert).toContain('Recorder response failed');
    expect(alert).toMatch(/outcome is unknown/i);
    expect(h.fetchMock).toHaveBeenCalledTimes(3);
    expect(h.calls('POST')).toHaveLength(1);
  });

  // ported: ResourceProfile.test.js "preserves accepted results when a read returns a malformed report"
  it('preserves accepted results when a read returns a malformed report', async () => {
    h.fetchMock
      .mockResolvedValueOnce(json(200, completedPython))
      .mockResolvedValueOnce(json(200, { error: 'Not a profile report' }));
    const view = h.mount<{ load: () => Promise<void> }>(ResourceProfile);
    await until(() => expect(h.target.querySelector('.insight-profile-summary')).not.toBeNull());

    await view.load();
    await until(() => expect(h.target.querySelector('[role="alert"]')).not.toBeNull());

    expect(h.target.querySelector('.insight-profile-summary')?.textContent).toContain('12 requests');
    expect(h.target.querySelector('[role="alert"]')?.textContent).toContain('Unable to read the resource profile');
    expect(h.fetchMock).toHaveBeenCalledTimes(2);
  });

  // ported: ResourceProfile.test.js "shows the canonical policy refusal without reconciling or discarding accepted data"
  it('shows the canonical policy refusal without reconciling or discarding accepted data', async () => {
    const reason = "Panel 'runtime-insights' is read-only (SHARPIT_PANELS_RUNTIME_INSIGHTS_READ_ONLY=true)";
    h.fetchMock
      .mockResolvedValueOnce(json(200, completedPython))
      .mockResolvedValueOnce(json(403, { error: 'sharpit panel access denied', panel: 'runtime-insights', reason }));
    h.mount(ResourceProfile);
    await until(() => expect(h.target.querySelector('.insight-profile-summary')).not.toBeNull());

    h.target.querySelector<HTMLButtonElement>('.insight-profile-start')!.click();
    await until(() => expect(h.target.querySelector('[role="alert"]')?.textContent).toContain(reason));

    expect(h.target.querySelector('[role="alert"]')?.textContent).not.toMatch(/unknown/i);
    expect(h.target.querySelector('.insight-profile-summary')?.textContent).toContain('12 requests');
    expect(h.fetchMock).toHaveBeenCalledTimes(2);
  });

  // ported: ResourceProfile.test.js "disables and guards stopping an existing session when the panel becomes read-only"
  it('disables and guards stopping a running session when read-only', async () => {
    respond(running);
    const view = h.mount<{ stop: () => Promise<void> }>(ResourceProfile, {
      readOnly: true,
      readOnlyReason: 'Profiling is read-only.',
    });
    await until(() => expect(h.target.querySelector('.insight-profile-stop')).not.toBeNull());

    const stopBtn = h.target.querySelector<HTMLButtonElement>('.insight-profile-stop')!;
    expect(stopBtn.disabled).toBe(true);
    expect(stopBtn.title).toBe('Profiling is read-only.');
    expect(h.text()).toContain('Profiling is read-only.');
    await view.stop();
    expect(h.calls('POST')).toEqual([]);
  });

  // ported: ResourceProfile.test.js "accepts a native %s report"
  it.each(['IDLE', 'RUNNING', 'COMPLETED', 'UNAVAILABLE', 'FAILED'] as const)('accepts a native %s report', async (state) => {
    respond({
      ...idle,
      state,
      reason: state === 'UNAVAILABLE' || state === 'FAILED' ? 'Profiler is unavailable.' : null,
    });
    h.mount(ResourceProfile);
    await until(() => expect(h.calls('GET')).toHaveLength(1));
    await flushMicrotasks();

    expect(Boolean(h.target.querySelector('[role="alert"]'))).toBe(state === 'FAILED');
    if (state === 'RUNNING') expect(h.target.querySelector('.insight-profile-stop')).not.toBeNull();
  });

  // ported: ResourceProfile.test.js "keeps positive request totals when route samples are withheld by policy"
  it('keeps positive request totals when route samples are withheld because the HTTP panel is off', async () => {
    respond({ ...completedPython, routes: [], limitations: [routesHidden] });
    h.mount(ResourceProfile);
    await until(() => expect(h.target.querySelector('.insight-profile-summary')).not.toBeNull());

    expect(h.target.querySelector('.insight-profile-summary')?.textContent).toContain('12 requests');
    expect(h.text()).toContain(routesHidden);
    expect(h.text()).not.toContain('No request ran');
    expect(h.text()).not.toContain('No request samples were attributed');
  });

  // ported: ResourceProfile.test.js "describes an empty attribution as missing samples rather than no requests"
  it('describes an empty attribution as missing samples rather than no requests', async () => {
    respond({ ...completedPython, requests: 0, routes: [] });
    h.mount(ResourceProfile);
    await until(() => expect(h.text()).toContain('No request samples were attributed'));

    expect(h.text()).not.toContain('No request ran');
  });

  // ported: ResourceProfile.test.js "does not infer a policy refusal from an empty route list and keeps omitted-route evidence"
  it('does not infer a policy refusal from an empty route list and keeps omitted-route evidence', async () => {
    respond({ ...completedPython, routes: [], routesOmitted: 2 });
    h.mount(ResourceProfile);
    await until(() => expect(h.text()).toContain('2 more routes not listed'));

    expect(h.text()).toContain('No request samples were attributed');
    expect(h.text()).not.toContain('http-exchanges panel is disabled');
    expect(h.text()).not.toContain('No request ran');
  });

  // ported: ResourceProfile.test.js "pins and clears a JFR baseline recording and renders per-route CPU, allocation, pinning, and hot frame diffs"
  it('pins and clears a baseline and renders per-route and hot-frame diffs (with Python null allocation/pinning hidden)', async () => {
    const pinnedFirst: RuntimeResourceProfile = {
      ...completedPython,
      baselinePinned: true,
      baselineStartedAt: 1_000,
      baselineFinishedAt: 31_100,
      comparison: null,
    };
    const comparedSecond: RuntimeResourceProfile = {
      ...completedPython,
      startedAt: 40_000,
      endsAt: 70_000,
      finishedAt: 70_050,
      cpuSamples: 620,
      requests: 15,
      baselinePinned: true,
      baselineStartedAt: 1_000,
      baselineFinishedAt: 31_100,
      comparison: {
        baselineSource: 'PINNED',
        baselineSampler: 'sys._current_frames',
        baselineStartedAt: 1_000,
        baselineFinishedAt: 31_100,
        baselineCpuSamples: 400,
        deltaCpuSamples: 220,
        baselineRequests: 12,
        deltaRequests: 3,
        baselinePinnedEvents: null,
        deltaPinnedEvents: null,
        baselinePinnedDurationMicros: null,
        deltaPinnedDurationMicros: null,
        routesOmitted: 1,
        routes: [
          {
            route: 'GET /api/report/{id}',
            status: 'GREW',
            baselineRequests: 10,
            currentRequests: 12,
            deltaRequests: 2,
            baselineCpuSamples: 270,
            currentCpuSamples: 480,
            deltaCpuSamples: 210,
            baselineCpuShare: 90,
            currentCpuShare: 96,
            deltaCpuShare: 6,
            baselineAllocatedBytes: null,
            currentAllocatedBytes: null,
            deltaAllocatedBytes: null,
            baselinePinnedEvents: null,
            currentPinnedEvents: null,
            deltaPinnedEvents: null,
            baselinePinnedDurationMicros: null,
            currentPinnedDurationMicros: null,
            deltaPinnedDurationMicros: null,
            frameChanges: [
              {
                frame: 'app.reports.service.render (service.py:42)',
                status: 'GREW',
                baselineSamples: 200,
                currentSamples: 380,
                deltaSamples: 180,
                baselineShare: 74.1,
                currentShare: 79.2,
                deltaShare: 5.1,
              },
              {
                frame: 'app.reports.service.apply_discount (service.py:91)',
                status: 'NEW',
                baselineSamples: 0,
                currentSamples: 100,
                deltaSamples: 100,
                baselineShare: 0,
                currentShare: 20.8,
                deltaShare: 20.8,
              },
              {
                frame: 'app.reports.service.load (service.py:17)',
                status: 'GONE',
                baselineSamples: 50,
                currentSamples: 0,
                deltaSamples: -50,
                baselineShare: 18.5,
                currentShare: 0,
                deltaShare: -18.5,
              },
            ],
          },
          {
            route: 'GET /api/health',
            status: 'GONE',
            baselineRequests: 2,
            currentRequests: 0,
            deltaRequests: -2,
            baselineCpuSamples: 30,
            currentCpuSamples: 0,
            deltaCpuSamples: -30,
            baselineCpuShare: 10,
            currentCpuShare: 0,
            deltaCpuShare: -10,
            baselineAllocatedBytes: null,
            currentAllocatedBytes: null,
            deltaAllocatedBytes: null,
            baselinePinnedEvents: null,
            currentPinnedEvents: null,
            deltaPinnedEvents: null,
            baselinePinnedDurationMicros: null,
            currentPinnedDurationMicros: null,
            deltaPinnedDurationMicros: null,
            frameChanges: [],
          },
        ],
      },
    };

    h.fetchMock
      .mockResolvedValueOnce(json(200, completedPython))
      .mockResolvedValueOnce(json(200, pinnedFirst))
      .mockResolvedValueOnce(json(200, comparedSecond))
      .mockResolvedValueOnce(json(200, completedPython));

    const view = h.mount<{ load: () => Promise<void> }>(ResourceProfile);
    await until(() => expect(h.target.querySelector('.insight-profile-pin-baseline')).not.toBeNull());

    h.target.querySelector<HTMLButtonElement>('.insight-profile-pin-baseline')!.click();
    await until(() => expect(h.target.querySelector('[data-testid="resource-profile-baseline-pinned-note"]')).not.toBeNull());
    expect(h.calls('POST')).toEqual(['api/runtime-insights/resource-profile/baseline']);
    expect(norm(h.target.querySelector('[data-testid="resource-profile-baseline-pinned-note"]')?.textContent)).toContain(
      'Pinned as baseline recording',
    );

    await view.load();
    await until(() => expect(h.target.querySelector('[data-testid="resource-profile-comparison"]')).not.toBeNull());

    const diff = h.target.querySelector('[data-testid="resource-profile-comparison"]')!;
    const diffText = norm(diff.textContent);
    expect(diffText).toContain('Compared with baseline recording');
    expect(diffText).toContain('Pinned baseline');
    expect(diffText).toContain('400 → 620 (+220)');
    expect(diffText).toContain('Grew');
    expect(diffText).toContain('90 % → 96 %');
    expect(diffText).toContain('+6 pts · +210 samples');
    expect(diffText).toContain('grew');
    expect(diffText).toContain('service.render (service.py:42)');
    expect(diffText).toContain('new');
    expect(diffText).toContain('service.apply_discount (service.py:91)');
    expect(diffText).toContain('gone');
    expect(diffText).toContain('service.load (service.py:17)');
    expect(diffText).toContain('1 more route not listed in comparison.');
    expect(diffText).not.toContain('0 B');
    expect(diffText).not.toContain('pins');

    // Toggle Show comparison switch off and back on.
    const toggle = diff.querySelector<HTMLInputElement>('#resource-profile-diff-toggle')!;
    expect(toggle.checked).toBe(true);
    toggle.click();
    flushSync();
    expect(diff.querySelector('table')).toBeNull();
    toggle.click();
    flushSync();
    expect(diff.querySelector('table')).not.toBeNull();

    // Clear baseline sends DELETE and removes comparison.
    h.target.querySelector<HTMLButtonElement>('.insight-profile-clear-baseline')!.click();
    await until(() => expect(h.target.querySelector('[data-testid="resource-profile-comparison"]')).toBeNull());
    expect(h.calls('DELETE')).toEqual(['api/runtime-insights/resource-profile/baseline']);
  });

  it('labels an unpinned automatic comparison as Previous recording', async () => {
    respond({
      ...completedPython,
      baselinePinned: false,
      baselineStartedAt: 100,
      baselineFinishedAt: 900,
      comparison: {
        baselineSource: 'PREVIOUS_RECORDING',
        baselineSampler: 'sys._current_frames',
        baselineStartedAt: 100,
        baselineFinishedAt: 900,
        baselineCpuSamples: 200,
        deltaCpuSamples: 200,
        baselineRequests: 6,
        deltaRequests: 6,
        baselinePinnedEvents: null,
        deltaPinnedEvents: null,
        baselinePinnedDurationMicros: null,
        deltaPinnedDurationMicros: null,
        routesOmitted: 0,
        routes: [],
      },
    });
    h.mount(ResourceProfile);
    await until(() => expect(h.target.querySelector('[data-testid="resource-profile-comparison"]')).not.toBeNull());

    const diffText = norm(h.target.querySelector('[data-testid="resource-profile-comparison"]')?.textContent);
    expect(diffText).toContain('Previous recording');
    expect(diffText).toContain('Neither recording attributed samples to a listed route.');
    expect(h.target.querySelector('.insight-profile-clear-baseline')).not.toBeNull();
  });

  it('reports when a previously pinned baseline was lost after a reload, but not after explicit Clear baseline', async () => {
    const pinned: RuntimeResourceProfile = {
      ...completedPython,
      baselinePinned: true,
      baselineStartedAt: 1_000,
      baselineFinishedAt: 31_100,
    };
    h.fetchMock.mockResolvedValueOnce(json(200, completedPython)).mockResolvedValueOnce(json(200, pinned));

    const target1 = document.createElement('div');
    document.body.append(target1);
    const comp1 = mount(ResourceProfile, { target: target1 });
    await until(() => expect(target1.querySelector('.insight-profile-pin-baseline')).not.toBeNull());
    target1.querySelector<HTMLButtonElement>('.insight-profile-pin-baseline')!.click();
    await until(() => expect(target1.querySelector('[data-testid="resource-profile-baseline-pinned-note"]')).not.toBeNull());
    unmount(comp1);
    target1.remove();

    // Server reloaded -> returns IDLE with no baseline.
    respond(idle);
    const target2 = document.createElement('div');
    document.body.append(target2);
    const comp2 = mount(ResourceProfile, { target: target2 });
    await until(() => expect(target2.querySelector('[data-testid="resource-profile-baseline-lost"]')).not.toBeNull());
    expect(norm(target2.querySelector('[data-testid="resource-profile-baseline-lost"]')?.textContent)).toContain(
      'pinned baseline is no longer held',
    );
    unmount(comp2);
    target2.remove();

    // Explicit Clear baseline removes the remembered marker, so a subsequent reload shows no lost-baseline notice.
    h.fetchMock
      .mockResolvedValueOnce(json(200, pinned))
      .mockResolvedValueOnce(json(200, completedPython))
      .mockResolvedValueOnce(json(200, idle));
    const target3 = document.createElement('div');
    document.body.append(target3);
    const comp3 = mount(ResourceProfile, { target: target3 });
    await until(() => expect(target3.querySelector('.insight-profile-clear-baseline')).not.toBeNull());
    target3.querySelector<HTMLButtonElement>('.insight-profile-clear-baseline')!.click();
    await until(() => expect(target3.querySelector('.insight-profile-clear-baseline')).toBeNull());
    unmount(comp3);
    target3.remove();

    const target4 = document.createElement('div');
    document.body.append(target4);
    const comp4 = mount(ResourceProfile, { target: target4 });
    await until(() => expect(target4.textContent).toContain('for 30 seconds'));
    expect(target4.querySelector('[data-testid="resource-profile-baseline-lost"]')).toBeNull();
    unmount(comp4);
    target4.remove();
  });

  it('uses panel-writable state cleanly when panel is enabled and not read-only', async () => {
    respond(idle);
    h.mount(ResourceProfile, { panel: panel('runtime-insights') });
    await until(() => expect(h.target.querySelector<HTMLButtonElement>('.insight-profile-start')?.disabled).toBe(false));
  });
});
