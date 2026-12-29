// @vitest-environment jsdom
import { flushSync, mount, unmount } from 'svelte';
import { expect, it, vi } from 'vitest';
import insightsFixtures from '../../../tests/fixtures/insights/insights_ui_responses.json';
import Palette from '../../src/components/Palette.svelte';
import Activity from '../../src/views/Activity.svelte';
import { FakeEventSource, harness, json, until } from './support';

const entry = {
  id: 'r1', type: 'REQUEST', timestamp: 1_700_000_000_000, severity: 'SLOW', summary: 'GET /owners', detail: null, durationMs: 1500,
  correlationId: 'r1', method: 'GET', path: '/owners', status: 200, thread: null, profileable: true, parentId: null,
  securedPrincipal: null, sqlNPlusOneSuspected: true,
};
const kpis = { requestsPerMinute: 12, errorRatePercent: 0, p50LatencyMs: 3, p95LatencyMs: 40, slowestEndpoint: '/owners', slowestEndpointMs: 1500 };
const report = (entries: unknown[]) => ({ available: true, entries, typeCounts: {}, kpis, sources: ['http-exchanges'], warnings: [], sampling: null, pageInfo: null });
const profile = {
  available: true, unavailableReason: null, request: { ...entry, method: 'GET' }, sql: [],
  sqlGroups: [{ sql: 'SELECT * FROM pet WHERE owner_id = ?', category: 'SELECT', executions: 7, totalDurationMillis: 21, maxDurationMillis: 4, potentialNPlusOne: true, callSites: ['app.py:30'] }],
  sqlCorrelationApproximate: false, exceptions: [], security: [], trace: null,
  timing: { totalMs: 1500, sqlMs: 21, sqlCount: 7, sqlPercent: 1.4 }, notes: [], childrenSampled: true,
};

const h = harness();
const isFeed = (url: string) => url === 'api/activity' || url.startsWith('api/activity?');

it('shows a loading state, then the empty state when nothing was captured', async () => {
  h.route((url) => (isFeed(url) ? json(200, report([])) : undefined));
  h.mount(Activity);
  expect(h.text()).toContain('Loading');
  await until(() => expect(h.text()).toContain('No requests captured yet'));
});

it('shows the error state with a retry', async () => {
  h.route(() => json(500, { error: 'boom' }));
  h.mount(Activity);
  await until(() => expect(h.target.querySelector('[role="alert"]')?.textContent).toContain('Could not load'));
  expect(h.target.querySelector('button')?.textContent).toBe('Retry');
});

it('lists the feed with the KPI strip and marks a slow request and a suspected N+1', async () => {
  h.route((url) => (isFeed(url) ? json(200, report([entry])) : undefined));
  h.mount(Activity);
  await until(() => expect(h.text()).toContain('GET /owners'));
  expect(h.text()).toContain('slow');
  expect(h.text()).toContain('N+1');
  expect(h.text()).toContain('40 ms'); // p95
});

it('opens the request profile with the N+1 group on top, and renders SQL as text', async () => {
  h.route((url) => {
    if (url.startsWith('api/activity/request/r1')) return json(200, { ...profile, sqlGroups: [{ ...profile.sqlGroups[0], sql: '<img src=x onerror=alert(1)>' }] });
    return isFeed(url) ? json(200, report([entry])) : undefined;
  });
  h.mount(Activity);
  await until(() => expect(h.text()).toContain('GET /owners'));
  [...h.target.querySelectorAll('button')].find((b) => b.textContent?.includes('GET /owners'))!.click();
  await until(() => expect(h.text()).toContain('7 executions'));
  expect(h.text()).toContain('potential N+1');
  expect(h.target.querySelector('img')).toBeNull();
  expect(h.text()).toContain('<img src=x onerror=alert(1)>');
});

// ported: LiveActivityTest.opens the request profile an HTTP Exchanges link names; stepping between entries is adapted because BootUI has no stepping control.
it('steps between profileable requests from the open profile', async () => {
  const second = { ...entry, id: 'r2', summary: 'GET /pets', path: '/pets' };
  const unprofileable = { ...entry, id: 'sql1', type: 'SQL', profileable: false, summary: 'SELECT 1' };
  h.route((url) => {
    if (url.startsWith('api/activity/request/')) return json(200, { ...profile, request: { ...(profile.request ?? entry), id: url.slice('api/activity/request/'.length) } });
    return isFeed(url) ? json(200, report([entry, unprofileable, second])) : undefined;
  });
  h.mount(Activity);
  await until(() => expect(h.text()).toContain('GET /pets'));
  [...h.target.querySelectorAll<HTMLButtonElement>('button.link')].find((button) => button.textContent?.includes('GET /owners'))!.click();
  await until(() => expect(h.text()).toContain('7 executions'));
  const nextButton = () => h.target.querySelector<HTMLButtonElement>('button[aria-label="Next profileable entry"]')!;
  const previousButton = () => h.target.querySelector<HTMLButtonElement>('button[aria-label="Previous profileable entry"]')!;
  await until(() => expect(h.text()).toContain('7 executions'));
  expect(previousButton().disabled).toBe(true);
  expect(nextButton().disabled).toBe(false);
  nextButton().click();
  await until(() => expect(h.calls('GET')).toContain('api/activity/request/r2'));
  await until(() => expect(previousButton().disabled).toBe(false));
  expect(h.calls('GET')).not.toContain('api/activity/request/sql1');
  expect(nextButton().disabled).toBe(true);
  previousButton().click();
  expect(h.calls('GET')).toContain('api/activity/request/r1');
  await until(() => expect(h.text()).toContain('7 executions'));
  await until(() => expect(previousButton().disabled).toBe(true));
  expect(nextButton().disabled).toBe(false);
});

it('reloads on a stream tick, and sends the route filter as q', async () => {
  h.route((url) => (isFeed(url) ? json(200, report([entry])) : undefined));
  h.mount(Activity, { q: 'abc' });
  await until(() => expect(h.text()).toContain('GET /owners'));
  expect(h.calls('GET')[0]).toContain('q=abc');
  const before = h.calls('GET').length;
  FakeEventSource.last.emit('update');
  await until(() => expect(h.calls('GET')).toHaveLength(before + 1));
  expect(FakeEventSource.last.url).toBe('api/activity/stream');
});

it('opens the request profile in a modal dialog and focuses it', async () => {
  h.route((url) => {
    if (url.startsWith('api/activity/request/r1')) return json(200, profile);
    return isFeed(url) ? json(200, report([entry])) : undefined;
  });
  h.mount(Activity);
  await until(() => expect(h.text()).toContain('GET /owners'));
  [...h.target.querySelectorAll('button')].find((b) => b.textContent?.includes('GET /owners'))!.click();
  await until(() => expect(h.target.querySelector('dialog[open][aria-modal="true"][aria-label="Request profile"]')).not.toBeNull());
  const dialog = h.target.querySelector('dialog[open][aria-modal="true"][aria-label="Request profile"]')!;
  expect(document.activeElement).toBe(dialog);
});

// ported: LiveActivity.test.js::restores focus to the drawer opener after close button, Escape, and backdrop closes
it('restores focus to the opener after Close, Escape and backdrop', async () => {
  h.route((url) => {
    if (url.startsWith('api/activity/request/r1')) return json(200, profile);
    return isFeed(url) ? json(200, report([entry])) : undefined;
  });
  h.mount(Activity);
  await until(() => expect(h.text()).toContain('GET /owners'));
  const opener = [...h.target.querySelectorAll<HTMLButtonElement>('button.link')].find((b) => b.textContent?.includes('GET /owners'))!;

  for (const close of ['button', 'escape', 'backdrop'] as const) {
    opener.focus();
    opener.click();
    await until(() => expect(h.target.querySelector('dialog[open][aria-modal="true"][aria-label="Request profile"]')).not.toBeNull());
    const dialog = h.target.querySelector<HTMLDialogElement>('dialog[open]')!;
    expect(document.activeElement).toBe(dialog);

    if (close === 'button') {
      [...dialog.querySelectorAll<HTMLButtonElement>('button')].find((b) => b.textContent?.trim() === 'Close')!.click();
    } else if (close === 'escape') {
      dialog.dispatchEvent(new KeyboardEvent('keydown', { key: 'Escape', bubbles: true }));
    } else {
      dialog.dispatchEvent(new PointerEvent('pointerdown', { bubbles: true }));
      dialog.dispatchEvent(new MouseEvent('click', { bubbles: true }));
    }

    await until(() => expect(h.target.querySelector('dialog[open]')).toBeNull());
    expect(document.activeElement).toBe(opener);
  }
});

// adapted from: LiveActivity.test.js::restores focus to the drawer opener after close button, Escape, and backdrop closes
it('keeps the request profile open when clicking inside the drawer panel', async () => {
  h.route((url) => {
    if (url.startsWith('api/activity/request/r1')) return json(200, profile);
    return isFeed(url) ? json(200, report([entry])) : undefined;
  });
  h.mount(Activity);
  await until(() => expect(h.text()).toContain('GET /owners'));
  [...h.target.querySelectorAll<HTMLButtonElement>('button.link')].find((b) => b.textContent?.includes('GET /owners'))!.click();
  await until(() => expect(h.target.querySelector('dialog[open]')?.textContent).toContain('7 executions'));

  const dialog = h.target.querySelector<HTMLDialogElement>('dialog[open]')!;
  const panel = dialog.querySelector<HTMLElement>('.drawer-body') ?? dialog;
  panel.dispatchEvent(new PointerEvent('pointerdown', { bubbles: true }));
  panel.dispatchEvent(new MouseEvent('click', { bubbles: true }));
  flushSync();
  expect(h.target.querySelector('dialog[open]')).not.toBeNull();
});

it('keeps the dialog and its focus across a stream tick', async () => {
  h.route((url) => {
    if (url.startsWith('api/activity/request/r1')) return json(200, profile);
    return isFeed(url) ? json(200, report([entry])) : undefined;
  });
  h.mount(Activity);
  await until(() => expect(h.text()).toContain('GET /owners'));
  [...h.target.querySelectorAll('button')].find((b) => b.textContent?.includes('GET /owners'))!.click();
  await until(() => expect(h.target.querySelector('dialog[open]')).not.toBeNull());
  const closeBtn = [...h.target.querySelectorAll<HTMLButtonElement>('dialog[open] button')].find((b) => b.textContent?.trim() === 'Close')!;
  closeBtn.focus();
  expect(document.activeElement).toBe(closeBtn);

  const before = h.calls('GET').length;
  FakeEventSource.last.emit('update');
  await until(() => expect(h.calls('GET')).toHaveLength(before + 1));
  expect(h.target.querySelector('dialog[open]')).not.toBeNull();
  expect(document.activeElement).toBe(closeBtn);
});

it('keeps the dialog open when a reload fails', async () => {
  let failFeed = false;
  h.route((url) => {
    if (url.startsWith('api/activity/request/r1')) return json(200, profile);
    if (isFeed(url)) return failFeed ? json(500, { error: 'boom' }) : json(200, report([entry]));
    return undefined;
  });
  h.mount(Activity);
  await until(() => expect(h.text()).toContain('GET /owners'));
  [...h.target.querySelectorAll('button')].find((b) => b.textContent?.includes('GET /owners'))!.click();
  await until(() => expect(h.target.querySelector('dialog[open]')?.textContent).toContain('7 executions'));

  failFeed = true;
  FakeEventSource.last.emit('update');
  await until(() => expect(h.target.querySelector('[role="alert"]')?.textContent).toContain('Could not load'));
  const dialog = h.target.querySelector('dialog[open]');
  expect(dialog).not.toBeNull();
  expect(dialog?.textContent).toContain('7 executions');
});

// ported: LiveActivity.vue:869-871 (`focusDrawer()` in the `finally` of `loadProfile`, stepping included)
it('moves focus to the dialog when stepping to the next profile', async () => {
  const second = { ...entry, id: 'r2', summary: 'GET /pets', path: '/pets' };
  const third = { ...entry, id: 'r3', summary: 'GET /vets', path: '/vets' };
  h.route((url) => {
    if (url.startsWith('api/activity/request/')) {
      const id = url.slice('api/activity/request/'.length);
      return json(200, { ...profile, request: { ...(profile.request ?? entry), id, summary: id === 'r2' ? 'GET /pets' : 'GET /owners' } });
    }
    return isFeed(url) ? json(200, report([entry, second, third])) : undefined;
  });
  h.mount(Activity);
  await until(() => expect(h.text()).toContain('GET /vets'));
  [...h.target.querySelectorAll<HTMLButtonElement>('button.link')].find((b) => b.textContent?.includes('GET /owners'))!.click();
  await until(() => expect(h.target.querySelector('dialog[open]')?.textContent).toContain('7 executions'));

  const next = h.target.querySelector<HTMLButtonElement>('dialog[open] button[aria-label="Next profileable entry"]')!;
  next.focus();
  next.click();
  await until(() => expect(h.target.querySelector('dialog[open]')?.textContent).toContain('GET /pets'));
  const dialog = h.target.querySelector('dialog[open]')!;
  expect(document.activeElement).toBe(dialog);
});

// ported: LiveActivity.vue::loadProfile
it('clears the previous profile and shows loading when stepping fails', async () => {
  const second = { ...entry, id: 'r2', summary: 'GET /pets', path: '/pets' };
  let resolveSecond!: (res: Response) => void;
  h.fetchMock.mockImplementation((input) => {
    const url = String(input);
    if (url.startsWith('api/activity/request/r1')) return Promise.resolve(json(200, profile));
    if (url.startsWith('api/activity/request/r2')) return new Promise<Response>((resolve) => (resolveSecond = resolve));
    return Promise.resolve(isFeed(url) ? json(200, report([entry, second])) : json(404, { error: 'unrouted' }));
  });
  h.mount(Activity);
  await until(() => expect(h.text()).toContain('GET /pets'));
  [...h.target.querySelectorAll<HTMLButtonElement>('button.link')].find((b) => b.textContent?.includes('GET /owners'))!.click();
  await until(() => expect(h.target.querySelector('dialog[open]')?.textContent).toContain('7 executions'));

  h.target.querySelector<HTMLButtonElement>('dialog[open] button[aria-label="Next profileable entry"]')!.click();
  flushSync();
  const dialog = h.target.querySelector<HTMLDialogElement>('dialog[open]')!;
  expect(dialog.querySelector('h2')?.textContent).not.toContain('GET /owners');
  expect(dialog.textContent).toContain('Loading');

  resolveSecond(json(500, { error: 'profile boom' }));
  await until(() => expect(dialog.querySelector('[role="alert"]')?.textContent).toContain('profile boom'));
  expect(dialog.querySelector('h2')?.textContent).toContain('Request profile');
  expect(dialog.querySelector('h2')?.textContent).not.toContain('GET /owners');
  expect(dialog.textContent).not.toContain('7 executions');
});

// ported: LiveActivity.vue::currentProfileIndex
it('two quick Next clicks step from A through B to C by requested id', async () => {
  const second = { ...entry, id: 'r2', summary: 'GET /pets', path: '/pets' };
  const third = { ...entry, id: 'r3', summary: 'GET /vets', path: '/vets' };
  let resolveB!: (res: Response) => void;
  let resolveC!: (res: Response) => void;
  h.fetchMock.mockImplementation((input) => {
    const url = String(input);
    if (url.startsWith('api/activity/request/r1')) return Promise.resolve(json(200, profile));
    if (url.startsWith('api/activity/request/r2')) return new Promise<Response>((resolve) => (resolveB = resolve));
    if (url.startsWith('api/activity/request/r3')) return new Promise<Response>((resolve) => (resolveC = resolve));
    return Promise.resolve(isFeed(url) ? json(200, report([entry, second, third])) : json(404, { error: 'unrouted' }));
  });
  h.mount(Activity);
  await until(() => expect(h.text()).toContain('GET /vets'));
  [...h.target.querySelectorAll<HTMLButtonElement>('button.link')].find((b) => b.textContent?.includes('GET /owners'))!.click();
  await until(() => expect(h.target.querySelector('dialog[open]')?.textContent).toContain('7 executions'));

  const next = () => h.target.querySelector<HTMLButtonElement>('dialog[open] button[aria-label="Next profileable entry"]')!;
  next().click();
  flushSync();
  next().click();
  flushSync();

  expect(h.calls('GET')).toContain('api/activity/request/r2');
  expect(h.calls('GET')).toContain('api/activity/request/r3');

  resolveC(json(200, { ...profile, request: { ...(profile.request ?? entry), id: 'r3', summary: 'GET /vets' } }));
  await until(() => expect(h.target.querySelector('dialog[open] h2')?.textContent).toContain('GET /vets'));

  resolveB(json(200, { ...profile, request: { ...(profile.request ?? entry), id: 'r2', summary: 'GET /pets' } }));
  await new Promise((r) => setTimeout(r, 20));
  expect(h.target.querySelector('dialog[open] h2')?.textContent).toContain('GET /vets');
  expect(next().disabled).toBe(true);
});

// adapted from: LiveActivity.vue (only the structure: action buttons beside the heading, not inside it, comes from BootUI)
it('renders the request summary alone in the drawer heading with no child elements', async () => {
  h.route((url) => {
    if (url.startsWith('api/activity/request/r1')) return json(200, profile);
    return isFeed(url) ? json(200, report([entry])) : undefined;
  });
  h.mount(Activity);
  await until(() => expect(h.text()).toContain('GET /owners'));
  [...h.target.querySelectorAll<HTMLButtonElement>('button.link')].find((b) => b.textContent?.includes('GET /owners'))!.click();
  await until(() => expect(h.target.querySelector('dialog[open]')?.textContent).toContain('7 executions'));

  const heading = h.target.querySelector('dialog[open] h2');
  expect(heading?.textContent).toBe('GET /owners');
  expect(heading?.children).toHaveLength(0);
});

// ported: LiveActivity.vue:944 (`opener?.focus?.()`, no fallback when the opener is gone)
it('does not move focus to a fallback when the opener is gone on close', async () => {
  let failFeed = false;
  h.route((url) => {
    if (url.startsWith('api/activity/request/r1')) return json(200, profile);
    if (isFeed(url)) return failFeed ? json(500, { error: 'boom' }) : json(200, report([entry]));
    return undefined;
  });
  h.mount(Activity);
  await until(() => expect(h.text()).toContain('GET /owners'));
  const opener = [...h.target.querySelectorAll<HTMLButtonElement>('button.link')].find((b) => b.textContent?.includes('GET /owners'))!;
  opener.focus();
  opener.click();
  await until(() => expect(h.target.querySelector('dialog[open]')?.textContent).toContain('7 executions'));

  failFeed = true;
  FakeEventSource.last.emit('update');
  await until(() => expect(h.target.querySelector('[role="alert"]')?.textContent).toContain('Could not load'));
  expect(opener.isConnected).toBe(false);
  failFeed = false;
  FakeEventSource.last.emit('update');
  const rowButton = () => [...h.target.querySelectorAll<HTMLButtonElement>('button.link')].find((b) => b.textContent?.includes('GET /owners'));
  await until(() => expect(rowButton()).toBeDefined());
  const sameRow = rowButton();
  expect(sameRow).not.toBe(opener);

  const dialog = h.target.querySelector<HTMLDialogElement>('dialog[open]')!;
  const closeBtn = [...dialog.querySelectorAll<HTMLButtonElement>('button')].find((b) => b.textContent?.trim() === 'Close')!;
  closeBtn.focus();
  dialog.dispatchEvent(new KeyboardEvent('keydown', { key: 'Escape', bubbles: true }));
  await until(() => expect(h.target.querySelector('dialog[open]')).toBeNull());
  expect(document.activeElement).not.toBe(sameRow);
  expect(document.activeElement?.id).not.toBe('activity-q');
});

// adapted from: LiveActivity.vue::onKeydown
it('leaves the request profile drawer open when Escape closes a palette opened on top', async () => {
  h.route((url) => {
    if (url.startsWith('api/activity/request/r1')) return json(200, profile);
    return isFeed(url) ? json(200, report([entry])) : undefined;
  });
  const origShowModal = HTMLDialogElement.prototype.showModal;
  const origClose = HTMLDialogElement.prototype.close;
  HTMLDialogElement.prototype.showModal = function () {
    this.setAttribute('open', '');
  };
  HTMLDialogElement.prototype.close = function () {
    this.removeAttribute('open');
    this.dispatchEvent(new Event('close'));
  };
  const paletteTarget = document.createElement('div');
  document.body.append(paletteTarget);
  let palette: ReturnType<typeof mount> | null = null;
  try {
    h.mount(Activity);
    await until(() => expect(h.text()).toContain('GET /owners'));
    [...h.target.querySelectorAll<HTMLButtonElement>('button.link')].find((b) => b.textContent?.includes('GET /owners'))!.click();
    await until(() => expect(h.target.querySelector('dialog[open]')?.textContent).toContain('7 executions'));
    const activityDialog = h.target.querySelector<HTMLDialogElement>('dialog[open]')!;

    palette = mount(Palette, { target: paletteTarget, props: { open: true, panels: [] } });
    flushSync();
    const paletteDialog = paletteTarget.querySelector<HTMLDialogElement>('dialog[open]')!;
    const paletteInput = paletteDialog.querySelector<HTMLInputElement>('input')!;
    expect(document.activeElement).toBe(paletteInput);

    const tab = new KeyboardEvent('keydown', { key: 'Tab', bubbles: true, cancelable: true });
    paletteInput.dispatchEvent(tab);
    expect(tab.defaultPrevented).toBe(false);

    const escape = new KeyboardEvent('keydown', { key: 'Escape', bubbles: true, cancelable: true });
    paletteInput.dispatchEvent(escape);
    if (!escape.defaultPrevented) {
      const cancel = new Event('cancel', { cancelable: true });
      paletteDialog.dispatchEvent(cancel);
      if (!cancel.defaultPrevented) paletteDialog.close();
    }
    flushSync();

    expect(escape.defaultPrevented).toBe(false);
    expect(paletteDialog.hasAttribute('open')).toBe(false);
    expect(activityDialog.hasAttribute('open')).toBe(true);
  } finally {
    if (palette) unmount(palette);
    paletteTarget.remove();
    HTMLDialogElement.prototype.showModal = origShowModal;
    HTMLDialogElement.prototype.close = origClose;
  }
});

it('recovers Tab and Shift+Tab from document.body while open, and ignores Tab once closed', async () => {
  const second = { ...entry, id: 'r2', summary: 'GET /pets', path: '/pets' };
  h.route((url) => {
    if (url.startsWith('api/activity/request/r1')) return json(200, profile);
    return isFeed(url) ? json(200, report([entry, second])) : undefined;
  });
  const rectsSpy = vi
    .spyOn(HTMLElement.prototype, 'getClientRects')
    .mockImplementation(() => [new DOMRect(0, 0, 48, 24)] as unknown as DOMRectList);
  try {
    h.mount(Activity);
    await until(() => expect(h.text()).toContain('GET /pets'));

    const beforeOpen = new KeyboardEvent('keydown', { key: 'Tab', bubbles: true, cancelable: true });
    document.body.dispatchEvent(beforeOpen);
    expect(beforeOpen.defaultPrevented).toBe(false);

    [...h.target.querySelectorAll<HTMLButtonElement>('button.link')].find((b) => b.textContent?.includes('GET /owners'))!.click();
    await until(() => expect(h.target.querySelector('dialog[open]')?.textContent).toContain('7 executions'));
    const dialog = h.target.querySelector<HTMLDialogElement>('dialog[open]')!;
    const next = dialog.querySelector<HTMLButtonElement>('button[aria-label="Next profileable entry"]')!;
    const closeBtn = [...dialog.querySelectorAll<HTMLButtonElement>('button')].find((b) => b.textContent?.trim() === 'Close')!;

    (document.activeElement as HTMLElement).blur();
    expect(document.activeElement).toBe(document.body);
    const forward = new KeyboardEvent('keydown', { key: 'Tab', bubbles: true, cancelable: true });
    document.body.dispatchEvent(forward);
    expect(forward.defaultPrevented).toBe(true);
    expect(document.activeElement).toBe(next);

    (document.activeElement as HTMLElement).blur();
    const backward = new KeyboardEvent('keydown', { key: 'Tab', shiftKey: true, bubbles: true, cancelable: true });
    document.body.dispatchEvent(backward);
    expect(backward.defaultPrevented).toBe(true);
    expect(document.activeElement).toBe(closeBtn);

    closeBtn.click();
    await until(() => expect(h.target.querySelector('dialog[open]')).toBeNull());
    (document.activeElement as HTMLElement).blur();
    const afterClose = new KeyboardEvent('keydown', { key: 'Tab', bubbles: true, cancelable: true });
    document.body.dispatchEvent(afterClose);
    expect(afterClose.defaultPrevented).toBe(false);
  } finally {
    rectsSpy.mockRestore();
  }
});

// ported: RequestJournalProfile.test.js "renders the timeline, GC pauses, route standing, and touched resources"
it('renders outbound HTTP calls, ORM flushes, ORM summary, and touched hosts from the recorded request journal', async () => {
  const recordedProfile = structuredClone(insightsFixtures.timelines.outboundAndOrmProfile);
  const recordedJournal = structuredClone(insightsFixtures.timelines.outboundAndOrmJournal);
  const id = recordedJournal.requestId;
  h.route((url) => {
    if (url === `api/activity/request/${id}`) return json(200, recordedProfile);
    if (url === `api/activity/request/${id}/journal`) return json(200, recordedJournal);
    return isFeed(url) ? json(200, report([])) : undefined;
  });
  h.mount(Activity, { request: id });
  await until(() => expect(h.target.querySelector('dialog[open]')?.textContent).toContain('Timeline'));

  const dialog = h.target.querySelector('dialog[open]')!;
  const text = dialog.textContent ?? '';
  expect(h.calls('GET')).toContain(`api/activity/request/${id}/journal`);
  expect(text).toContain('POST inventory.example.test/v1/items/{…} → 201');
  expect(text).toContain('httpx.Client');
  expect(text).toContain('Auto-flush before a query');
  expect(text).toContain('Flush');
  expect(text).toContain('at least 2 entities in context');
  expect(text).toContain('1 session');
  expect(text).toContain('5 statements');
  expect(text).toContain('Hosts called');
  expect(text).toContain('inventory.example.test');
  expect(text).toContain(
    'CPU time, memory, and GC pauses are not measured: the runtime journal does not record the resources source (SHARPIT_RUNTIME_JOURNAL_SOURCES).',
  );
  expect(text).not.toContain('Hibernate');
});

it('renders incomplete ORM sessions and unknown-origin flushes as unknown rather than zero', async () => {
  const recordedProfile = structuredClone(insightsFixtures.timelines.outboundAndOrmProfile);
  const incompleteJournal = structuredClone(insightsFixtures.timelines.ormIncompleteJournal);
  const id = incompleteJournal.requestId;
  recordedProfile.request.id = id;
  recordedProfile.request.requestId = id;
  h.route((url) => {
    if (url === `api/activity/request/${id}`) return json(200, recordedProfile);
    if (url === `api/activity/request/${id}/journal`) return json(200, incompleteJournal);
    return isFeed(url) ? json(200, report([])) : undefined;
  });
  h.mount(Activity, { request: id });
  await until(() => expect(h.target.querySelector('dialog[open]')?.textContent).toContain('Flush of unknown origin'));

  const text = h.target.querySelector('dialog[open]')?.textContent ?? '';
  expect(text).toContain('at least 1 entity in context');
  expect(text).toContain('statements unknown');
  expect(text).toContain('flush time unknown');
  expect(text).toContain('1 flush of unknown origin');
  expect(text).not.toContain('0 statements');
});

it('renders retained and evicted GC pauses on the timeline without claiming causation', async () => {
  const recordedProfile = structuredClone(insightsFixtures.timelines.outboundAndOrmProfile);
  const gcJournal = structuredClone(insightsFixtures.timelines.gcPausesJournal);
  const id = gcJournal.requestId;
  recordedProfile.request.id = id;
  recordedProfile.request.requestId = id;
  h.route((url) => {
    if (url === `api/activity/request/${id}`) return json(200, recordedProfile);
    if (url === `api/activity/request/${id}/journal`) return json(200, gcJournal);
    return isFeed(url) ? json(200, report([])) : undefined;
  });
  h.mount(Activity, { request: id });
  await until(() =>
    expect(h.target.querySelector('dialog[open]')?.textContent).toContain('Generation 2 #8 completed during this request'),
  );

  const text = h.target.querySelector('dialog[open]')?.textContent ?? '';
  expect(text).toContain('allocation threshold');
  expect(text).toContain('3 ms pause');
  expect(text).toContain('Generation 2 #9 completed during this request');
  expect(text).toContain('no longer retained');
  expect(text.toLowerCase()).not.toContain('caused');
});

it('renders repeated identical outbound calls and masked log lines without colliding keys', async () => {
  const recordedProfile = structuredClone(insightsFixtures.timelines.outboundAndOrmProfile);
  const repeatedJournal = structuredClone(insightsFixtures.timelines.repeatedMaskedJournal);
  const id = repeatedJournal.requestId;
  recordedProfile.request.id = id;
  recordedProfile.request.requestId = id;
  h.route((url) => {
    if (url === `api/activity/request/${id}`) return json(200, recordedProfile);
    if (url === `api/activity/request/${id}/journal`) return json(200, repeatedJournal);
    return isFeed(url) ? json(200, report([])) : undefined;
  });
  h.mount(Activity, { request: id });
  await until(() => expect(h.target.querySelector('dialog[open]')?.textContent).toContain('token=******'));

  const rows = [...h.target.querySelectorAll('dialog[open] ol.timeline > li')];
  const restRows = rows.filter((li) => li.textContent?.includes('GET api.example.test/v1/items/{…} → 200'));
  const maskedRows = rows.filter((li) => li.textContent?.includes('token=******'));
  expect(restRows).toHaveLength(3);
  expect(maskedRows).toHaveLength(3);
});

it.each(['emptyNoWorkJournal', 'emptyPanelsDisabledJournal'] as const)(
  'uses wording that stays true when the timeline is empty (%s) and keeps the server source-off note',
  async (fixtureKey) => {
    const recordedProfile = structuredClone(insightsFixtures.timelines.outboundAndOrmProfile);
    const emptyJournal = structuredClone(insightsFixtures.timelines[fixtureKey]);
    const id = emptyJournal.requestId;
    recordedProfile.request.id = id;
    recordedProfile.request.requestId = id;
    h.route((url) => {
      if (url === `api/activity/request/${id}`) return json(200, recordedProfile);
      if (url === `api/activity/request/${id}/journal`) return json(200, emptyJournal);
      return isFeed(url) ? json(200, report([])) : undefined;
    });
    h.mount(Activity, { request: id });
    await until(() => expect(h.target.querySelector('dialog[open]')?.textContent).toContain('Timeline'));

    const text = h.target.querySelector('dialog[open]')?.textContent ?? '';
    expect(text).toContain('No work of this request is available here. Work of a switched-off panel is not shown.');
    expect(text).not.toContain('No work of this request was recorded.');
    expect(text).toContain(
      'CPU time, memory, and GC pauses are not measured: the runtime journal does not record the resources source (SHARPIT_RUNTIME_JOURNAL_SOURCES).',
    );
  },
);

it('shows the first 200 of 1,000 timeline rows including repeated and masked rows, then reveals 200 more at a time', async () => {
  const recordedProfile = structuredClone(insightsFixtures.timelines.outboundAndOrmProfile);
  const baseJournal = structuredClone(insightsFixtures.timelines.repeatedMaskedJournal);
  const repeatedRest = baseJournal.timeline.find((item) => item.source === 'rest-client')!;
  const maskedLog = baseJournal.timeline.find((item) => item.label.includes('******'))!;
  const longTimeline = Array.from({ length: 1_000 }, (_, i) =>
    i % 2 === 0
      ? { ...repeatedRest, offsetMillis: Math.floor(i / 4) }
      : { ...maskedLog, offsetMillis: Math.floor(i / 4) },
  );
  const longJournal = { ...baseJournal, timeline: longTimeline };
  const id = longJournal.requestId;
  recordedProfile.request.id = id;
  recordedProfile.request.requestId = id;
  h.route((url) => {
    if (url === `api/activity/request/${id}`) return json(200, recordedProfile);
    if (url === `api/activity/request/${id}/journal`) return json(200, longJournal);
    return isFeed(url) ? json(200, report([])) : undefined;
  });
  h.mount(Activity, { request: id });
  await until(() => expect(h.target.querySelectorAll('dialog[open] ol.timeline > li').length).toBeGreaterThan(0));

  const dialog = h.target.querySelector('dialog[open]')!;
  const moreButton = () =>
    [...dialog.querySelectorAll<HTMLButtonElement>('button')].find((button) =>
      /^Show \d+(?:,\d+)? more$/.test(button.textContent?.trim() ?? ''),
    );

  expect(dialog.querySelectorAll('ol.timeline > li')).toHaveLength(200);
  expect(dialog.textContent).toContain('200 of 1,000 shown');
  expect(moreButton()?.textContent?.trim()).toBe('Show 200 more');

  for (const expectedCount of [400, 600, 800]) {
    moreButton()!.click();
    flushSync();
    expect(dialog.querySelectorAll('ol.timeline > li')).toHaveLength(expectedCount);
    expect(dialog.textContent).toContain(`${expectedCount} of 1,000 shown`);
    expect(moreButton()?.textContent?.trim()).toBe('Show 200 more');
  }

  moreButton()!.focus();
  moreButton()!.click();
  await until(() => expect(dialog.querySelectorAll('ol.timeline > li')).toHaveLength(1_000));

  const allRows = [...dialog.querySelectorAll('ol.timeline > li')];
  expect(allRows).toHaveLength(1_000);
  expect(allRows.filter((li) => li.textContent?.includes('GET api.example.test/v1/items/{…} → 200'))).toHaveLength(500);
  expect(allRows.filter((li) => li.textContent?.includes('token=******'))).toHaveLength(500);
  expect(moreButton()).toBeUndefined();
  expect(dialog.textContent).not.toContain('of 1,000 shown');
  expect(document.activeElement).toBe(allRows[800]);
});

it('includes trailing GC pauses in the 200-row count and resets the row limit when stepping to another request', async () => {
  const recordedProfile = structuredClone(insightsFixtures.timelines.outboundAndOrmProfile);
  const baseJournal = structuredClone(insightsFixtures.timelines.repeatedMaskedJournal);
  const gcJournal = structuredClone(insightsFixtures.timelines.gcPausesJournal);
  const sampleItem = baseJournal.timeline[0]!;
  const firstJournal = {
    ...baseJournal,
    requestId: 'r1',
    timeline: Array.from({ length: 205 }, (_, i) => ({ ...sampleItem, offsetMillis: i })),
    gcPauses: gcJournal.gcPauses,
  };
  const secondJournal = {
    ...baseJournal,
    requestId: 'r2',
    timeline: Array.from({ length: 220 }, (_, i) => ({ ...sampleItem, offsetMillis: i })),
    gcPauses: [],
  };
  const secondEntry = { ...entry, id: 'r2', summary: 'GET /pets', path: '/pets' };
  h.route((url) => {
    if (url === 'api/activity/request/r1') return json(200, { ...recordedProfile, request: { ...recordedProfile.request, id: 'r1', requestId: 'r1' } });
    if (url === 'api/activity/request/r1/journal') return json(200, firstJournal);
    if (url === 'api/activity/request/r2') return json(200, { ...recordedProfile, request: { ...recordedProfile.request, id: 'r2', requestId: 'r2' } });
    if (url === 'api/activity/request/r2/journal') return json(200, secondJournal);
    return isFeed(url) ? json(200, report([entry, secondEntry])) : undefined;
  });
  h.mount(Activity);
  await until(() => expect(h.text()).toContain('GET /pets'));
  [...h.target.querySelectorAll<HTMLButtonElement>('button.link')].find((b) => b.textContent?.includes('GET /owners'))!.click();
  await until(() => expect(h.target.querySelectorAll('dialog[open] ol.timeline > li')).toHaveLength(200));

  const dialog = h.target.querySelector('dialog[open]')!;
  expect(dialog.textContent).toContain('200 of 207 shown');
  const showMoreBtn = [...dialog.querySelectorAll<HTMLButtonElement>('button')].find(
    (b) => b.textContent?.trim() === 'Show 7 more',
  );
  expect(showMoreBtn).toBeDefined();
  showMoreBtn!.click();
  flushSync();
  expect(dialog.querySelectorAll('ol.timeline > li')).toHaveLength(207);
  expect(dialog.textContent).toContain('Generation 2 #8 completed during this request');
  expect(dialog.textContent).toContain('Generation 2 #9 completed during this request');

  dialog.querySelector<HTMLButtonElement>('button[aria-label="Next profileable entry"]')!.click();
  await until(() => expect(dialog.textContent).toContain('200 of 220 shown'));
  expect(dialog.querySelectorAll('ol.timeline > li')).toHaveLength(200);
});
