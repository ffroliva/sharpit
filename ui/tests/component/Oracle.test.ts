// @vitest-environment jsdom
// The answers are the routes' own, one per state: tests/fastapi/test_oracle_page_answers.py records them through the
// routes and fails when they no longer match.
import { flushSync } from 'svelte';
import { afterEach, describe, expect, test, vi } from 'vitest';
import answers from '../../../tests/fixtures/oracle/page_answers.json';
import { scannedWhen } from '../../src/lib/format';
import { clock } from '../../src/lib/status';
import type { Panel } from '../../src/lib/types';
import Oracle from '../../src/views/Oracle.svelte';
import { harness, json, until } from './support';

const h = harness();
const READ = '/oracle/read';
type Answer = Response | Promise<Response>;

const squeeze = (el: Element | null | undefined) => (el?.textContent ?? '').replace(/\s+/g, ' ').trim();
const text = () => squeeze(h.target);
const button = () => h.target.querySelector<HTMLButtonElement>('.panel-head button')!;
const source = (index = 0) => h.target.querySelectorAll<HTMLElement>('section.source')[index]!;
const tabs = () => [...h.target.querySelectorAll<HTMLElement>('[role="tab"]')];
const tab = (name: string) => tabs().find((t) => squeeze(t).startsWith(name))!;
const tabPanel = () => squeeze(h.target.querySelector('[role="tabpanel"]'));
const table = (label: string) => h.target.querySelector<HTMLElement>(`[role="region"][aria-label="${label}"]`)!;
const cells = (label: string) =>
  [...table(label).querySelectorAll('tbody tr')].map((row) => [...row.children].map((cell) => squeeze(cell)));
const columnOf = (label: string, header: string) => {
  const at = [...table(label).querySelectorAll('th')].findIndex((th) => squeeze(th).startsWith(header));
  return cells(label).map((row) => row[at]);
};
const fact = (name: string) => {
  const term = [...h.target.querySelectorAll('dt')].find((dt) => squeeze(dt) === name);
  return squeeze(term?.nextElementSibling);
};
const press = (el: HTMLElement) => {
  el.click();
  flushSync();
};
const held = () => {
  let answer!: (response: Response) => void;
  const response = new Promise<Response>((resolve) => (answer = resolve));
  return { response, answer };
};
const reads = () => h.calls('POST');

/** The page with `stored` as the last report and `next` as the answers of the reads, in order. */
async function open(stored: unknown, ...next: (() => Answer)[]) {
  return openAs(answers.panel, stored, ...next);
}
async function openAs(panel: unknown, stored: unknown, ...next: (() => Answer)[]) {
  h.route((url, init) => {
    if (url.endsWith(READ) && init?.method === 'POST') return next.shift()?.();
    if (url.endsWith('/oracle')) return json(200, stored);
  });
  h.mount(Oracle, { panel: panel as Panel });
  await until(() => expect(h.target.querySelector('[aria-busy="true"]')).toBeNull());
}
const ok = (body: unknown) => () => json(200, body);

describe('before a read', () => {
  test('opening the page asks for the stored report and starts no read', async () => {
    await open(answers.notRead);
    expect([h.calls('GET').length, reads().length]).toEqual([1, 0]);
  });

  test('says that there are no data and shows nothing that looks measured', async () => {
    await open(answers.notRead);
    expect(text()).toContain('No Oracle data yet');
    expect(h.target.querySelector('section.source')).toBeNull();
    expect(h.target.querySelector('.ok')).toBeNull();
  });

  test('says why an earlier report is gone after the exposure policy changed', async () => {
    await open(answers.policyChanged);
    expect(text()).toContain('Exposure policy changed; the cached report was invalidated without contacting Oracle.');
  });

  test('a read-only panel shows its reason and cannot start a read', async () => {
    await openAs(answers.readOnlyPanel, answers.read);
    press(button());
    expect(button().disabled).toBe(true);
    expect(button().title).toBe(answers.readOnlyPanel.readOnlyReason);
    expect(reads()).toEqual([]);
    expect(squeeze(source())).toContain('orders');
  });

  test.each(['disabled', 'withoutSqlalchemy'] as const)('the %s report says why and can be asked again', async (state) => {
    await open(answers[state], ok(answers.read));
    expect(text()).toContain(answers[state].message);
    press(button());
    await until(() => expect(squeeze(source())).toContain('orders'));
  });

  test('a report that cannot be loaded offers a retry and starts no read', async () => {
    let failing = true;
    h.route((url) => (url.endsWith('/oracle') ? (failing ? json(500, { error: 'boom' }) : json(200, answers.read)) : undefined));
    h.mount(Oracle, { panel: answers.panel as Panel });
    await until(() => expect(text()).toContain('boom'));
    failing = false;
    press([...h.target.querySelectorAll('button')].find((b) => squeeze(b) === 'Retry')!);
    await until(() => expect(squeeze(source())).toContain('orders'));
    expect(reads()).toEqual([]);
  });
});

describe('reading', () => {
  test('one press starts one read and shows its answer', async () => {
    const { response, answer } = held();
    await open(answers.notRead, () => response);
    press(button());
    press(button());
    expect(squeeze(button())).toBe('Reading…');
    expect(button().getAttribute('aria-disabled')).toBe('true');
    expect(reads()).toHaveLength(1);
    answer(json(200, answers.read));
    await until(() => expect(squeeze(source())).toContain('orders'));
    expect(squeeze(button())).toBe('Run Oracle read');
    expect(h.calls('GET')).toHaveLength(1);
  });

  test('the button keeps the focus and the outcome is announced', async () => {
    await open(answers.notRead, ok(answers.partial));
    button().focus();
    press(button());
    const status = h.target.querySelector('[role="status"].visually-hidden');
    expect(squeeze(status)).toBe('Reading Oracle…');
    expect(button().disabled).toBe(false); // a browser takes the focus from a disabled button
    await until(() => expect(squeeze(status)).toBe('Oracle read finished: Partly read.'));
    expect(document.activeElement).toBe(button());
  });

  test('a read that is refused as busy shows the reason and keeps the last report', async () => {
    await open(answers.read, () => json(409, answers.busy));
    press(button());
    await until(() => expect(text()).toContain(answers.busy.message));
    expect(text()).toContain('The last completed report is still shown below. No retry runs automatically.');
    expect(squeeze(source())).toContain('orders');
    expect(reads()).toHaveLength(1);
  });

  test('a read that the panel refuses shows the reason', async () => {
    await open(answers.notRead, () => json(403, answers.refused));
    press(button());
    await until(() => expect(squeeze(h.target.querySelector('[role="alert"]'))).toContain(answers.refused.reason));
    expect(text()).not.toContain('The last completed report');
  });

  test('a read without an answer says so', async () => {
    await open(answers.notRead, () => Promise.reject(new TypeError('network')));
    press(button());
    await until(() => expect(squeeze(h.target.querySelector('[role="alert"]'))).toContain('Oracle could not be read.'));
  });

  test('no read starts before the stored report has answered', async () => {
    const slow = held();
    h.route((url) => (url.endsWith('/oracle') ? slow.response : undefined));
    h.mount(Oracle, { panel: answers.panel as Panel });
    expect(button().disabled).toBe(true);
    press(button());
    expect(reads()).toEqual([]);
    slow.answer(json(200, answers.notRead));
    await until(() => expect(button().disabled).toBe(false));
  });

  describe('with a fake clock', () => {
    afterEach(() => vi.useRealTimers());

    test('nothing is polled', async () => {
      vi.useFakeTimers(); // before the page opens: a timer that it starts must be a fake one
      h.route((url) => (url.endsWith('/oracle') ? json(200, answers.read) : undefined));
      h.mount(Oracle, { panel: answers.panel as Panel });
      await vi.advanceTimersByTimeAsync(0);
      press(tab('Storage'));
      await vi.advanceTimersByTimeAsync(100); // one frame of the renderer
      expect(vi.getTimerCount()).toBe(0);
      await vi.advanceTimersByTimeAsync(60_000);
      expect(h.fetchMock.mock.calls).toHaveLength(1);
    });

    test('leaving the page during a read leaves no timer and no error', async () => {
      const { response, answer } = held();
      h.route((url, init) => (init?.method === 'POST' ? response : url.endsWith('/oracle') ? json(200, answers.notRead) : undefined));
      vi.useFakeTimers();
      const page = h.mount(Oracle, { panel: answers.panel as Panel });
      await vi.advanceTimersByTimeAsync(0);
      press(button());
      const { unmount } = await import('svelte');
      await unmount(page);
      answer(json(200, answers.read));
      await vi.advanceTimersByTimeAsync(0);
      expect(reads()).toHaveLength(1);
      expect(vi.getTimerCount()).toBe(0);
      expect(text()).toBe('');
    });
  });
});

describe('a report', () => {
  test('says when it was read and how many sources answered', async () => {
    await open(answers.read);
    const [began, read, observed] = [1_797_678_001_000, 1_797_678_009_000, 1_797_678_005_000];
    const report = Object.assign(structuredClone(answers.readAgain), { readStartedAt: began, readAt: read });
    report.dataSources[0]!.readAt = observed;
    h.route(() => json(200, report));
    press(button());
    await until(() => expect(squeeze(source())).toContain(`observed ${clock(observed)}`));
    expect(squeeze(h.target.querySelectorAll('.meta')[1])).toBe(
      `Read last read ${scannedWhen(read)} · collection began ${clock(began)} · 1 datasource read`,
    );
  });

  test('names the source, its version, container, instance, schema, session user and role', async () => {
    await open(answers.read);
    expect(squeeze(source().querySelector('h2'))).toBe('orders');
    expect(['Version', 'Container', 'Instance', 'Schema', 'Session user', 'Role'].map(fact)).toEqual([
      '23.26.0.0.0', 'FREEPDB1 (#3)', 'FREE (#1)', 'APP', 'APP', 'PRIMARY',
    ]);
  });

  test('calls an identity that the account may not read not known', async () => {
    const report = structuredClone(answers.read);
    Object.assign(report.dataSources[0]!, { serverVersion: null, instanceName: null, databaseRole: null });
    await open(report);
    expect(['Version', 'Instance', 'Role'].map(fact)).toEqual(['not known', 'not known', 'not known']);
  });

  test('shows an unknown metric as a dash and a zero as a zero', async () => {
    await open(answers.read);
    const metric = (id: string) => answers.read.dataSources[0]!.vitalSigns.find((m) => m.id === id)!.label;
    expect(fact(metric('pga:over allocation count'))).toBe('—');
    expect(fact(metric('physical reads'))).toBe('0 blocks');
    expect(fact(metric('transactions_limit'))).toBe('Unlimited');
  });

  test('keeps every digit of a counter and shows the time model in milliseconds', async () => {
    await open(answers.read);
    const label = answers.read.dataSources[0]!.vitalSigns.find((m) => m.id === 'session logical reads')!.label;
    expect(fact(label)).toBe('9,007,199,254,740,993 blocks');
    expect(fact(answers.read.dataSources[0]!.timeModel.find((m) => m.id === 'DB time')!.label)).toBe('10,000 ms');
  });

  test('has changes only from the second read on', async () => {
    await open(answers.read, ok(answers.readAgain));
    expect(text()).not.toContain('Changes between compatible observations');
    press(button());
    await until(() => expect(text()).toContain('Changes between compatible observations (6)'));
    const label = answers.read.dataSources[0]!.vitalSigns.find((m) => m.id === 'session logical reads')!.label;
    expect(fact(label)).toBe('9,007,199,254,740,995 blocks (+2 blocks)');
  });

  test('a change of another scope is not shown beside a metric of the same name', async () => {
    const report = structuredClone(answers.readAgain);
    const { vitalSigns, changes } = report.dataSources[0]!;
    changes.find((c) => c.metric === 'session logical reads')!.scope = 'INSTANCE';
    await open(report);
    expect(fact(vitalSigns.find((m) => m.id === 'session logical reads')!.label)).toBe('9,007,199,254,740,995 blocks');
  });

  test.each([
    ['Sessions', 'orders sessions', 4],
    ['Sessions', 'orders contending enqueue locks', 3],
    ['Statements', 'orders statements', 3],
    ['Waits', 'orders waits', 1],
    ['Tables', 'orders tables', 2],
    ['Indexes', 'orders indexes', 2],
    ['Storage', 'orders storage', 3],
    ['Storage', 'orders undo intervals', 2],
    ['Settings', 'orders settings', 6],
    ['Settings', 'orders capabilities', 31],
  ])('the section %s holds the table %s', async (section, label, rows) => {
    await open(answers.read);
    press(tab(section));
    expect(cells(label)).toHaveLength(rows);
  });

  test('equal statements stay two rows with their own digits', async () => {
    await open(answers.read);
    press(tab('Statements'));
    expect(columnOf('orders statements', 'Literal-redacted SQL')).toEqual([
      'SELECT id FROM orders WHERE note = ?', 'SELECT id FROM orders WHERE note = ?', 'Withheld',
    ]);
    expect(columnOf('orders statements', 'Buffer gets').slice(0, 2)).toEqual([
      '9,007,199,254,740,992', '9,007,199,254,740,993',
    ]);
  });

  test('names who blocks whom, and the sessions whose state is unknown', async () => {
    await open(answers.read);
    const report = answers.read.dataSources[0]!;
    expect(columnOf('orders sessions', 'Blocking SID')).toEqual(report.sessions.map((s) => s.blockingSid ?? '—'));
    const state = (name: string) => report.sessions.filter((s) => s.status === name).length;
    const unknown = report.sessions.length - state('ACTIVE') - state('INACTIVE');
    expect(tabPanel()).toContain(`${state('ACTIVE')} active · ${state('INACTIVE')} inactive · ${unknown} in another or unknown state`);
    expect(tabPanel()).toContain('sharpit probe SID 99');
  });

  test('two sources of one masked name are numbered wherever the name is shown or announced', async () => {
    await open(answers.twins);
    for (const [index, name] of ['password=****** (1)', 'password=****** (2)'].entries()) {
      const at = source(index);
      expect(squeeze(at.querySelector('h2'))).toBe(name);
      expect(at.getAttribute('aria-label')).toBe(`${name} datasource`);
      expect(at.querySelector('[role="tablist"]')?.getAttribute('aria-label')).toBe(`${name} sections`);
      expect(at.querySelector('[role="region"]')?.getAttribute('aria-label')).toBe(`${name} sessions`);
      expect(squeeze(at.querySelector('caption'))).toContain(`${name} sessions`);
      expect(squeeze(at.querySelector('label'))).toContain(`retained ${name} sessions`);
    }
    const names = [...h.target.querySelectorAll('[aria-label]')].map((el) => el.getAttribute('aria-label')!);
    expect(names.filter((n) => n.startsWith('password=****** ') && !/^password=\*{6} \([12]\) /.test(n))).toEqual([]);
  });

  test('two sources and sessions of one masked name are all shown', async () => {
    await open(answers.twins);
    expect(h.target.querySelectorAll('section.source')).toHaveLength(2);
    press(source(1).querySelectorAll<HTMLElement>('[role="tab"]')[1]!);
    const selected = (index: number) => squeeze(source(index).querySelector('[role="tab"][aria-selected="true"]'));
    expect(selected(0)).toMatch(/^Sessions/);
    expect(selected(1)).toMatch(/^Statements/);
    expect(new Set([...h.target.querySelectorAll('[id]')].map((el) => el.id)).size).toBe(h.target.querySelectorAll('[id]').length);
    expect(text()).toContain('A non-Oracle SQLAlchemy engine was skipped without borrowing');
  });
});

describe('an incomplete report', () => {
  test('a skipped and a failed section say why and claim nothing', async () => {
    await open(answers.partial);
    const [sessions, waits] = ['sessions', 'waits'].map((id) => answers.partial.dataSources[0]!.sections.find((s) => s.id === id)!);
    expect(text()).toContain('Incomplete read.');
    press(tab('Sessions'));
    expect(squeeze(tab('Sessions'))).toBe('Sessions Skipped');
    expect(tabPanel()).toContain(sessions!.reason);
    expect(tabPanel()).toContain(sessions!.hint);
    expect(tabPanel()).toContain('This section was not read. Missing observations do not establish absence.');
    expect(h.target.querySelector('[role="tabpanel"] table')).toBeNull();
    press(tab('Waits'));
    expect(squeeze(tab('Waits'))).toBe('Waits Failed');
    expect(tabPanel()).toContain(waits!.reason);
  });

  test('a section that was read in part is not called available', async () => {
    await open(answers.partial);
    press(tab('Storage'));
    expect(squeeze(tab('Storage'))).toContain('Partly read');
    expect(tabPanel()).toContain('10-minute undo');
  });

  test('the grant guidance is copied and leaves no timer', async () => {
    const writeText = vi.fn(() => Promise.resolve());
    vi.stubGlobal('navigator', { clipboard: { writeText } });
    await open(answers.leastPrivilege);
    press(tab('Sessions'));
    const copy = () => [...h.target.querySelectorAll<HTMLButtonElement>('[role="tabpanel"] button')].find((b) => /Cop/.test(squeeze(b)))!;
    press(copy());
    await until(() => expect(squeeze(copy())).toBe('Copied'));
    expect(writeText).toHaveBeenCalledWith(answers.leastPrivilege.dataSources[0]!.sections.find((s) => s.id === 'sessions')!.hint);
  });

  test('a blocked clipboard is said and nothing claims a copy', async () => {
    vi.stubGlobal('navigator', { clipboard: { writeText: () => Promise.reject(new Error('denied')) } });
    await open(answers.leastPrivilege);
    press(tab('Sessions'));
    press([...h.target.querySelectorAll<HTMLButtonElement>('[role="tabpanel"] button')].find((b) => /Cop/.test(squeeze(b)))!);
    await until(() => expect(tabPanel()).toContain('The browser blocked the clipboard'));
    expect(tabPanel()).not.toContain('Copied');
  });

  test('a row limit is no failure, and says how many rows were kept', async () => {
    await open(answers.truncated);
    expect(squeeze(h.target.querySelector('.meta .tag'))).toBe('Limited results');
    expect(text()).not.toContain('Incomplete read.');
    press(tab('Statements'));
    expect(tabPanel()).toContain('Showing the top 2 statements by total elapsed time. Additional statements are not shown.');
  });

  test('a report without SQL texts says why they are withheld', async () => {
    await open(answers.metadataOnly);
    press(tab('Statements'));
    expect(new Set(columnOf('orders statements', 'Literal-redacted SQL'))).toEqual(new Set(['Withheld']));
    expect(tabPanel()).toContain('METADATA_ONLY');
  });

  test('a source that could not be read shows its message and nothing measured', async () => {
    await open(answers.error);
    expect(text()).toContain('Read failed.');
    expect(squeeze(source())).toContain(answers.error.dataSources[0]!.message);
    expect(squeeze(source())).toContain('Unreadable');
    expect(source().querySelector('dl, table, [role="tab"], .ok')).toBeNull();
  });

  test('two incomplete sources of one masked name keep separate numbered reasons', async () => {
    const partial = structuredClone(answers.partial);
    const twin = structuredClone(partial.dataSources[0]!);
    twin.name = 'password=******';
    partial.dataSources = [twin, structuredClone(twin)];
    await open(partial);
    const items = [...h.target.querySelectorAll('.reasons li')].map(squeeze);
    const sessions = twin.sections.find((s) => s.id === 'sessions')!;
    expect(items).toContain(`password=****** (1) / Sessions: ${sessions.reason}`);
    expect(items).toContain(`password=****** (2) / Sessions: ${sessions.reason}`);
    expect(items.filter((item) => item.startsWith('password=****** / '))).toEqual([]);
  });

  test('two unreadable sources of one masked name keep separate numbered messages', async () => {
    const failed = structuredClone(answers.error);
    const twin = structuredClone(failed.dataSources[0]!);
    twin.name = 'password=******';
    failed.dataSources = [twin, structuredClone(twin)];
    await open(failed);
    const items = [...h.target.querySelectorAll('.reasons li')].map(squeeze);
    expect(items).toContain(`password=****** (1): ${twin.message}`);
    expect(items).toContain(`password=****** (2): ${twin.message}`);
    expect(items.filter((item) => item.startsWith('password=******: '))).toEqual([]);
  });
});

describe('tables and tabs', () => {
  const header = (label: string, name: string) =>
    [...table(label).querySelectorAll('th')].find((th) => squeeze(th).startsWith(name))!;

  test('a heading sorts, then turns the order, and unknown stays last', async () => {
    await open(answers.read);
    press(tab('Sessions'));
    press(header('orders sessions', 'SID').querySelector('button')!);
    expect(columnOf('orders sessions', 'SID')).toEqual(['55', '87', '99', '142']);
    press(header('orders sessions', 'SID').querySelector('button')!);
    expect(columnOf('orders sessions', 'SID')).toEqual(['142', '99', '87', '55']);
    expect(header('orders sessions', 'SID').getAttribute('aria-sort')).toBe('descending');
    press(header('orders sessions', 'Blocking SID').querySelector('button')!);
    expect(columnOf('orders sessions', 'Blocking SID')).toEqual(['87', '—', '—', '—']);
  });

  test('the filter narrows the rows that were kept and asks the server nothing', async () => {
    await open(answers.read);
    press(tab('Settings'));
    const input = h.target.querySelector<HTMLInputElement>('[role="tabpanel"] input[type="search"]')!;
    const name = cells('orders settings')[0]![0]!;
    input.value = name.toUpperCase();
    input.dispatchEvent(new Event('input', { bubbles: true }));
    flushSync();
    expect(columnOf('orders settings', 'Setting')).toContain(name);
    expect(tabPanel()).toMatch(/\b\d of 6 retained rows/);
    input.value = 'no such row';
    input.dispatchEvent(new Event('input', { bubbles: true }));
    flushSync();
    expect(tabPanel()).toContain('No retained row matches the filter.');
    expect(h.fetchMock.mock.calls).toHaveLength(1);
  });

  test('the arrow keys, Home and End move between the sections', async () => {
    await open(answers.read);
    const key = (name: string) => {
      document.activeElement!.dispatchEvent(new KeyboardEvent('keydown', { key: name, bubbles: true, cancelable: true }));
      flushSync();
      return squeeze(document.activeElement).replace(/ .*/, '');
    };
    tabs()[0]!.focus();
    expect([key('ArrowRight'), key('End'), key('ArrowRight'), key('ArrowLeft'), key('Home')]).toEqual([
      'Statements', 'Settings', 'Sessions', 'Settings', 'Sessions',
    ]);
    expect(tabs().filter((t) => t.tabIndex === 0)).toHaveLength(1);
    expect(tab('Sessions').getAttribute('aria-selected')).toBe('true');
  });
});
