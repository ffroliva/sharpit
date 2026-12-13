// @vitest-environment jsdom
import { expect, it } from 'vitest';
import { harness, json, until } from './support';

const h = harness();

it('renders the lifespan step and its duration/tags, and reports no startup data without inventing child steps', async () => {
  const views = import.meta.glob('../../src/views/*.svelte', { eager: true });
  const component = (views['../../src/views/Startup.svelte'] as { default: Parameters<typeof h.mount>[0] } | undefined)?.default;
  expect(component).toBeDefined();
  if (!component) return;

  h.route((url) => url === 'api/startup'
    ? json(200, { steps: [{ id: 1, parentId: null, name: 'asgi.lifespan.startup', durationMs: 12.5, tags: [{ key: 'phase', value: 'startup' }] }] })
    : undefined);
  h.mount(component);
  await until(() => expect(h.text()).toContain('asgi.lifespan.startup'));
  expect(h.text()).toContain('12.5 ms');
  expect(h.text()).toContain('phase=startup');
  expect(h.target.querySelectorAll('[data-startup-step]')).toHaveLength(1);
  expect(h.calls('GET')).toEqual(['api/startup']);

  h.route((url) => url === 'api/startup' ? json(200, { steps: [] }) : undefined);
  [...h.target.querySelectorAll('button')].find((button) => button.textContent === 'Refresh')?.click();
  await until(() => expect(h.text()).toContain('No startup data available'));
  expect(h.target.querySelectorAll('[data-startup-step]')).toHaveLength(0);
  expect(h.calls('GET')).toEqual(['api/startup', 'api/startup']);
});
