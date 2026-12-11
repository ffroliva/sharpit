// @vitest-environment jsdom
import { flushSync, mount, unmount } from 'svelte';
import { afterEach, beforeEach, expect, it, vi } from 'vitest';
import AdvisorPanel from '../../src/components/AdvisorPanel.svelte';
import { ApiError } from '../../src/lib/api';
import { until } from './support';

const rule = (id: string, severity: string, over: object = {}) => ({
  id, name: `${id} name`, category: 'Naming', severity, description: `${id} description`, status: 'FAILED',
  violationCount: 2, sampleViolations: [`${id} sample 1`, `${id} sample 2`], recommendation: `Fix ${id}`,
  learnMoreUrl: null, dismissed: false, ...over,
});
const counts = (high: number, medium: number) => ['CRITICAL', 'HIGH', 'MEDIUM', 'LOW', 'INFO'].map((severity) => ({
  severity, count: severity === 'HIGH' ? high : severity === 'MEDIUM' ? medium : 0,
}));
const scanned = (dismissHigh = false) => ({
  scan: { status: 'SCANNED', message: 'done', scannedAt: 1_761_811_200_000 },
  severityCounts: dismissHigh ? counts(0, 2) : counts(2, 2),
  evidence: { usable: true, coverageComplete: true, limitations: [] },
  violationDetails: { scanId: 'abc', total: 4, retained: 4, retentionLimit: 10000, truncated: false },
  results: [rule('RAPI-NAME-001', 'HIGH', { dismissed: dismissHigh }), rule('RAPI-RESP-001', 'MEDIUM')],
});
const notScanned = () => ({
  scan: { status: 'NOT_SCANNED', message: 'Not run yet.', scannedAt: null },
  severityCounts: counts(0, 0), evidence: { usable: false, coverageComplete: false, limitations: [] }, results: [],
});

let target: HTMLElement;
let component: ReturnType<typeof mount> | null = null;
let props: Record<string, any> = {};
function render(over: Record<string, unknown>) {
  props = {
    title: 'REST API', report: scanned(), loadError: null,
    onScan: vi.fn(async () => {}), onDismiss: vi.fn(async () => {}), onRestore: vi.fn(async () => {}),
    loadViolations: vi.fn(async () => ({ violations: [], page: { hasMore: false, offset: 0, returned: 0 } })),
    ...over,
  };
  component = mount(AdvisorPanel, { target, props });
  flushSync();
}
const text = () => target.textContent!.replace(/\s+/g, ' ');
const button = (name: RegExp) => [...target.querySelectorAll('button')].find((b) => name.test(b.getAttribute('aria-label') ?? b.textContent ?? ''))!;
const score = () => target.querySelector('[data-score]')?.getAttribute('data-score');
const phase = () => target.querySelector('[data-phase]')?.getAttribute('data-phase');

beforeEach(() => {
  target = document.createElement('div');
  document.body.append(target);
});
afterEach(() => {
  if (component) unmount(component);
  component = null;
  target.remove();
});

it('shows the score, the severity counts and each failing rule with its samples', () => {
  render({});
  expect(phase()).toBe('results');
  expect(score()).toBe('74'); // 100 - 2 HIGH x 10 - 2 MEDIUM x 3
  expect(text()).toContain('HIGH 2');
  expect(text()).toContain('RAPI-NAME-001');
  expect(text()).toContain('RAPI-NAME-001 sample 1');
  expect(text()).toContain('Fix RAPI-RESP-001');
});

it('never scanned: says so, shows no score, and Scan calls onScan', async () => {
  render({ report: notScanned() });
  expect(phase()).toBe('never-scanned');
  expect(text()).toContain('Not scanned yet');
  button(/^Scan/).click();
  await until(() => expect(props.onScan).toHaveBeenCalledTimes(1));
});

it('busy (409) shows the server message; another error shows the failed state', async () => {
  const onScan = vi.fn()
    .mockRejectedValueOnce(new ApiError(409, { message: 'Scan already running.' }))
    .mockRejectedValueOnce(new ApiError(500, { error: 'Internal Server Error' }));
  render({ report: notScanned(), onScan });
  button(/^Scan/).click();
  await until(() => expect(target.querySelector('[role="status"]')?.textContent).toBe('Scan already running.'));
  expect(phase()).toBe('never-scanned');
  button(/^Scan/).click();
  await until(() => expect(phase()).toBe('failed'));
  expect(target.querySelector('[role="alert"]')?.textContent).toContain('Internal Server Error');
});

// ported: DatabaseAdvisor.vue:296 (`v-if="panel.dismissedResults.length > 0"`, no checkbox), Hibernate.vue:244
it('dismiss calls onDismiss with the rule id; a dismissed rule shows under Dismissed rules, then offers Restore', async () => {
  render({});
  expect(target.querySelector('section[aria-label="Dismissed rules"]')).toBeNull();
  button(/^Dismiss RAPI-NAME-001/).click();
  await until(() => expect(props.onDismiss).toHaveBeenCalledWith('RAPI-NAME-001'));
  component && unmount(component);
  render({ report: scanned(true) });
  expect(score()).toBe('94'); // the server's recomputed counts: the dismissed HIGH no longer costs points
  expect(target.querySelector('input[type="checkbox"]')).toBeNull();
  expect(target.querySelector('section[aria-label="Dismissed rules"]')?.textContent).toContain('Dismissed rules (1) — not counted in score');
  expect(text()).toContain('RAPI-NAME-001 description');
  button(/^Restore RAPI-NAME-001/).click();
  await until(() => expect(props.onRestore).toHaveBeenCalledWith('RAPI-NAME-001'));
});

it('a failed dismiss reports the action error and keeps the report', async () => {
  render({ onDismiss: vi.fn(async () => { throw new ApiError(403, { error: 'Panel is read-only' }); }) });
  button(/^Dismiss RAPI-NAME-001/).click();
  await until(() => expect(target.querySelector('[role="alert"]')?.textContent).toContain('Dismiss failed: Panel is read-only'));
  expect(text()).toContain('RAPI-NAME-001 description');
});

it('read-only: Scan and Dismiss are disabled and the reason is shown', () => {
  render({ panel: { id: 'rest-api', readOnly: true, readOnlyReason: 'Read-only: SHARPIT_READ_ONLY=true' } });
  expect(text()).toContain('Read-only: SHARPIT_READ_ONLY=true');
  expect(button(/^Scan/).disabled).toBe(true);
  expect(button(/^Dismiss RAPI-NAME-001/).disabled).toBe(true);
});

it('View violations pages through loadViolations', async () => {
  const loadViolations = vi.fn()
    .mockResolvedValueOnce({ violations: ['GET /a', 'GET /b'], page: { hasMore: true, offset: 0, returned: 2 } })
    .mockResolvedValueOnce({ violations: ['GET /c'], page: { hasMore: false, offset: 2, returned: 1 } });
  render({ loadViolations });
  button(/^View violations for RAPI-NAME-001/).click();
  await until(() => expect(text()).toContain('GET /b'));
  expect(loadViolations).toHaveBeenCalledWith('RAPI-NAME-001', 0);
  button(/^Load more/).click();
  await until(() => expect(text()).toContain('GET /c'));
  expect(loadViolations).toHaveBeenLastCalledWith('RAPI-NAME-001', 2);
  expect(button(/^Load more/)).toBeUndefined();
});

it('load failure shows the error', () => {
  render({ report: null, loadError: 'boom' });
  expect(phase()).toBe('load-failed');
  expect(target.querySelector('[role="alert"]')?.textContent).toContain('boom');
});

it('Retry calls onretry and leaves focus in the panel region', () => {
  const onretry = vi.fn();
  render({ report: null, loadError: 'boom', onretry });
  button(/^Retry$/).click();
  expect(onretry).toHaveBeenCalledOnce();
  expect(document.activeElement).toBe(target.querySelector('.panel-body'));
});

// ported: PanelHeader.test.js::disables the error retry action while a refresh is pending
it('disables Retry while the retry is pending', async () => {
  let resolveRetry!: () => void;
  const onretry = vi.fn(() => new Promise<void>((resolve) => (resolveRetry = resolve)));
  render({ report: null, loadError: 'boom', onretry });

  const retry = target.querySelector<HTMLButtonElement>('[role="alert"] button')!;
  retry.click();
  flushSync();

  expect(retry.disabled).toBe(true);
  expect(retry.getAttribute('aria-busy')).toBe('true');
  retry.click();
  expect(onretry).toHaveBeenCalledTimes(1);

  resolveRetry();
  await until(() => expect(retry.disabled).toBe(false));
  expect(retry.getAttribute('aria-busy')).toBeNull();
});

it('loading before the report arrives', () => {
  render({ report: null });
  expect(phase()).toBe('loading');
});

it('reopening a rule before the first page returns lists the rows once (final-review F2a)', async () => {
  const pending: Array<(p: object) => void> = [];
  const loadViolations = vi.fn(() => new Promise<any>((resolve) => pending.push(resolve)));
  render({ loadViolations });
  button(/^View violations for RAPI-NAME-001/).click(); // open
  button(/^View violations for RAPI-NAME-001/).click(); // close
  button(/^View violations for RAPI-NAME-001/).click(); // reopen: two requests in flight
  const page = { violations: ['GET /a', 'GET /b'], page: { hasMore: false, offset: 0, returned: 2 } };
  pending.forEach((resolve) => resolve(page));
  await until(() => expect(text()).toContain('GET /b'));
  expect(target.querySelectorAll('.violations li')).toHaveLength(2);
});

it('scanning again closes the open rule and drops its in-flight page (final-review F2c)', async () => {
  let resolveFirst!: (p: object) => void;
  const loadViolations = vi.fn(() => new Promise<any>((resolve) => (resolveFirst = resolve)));
  render({ loadViolations });
  button(/^View violations for RAPI-NAME-001/).click();
  button(/^Scan again/).click();
  await until(() => expect(props.onScan).toHaveBeenCalled());
  resolveFirst({ violations: ['OLD scan row'], page: { hasMore: true, offset: 0, returned: 1 } });
  await new Promise((r) => setTimeout(r, 20));
  expect(text()).not.toContain('OLD scan row');
  expect(button(/^View violations for RAPI-NAME-001/).getAttribute('aria-expanded')).toBe('false');
});

// ported: AdvisorRuleResults.test.js::searches names, ids, descriptions, recommendations and cached samples, counts rules separately, and preserves ordering
it('searches names, ids, descriptions, recommendations and cached samples, counts rules separately, and preserves ordering', async () => {
  const alpha = rule('RULE /? &', 'HIGH', {
    name: 'Alpha rule',
    description: 'Inspect the schema',
    recommendation: 'Review indexes',
    violationCount: 29,
    sampleViolations: ['cached untrusted evidence'],
  });
  const beta = rule('RULE-B', 'LOW', {
    name: 'Beta rule',
    description: 'Different description',
    recommendation: 'Check pool configuration',
    violationCount: 3,
    sampleViolations: ['cached pool text'],
  });
  const loadViolations = vi.fn(async () => ({ violations: ['loaded row evidence'], page: { hasMore: false, offset: 0, returned: 1 } }));
  render({
    report: {
      ...scanned(),
      results: [alpha, beta],
    },
    loadViolations,
  });

  const visibleIds = () => [...target.querySelectorAll('article.rule header .mono')].map((el) => el.textContent);
  const search = target.querySelector<HTMLInputElement>('input[type="search"]');
  expect(search).not.toBeNull();
  const severity = target.querySelector<HTMLSelectElement>('select');
  expect(severity).not.toBeNull();

  const setSearch = (value: string) => {
    search!.value = value;
    search!.dispatchEvent(new Event('input', { bubbles: true }));
    flushSync();
  };
  const setSeverity = (value: string) => {
    severity!.value = value;
    severity!.dispatchEvent(new Event('change', { bubbles: true }));
    flushSync();
  };

  for (const term of ['Alpha', 'RULE /?', 'schema', 'indexes', 'untrusted']) {
    setSearch(term);
    expect(visibleIds()).toEqual([alpha.id]);
    expect(text()).toContain('1 of 2 active rules match · 29 active findings');
  }

  setSearch('');
  setSeverity('LOW');
  expect(visibleIds()).toEqual([beta.id]);

  setSeverity('CRITICAL');
  expect(visibleIds()).toEqual([]);
  expect(text()).toContain('No rules match these filters.');
  expect(text()).not.toContain('No active findings');

  setSeverity('');
  expect(visibleIds()).toEqual([alpha.id, beta.id]);
  expect(text()).toContain('not unloaded violations');
  expect(loadViolations).not.toHaveBeenCalled();

  button(/^View violations for RULE \/\? &/).click();
  await until(() => expect(text()).toContain('loaded row evidence'));
  setSearch('loaded row');
  expect(visibleIds()).toEqual([alpha.id]);
});

// ported: AdvisorRuleResults.vue:53-57,252; DatabaseAdvisor.vue:296
it('keeps dismissed rules unfiltered and shows no-match when no active rule matches', () => {
  const activeRule = rule('RULE-ACT', 'HIGH', { violationCount: 5 });
  const dismissedHigh = rule('RULE-DIS-HIGH', 'HIGH', { dismissed: true, violationCount: 9 });
  const dismissedLow = rule('RULE-DIS-LOW', 'LOW', { dismissed: true, violationCount: 4 });
  render({ report: { ...scanned(), results: [activeRule, dismissedHigh, dismissedLow] } });

  const visibleIds = () => [...target.querySelectorAll('article.rule header .mono')].map((el) => el.textContent);
  const search = target.querySelector<HTMLInputElement>('input[type="search"]')!;
  const severity = target.querySelector<HTMLSelectElement>('select')!;

  expect(text()).toContain('1 of 1 active rules match · 5 active findings');
  expect(visibleIds()).toEqual(['RULE-ACT', 'RULE-DIS-HIGH', 'RULE-DIS-LOW']);

  search.value = 'RULE-DIS';
  search.dispatchEvent(new Event('input', { bubbles: true }));
  flushSync();
  expect(text()).toContain('0 of 1 active rules match · 0 active findings');
  expect(text()).toContain('No rules match these filters.');
  expect(visibleIds()).toEqual(['RULE-DIS-HIGH', 'RULE-DIS-LOW']);

  search.value = '';
  search.dispatchEvent(new Event('input', { bubbles: true }));
  severity.value = 'LOW';
  severity.dispatchEvent(new Event('change', { bubbles: true }));
  flushSync();
  expect(text()).toContain('0 of 1 active rules match · 0 active findings');
  expect(text()).toContain('No rules match these filters.');
  expect(visibleIds()).toEqual(['RULE-DIS-HIGH', 'RULE-DIS-LOW']);
});

// ported: AdvisorRuleResults.vue:252; DatabaseAdvisor.vue:296
it('keeps the No active findings state when only dismissed rules exist', () => {
  const dismissedRule = rule('RULE-DIS', 'LOW', { dismissed: true, violationCount: 9 });
  render({ report: { ...scanned(), results: [dismissedRule] } });

  expect(text()).toContain('No active findings');
  expect([...target.querySelectorAll('article.rule header .mono')].map((el) => el.textContent)).toEqual(['RULE-DIS']);
});
