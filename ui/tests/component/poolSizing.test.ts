// @vitest-environment jsdom
// The answers in fixtures/poolSizing.json are the sizing route's own, one per state, with the file paths shortened.
import { flushSync } from 'svelte';
import { expect, it, vi } from 'vitest';
import PoolSizing from '../../src/components/PoolSizing.svelte';
import { poolSizingMarkdown } from '../../src/lib/poolSizing';
import type { PoolSizingReport } from '../../src/lib/types';
import answers from './fixtures/poolSizing.json';
import { harness, json, until } from './support';

const URL = 'api/database-connection-pools/sizing';
const h = harness();
const empty = document.createElement('i');
const all = (selector: string) => [...h.target.querySelectorAll(selector)];
const text = (node: Element | null = h.target) => (node?.textContent ?? '').replace(/\s+/g, ' ').trim();
const cards = () => all('section.block');
const button = (name: string) => all('button').find((b) => text(b) === name) as HTMLButtonElement | undefined;
const click = (name: string) => {
  expect(button(name), `no button ${name}`).toBeDefined();
  button(name)!.click();
  flushSync();
};
/** The value beside a label in a pool's figures. */
const figure = (label: string, card = 0) =>
  text([...(cards()[card]?.querySelectorAll('dt') ?? [])].find((dt) => text(dt) === label)?.nextElementSibling ?? empty);
const copyOf = (state: keyof typeof answers) => structuredClone(answers[state]) as unknown as PoolSizingReport;

async function show(report: PoolSizingReport) {
  h.route((url) => (url === URL ? json(200, report) : undefined));
  h.mount(PoolSizing);
  await until(() => expect(text()).not.toMatch(/^Loading/));
}

// ported: PoolSizingGuidance.test.js "renders loading and error retry states honestly when no recommendation is loaded yet"
it('says that it loads, shows a failure, and asks again on Retry', async () => {
  let answer = json(503, { error: 'sizing is away' });
  h.route((url) => (url === URL ? answer : undefined));
  h.mount(PoolSizing);
  expect(text(h.target.querySelector('[role="status"]'))).toContain('Loading pool sizing');
  await until(() => expect(text(h.target.querySelector('[role="alert"]'))).toContain('Could not load'));
  expect(button('Copy for AI')).toBeUndefined();
  answer = json(200, answers.healthy);
  click('Retry');
  await until(() => expect(cards()).toHaveLength(1));
  expect(h.target.querySelector('[role="alert"]')).toBeNull();
});

it('keeps the last report and says so when a refresh fails', async () => {
  await show(copyOf('healthy'));
  h.route(() => json(503, { error: 'sizing is away' }));
  click('Refresh');
  await until(() => expect(text(h.target.querySelector('[role="alert"]'))).toContain('last loaded report'));
  expect(cards()).toHaveLength(1);
});

// ported: PoolSizingGuidance.test.js "distinguishes all four recommendation states and omits unverified custom Spring snippets"
it.each([
  ['healthy', 'No resize needed'],
  ['few', 'Insufficient evidence'],
  ['shorten', 'Shorten hold time first'],
  ['traceoff', 'Insufficient evidence'],
] as const)('%s: names the status and shows the headline, the explanation and the steps', async (state, label) => {
  await show(copyOf(state));
  const [pool] = answers[state].pools;
  expect(text(cards()[0]!.querySelector('.tag'))).toBe(label);
  expect(text()).toContain(pool!.headline);
  expect(text()).toContain(pool!.explanation);
  for (const step of pool!.validationSteps) expect(text()).toContain(step);
});

it.each(['healthy', 'few', 'shorten', 'traceoff'] as const)('%s: shows every limitation without a click', async (state) => {
  await show(copyOf(state));
  const shown = all('section.block li').map((li) => text(li));
  for (const limitation of answers[state].pools[0]!.limitations) expect(shown).toContain(limitation);
  expect(h.target.querySelector('details')).toBeNull();
});

it.each(['healthy', 'few', 'shorten', 'traceoff', 'samename'] as const)('%s: proposes no pool size', async (state) => {
  await show(copyOf(state));
  expect(cards()).toHaveLength(answers[state].pools.length);
  expect(text()).not.toMatch(/candidate|recommended|increase (it|the pool) to/i);
});

// ported: PoolSizingGuidance.test.js "keeps measured and simulated values distinct and copies configuration with feedback and fallback"
it('shows the measured values', async () => {
  await show(copyOf('healthy'));
  expect(figure('Current maximum')).toBe('7');
  expect(figure('Checkout timeout')).toBe('5 s');
  expect(figure('Recording')).toBe('active');
  expect(figure('Completed checkouts')).toBe('25');
  expect(figure('Most connections seen in use at once')).toBe('at least 1');
  expect(figure('Hold time outside SQL')).toBe('92%');
});

it('tells a measured zero from a value that is not known', async () => {
  await show(copyOf('healthy'));
  expect(figure('Failed connects')).toBe('0');
  expect(figure('Checkout timeouts of this pool')).toBe('not known');
  expect(figure('Wait for a connection, 99th percentile')).toBe('not known');
  expect(figure('Hold time in outbound calls')).toBe('not known');
});

it('shows no zero while SQL Trace is off, because nothing was measured', async () => {
  await show(copyOf('traceoff'));
  expect(figure('Recording')).toBe('not active');
  expect(figure('Completed checkouts')).toBe('not known');
  expect(figure('Most connections seen in use at once')).toBe('not known');
  expect(all('section.block dd').map((dd) => text(dd))).not.toContain('0');
});

it('says that the recorded window is incomplete', async () => {
  const report = copyOf('healthy');
  report.pools[0]!.observed.staleOrIncomplete = true;
  await show(report);
  expect(figure('Recording')).toBe('active, but the recorded window is incomplete');
});

it('leaves an unknown maximum to the headline, which tells "none" from "unknown"', async () => {
  const report = copyOf('few');
  Object.assign(report.pools[0]!, { currentMaximumPoolSize: null, connectionTimeoutMs: null, headline: 'Current maximum: none · Insufficient evidence.' });
  await show(report);
  expect(figure('Current maximum')).toBe('');
  expect(figure('Checkout timeout')).toBe('not known');
});

it('shows a pool whose explanation was withheld', async () => {
  const report = copyOf('few');
  report.pools[0]!.explanation = null;
  await show(report);
  expect(text()).toContain(report.pools[0]!.headline);
  expect(text()).not.toContain('null');
});

it('links Runtime Insights only when the report names a finding', async () => {
  await show(copyOf('shorten'));
  expect(h.target.querySelector('a')?.getAttribute('href')).toBe('#/runtime-insights');
});

it('has no link without a finding', async () => {
  await show(copyOf('healthy'));
  expect(cards()).toHaveLength(1);
  expect(h.target.querySelector('a')).toBeNull();
});

it('lists two engines on one database, each with its own figures', async () => {
  await show(copyOf('samename'));
  expect(cards().map((card) => text(card.querySelector('h2')))).toEqual(answers.samename.pools.map((p) => p.poolName));
  expect([figure('Completed checkouts', 0), figure('Completed checkouts', 1)]).toEqual(['25', '1']);
});

it('lists two pools whose names are equal', async () => {
  const report = copyOf('samename');
  for (const pool of report.pools) pool.poolName = '******';
  await show(report);
  expect([figure('Completed checkouts', 0), figure('Completed checkouts', 1)]).toEqual(['25', '1']);
});

it('says that there is no pool library', async () => {
  await show(copyOf('nolib'));
  expect(text()).toContain('SQLAlchemy 2.0 or later is not imported by this application');
  expect(cards()).toHaveLength(0);
});

it('says that no engine is registered', async () => {
  await show({ ...copyOf('nolib'), poolLibraryPresent: true });
  expect(text()).toContain('No database engine registered');
});

// ported: PoolSizingGuidance.test.js "opens Copy for AI preview without JDBC URLs or credentials and restores focus on Back"
it('previews one pool for an agent, copies exactly the preview, and returns the focus', async () => {
  const writeText = vi.fn(async () => {});
  Object.defineProperty(navigator, 'clipboard', { configurable: true, value: { writeText } });
  await show(copyOf('shorten'));
  const opener = button('Copy for AI');
  click('Copy for AI');
  const markdown = h.target.querySelector('textarea')?.value ?? '';
  expect(markdown).toContain('# sharpit pool sizing');
  click('Copy Markdown');
  await until(() => expect(writeText).toHaveBeenCalledWith(markdown));
  click('Back');
  await until(() => expect(document.activeElement).toBe(button('Copy for AI')));
  expect(opener).toBeDefined();
  expect(h.target.querySelector('textarea')).toBeNull();
  expect(h.calls('GET')).toEqual([URL]);
});

it('exports what the page shows, without the address of the database', () => {
  const { pools: [pool], framework } = copyOf('shorten');
  pool!.poolName = 'postgresql+asyncpg://secret-host:5432/orders';
  const { markdown, omissions } = poolSizingMarkdown(pool!, framework, '1 of 1');
  expect(markdown).toContain('postgresql+asyncpg');
  expect(markdown).not.toContain('secret-host');
  expect(markdown).not.toContain('orders');
  expect(markdown).toContain('- Checkout timeouts of this pool: not known');
  expect(markdown).toContain('- Completed checkouts: 2');
  expect(markdown).not.toMatch(/null|undefined|candidate/i);
  expect(markdown).toContain('explicit user approval');
  expect(markdown.match(/^- .*This process only/gm)).toHaveLength(1);
  expect(omissions.join(' ')).toContain('host, port and database name');
});

it('exports a pool whose whole name is masked', () => {
  const { pools: [pool], framework } = copyOf('few');
  pool!.poolName = '******';
  expect(poolSizingMarkdown(pool!, framework, '1 of 1').markdown).toContain('- Driver: not known');
});

it('closes the preview on Refresh, because it shows the report that is replaced', async () => {
  await show(copyOf('healthy'));
  click('Copy for AI');
  expect(h.target.querySelector('textarea')).not.toBeNull();
  click('Refresh');
  expect(h.target.querySelector('textarea')).toBeNull();
});

/** Answers the next requests only when the test says so. */
const held = (report: PoolSizingReport) => {
  let answer = () => {};
  const gate = new Promise<void>((resolve) => (answer = resolve));
  h.fetchMock.mockImplementation(() => gate.then(() => json(200, report)));
  return () => answer();
};

it('keeps Refresh focusable while it loads, and a second press starts no second request', async () => {
  await show(copyOf('healthy'));
  const answer = held(copyOf('few'));
  button('Refresh')!.focus();
  click('Refresh');
  expect(button('Refresh')!.disabled).toBe(false); // a browser moves the focus of a disabled button to BODY
  expect(button('Refresh')!.getAttribute('aria-disabled')).toBe('true');
  click('Refresh');
  expect(h.calls('GET')).toHaveLength(2); // the first report and one refresh
  answer();
  await until(() => expect(text()).toContain('Insufficient evidence'));
  await until(() => expect(button('Refresh')!.getAttribute('aria-disabled')).toBe('false'));
  expect(document.activeElement).toBe(button('Refresh'));
  click('Refresh');
  expect(h.calls('GET')).toHaveLength(3);
  await until(() => expect(button('Refresh')!.getAttribute('aria-disabled')).toBe('false'));
});

it('names each pool by its position, on the page and in its export', async () => {
  const report = copyOf('samename');
  await show(report);
  const markdown = [0, 1].map((i) => {
    [...cards()[i]!.querySelectorAll('button')].find((b) => text(b) === 'Copy for AI')!.click();
    flushSync();
    const value = h.target.querySelector('textarea')!.value;
    click('Back');
    return value;
  });
  expect(cards().map((card) => text(card.querySelector('.position')))).toEqual(['Pool 1 of 2', 'Pool 2 of 2']);
  expect(markdown[0]).toContain('- Pool: 1 of 2\n');
  expect(markdown[1]).toContain('- Pool: 2 of 2\n');
});

it('previews only the pool whose button was pressed', async () => {
  await show(copyOf('samename'));
  click('Copy for AI');
  expect(h.target.querySelectorAll('textarea')).toHaveLength(1);
  expect(cards()[0]!.querySelector('textarea')).not.toBeNull();
  expect(text(cards()[1]!)).toContain('Steps to verify');
});

it('escapes the lists of the exported text', () => {
  const { pools: [pool], framework } = copyOf('few');
  pool!.limitations = ['a [link](x) <b>'];
  pool!.validationSteps = ['run *this* <i>'];
  const { markdown } = poolSizingMarkdown(pool!, framework, '1 of 1');
  expect(markdown).not.toContain('[link](x)');
  expect(markdown).not.toContain('<b>');
  expect(markdown).not.toContain('*this*');
  expect(markdown).not.toContain('<i>');
});
