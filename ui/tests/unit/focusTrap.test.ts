// @vitest-environment jsdom
import { afterEach, beforeEach, expect, it, vi } from 'vitest';
import { trapTab } from '../../src/lib/focusTrap';

let root: HTMLDivElement;
let outside: HTMLButtonElement;
let rectsSpy: ReturnType<typeof vi.spyOn>;

function tabEvent(shiftKey = false) {
  return new KeyboardEvent('keydown', { key: 'Tab', shiftKey, bubbles: true, cancelable: true });
}

function makeButton(label: string, opts: { disabled?: boolean; tabIndex?: number; hidden?: boolean; zeroRect?: boolean; inert?: boolean } = {}) {
  const btn = document.createElement('button');
  btn.textContent = label;
  if (opts.disabled) btn.disabled = true;
  if (opts.tabIndex !== undefined) btn.tabIndex = opts.tabIndex;
  if (opts.hidden) btn.style.visibility = 'hidden';
  if (opts.zeroRect) btn.dataset.zeroRect = '1';
  if (opts.inert) {
    const wrap = document.createElement('div');
    wrap.setAttribute('inert', '');
    wrap.append(btn);
    root.append(wrap);
    return btn;
  }
  root.append(btn);
  return btn;
}

beforeEach(() => {
  root = document.createElement('div');
  root.tabIndex = -1;
  outside = document.createElement('button');
  outside.textContent = 'outside';
  document.body.append(outside, root);
  rectsSpy = vi.spyOn(HTMLElement.prototype, 'getClientRects').mockImplementation(function (this: HTMLElement) {
    if (this.dataset.zeroRect === '1') return [] as unknown as DOMRectList;
    return [new DOMRect(0, 0, 48, 24)] as unknown as DOMRectList;
  });
});

afterEach(() => {
  rectsSpy.mockRestore();
  root.remove();
  outside.remove();
});

// ported: LiveActivity.test.js::wraps request drawer focus in %s (%s) with %s (adapted: no tabs in sharpit's drawer)
it('wraps Tab from the last tabbable element to the first and Shift+Tab from the first or root to the last', () => {
  const first = makeButton('First');
  const middle = makeButton('Middle');
  const last = makeButton('Last');

  last.focus();
  const forward = tabEvent(false);
  trapTab(root, forward);
  expect(forward.defaultPrevented).toBe(true);
  expect(document.activeElement).toBe(first);

  first.focus();
  const backward = tabEvent(true);
  trapTab(root, backward);
  expect(backward.defaultPrevented).toBe(true);
  expect(document.activeElement).toBe(last);

  root.focus();
  const fromRoot = tabEvent(true);
  trapTab(root, fromRoot);
  expect(fromRoot.defaultPrevented).toBe(true);
  expect(document.activeElement).toBe(last);

  middle.focus();
  const inMiddle = tabEvent(false);
  trapTab(root, inMiddle);
  expect(inMiddle.defaultPrevented).toBe(false);
});

// ported: LiveActivity.test.js::wraps request drawer focus in %s (%s) with %s
it('recovers focus from outside the root into the first or last tabbable element', () => {
  const first = makeButton('First');
  const last = makeButton('Last');

  outside.focus();
  const forward = tabEvent(false);
  trapTab(root, forward);
  expect(forward.defaultPrevented).toBe(true);
  expect(document.activeElement).toBe(first);

  outside.focus();
  const backward = tabEvent(true);
  trapTab(root, backward);
  expect(backward.defaultPrevented).toBe(true);
  expect(document.activeElement).toBe(last);
});

// ported: LiveActivity.test.js::wraps request drawer focus in %s (%s) with %s
it('skips disabled, negative tabindex, inert, hidden, and zero-rect elements', () => {
  makeButton('Disabled', { disabled: true });
  makeButton('NegTab', { tabIndex: -1 });
  makeButton('Inert', { inert: true });
  makeButton('Hidden', { hidden: true });
  makeButton('ZeroRect', { zeroRect: true });
  const only = makeButton('Only');

  only.focus();
  const forward = tabEvent(false);
  trapTab(root, forward);
  expect(forward.defaultPrevented).toBe(true);
  expect(document.activeElement).toBe(only);
});

// ported: LiveActivity.test.js::lets the browser handle %s from a non-tabbable element focused inside the drawer
it('lets the browser handle Tab and Shift+Tab from a non-tabbable element inside the root', () => {
  makeButton('First');
  const scrollRegion = document.createElement('div');
  scrollRegion.tabIndex = -1;
  root.append(scrollRegion);

  scrollRegion.focus();
  for (const shiftKey of [false, true]) {
    const event = tabEvent(shiftKey);
    trapTab(root, event);
    expect(event.defaultPrevented).toBe(false);
    expect(document.activeElement).toBe(scrollRegion);
  }
});

it('does not steal Tab when focus is inside another dialog', () => {
  makeButton('First');
  const other = document.createElement('dialog');
  other.setAttribute('open', '');
  const input = document.createElement('input');
  other.append(input);
  document.body.append(other);
  try {
    input.focus();
    const event = tabEvent(false);
    input.dispatchEvent(event);
    trapTab(root, event);
    expect(event.defaultPrevented).toBe(false);
    expect(document.activeElement).toBe(input);
  } finally {
    other.remove();
  }
});
