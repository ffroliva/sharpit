// @vitest-environment jsdom
import { expect, it } from 'vitest';
import App from '../../src/App.svelte';
import { groupPanels } from '../../src/lib/nav';
import { harness, json, until } from './support';

const h = harness();
const panels = ['startup', 'scheduled', 'threads', 'live-memory', 'code-paths'].map((id) => ({
  id, title: id, available: true, unavailableReason: null, enabled: true, readOnly: false, readOnlyReason: null,
}));

it('routes only Startup, Scheduled Tasks and Threads, and lists each once in navigation', async () => {
  Object.defineProperty(HTMLElement.prototype, 'scrollIntoView', { configurable: true, value: () => {} });
  h.route((url) => {
    if (url === 'api/panels') return json(200, { panels });
    if (url === 'api/startup') return json(200, { steps: [{ id: 1, parentId: null, name: 'asgi.lifespan.startup', durationMs: 3, tags: [] }] });
    if (url === 'api/scheduled') return json(200, { schedulingPresent: false, total: 0, tasks: [] });
    if (url.startsWith('api/threads')) return json(200, { available: true, unavailableReason: null, capturedAt: null, totalThreads: 0, daemonThreads: 0, stateCounts: [], threads: [], page: { hasMore: false }, tasks: [], taskCount: 0, warnings: [] });
    return undefined;
  });
  h.mount(App);

  for (const [id, marker] of [['startup', 'asgi.lifespan.startup'], ['scheduled', 'No scheduling detected'], ['threads', '0 threads, 0 tasks']] as const) {
    location.hash = `#/${id}`;
    window.dispatchEvent(new Event('hashchange'));
    await until(() => expect(h.text()).toContain(marker));
    expect(h.text()).not.toContain('no view for this panel yet');
  }

  const grouped = groupPanels(panels);
  for (const id of ['startup', 'scheduled', 'threads']) {
    expect(grouped.flatMap((group) => group.panels).filter((panel) => panel.id === id)).toHaveLength(1);
  }
  expect(grouped.flatMap((group) => group.panels).some((panel) => panel.id === 'live-memory')).toBe(true);
  expect(grouped.flatMap((group) => group.panels).some((panel) => panel.id === 'code-paths')).toBe(true);
  for (const id of ['live-memory', 'code-paths']) {
    location.hash = `#/${id}`;
    window.dispatchEvent(new Event('hashchange'));
    await until(() => expect(h.text()).toContain('no view for this panel yet'));
  }
  expect(h.calls('GET')).toEqual(['api/panels', 'api/startup', 'api/scheduled', 'api/threads?limit=1000']);
  expect(h.calls('POST')).toEqual([]);
});
