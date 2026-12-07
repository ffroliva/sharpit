// @vitest-environment jsdom
import { createRawSnippet, flushSync, mount, unmount } from 'svelte';
import { afterEach, beforeEach, expect, it, vi } from 'vitest';
import PanelShell from '../../src/components/PanelShell.svelte';
import { until } from './support';

let target: HTMLElement;
let component: ReturnType<typeof mount> | null = null;
const children = createRawSnippet(() => ({ render: () => '<p>body</p>' }));

beforeEach(() => {
  target = document.createElement('div');
  document.body.append(target);
});

afterEach(() => {
  if (component) unmount(component);
  component = null;
  target.remove();
});

// ported: PanelHeader.test.js::disables the error retry action while a refresh is pending
it('disables Retry while the retry is pending', async () => {
  let resolveRetry!: () => void;
  const onretry = vi.fn(() => new Promise<void>((resolve) => (resolveRetry = resolve)));
  component = mount(PanelShell, {
    target,
    props: { title: 'Health', error: 'Load failed', onretry, children },
  });
  flushSync();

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
