// @vitest-environment jsdom
import { expect, it } from 'vitest';
import { harness, json, until } from './support';

const h = harness();

it('renders grouped meters and server paging, then loads measurements and samples for a selected meter', async () => {
  const views = import.meta.glob('../../src/views/*.svelte', { eager: true });
  const component = (views['../../src/views/Metrics.svelte'] as { default: Parameters<typeof h.mount>[0] }).default;
  h.route((url) => {
    if (url.startsWith('api/metrics/detail?')) return json(200, { metricsAvailable: true, name: 'requests.total', description: 'Requests', baseUnit: 'count', type: 'COUNTER', measurements: [{ statistic: 'COUNT', value: 7 }], availableTags: [{ key: 'route', values: ['/health'], truncated: false }], samples: [{ tags: [{ key: 'route', value: '/health' }], measurements: [{ statistic: 'COUNT', value: 7 }] }], totalSamples: 1, samplePage: { total: 1, matched: 1, offset: 0, limit: 100, returned: 1, hasMore: false }, samplesTruncated: false, provenance: null });
    if (url.startsWith('api/metrics?')) return json(200, { metricsAvailable: true, total: 1, meters: [{ name: 'requests.total', description: 'Requests', baseUnit: 'count', type: 'COUNTER', availableTags: [], provenance: null }], availableTypes: ['COUNTER'], page: { total: 1, matched: 1, offset: 0, limit: 200, returned: 1, hasMore: false }, groups: [{ id: 'web', label: 'Web', contributor: 'fastapi', summary: 'HTTP', interpretation: 'Host requests', meterCount: 1, describedMeterCount: 1, families: [], commonTagKeys: [], baseUnits: ['count'] }], catalogueVersion: '2026.1' });
    return undefined;
  });
  h.mount(component);
  await until(() => expect(h.text()).toContain('requests.total'));
  expect(h.text()).toContain('Web');
  h.target.querySelector<HTMLButtonElement>('button.meter')?.click();
  await until(() => expect(h.text()).toContain('/health'));
  expect(h.text()).toContain('7');
  expect(h.calls('GET')).toHaveLength(2);
  expect(h.calls('GET').every((url) => url.startsWith('api/metrics'))).toBe(true);
});

it('shows unavailable metrics without describing an empty registry as zero meters', async () => {
  const views = import.meta.glob('../../src/views/*.svelte', { eager: true });
  const component = (views['../../src/views/Metrics.svelte'] as { default: Parameters<typeof h.mount>[0] }).default;
  h.route((url) => url.startsWith('api/metrics?') ? json(200, { metricsAvailable: false, total: 0, meters: [], availableTypes: [], page: { total: 0, matched: 0, offset: 0, limit: 200, returned: 0, hasMore: false }, groups: [], catalogueVersion: null }) : undefined);
  h.mount(component);
  await until(() => expect(h.text()).toMatch(/unavailable|not available/i));
  expect(h.text()).not.toContain('0 meters');
  expect(h.calls('GET')).toEqual(['api/metrics?offset=0&limit=200']);
});

it('uses server filters and offsets for the meter catalogue', async () => {
  const views = import.meta.glob('../../src/views/*.svelte', { eager: true });
  const component = (views['../../src/views/Metrics.svelte'] as { default: Parameters<typeof h.mount>[0] }).default;
  h.route((url) => url.startsWith('api/metrics?') ? json(200, { metricsAvailable: true, total: 201, meters: [{ name: url.includes('offset=1') ? 'requests.more' : 'requests.total', description: null, baseUnit: 'count', type: 'COUNTER', availableTags: [], provenance: null }], availableTypes: ['COUNTER'], page: { total: 201, matched: 201, offset: 0, limit: 200, returned: 1, hasMore: true }, groups: [{ id: 'web', label: 'Web', contributor: null, summary: null, interpretation: null, meterCount: 201, describedMeterCount: 0, families: [], commonTagKeys: [], baseUnits: [] }], catalogueVersion: null }) : undefined);
  h.mount(component);
  await until(() => expect(h.text()).toContain('requests.total'));
  h.target.querySelector<HTMLButtonElement>('button[aria-label="Web, 201 meters"]')!.click();
  await until(() => expect(h.calls('GET')).toHaveLength(2));
  expect(h.calls('GET')[1]).toContain('group=web');
  const search = h.target.querySelector<HTMLInputElement>('input[aria-label="Search metrics"]')!;
  search.value = 'requests';
  search.dispatchEvent(new Event('input', { bubbles: true }));
  await until(() => expect(h.calls('GET')).toHaveLength(3));
  expect(h.calls('GET')[2]).toContain('q=requests');
  const type = h.target.querySelector<HTMLSelectElement>('select[aria-label="Filter by type"]')!;
  type.value = 'COUNTER';
  type.dispatchEvent(new Event('change', { bubbles: true }));
  await until(() => expect(h.calls('GET')).toHaveLength(4));
  expect(h.calls('GET')[3]).toContain('type=COUNTER');
  [...h.target.querySelectorAll<HTMLButtonElement>('button')].find((button) => button.textContent?.includes('Load more meters'))!.click();
  await until(() => expect(h.calls('GET').at(-1)).toContain('offset=1'));
  await until(() => expect(h.text()).toContain('requests.more'));
});

it('keeps the detail of the meter selected last when an earlier answer arrives late', async () => {
  const views = import.meta.glob('../../src/views/*.svelte', { eager: true });
  const component = (views['../../src/views/Metrics.svelte'] as { default: Parameters<typeof h.mount>[0] }).default;
  const meter = (name: string) => ({ name, description: null, baseUnit: 'count', type: 'COUNTER', availableTags: [], provenance: null });
  const detail = (name: string) => json(200, { metricsAvailable: true, name, description: `About ${name}`, baseUnit: 'count', type: 'COUNTER', measurements: [], availableTags: [], samples: [], totalSamples: 0, samplePage: { total: 0, matched: 0, offset: 0, limit: 100, returned: 0, hasMore: false }, samplesTruncated: false, provenance: null });
  let answerFirst!: (response: Response) => void;
  h.fetchMock.mockImplementation((input) => {
    const url = String(input);
    if (url.includes('name=first.meter')) return new Promise<Response>((resolve) => { answerFirst = resolve; });
    if (url.includes('name=second.meter')) return Promise.resolve(detail('second.meter'));
    return Promise.resolve(json(200, { metricsAvailable: true, total: 2, meters: [meter('first.meter'), meter('second.meter')], availableTypes: ['COUNTER'], page: { total: 2, matched: 2, offset: 0, limit: 200, returned: 2, hasMore: false }, groups: [], catalogueVersion: null }));
  });
  h.mount(component);
  await until(() => expect(h.target.querySelectorAll('button.meter')).toHaveLength(2));
  const [first, second] = h.target.querySelectorAll<HTMLButtonElement>('button.meter');
  first!.click();
  second!.click();
  await until(() => expect(h.text()).toContain('About second.meter'));
  answerFirst(detail('first.meter'));
  await new Promise((resolve) => setTimeout(resolve, 20));
  expect(h.text()).toContain('About second.meter');
  expect(h.text()).not.toContain('About first.meter');
});

it('lists meters whose names are equal after masking', async () => {
  const views = import.meta.glob('../../src/views/*.svelte', { eager: true });
  const component = (views['../../src/views/Metrics.svelte'] as { default: Parameters<typeof h.mount>[0] }).default;
  const meter = (description: string) => ({ name: '******', description, baseUnit: 'count', type: 'COUNTER', availableTags: [], provenance: null });
  h.route((url) => url.startsWith('api/metrics?') ? json(200, { metricsAvailable: true, total: 2, meters: [meter('first meter'), meter('second meter')], availableTypes: ['COUNTER'], page: { total: 2, matched: 2, offset: 0, limit: 200, returned: 2, hasMore: false }, groups: [], catalogueVersion: '2026.1' }) : undefined);
  h.mount(component);
  await until(() => expect(h.text()).toContain('first meter'));
  expect(h.text()).toContain('second meter');
});
