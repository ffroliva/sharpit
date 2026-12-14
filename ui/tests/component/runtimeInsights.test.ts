// @vitest-environment jsdom
import { expect, it } from 'vitest';
import { harness, json, until } from './support';

const h = harness();
const report = { available: true, unavailableReason: null, window: { runId: 'run/1', firstEventAt: 1, lastEventAt: 2, retainedEvents: 5, requests: 2, evictedEvents: 0, droppedEvents: 0 }, coverage: [{ source: 'sql', events: 2, byRequestId: 1, byExecutionId: 0, byTraceId: 0, unlinked: 1, dropped: 0 }], checks: [{ kind: 'sql', title: 'Slow queries', status: 'PARTIAL', eligibleRequests: 2, findings: 1, reason: 'Some requests were not sampled.' }, { kind: 'cache', title: 'Cache coverage', status: 'INSUFFICIENT', eligibleRequests: 0, findings: 0, reason: 'No cache events were captured.' }, { kind: 'exceptions', title: 'Exception patterns', status: 'UNAVAILABLE', eligibleRequests: 0, findings: 0, reason: 'Exception capture is unavailable.' }], observations: [{ id: 'obs/1', kind: 'sql', subject: 'query', status: 'PARTIAL', sentence: 'Query repeated', eligible: 2, affected: 1, minimumTier: 'standard', whatToCheck: ['Review query plan'], exemplarRequestIds: ['req/1'], evidenceRows: 1, limitations: ['Partial coverage'], listed: true, unlistedReason: null }], limitations: ['Only captured requests are analyzed.'], notExercised: ['POST /checkout'], notExercisedOmitted: 0 };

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
