// @vitest-environment jsdom
import { expect, it, vi } from 'vitest';
import App from '../../src/App.svelte';
import { groupPanels } from '../../src/lib/nav';
import { harness, json, until } from './support';

const h = harness();
const panels = ['startup', 'scheduled', 'threads', 'metrics', 'runtime-insights', 'pentesting', 'live-memory', 'code-paths'].map((id) => ({
  id, title: id, available: true, unavailableReason: null, enabled: true, readOnly: false, readOnlyReason: null,
}));

it('selects and scrolls the vulnerabilities nav link for the Dependencies route', async () => {
  const scrollTargets: HTMLElement[] = [];
  const scroll = vi.fn(function (this: HTMLElement) { scrollTargets.push(this); });
  Object.defineProperty(HTMLElement.prototype, 'scrollIntoView', { configurable: true, value: scroll });
  const appPanels = [
    { id: 'overview', title: 'Overview', available: true, unavailableReason: null, enabled: true, readOnly: false, readOnlyReason: null },
    { id: 'vulnerabilities', title: 'Dependencies', available: true, unavailableReason: null, enabled: true, readOnly: false, readOnlyReason: null },
  ];
  h.route((url) => {
    if (url === 'api/panels') return json(200, { panels: appPanels });
    if (url === 'api/vulnerabilities') return json(200, { scanningEnabled: false, scan: { status: 'NOT_SCANNED', scannedAt: null }, total: 0, vulnerable: 0, dependencies: [], severityCounts: [] });
    return undefined;
  });
  h.mount(App);
  location.hash = '#/dependencies';
  window.dispatchEvent(new Event('hashchange'));
  await until(() => expect(h.target.querySelector('nav.rail a[aria-current="page"]')?.getAttribute('href')).toBe('#/dependencies'));
  const dependencyLink = h.target.querySelector<HTMLElement>('nav.rail a[aria-current="page"]')!;
  await until(() => expect(scrollTargets).toContain(dependencyLink));
});

it('routes every implemented panel once and leaves dropped panels without a screen', async () => {
  Object.defineProperty(HTMLElement.prototype, 'scrollIntoView', { configurable: true, value: () => {} });
  h.route((url) => {
    if (url === 'api/panels') return json(200, { panels });
    if (url === 'api/startup') return json(200, { steps: [{ id: 1, parentId: null, name: 'asgi.lifespan.startup', durationMs: 3, tags: [] }] });
    if (url === 'api/scheduled') return json(200, { schedulingPresent: false, total: 0, tasks: [] });
    if (url.startsWith('api/threads')) return json(200, { available: true, unavailableReason: null, capturedAt: null, totalThreads: 0, daemonThreads: 0, stateCounts: [], threads: [], page: { hasMore: false }, tasks: [], taskCount: 0, warnings: [] });
    if (url.startsWith('api/metrics?')) return json(200, { metricsAvailable: false, total: 0, meters: [], availableTypes: [], page: { hasMore: false }, groups: [], catalogueVersion: null });
    if (url === 'api/runtime-insights') return json(200, { available: false, unavailableReason: 'Capture is disabled.', coverage: [], checks: [], observations: [], limitations: [], notExercised: [], notExercisedOmitted: 0, window: null });
    if (url === 'api/pentesting') return json(200, { localOnly: true, disclaimer: 'Local checks only.', checksRun: 0, findingsFound: 0, severityCounts: [], scan: { scanner: 'sharpit', status: 'NOT_SCANNED', message: 'Not run.', scannedAt: null, checksRun: 0, findingsFound: 0 }, coverage: [], findings: [], evidence: { usable: false, coverageComplete: false, limitations: [] } });
    return undefined;
  });
  h.mount(App);

  for (const [id, marker] of [['startup', 'asgi.lifespan.startup'], ['scheduled', 'No scheduling detected'], ['threads', '0 threads, 0 tasks'], ['metrics', 'Metrics are unavailable'], ['runtime-insights', 'Capture is disabled.'], ['pentesting', 'Local checks only.']] as const) {
    location.hash = `#/${id}`;
    window.dispatchEvent(new Event('hashchange'));
    await until(() => expect(h.text()).toContain(marker));
    expect(h.text()).not.toContain('no view for this panel yet');
  }

  const grouped = groupPanels(panels);
  for (const id of ['startup', 'scheduled', 'threads', 'metrics', 'runtime-insights', 'pentesting']) {
    expect(grouped.flatMap((group) => group.panels).filter((panel) => panel.id === id)).toHaveLength(1);
  }
  expect(grouped.flatMap((group) => group.panels).some((panel) => panel.id === 'live-memory')).toBe(true);
  expect(grouped.flatMap((group) => group.panels).some((panel) => panel.id === 'code-paths')).toBe(true);
  for (const id of ['live-memory', 'code-paths']) {
    location.hash = `#/${id}`;
    window.dispatchEvent(new Event('hashchange'));
    await until(() => expect(h.text()).toContain('no view for this panel yet'));
  }
  expect(h.calls('GET')).toEqual(['api/panels', 'api/startup', 'api/scheduled', 'api/threads?limit=1000', 'api/metrics?offset=0&limit=200', 'api/runtime-insights', 'api/pentesting']);
  expect(h.calls('POST')).toEqual([]);
});
