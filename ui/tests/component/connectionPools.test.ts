// @vitest-environment jsdom
import { afterEach, expect, it, vi } from 'vitest';
import ConnectionPools from '../../src/views/ConnectionPools.svelte';
import answers from './fixtures/poolSizing.json';
import { harness, json, until } from './support';

const pool = (name: string, over: object = {}) => ({
  beanName: name, poolName: name, jdbcUrl: name, username: null, driverClassName: 'sqlite+pysqlite (QueuePool)',
  minimumIdle: null, maximumPoolSize: 15, connectionTimeoutMs: 30000, idleTimeoutMs: null, maxLifetimeMs: null,
  validationTimeoutMs: null, keepaliveTimeMs: null, readOnly: false, autoCommit: false, available: true,
  unavailableReason: null, snapshot: { timestamp: 1, active: 2, idle: 3, total: 5, pending: null }, ...over,
});
const report = (pools: object[]) => ({ hikariPresent: true, total: pools.length, pools });
const h = harness();
const text = () => h.text().replace(/\s+/g, ' ');
afterEach(() => vi.useRealTimers());

it('one card per pool with active, idle and max; a pool without statistics shows its reason', async () => {
  h.route((url) => (url === 'api/database-connection-pools/pools'
    ? json(200, report([pool('main'), pool('other', { available: false, unavailableReason: 'NullPool keeps no pool statistics', snapshot: null })]))
    : undefined));
  h.mount(ConnectionPools);
  expect(h.target.querySelector('h1')?.textContent).toBe('Connection Pools');
  expect(text()).toContain('Loading');
  await until(() => expect(text()).toContain('main'));
  expect(text()).toMatch(/2\s*active/);
  expect(text()).toMatch(/3\s*idle/);
  expect(text()).toMatch(/max\s*15/);
  expect(text()).toContain('sqlite+pysqlite (QueuePool)');
  expect(text()).toContain('NullPool keeps no pool statistics');
});

it('polls each pool snapshot every 2 s while visible', async () => {
  vi.useFakeTimers({ toFake: ['setInterval', 'clearInterval'] });
  h.route((url) => {
    if (url === 'api/database-connection-pools/pools') return json(200, report([pool('main')]));
    if (url === 'api/database-connection-pools/pools/main/snapshot') return json(200, { timestamp: 2, active: 4, idle: 1, total: 5, pending: null });
    return undefined;
  });
  h.mount(ConnectionPools);
  await until(() => expect(text()).toMatch(/2\s*active/));
  vi.advanceTimersByTime(2000);
  await until(() => expect(text()).toMatch(/4\s*active/));
  expect(h.calls('GET')).toContain('api/database-connection-pools/pools/main/snapshot');
});

it('empty: no pools shows the engines= snippet', async () => {
  h.route((url) => (url === 'api/database-connection-pools/pools' ? json(200, report([])) : undefined));
  h.mount(ConnectionPools);
  await until(() => expect(text()).toContain('engines=['));
});

it('shows the error state', async () => {
  h.route(() => json(500, { error: 'x' }));
  h.mount(ConnectionPools);
  await until(() => expect(h.target.querySelector('[role="alert"]')?.textContent).toContain('Could not load'));
});

const SIZING = 'api/database-connection-pools/sizing';
const tab = (name: string) => [...h.target.querySelectorAll<HTMLButtonElement>('[role="tab"]')].find((t) => t.textContent?.trim() === name);
const routes = (pools: object[]) => (url: string) => {
  if (url === 'api/database-connection-pools/pools') return json(200, report(pools));
  return url === SIZING ? json(200, answers.healthy) : undefined;
};

it('asks for the sizing report only while its tab is open', async () => {
  h.route(routes([pool('main')]));
  h.mount(ConnectionPools);
  await until(() => expect(text()).toMatch(/2\s*active/));
  expect(tab('Configuration')?.getAttribute('aria-selected')).toBe('true');
  expect(h.calls('GET')).not.toContain(SIZING);
  tab('Pool sizing')?.click();
  await until(() => expect(text()).toContain('No resize needed under observed traffic'));
  expect(h.calls('GET').filter((url) => url === SIZING)).toHaveLength(1);
  expect(tab('Pool sizing')?.getAttribute('aria-selected')).toBe('true');
  expect(text()).not.toMatch(/2\s*active/);
});

it('never asks for the sizing report from the timer that polls the counters', async () => {
  vi.useFakeTimers({ toFake: ['setInterval', 'clearInterval'] });
  h.route(routes([pool('main')]));
  h.mount(ConnectionPools);
  await until(() => expect(tab('Pool sizing')).toBeDefined());
  tab('Pool sizing')!.click();
  await until(() => expect(h.calls('GET')).toContain(SIZING));
  vi.advanceTimersByTime(10_000);
  await until(() => expect(h.calls('GET')).toContain('api/database-connection-pools/pools/main/snapshot'));
  expect(h.calls('GET').filter((url) => url === SIZING)).toHaveLength(1);
});

it('lists two pools whose names are equal', async () => {
  h.route(routes([pool('******'), pool('******', { maximumPoolSize: 4 })]));
  h.mount(ConnectionPools);
  await until(() => expect(h.target.querySelectorAll('section.block')).toHaveLength(2));
  expect(text()).toMatch(/max\s*15.*max\s*4/);
});
