// @vitest-environment jsdom
import { expect, it } from 'vitest';
import { harness, json, until } from './support';

const h = harness();

it('renders and filters scheduled task definitions, distinguishing no scheduler from no registered tasks', async () => {
  const views = import.meta.glob('../../src/views/*.svelte', { eager: true });
  const component = (views['../../src/views/Scheduled.svelte'] as { default: Parameters<typeof h.mount>[0] } | undefined)?.default;
  expect(component).toBeDefined();
  if (!component) return;

  h.route((url) => url === 'api/scheduled' ? json(200, { schedulingPresent: true, total: 2, tasks: [
    { runnable: 'RefreshCatalog', triggerType: 'CRON', expression: '0 * * * *', initialDelayMs: null, timeUnit: 'ms' },
    { runnable: 'FlushQueue', triggerType: 'FIXED_RATE', expression: '5000', initialDelayMs: 1000, timeUnit: 'ms' },
  ] }) : undefined);
  h.mount(component);
  await until(() => expect(h.text()).toContain('RefreshCatalog'));
  expect(h.text()).toContain('0 * * * *');
  expect(h.text()).toContain('5000 ms');
  const input = h.target.querySelector<HTMLInputElement>('input[aria-label="Filter scheduled tasks"]')!;
  input.value = 'queue';
  input.dispatchEvent(new Event('input', { bubbles: true }));
  await until(() => expect(h.text()).toContain('FlushQueue'));
  expect(h.text()).not.toContain('RefreshCatalog');
  expect(h.calls('GET')).toEqual(['api/scheduled']);

  h.route((url) => url === 'api/scheduled' ? json(200, { schedulingPresent: false, total: 0, tasks: [] }) : undefined);
  [...h.target.querySelectorAll('button')].find((button) => button.textContent === 'Refresh')!.click();
  await until(() => expect(h.text()).toContain('No scheduling detected on the classpath.'));
  h.route((url) => url === 'api/scheduled' ? json(200, { schedulingPresent: true, total: 0, tasks: [] }) : undefined);
  [...h.target.querySelectorAll('button')].find((button) => button.textContent === 'Refresh')!.click();
  await until(() => expect(h.text()).toContain('No scheduled tasks registered.'));
  expect(h.calls('GET')).toEqual(['api/scheduled', 'api/scheduled', 'api/scheduled']);
});
