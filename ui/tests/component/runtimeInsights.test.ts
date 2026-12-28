// @vitest-environment jsdom
import { expect, it } from 'vitest';
import shared from '../../../tests/fixtures/insights/default_list.json';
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
