// @vitest-environment jsdom
import { flushSync, unmount } from 'svelte';
import { describe, expect, it } from 'vitest';
import fixtures from '../../../tests/fixtures/sampling_ui_responses.json';
import App from '../../src/App.svelte';
import Activity from '../../src/views/Activity.svelte';
import RuntimeInsights from '../../src/views/RuntimeInsights.svelte';
import SideEffects from '../../src/views/SideEffects.svelte';
import { FakeEventSource, harness, json, panel, until } from './support';

const h = harness();
const clone = <T>(value: T): T => structuredClone(value);
const norm = (text: string | null | undefined) => (text ?? '').replace(/\s+/g, ' ').trim();
const isFeed = (url: string) => url === 'api/activity' || url.startsWith('api/activity?');

/** Live regions whose text changed during `run`; each non-empty change is announced by a screen reader. */
function liveRegions(): Element[] {
  return [...h.target.querySelectorAll('[aria-live], [role="status"], [role="alert"]')];
}

async function announced(run: () => Promise<unknown>): Promise<string[]> {
  const before = new Map(liveRegions().map((el) => [el, norm(el.textContent)]));
  await run();
  return liveRegions()
    .filter((el) => norm(el.textContent) && before.get(el) !== norm(el.textContent))
    .map((el) => norm(el.textContent));
}

describe('sampling off keeps requests, text, and headings identical to before', () => {
  it('Live Activity makes only GET api/activity and renders no sampling chrome when sampling is off', async () => {
    h.route((url) => (isFeed(url) ? json(200, clone(fixtures.off.activity)) : undefined));
    h.mount(Activity);
    await until(() => expect(h.text()).toContain('GET /owners/1'));

    expect(h.calls('GET')).toEqual(['api/activity']);
    expect(h.target.querySelector('.sampling-status')).toBeNull();
    expect(liveRegions()).toEqual([]);

    FakeEventSource.last.emit('update');
    await until(() => expect(h.calls('GET')).toHaveLength(2));
    expect(h.calls('GET')).toEqual(['api/activity', 'api/activity']);
  });

  it('Live Activity drawer keeps "Request profile" heading for a real server profile without summary', async () => {
    const profileId = fixtures.off.profileSampled.request.id;
    h.route((url) => {
      if (url === `api/activity/request/${profileId}`) return json(200, clone(fixtures.off.profileSampled));
      if (url === `api/activity/request/${profileId}/journal`) return json(200, clone(fixtures.off.profileSampledJournal));
      return isFeed(url) ? json(200, clone(fixtures.off.activity)) : undefined;
    });
    h.mount(Activity);
    await until(() => expect(h.text()).toContain('GET /owners/1'));

    const rowButtons = [...h.target.querySelectorAll<HTMLButtonElement>('tbody button.link')];
    const targetBtn = rowButtons.find((b) => b.textContent?.includes('GET /owners/1'))!;
    const entryIndex = fixtures.off.activity.entries
      .filter((e) => e.type === 'REQUEST' && e.profileable)
      .findIndex((e) => e.id === profileId);
    (rowButtons[entryIndex] ?? targetBtn).click();

    await until(() => expect(h.target.querySelector('dialog[open]')?.textContent).toContain('Timeline'));
    expect(h.calls('GET')).toEqual([
      'api/activity',
      `api/activity/request/${profileId}`,
      `api/activity/request/${profileId}/journal`,
    ]);
    const dialog = h.target.querySelector('dialog[open]')!;
    // Server's HttpExchangeDto has no summary key, so the drawer heading stays "Request profile".
    expect(norm(dialog.querySelector('h2')?.textContent)).toBe('Request profile');
    expect(dialog.querySelector('.bar')).not.toBeNull();
    expect(dialog.querySelector('.notice.warn')).toBeNull();
  });

  it('Live Activity empty state with sampling off keeps exact text and makes no extra requests', async () => {
    h.route((url) => (isFeed(url) ? json(200, clone(fixtures.off.activityEmpty)) : undefined));
    h.mount(Activity, { q: 'nomatch' });
    await until(() => expect(h.text()).toContain('No requests captured yet'));
    expect(h.calls('GET')).toEqual(['api/activity?q=nomatch']);
    expect(h.target.querySelector('.sampling-status')).toBeNull();
    expect(h.text()).not.toContain('Look up request');
  });

  it('Runtime Insights with sampling off makes one request and keeps "Unavailable" for nulls', async () => {
    // Stated variation of fixtures.off.runtimeInsights: null runId and null eligible while unsampledRequests is 0.
    const withNulls = clone(fixtures.off.runtimeInsights);
    (withNulls.window as Record<string, unknown>).runId = null;
    withNulls.observations = [{ ...withNulls.observations[0]!, listed: true, eligible: null as unknown as number }];
    h.route((url) => (url === 'api/runtime-insights' ? json(200, withNulls) : undefined));
    h.mount(RuntimeInsights);
    await until(() => expect(h.text()).toContain('Capture window'));

    expect(h.calls('GET')).toEqual(['api/runtime-insights']);
    expect(h.target.querySelector('.window-line')).toBeNull();
    const dts = [...h.target.querySelectorAll('section[aria-label="Capture window"] dt')].map((el) => norm(el.textContent));
    expect(dts).toEqual(['Run', 'Requests', 'Retained events', 'Evicted', 'Dropped']);
    expect(h.target.querySelector('section[aria-label="Capture window"] dd')?.textContent).toBe('Unavailable');
    const obsSection = [...h.target.querySelectorAll('section')].find((s) => s.querySelector('h2')?.textContent === 'Observations')!;
    const obsRowCells = [...obsSection.querySelectorAll('tbody tr td')].map((el) => norm(el.textContent));
    expect(obsRowCells).toContain('Unavailable');
    expect(obsRowCells).not.toContain('unknown');
    expect(norm(h.target.querySelector('section[aria-label="Capture window"]')?.textContent)).not.toContain('unknown');
  });

  it('Side Effects with sampling off makes one summary fetch and shows no not-checked warning', async () => {
    h.route((url) => {
      if (url === 'api/side-effects') return json(200, clone(fixtures.off.sideEffects));
      if (url.startsWith('api/side-effects/sensor') && url.includes('sensor=security-sinks')) {
        return json(200, clone(fixtures.off.sideEffectsSecuritySinks));
      }
      return undefined;
    });
    h.mount(SideEffects, { panel: panel('side-effects', { title: 'Side Effects' }) });
    await until(() => expect(norm(h.text())).toContain('3 sensors are recording side effects'));
    expect(h.calls('GET')).toEqual(['api/side-effects']);
    expect(h.target.querySelector('.side-effects-not-checked')).toBeNull();

    const securityTab = [...h.target.querySelectorAll<HTMLElement>('[role="tab"]')].find(
      (t) => t.textContent?.trim() === 'Security sinks',
    )!;
    securityTab.click();
    await until(() => expect(h.text()).toContain('No request input has reached SQL text'));
    expect(h.target.querySelector('.side-effects-empty-not-checked')).toBeNull();
  });
});

describe('Live Activity sampling status: selected/not selected, active now vs after load falls, and live region', () => {
  it('shows quiet state with selected counts without claiming "since the application started" or calling activity/journal', async () => {
    h.route((url) => (isFeed(url) ? json(200, clone(fixtures.quiet.activity)) : undefined));
    h.mount(Activity);
    await until(() => expect(h.target.querySelector('.sampling-status')).not.toBeNull());

    expect(h.calls('GET')).toEqual(['api/activity']);
    const bar = h.target.querySelector('.sampling-status')!;
    expect(bar.getAttribute('role')).toBeNull();
    expect(bar.querySelector('.tag')?.textContent).toBe('quiet');
    expect(bar.querySelector('.tag.warn')).toBeNull();
    const text = norm(bar.textContent);
    expect(text).toContain('Sampling: 2 of 2 requests selected');
    expect(text).toContain('now at or below 5 requests/s');
    expect(text).not.toContain('recorded');
    expect(text).not.toContain('left out');
    expect(text).not.toContain('since the application started');
  });

  it('switches from active under load back to quiet when load falls while idle, with one request per tick', async () => {
    let current: unknown = clone(fixtures.underLoad.activity);
    h.route((url) => (isFeed(url) ? json(200, current) : undefined));
    h.mount(Activity);
    await until(() => expect(h.target.querySelector('.sampling-status')).not.toBeNull());

    expect(h.calls('GET')).toEqual(['api/activity']);
    const bar = () => h.target.querySelector('.sampling-status')!;
    expect(bar().querySelector('.tag.warn')?.textContent).toBe('active');
    expect(norm(bar().textContent)).toContain('Sampling: 5 of 14 requests selected · 9 not selected · now above 5 requests/s');
    expect(norm(bar().textContent)).not.toContain('recorded');
    expect(norm(bar().textContent)).not.toContain('left out');

    const kpiLine = norm(h.target.querySelector('.kpis')?.textContent);
    expect(kpiLine).toContain('unknown requests/min');
    expect(kpiLine).toContain('0% errors (sampled)');
    expect(kpiLine).toContain('over 5 sampled requests');

    // The load stops: the server sends no update, since only a request causes one. It ends each stream after
    // `stream_max_seconds`, and the page reads again when the browser has reopened it.
    current = clone(fixtures.afterLoadFell.activityIdle);
    FakeEventSource.last.fail(false);
    FakeEventSource.last.open();
    await until(() => expect(bar().querySelector('.tag')?.textContent).toBe('quiet'));
    expect(bar().querySelector('.tag.warn')).toBeNull();
    expect(norm(bar().textContent)).toContain('Sampling: 5 of 14 requests selected · 9 not selected · now at or below 5 requests/s');
    expect(h.calls('GET')).toEqual(['api/activity', 'api/activity']);

    // A quiet request arrives after load fell: stays quiet and increments selected count.
    current = clone(fixtures.afterLoadFell.activityAfterQuietRequest);
    FakeEventSource.last.emit('update');
    await until(() => expect(norm(bar().textContent)).toContain('6 of 15 requests selected'));
    expect(bar().querySelector('.tag')?.textContent).toBe('quiet');
    expect(h.calls('GET')).toEqual(['api/activity', 'api/activity', 'api/activity']);
  });

  it('announces sampling state in a live region only when the state changes, not on counter ticks', async () => {
    let current: unknown = clone(fixtures.quiet.activity);
    h.route((url) => (isFeed(url) ? json(200, current) : undefined));
    h.mount(Activity);
    await until(() => expect(h.target.querySelector('.sampling-status')).not.toBeNull());

    // The region is there before the first change, outside the counters, and has nothing to say on arrival.
    expect(h.target.querySelector('.sampling-status')?.getAttribute('role')).toBeNull();
    expect(liveRegions().map((el) => norm(el.textContent))).toEqual(['']);

    // Tick while still quiet with new counter values -> silent.
    const quietTick = clone(fixtures.quiet.activity);
    quietTick.sampling!.sampledRequests = 4;
    current = quietTick;
    const onQuietCounterTick = await announced(async () => {
      FakeEventSource.last.emit('update');
      await until(() => expect(norm(h.target.querySelector('.sampling-status')?.textContent)).toContain('4 of 4'));
    });
    expect(onQuietCounterTick).toEqual([]);

    // State changes quiet -> active -> announces once.
    current = clone(fixtures.underLoad.activity);
    const onActivate = await announced(async () => {
      FakeEventSource.last.emit('update');
      await until(() => expect(h.target.querySelector('.sampling-status .tag')?.textContent).toBe('active'));
    });
    expect(onActivate).toEqual(['Adaptive sampling active']);

    // Tick while still active with higher counters -> silent.
    const loadTick = clone(fixtures.underLoad.activity);
    loadTick.sampling!.sampledRequests = 8;
    loadTick.sampling!.unsampledRequests = 40;
    current = loadTick;
    const onActiveCounterTick = await announced(async () => {
      FakeEventSource.last.emit('update');
      await until(() => expect(norm(h.target.querySelector('.sampling-status')?.textContent)).toContain('40 not selected'));
    });
    expect(onActiveCounterTick).toEqual([]);

    // State changes active -> quiet when load falls -> announces once.
    current = clone(fixtures.afterLoadFell.activityIdle);
    const onFall = await announced(async () => {
      FakeEventSource.last.emit('update');
      await until(() => expect(h.target.querySelector('.sampling-status .tag')?.textContent).toBe('quiet'));
    });
    expect(onFall).toEqual(['Adaptive sampling quiet']);

    // A failed read and the next good one, in the same state -> silent: the region outlives the error page.
    const region = liveRegions().find((el) => norm(el.textContent) === 'Adaptive sampling quiet')!;
    h.route(() => json(500, { error: 'temporary failure' }));
    FakeEventSource.last.emit('update');
    await until(() => expect(h.text()).toContain('temporary failure'));
    expect(region.isConnected).toBe(true);
    h.route((url) => (isFeed(url) ? json(200, current) : undefined));
    FakeEventSource.last.emit('update');
    await until(() => expect(h.target.querySelector('.sampling-status')).not.toBeNull());
    expect(liveRegions()).toEqual([region]);
    expect(norm(region.textContent)).toBe('Adaptive sampling quiet');
  });

  it('shows a report without the sampling key as unknown, never as sampling off', async () => {
    // Stated variation of fixtures.off.activity: the key is missing, which the server never sends.
    const { sampling: _, ...missing } = clone(fixtures.off.activity);
    h.route((url) => (isFeed(url) ? json(200, missing) : undefined));
    h.mount(Activity);
    await until(() => expect(h.target.querySelector('.sampling-status .tag.warn')?.textContent).toBe('unknown'));
    expect(norm(h.target.querySelector('.sampling-status')?.textContent)).toContain('unknown of unknown requests selected');
  });

  it('renders null or missing sampling counts and state as unknown with warning, never as 0 or quiet', async () => {
    // Stated variation of fixtures.underLoad.activity with null inner sampling fields.
    const unknownSampling = clone(fixtures.underLoad.activity);
    unknownSampling.sampling = {
      aboveThreshold: null as unknown as boolean,
      thresholdPerSecond: 5,
      sampledRequests: null as unknown as number,
      unsampledRequests: null as unknown as number,
    };
    h.route((url) => (isFeed(url) ? json(200, unknownSampling) : undefined));
    h.mount(Activity);
    await until(() => expect(h.target.querySelector('.sampling-status')).not.toBeNull());

    const bar = h.target.querySelector('.sampling-status')!;
    expect(bar.querySelector('.tag.warn')?.textContent).toBe('unknown');
    const text = norm(bar.textContent);
    expect(text).toContain('Sampling: unknown of unknown requests selected · not-selected count unknown');
    expect(text).not.toContain('0 of 0');
  });

  it('says that the feed is incomplete only when some requests were not selected, and restricts Look up request to request ids', async () => {
    // Quiet empty state: unsampledRequests is 0 -> the words of sampling off, no lookup button.
    let current: unknown = clone(fixtures.quiet.activityEmpty);
    h.route((url) => (isFeed(url) ? json(200, current) : undefined));
    h.mount(Activity, { q: 'SELECT * FROM owners' });
    await until(() => expect(h.target.querySelector('.sampling-status')).not.toBeNull());
    expect(h.text()).toContain('No requests captured yet');
    expect(h.text()).not.toContain('does not record every request');
    expect(h.text()).not.toContain('Look up request');

    // Under load with SQL query text -> still no "Look up request" button for SQL.
    current = clone(fixtures.underLoad.activityEmpty);
    FakeEventSource.last.emit('update');
    await until(() => expect(h.text()).toContain('Adaptive sampling does not record every request.'));
    expect(h.text()).not.toContain('Look up request');

    // Type a real 16-hex request id -> "Look up request <id>" appears and opens the left-out profile.
    const id = fixtures.underLoad.leftOutRequestId;
    h.route((url) => {
      if (url === `api/activity/request/${id}`) return json(200, clone(fixtures.underLoad.profileLeftOut));
      return isFeed(url) ? json(200, clone(fixtures.underLoad.activityEmpty)) : undefined;
    });
    const input = h.target.querySelector<HTMLInputElement>('#activity-q')!;
    input.value = id;
    input.dispatchEvent(new Event('input', { bubbles: true }));
    await until(() => expect(h.text()).toContain(`Look up request ${id}`));

    const lookup = [...h.target.querySelectorAll<HTMLButtonElement>('button')].find((b) =>
      b.textContent?.includes(`Look up request ${id}`),
    )!;
    lookup.focus();
    lookup.click();
    await until(() =>
      expect(h.target.querySelector('dialog[open]')?.textContent).toContain(fixtures.underLoad.profileLeftOut.unavailableReason),
    );
    const dialog = h.target.querySelector<HTMLDialogElement>('dialog[open]')!;
    dialog.dispatchEvent(new KeyboardEvent('keydown', { key: 'Escape', bubbles: true }));
    await until(() => expect(h.target.querySelector('dialog[open]')).toBeNull());
    expect(document.activeElement).toBe(lookup);
  });

  it('recovers and displays the sampling bar after an initial load failure when an update or retry succeeds', async () => {
    let fail = true;
    h.route((url) => {
      if (!isFeed(url)) return undefined;
      return fail ? json(500, { error: 'temporary failure' }) : json(200, clone(fixtures.underLoad.activity));
    });
    h.mount(Activity);
    await until(() => expect(h.target.querySelector('[role="alert"]')?.textContent).toContain('temporary failure'));
    expect(h.target.querySelector('.sampling-status')).toBeNull();
    expect(h.calls('GET')).toEqual(['api/activity']);

    fail = false;
    FakeEventSource.last.emit('update');
    await until(() => expect(h.target.querySelector('.sampling-status')).not.toBeNull());
    expect(h.target.querySelector('.sampling-status .tag.warn')?.textContent).toBe('active');
    expect(h.calls('GET')).toEqual(['api/activity', 'api/activity']);
  });

  it('closes the stream and discards late responses when leaving the page', async () => {
    let resolveFeed!: (res: Response) => void;
    let resolveProfile!: (res: Response) => void;
    h.fetchMock.mockImplementation((input) => {
      const url = String(input);
      if (url.startsWith('api/activity/request/')) return new Promise<Response>((r) => (resolveProfile = r));
      if (isFeed(url)) return new Promise<Response>((r) => (resolveFeed = r));
      return Promise.resolve(json(404, { error: 'unrouted' }));
    });
    const mounted = h.mount(Activity, { request: fixtures.underLoad.leftOutRequestId });
    const stream = FakeEventSource.last;
    expect(stream.readyState).toBe(0);

    unmount(mounted);
    expect(stream.readyState).toBe(2);

    const callsBefore = h.calls('GET').length;
    resolveFeed(json(200, clone(fixtures.underLoad.activity)));
    resolveProfile(json(200, clone(fixtures.underLoad.profileLeftOut)));
    await new Promise((r) => setTimeout(r, 20));
    expect(h.calls('GET')).toHaveLength(callsBefore);
  });
});

describe('Request detail uses childrenSampled without parsing sentences and encodes dot-segment ids', () => {
  it('hides the SQL bar and warns for rescued unsampled requests even when server notes are reworded', async () => {
    // Stated variation of fixtures.underLoad.profileRescuedNoSql: notes reworded.
    const rewordedNoSql = clone(fixtures.underLoad.profileRescuedNoSql);
    rewordedNoSql.notes = ['Completely different server note wording.'];
    const id = rewordedNoSql.request.id;
    h.route((url) => {
      if (url === `api/activity/request/${id}`) return json(200, rewordedNoSql);
      return isFeed(url) ? json(200, clone(fixtures.underLoad.activity)) : undefined;
    });
    h.mount(Activity, { request: id });
    await until(() => expect(h.target.querySelector('dialog[open] .notice.warn')).not.toBeNull());

    const dialog = h.target.querySelector('dialog[open]')!;
    expect(dialog.querySelector('.bar')).toBeNull();
    expect(dialog.textContent).not.toContain('SQL 0 ms');
    expect(dialog.textContent).not.toContain('0 statements');
    expect(dialog.textContent).toContain('SQL share unknown');
    expect(dialog.textContent).toContain('Completely different server note wording.');
  });

  it('shows recorded failed or slow SQL without contradicting it when rescued request has SQL', async () => {
    const withSql = clone(fixtures.underLoad.profileRescuedWithSql);
    const id = withSql.request.id;
    h.route((url) => {
      if (url === `api/activity/request/${id}`) return json(200, withSql);
      return isFeed(url) ? json(200, clone(fixtures.underLoad.activity)) : undefined;
    });
    h.mount(Activity, { request: id });
    await until(() => expect(h.target.querySelector('dialog[open]')?.textContent).toContain('SELECT name FROM nowhere'));

    const dialog = h.target.querySelector('dialog[open]')!;
    expect(dialog.querySelector('.bar')).toBeNull();
    expect(dialog.textContent).toContain('Recorded failed or slow SQL');
    expect(dialog.textContent).toContain('share unknown');
    expect(dialog.textContent).not.toContain('Its SQL was not recorded.');
  });

  it.each([
    [false, 'Recorded failed or slow SQL'],
    [null, 'Recorded SQL'],
  ] as const)(
    'shows the recorded SQL line with an unknown count when childrenSampled is %s, sqlCount is null, and sqlMs is known',
    async (childrenSampled, prefix) => {
      const withNullCount = clone(fixtures.underLoad.profileRescuedWithSql) as Record<string, unknown>;
      withNullCount.childrenSampled = childrenSampled;
      withNullCount.timing = { totalMs: 80, sqlMs: 14, sqlCount: null, sqlPercent: null };
      const id = fixtures.underLoad.profileRescuedWithSql.request.id;
      h.route((url) => {
        if (url === `api/activity/request/${id}`) return json(200, withNullCount);
        return isFeed(url) ? json(200, clone(fixtures.underLoad.activity)) : undefined;
      });
      h.mount(Activity, { request: id });
      await until(() => expect(h.target.querySelector('dialog[open]')?.textContent).toContain('SELECT name FROM nowhere'));

      const dialog = h.target.querySelector('dialog[open]')!;
      expect(dialog.querySelector('.bar')).toBeNull();
      expect(norm(dialog.textContent)).toContain(`${prefix}: 14 ms of 80 ms (statement count unknown, share unknown)`);
    },
  );

  it('uses honest empty-timeline wording and deduplicates the unsampled note for a rescued request without recorded work', async () => {
    const profile = clone(fixtures.underLoad.profileRescuedNoSql);
    const journal = clone(fixtures.underLoad.profileRescuedNoSqlJournal);
    const id = profile.request.id;
    h.route((url) => {
      if (url === `api/activity/request/${id}`) return json(200, profile);
      if (url === `api/activity/request/${id}/journal`) return json(200, journal);
      return isFeed(url) ? json(200, clone(fixtures.underLoad.activity)) : undefined;
    });
    h.mount(Activity, { request: id });
    await until(() =>
      expect(h.target.querySelector('dialog[open]')?.textContent).toContain(
        'No failed or slow work of this request is available here. Work of a switched-off panel is not shown.',
      ),
    );
    const text = h.target.querySelector('dialog[open]')?.textContent ?? '';
    expect(text).not.toContain('No work of this request was recorded.');
    const note = profile.notes[0]!;
    expect(text.split(note).length - 1).toBe(1);
  });

  it('shows recorded failed work in the timeline of a rescued unsampled request without duplicating the unsampled note', async () => {
    const profile = clone(fixtures.underLoad.profileRescuedWithSql);
    const journal = clone(fixtures.underLoad.profileRescuedWithSqlJournal);
    const id = profile.request.id;
    h.route((url) => {
      if (url === `api/activity/request/${id}`) return json(200, profile);
      if (url === `api/activity/request/${id}/journal`) return json(200, journal);
      return isFeed(url) ? json(200, clone(fixtures.underLoad.activity)) : undefined;
    });
    h.mount(Activity, { request: id });
    await until(() => expect(h.target.querySelector('dialog[open] ol.timeline')).not.toBeNull());
    const dialog = h.target.querySelector('dialog[open]')!;
    const timelineText = dialog.querySelector('ol.timeline')?.textContent ?? '';
    expect(timelineText).toContain('rolled back');
    expect(timelineText).toContain('SELECT name FROM nowhere');
    const note = profile.notes[0]!;
    expect((dialog.textContent ?? '').split(note).length - 1).toBe(1);
  });

  it.each(['null', 'missing'] as const)(
    'treats %s childrenSampled on an available profile as unknown and shows the warning instead of the SQL bar',
    async (mode) => {
      const unknownProfile = clone(fixtures.off.profileSampled) as Record<string, unknown>;
      if (mode === 'null') unknownProfile.childrenSampled = null;
      else delete unknownProfile.childrenSampled;
      const id = fixtures.off.profileSampled.request.id;
      h.route((url) => {
        if (url === `api/activity/request/${id}`) return json(200, unknownProfile);
        return isFeed(url) ? json(200, clone(fixtures.off.activity)) : undefined;
      });
      h.mount(Activity, { request: id });
      await until(() => expect(h.target.querySelector('dialog[open] .notice.warn')).not.toBeNull());
      const dialog = h.target.querySelector('dialog[open]')!;
      expect(dialog.querySelector('.bar')).toBeNull();
      expect(norm(dialog.querySelector('.notice.warn')?.textContent)).toContain('unknown');
    },
  );

  it('styles an unavailable left-out profile from childrenSampled=false even when unavailableReason is reworded, and keeps evicted plain', async () => {
    // Stated variation of fixtures.underLoad.profileLeftOut with reworded unavailableReason.
    const leftOut = clone(fixtures.underLoad.profileLeftOut);
    leftOut.unavailableReason = 'Custom left-out wording.';
    const leftOutId = fixtures.underLoad.leftOutRequestId;
    h.route((url) => {
      if (url === `api/activity/request/${leftOutId}`) return json(200, leftOut);
      if (url === 'api/activity/request/ffffffffffffffff') return json(200, clone(fixtures.underLoad.profileEvicted));
      return isFeed(url) ? json(200, clone(fixtures.underLoad.activity)) : undefined;
    });
    const first = h.mount(Activity, { request: leftOutId });
    await until(() => expect(h.target.querySelector('dialog[open] .notice.warn')?.textContent).toBe('Custom left-out wording.'));
    unmount(first);

    h.mount(Activity, { request: 'ffffffffffffffff' });
    await until(() =>
      expect(h.target.querySelector('dialog[open]')?.textContent).toContain(fixtures.underLoad.profileEvicted.unavailableReason),
    );
    expect(h.target.querySelector('dialog[open] .notice.warn')).toBeNull();
  });

  it.each(['..', '.'])('encodes %j in ?request= so the fetch never normalizes out of api/activity/request/', async (dotId) => {
    Object.defineProperty(HTMLElement.prototype, 'scrollIntoView', { configurable: true, value: () => {} });
    const requestedUrls: string[] = [];
    h.route((url) => {
      requestedUrls.push(url);
      if (url === 'api/panels') return json(200, { panels: [panel('activity', { title: 'Live Activity' })] });
      if (url.startsWith('api/activity/request/')) return json(200, clone(fixtures.off.profileEvicted));
      return isFeed(url) ? json(200, clone(fixtures.off.activity)) : undefined;
    });
    location.hash = `#/activity?request=${dotId}`;
    h.mount(App);
    await until(() =>
      expect(h.target.querySelector('dialog[open]')?.textContent).toContain(fixtures.off.profileEvicted.unavailableReason),
    );

    const profileCall = requestedUrls.find((u) => u.startsWith('api/activity/request/'));
    expect(profileCall).toBeDefined();
    const resolved = new URL(profileCall!, 'http://localhost/sharpit/');
    expect(resolved.pathname.startsWith('/sharpit/api/activity/request/')).toBe(true);
    expect(resolved.pathname).not.toBe('/sharpit/api/activity/');
    location.hash = '';
  });
});

describe('Runtime Insights sampled window states from real fixtures', () => {
  it('shows sampled window summary with Recorded requests and Not selected from underLoad fixture', async () => {
    h.route((url) => (url === 'api/runtime-insights' ? json(200, clone(fixtures.underLoad.runtimeInsights)) : undefined));
    h.mount(RuntimeInsights);
    await until(() => expect(h.target.querySelector('.window-line')).not.toBeNull());

    const section = h.target.querySelector('section[aria-label="Capture window"]')!;
    expect(norm(section.querySelector('.window-line')?.textContent)).toBe(
      'Sampled window: 7 recorded requests · 24 retained events · 9 not selected',
    );
    const dts = [...section.querySelectorAll('dt')].map((el) => norm(el.textContent));
    expect(dts).toContain('Recorded requests');
    expect(dts).toContain('Not selected');
    expect(h.text()).toContain(fixtures.underLoad.runtimeInsights.limitations[0]);
  });

  it('shows sampled and evicted window summary when evictedEvents > 0', async () => {
    // Stated variation of fixtures.underLoad.runtimeInsights with evictedEvents > 0.
    const evicted = clone(fixtures.underLoad.runtimeInsights);
    evicted.window.evictedEvents = 15;
    h.route((url) => (url === 'api/runtime-insights' ? json(200, evicted) : undefined));
    h.mount(RuntimeInsights);
    await until(() => expect(h.target.querySelector('.window-line')).not.toBeNull());
    expect(norm(h.target.querySelector('.window-line')?.textContent)).toBe(
      'Sampled and evicted window: 7 recorded requests · 24 retained events · 15 evicted · 9 not selected',
    );
  });

  it.each(['null', 'missing'] as const)(
    'treats %s unsampledRequests as unknown and shows the sampled window warning, never as 0',
    async (mode) => {
      const unknown = clone(fixtures.underLoad.runtimeInsights);
      if (mode === 'null') (unknown.window as Record<string, unknown>).unsampledRequests = null;
      else delete (unknown.window as Record<string, unknown>).unsampledRequests;
      h.route((url) => (url === 'api/runtime-insights' ? json(200, unknown) : undefined));
      h.mount(RuntimeInsights);
      await until(() => expect(h.target.querySelector('.window-line')).not.toBeNull());

      expect(norm(h.target.querySelector('.window-line')?.textContent)).toBe(
        'Sampled window: 7 recorded requests · 24 retained events · not-selected count unknown',
      );
      const dts = [...h.target.querySelectorAll('section[aria-label="Capture window"] dt')];
      const notSelectedDd = dts.find((dt) => dt.textContent?.trim() === 'Not selected')?.nextElementSibling;
      expect(notSelectedDd?.textContent?.trim()).toBe('unknown');
    },
  );
});

describe('Side Effects requestsNotSampled without sentence parsing and single live announcement', () => {
  it('shows the warning from requestsNotSampled even when limitations are reworded, and announces it once on Security sinks', async () => {
    // Stated variation of fixtures.underLoad.sideEffects / sideEffectsSecuritySinks: limitations reworded.
    const summary = clone(fixtures.underLoad.sideEffects);
    const sensor = clone(fixtures.underLoad.sideEffectsSecuritySinks);
    summary.limitations = ['Reworded limitation without any number.'];
    sensor.limitations = ['Reworded limitation without any number.'];

    h.route((url) => {
      if (url === 'api/side-effects') return json(200, summary);
      if (url.startsWith('api/side-effects/sensor') && url.includes('sensor=security-sinks')) return json(200, sensor);
      return undefined;
    });
    h.mount(SideEffects, { panel: panel('side-effects', { title: 'Side Effects' }) });
    await until(() => expect(h.target.querySelector('.side-effects-not-checked')).not.toBeNull());

    const expected = '7 requests that request sampling did not select were not checked in full.';
    const topNotice = h.target.querySelector('.side-effects-not-checked')!;
    expect(topNotice.getAttribute('role')).toBe('status');
    expect(norm(topNotice.textContent)).toBe(expected);
    expect(topNotice.closest('details')).toBeNull();

    const securityTab = [...h.target.querySelectorAll<HTMLElement>('[role="tab"]')].find(
      (t) => t.textContent?.trim() === 'Security sinks',
    )!;
    securityTab.click();
    flushSync();
    await until(() => expect(h.target.querySelector('.side-effects-empty-not-checked')).not.toBeNull());

    const emptyNotice = h.target.querySelector('.side-effects-empty-not-checked')!;
    expect(norm(emptyNotice.textContent)).toBe(expected);
    // Announced once: only the top status notice has role="status" when both show the warning.
    const statusWithSentence = liveRegions().filter((el) => norm(el.textContent) === expected);
    expect(statusWithSentence).toHaveLength(1);
  });

  it.each(['null', 'missing'] as const)(
    'treats %s requestsNotSampled as unknown and warns above the tabs and on empty Security sinks',
    async (mode) => {
      const summary = clone(fixtures.off.sideEffects) as Record<string, unknown>;
      const sensor = clone(fixtures.off.sideEffectsSecuritySinks) as Record<string, unknown>;
      if (mode === 'null') {
        summary.requestsNotSampled = null;
        sensor.requestsNotSampled = null;
      } else {
        delete summary.requestsNotSampled;
        delete sensor.requestsNotSampled;
      }
      h.route((url) => {
        if (url === 'api/side-effects') return json(200, summary);
        if (url.startsWith('api/side-effects/sensor') && url.includes('sensor=security-sinks')) return json(200, sensor);
        return undefined;
      });
      h.mount(SideEffects, { panel: panel('side-effects', { title: 'Side Effects' }) });
      await until(() => expect(h.target.querySelector('.side-effects-not-checked')).not.toBeNull());
      const expected = 'How many requests that request sampling did not select were not checked in full is unknown.';
      expect(norm(h.target.querySelector('.side-effects-not-checked')?.textContent)).toBe(expected);

      const securityTab = [...h.target.querySelectorAll<HTMLElement>('[role="tab"]')].find(
        (t) => t.textContent?.trim() === 'Security sinks',
      )!;
      securityTab.click();
      flushSync();
      await until(() => expect(h.target.querySelector('.side-effects-empty-not-checked')).not.toBeNull());
      expect(norm(h.target.querySelector('.side-effects-empty-not-checked')?.textContent)).toBe(expected);
      expect(liveRegions().filter((el) => norm(el.textContent) === expected)).toHaveLength(1);
    },
  );

  it('announces the empty Security sinks notice when the summary had 0 not-selected requests', async () => {
    const summary = clone(fixtures.quiet.sideEffects);
    const sensor = clone(fixtures.underLoad.sideEffectsSecuritySinks);
    h.route((url) => {
      if (url === 'api/side-effects') return json(200, summary);
      if (url.startsWith('api/side-effects/sensor') && url.includes('sensor=security-sinks')) return json(200, sensor);
      return undefined;
    });
    h.mount(SideEffects, { panel: panel('side-effects', { title: 'Side Effects' }) });
    await until(() => expect(h.target.querySelectorAll('[role="tab"]').length).toBeGreaterThan(0));
    expect(h.target.querySelector('.side-effects-not-checked')).toBeNull();

    const securityTab = [...h.target.querySelectorAll<HTMLElement>('[role="tab"]')].find(
      (t) => t.textContent?.trim() === 'Security sinks',
    )!;
    securityTab.click();
    flushSync();
    await until(() => expect(h.target.querySelector('.side-effects-empty-not-checked')).not.toBeNull());

    const expected = '7 requests that request sampling did not select were not checked in full.';
    expect(liveRegions().filter((el) => norm(el.textContent) === expected)).toHaveLength(1);
  });
});
