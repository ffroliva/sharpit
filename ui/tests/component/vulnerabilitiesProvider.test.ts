// @vitest-environment jsdom
// What the Dependencies page says about the configured scanner: its name, what a scan sends, and what a result covers.
import { flushSync, mount, unmount } from 'svelte';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import Vulnerabilities from '../../src/views/Vulnerabilities.svelte';
import { scannedWhen } from '../../src/lib/format';
import type { Dependency, Panel, VulnReport } from '../../src/lib/types';
import golden from '../../../tests/fixtures/bootui/vulnerabilities.json';

const fetchMock = vi.fn<typeof fetch>();
const panel: Panel = {
  id: 'vulnerabilities', title: 'Dependencies', available: true, unavailableReason: null,
  enabled: true, readOnly: false, readOnlyReason: null,
};
const NEXUS = 'Sonatype Nexus IQ';
const TRACK = 'OWASP Dependency-Track';
const SCANNED_AT = 1761811200000;
const UPLOAD =
  "A scan uploads the names and versions of all installed packages to dt.test (project 'orders' version '1.0'), " +
  "which replaces the project's component list.";
const invite = (scanner: string) => `Dependency inventory loaded. Click Scan with ${scanner} to check for known vulnerabilities.`;

const json = (status: number, body: unknown) =>
  new Response(JSON.stringify(body), { status, headers: { 'content-type': 'application/json' } });

type Scan = Partial<VulnReport['scan']>;

function inventory(scanner: string, scan: Scan = {}): VulnReport {
  const r = structuredClone(golden) as unknown as VulnReport;
  r.scan = { ...r.scan, scanner, status: 'NOT_SCANNED', message: invite(scanner), scannedAt: null, ...scan };
  return r;
}

const dependency = (over: Partial<Dependency> = {}): Dependency => ({
  packageName: 'jinja2', version: '3.1.2', vulnerabilityCount: 0, highestSeverity: 'NONE', vulnerabilities: [],
  assessment: { queryComplete: true, detailAssessmentComplete: true, unassessedAdvisoryIds: [], unassessedAdvisoryCount: 0 },
  ...over,
});

const vulnerable = (id: string, references: string[] = []): Dependency => dependency({
  vulnerabilityCount: 1, highestSeverity: 'HIGH',
  vulnerabilities: [{ id, summary: null, severity: 'HIGH', score: null, cvssVersion: null, aliases: [], references,
    fixedVersions: [], fixAvailable: false, dismissed: false }],
});

/** A complete scan of one package; `limitations` makes its evidence incomplete, as the server does. */
function scanned(scanner: string, scan: Scan = {}, dep = dependency(), limitations: string[] = []): VulnReport {
  const r = inventory(scanner);
  r.scan = { ...r.scan, status: 'SCANNED', message: `Scan completed against ${scanner}.`, scannedAt: SCANNED_AT,
    packagesScanned: 1, packagesSkipped: 0, vulnerabilitiesFound: dep.vulnerabilityCount, ...scan };
  r.total = 1;
  r.vulnerable = dep.vulnerabilityCount;
  r.dependencies = [dep];
  r.evidence = { usable: true, coverageComplete: limitations.length === 0, limitations };
  r.coverage = { status: 'COMPLETE', archivesFound: 1, archivesIdentified: 1, archivesUnidentified: 0,
    unidentifiedArchives: [], unidentifiedArchivesTruncated: false, archivesFirstParty: 0, firstPartyArchives: [],
    firstPartyArchivesTruncated: false };
  return r;
}

let target: HTMLElement;
let component: ReturnType<typeof mount> | null = null;

function render(p: Panel = panel) {
  component = mount(Vulnerabilities, { target, props: { panel: p } });
  flushSync();
}
const phase = () => target.querySelector('[data-phase]')?.getAttribute('data-phase');
const until = (fn: () => void) => vi.waitFor(fn, { timeout: 1000, interval: 5 });
const reaches = (name: string) => until(() => expect(phase()).toBe(name));
const scanButton = () => target.querySelector<HTMLButtonElement>('header button.primary')!;
const plain = (node: Element | null | undefined) => (node?.textContent ?? '').replace(/\s+/g, ' ').trim();
const text = () => plain(target);
const visible = () => {
  const copy = target.cloneNode(true) as HTMLElement;
  copy.querySelectorAll('.visually-hidden').forEach((node) => node.remove());
  return plain(copy);
};
const times = (part: string) => visible().split(part).length - 1;
const row = () => plain([...target.querySelectorAll('table')].at(-1)?.querySelector('tbody tr'));
const posts = () => fetchMock.mock.calls.filter(([, init]) => init?.method === 'POST').length;

beforeEach(() => {
  fetchMock.mockReset();
  vi.stubGlobal('fetch', fetchMock);
  target = document.createElement('div');
  document.body.append(target);
});
afterEach(() => {
  vi.useRealTimers();
  if (component) unmount(component);
  component = null;
  target.remove();
  vi.unstubAllGlobals();
});

async function show(report: VulnReport, name = 'results', p: Panel = panel) {
  fetchMock.mockResolvedValueOnce(json(200, report));
  render(p);
  await reaches(name);
}

// ported: Dependencies.test.js "adapts button, privacy, truncation, candidate, and fix copy to a non-OSV scanner name"
describe('the scanner of the report', () => {
  it('is named by the button before a scan', async () => {
    await show(inventory(NEXUS), 'never-scanned');
    expect(plain(scanButton())).toBe(`Scan with ${NEXUS}`);
  });

  it('is named while the scan runs', async () => {
    fetchMock.mockResolvedValueOnce(json(200, inventory(NEXUS))).mockReturnValueOnce(new Promise<Response>(() => {}));
    render();
    await reaches('never-scanned');
    scanButton().click();
    await reaches('scanning');
    expect(plain(target.querySelector('header [aria-live]'))).toContain(`packages with ${NEXUS}`);
  });

  it('is named by the status line and the button after a scan', async () => {
    await show(scanned(NEXUS));
    expect(plain(target.querySelector('header'))).toMatch(new RegExp(`scanned with ${NEXUS} .*Scan again with ${NEXUS}$`));
  });

  it('is named beside candidates and a finding without a fix', async () => {
    const dep = vulnerable('sonatype-2026-0001');
    dep.assessment = { queryComplete: true, detailAssessmentComplete: false, unassessedAdvisoryIds: ['sonatype-2026-0002'], unassessedAdvisoryCount: 1 };
    await show(scanned(NEXUS, { status: 'PARTIAL' }, dep, ['Some advisory details were unavailable.']));
    expect(text()).toContain(`No fixed version reported by ${NEXUS}`);
    expect(text()).toContain(`${NEXUS} returned these IDs, but their details were not assessed.`);
  });

  it.each([['before a scan', inventory(NEXUS), 'never-scanned'], ['after a scan', scanned(NEXUS, {}, vulnerable('sonatype-1')), 'results'],
    ['after a failed scan', scanned(NEXUS, { status: 'ERROR', message: `${NEXUS} scan failed.` }), 'failed']])(
    'leaves no mention of OSV %s', async (_when, report, name) => {
      await show(report, name);
      expect(target.innerHTML.toLowerCase()).not.toContain('osv');
    });

  it('gets no other name when the report has none', async () => {
    await show(inventory('  ', { message: 'Dependency inventory loaded.' }), 'never-scanned');
    expect(plain(scanButton())).toBe('Scan with the configured scanner');
  });

  it('links an advisory to its own reference, and to osv.dev for OSV.dev only', async () => {
    await show(scanned('Snyk', {}, vulnerable('SNYK-PYTHON-JINJA2-1', ['javascript:alert(1)', 'https://security.snyk.io/vuln/1'])));
    const links = [...target.querySelectorAll('tbody a')].map((a) => [plain(a), a.getAttribute('href')]);
    expect(links).toEqual([['SNYK-PYTHON-JINJA2-1', 'https://security.snyk.io/vuln/1']]);
  });

  it('shows an advisory without a usable reference as text', async () => {
    await show(scanned('Snyk', {}, vulnerable('SNYK-PYTHON-JINJA2-1')));
    expect(text()).toContain('SNYK-PYTHON-JINJA2-1');
    expect(target.querySelectorAll('tbody a')).toHaveLength(0);
  });
});

describe('what a scan sends', () => {
  it('is said for a scanner that receives the packages', async () => {
    await show(inventory(NEXUS), 'never-scanned');
    expect(text()).toContain(`installed packages to ${NEXUS}. Nothing leaves this machine until you press Scan.`);
  });

  it('is not claimed for Dependency-Track, which reads a project', async () => {
    await show(inventory(TRACK), 'never-scanned');
    expect(text()).not.toMatch(/names and versions/);
    expect(text()).toContain('Nothing leaves this machine until you press Scan.');
  });

  it('is not claimed for Dependency-Track while it scans', async () => {
    fetchMock.mockResolvedValueOnce(json(200, inventory(TRACK))).mockReturnValueOnce(new Promise<Response>(() => {}));
    render();
    await reaches('never-scanned');
    scanButton().click();
    await reaches('scanning');
    expect(text()).not.toMatch(/names and versions/);
  });

  it('is not promised when scanning is disabled without a reason', async () => {
    const off = inventory('Snyk', { message: '' });
    off.scanningEnabled = false;
    await show(off, 'never-scanned');
    expect(times('Scan status is unavailable.')).toBe(1);
  });

  it('is not promised when scanning is disabled', async () => {
    const off = inventory('Snyk', { message: 'Snyk scanning requires SHARPIT_VULNERABILITIES_SNYK_TOKEN.' });
    off.scanningEnabled = false;
    await show(off, 'never-scanned');
    expect(times(off.scan.message)).toBe(1);
    expect(text()).not.toContain('until you press Scan');
    expect(scanButton().disabled).toBe(true);
  });
});

describe('a scan that uploads', () => {
  const announced = () => inventory(TRACK, { message: `${invite(TRACK)} ${UPLOAD}` });

  it("shows the server's text with the server, the project and the replacement before the scan", async () => {
    await show(announced(), 'never-scanned');
    expect(visible()).toContain(UPLOAD);
    expect(scanButton().disabled).toBe(false);
  });

  it('cannot start while the text is still loading', () => {
    fetchMock.mockReturnValue(new Promise<Response>(() => {}));
    render();
    expect(phase()).toBe('loading');
    scanButton().disabled = false; // a click that comes before the text must not count either
    scanButton().click();
    expect(posts()).toBe(0);
  });

  it('cannot start when the report could not be loaded', async () => {
    fetchMock.mockResolvedValueOnce(json(500, { error: 'Internal Server Error' }));
    render();
    await reaches('load-failed');
    expect(scanButton().disabled).toBe(true);
  });

  it.each([undefined, '', '  '])('cannot start when the server sent no text (%j)', async (message) => {
    await show(inventory(TRACK, { message: message as string }), 'never-scanned');
    expect(scanButton().disabled).toBe(true);
    expect(visible()).toContain('Scan status is unavailable.');
  });

  it('keeps the text on the screen when the request for a scan fails', async () => {
    fetchMock.mockResolvedValueOnce(json(200, announced())).mockResolvedValueOnce(json(500, { error: 'Internal Server Error' }));
    render();
    await reaches('never-scanned');
    scanButton().click();
    await reaches('failed');
    expect(visible()).toContain('Internal Server Error');
    expect(visible()).toContain(UPLOAD);
  });

  it('shows the text of a failed scan once when another scan is running', async () => {
    await show(scanned(TRACK, { status: 'ERROR', message: `${TRACK} scan failed. ${UPLOAD}` }), 'failed');
    fetchMock.mockResolvedValueOnce(json(409, { message: 'Already running.' }));
    scanButton().click();
    await until(() => expect(visible()).toContain('Already running.'));
    expect(times(UPLOAD)).toBe(1);
  });

  it('keeps the text of a failed scan when the next request fails', async () => {
    const message = `${TRACK} scan failed. Nothing was uploaded. ${UPLOAD}`;
    await show(scanned(TRACK, { status: 'ERROR', message }), 'failed');
    expect(times(UPLOAD)).toBe(1);
    fetchMock.mockResolvedValueOnce(json(500, { error: 'Internal Server Error' }));
    scanButton().click();
    await until(() => expect(visible()).toContain('Internal Server Error'));
    expect(visible()).toContain(UPLOAD);
  });

  it('shows the text beside the reason of a read-only panel', async () => {
    await show(announced(), 'never-scanned', { ...panel, readOnly: true, readOnlyReason: 'Read-only here.' });
    expect(visible()).toContain('Read-only here.');
    expect(visible()).toContain(UPLOAD);
  });
});

describe('what a result covers', () => {
  const limitation = 'Some dependency queries were not completed.';

  it.each(['SCANNED', 'PARTIAL'])("shows the server's message of a %s scan once", async (status) => {
    const message = `Scan completed against ${NEXUS}. EPSS: 1 of 2 requested CVEs have scores.`;
    await show(scanned(NEXUS, { status, message }, dependency(), status === 'PARTIAL' ? [limitation] : []));
    expect(times(message)).toBe(1);
  });

  it('lists every limitation of the evidence', async () => {
    const limitations = [limitation, 'Some inventory packages were excluded by the scan limit.'];
    await show(scanned(NEXUS, { status: 'PARTIAL' }, dependency(), limitations));
    const list = target.querySelector('ul[aria-label="Limitations of this result"]');
    expect([...(list?.querySelectorAll('li') ?? [])].map(plain)).toEqual(limitations);
    expect(times(limitation)).toBe(1);
  });

  it('shows the message once when nothing could be scored', async () => {
    const message = 'Scan completed, but no package was recognized.';
    const report = scanned(NEXUS, { status: 'PARTIAL', message }, dependency(), [limitation]);
    report.evidence!.usable = false;
    await show(report);
    expect(times(message)).toBe(1);
  });

  it('shows no list for complete evidence', async () => {
    await show(scanned(NEXUS));
    expect(target.querySelector('ul[aria-label="Limitations of this result"]')).toBeNull();
  });

  const unread = scanned(NEXUS);
  unread.coverage = { ...unread.coverage!, status: 'INCOMPLETE', archivesFound: 2, archivesUnidentified: 1 };
  // one sign is enough, also when the others are missing from the answer
  const uncovered = scanned(NEXUS);
  uncovered.evidence!.coverageComplete = false;
  const limitedOnly = scanned(NEXUS);
  limitedOnly.evidence!.limitations = [limitation];
  const incomplete: [string, VulnReport][] = [
    ['without complete coverage', uncovered],
    ['limited but called complete', limitedOnly],
    ['cut by the package limit', scanned(NEXUS, { packagesSkipped: 1 })],
    ['partial', scanned(NEXUS, { status: 'PARTIAL' }, dependency(), [limitation])],
    ['partial without a limitation', scanned(NEXUS, { status: 'PARTIAL' })],
    ['limited', scanned(NEXUS, {}, dependency(), [limitation])],
    ['missing a distribution', unread],
  ];
  it.each(incomplete)('makes no clean statement about a scan that is %s', async (_what, report) => {
    await show(report);
    expect(plain(target.querySelector('.summary'))).toContain('Assessment incomplete');
    expect(text()).not.toMatch(/No known vulnerabilities|None found/);
    expect(row()).toContain('None reported; evidence incomplete');
  });

  it('says beside the score that the evidence is incomplete', async () => {
    await show(scanned(NEXUS, { status: 'PARTIAL' }, dependency(), [limitation]));
    expect(plain(target.querySelector('section[aria-label="Score"]'))).toContain('The evidence of this scan is incomplete');
  });

  it.each([['ok', []], ['warn', [limitation]]])('colours a full score %s for the limitations %j', async (tone, limitations) => {
    await show(scanned(NEXUS, {}, dependency(), limitations));
    expect(target.querySelector('section[aria-label="Score"] svg')?.classList.contains(tone)).toBe(true);
  });

  it('makes no clean statement about a package whose findings are all triaged in a partial scan', async () => {
    const dep = vulnerable('GHSA-1');
    dep.vulnerabilities[0]!.dismissed = true;
    await show(scanned(NEXUS, { status: 'PARTIAL' }, { ...dep, vulnerabilityCount: 0, highestSeverity: 'NONE' }, [limitation]));
    expect(row()).toContain('None open; evidence incomplete');
  });

  it('still says that a complete scan found nothing', async () => {
    await show(scanned(NEXUS));
    expect(text()).toContain('No known vulnerabilities in 1 packages.');
    expect(row()).toContain('None found in the assessed evidence');
  });

  it('says that a partial scan with findings can miss some', async () => {
    await show(scanned(NEXUS, { status: 'PARTIAL' }, vulnerable('sonatype-1'), [limitation]));
    const summary = plain(target.querySelector('.summary'));
    expect(summary).toContain('1 of 1 packages have 1 known vulnerability.');
    expect(summary).toContain('Assessment incomplete');
  });

  it('does not say so for a complete scan with findings', async () => {
    await show(scanned(NEXUS, {}, vulnerable('sonatype-1')));
    expect(plain(target.querySelector('.summary'))).not.toContain('Assessment incomplete');
  });
});

describe('a failed scan', () => {
  const failed = () => scanned(NEXUS, { status: 'ERROR', message: `${NEXUS} scan failed: rate limit exceeded.`, scannedAt: SCANNED_AT + 60_000 });
  const heading = `Previous result, scanned ${scannedWhen(SCANNED_AT)}`;

  async function failAfterResult() {
    fetchMock.mockResolvedValueOnce(json(200, scanned(NEXUS, {}, vulnerable('sonatype-1')))).mockResolvedValueOnce(json(200, failed()));
    render();
    await reaches('results');
    scanButton().click();
    await reaches('failed');
  }

  it('keeps the previous result with its time below the reason', async () => {
    await failAfterResult();
    expect(plain(target.querySelector('[role="alert"]'))).toContain('rate limit exceeded');
    expect([...target.querySelectorAll('h2')].map(plain)).toContain(heading);
    expect(text()).toContain('1 of 1 packages have 1 known vulnerability.');
  });

  it('keeps it over a second failure', async () => {
    await failAfterResult();
    const again = failed();
    again.scan.message = 'The second reason.';
    fetchMock.mockResolvedValueOnce(json(200, again));
    scanButton().click();
    await until(() => expect(plain(target.querySelector('[role="alert"]'))).toContain('The second reason.'));
    expect(text()).toContain('sonatype-1');
  });

  it('offers no triage on a result that the server no longer holds', async () => {
    await failAfterResult();
    const triage = [...target.querySelectorAll<HTMLButtonElement>('tbody button')].find((b) => /Triage/.test(plain(b)));
    expect(triage?.disabled).toBe(true);
    expect(triage?.title).toBe('The server keeps the failed scan only. Scan again to triage.');
  });

  it('is replaced by the next result', async () => {
    await failAfterResult();
    fetchMock.mockResolvedValueOnce(json(200, scanned(NEXUS)));
    scanButton().click();
    await reaches('results');
    expect(text()).not.toContain('sonatype-1');
    expect(text()).not.toContain('Previous result');
  });

  it('shows no previous result when there was none', async () => {
    await show(failed(), 'failed');
    expect(text()).not.toContain('Previous result');
  });

  it('drops a result of another scanner, which the page would name wrongly', async () => {
    fetchMock.mockResolvedValueOnce(json(200, scanned('Snyk', {}, vulnerable('SNYK-1')))).mockResolvedValueOnce(json(200, failed()));
    render();
    await reaches('results');
    scanButton().click();
    await reaches('failed');
    expect(text()).not.toContain('SNYK-1');
  });

  it('keeps the result when the request itself fails', async () => {
    fetchMock.mockResolvedValueOnce(json(200, scanned(NEXUS, {}, vulnerable('sonatype-1')))).mockResolvedValueOnce(json(500, { error: 'boom' }));
    render();
    await reaches('results');
    scanButton().click();
    await reaches('failed');
    expect([...target.querySelectorAll('h2')].map(plain)).toContain(heading);
  });
});

describe('a long scan', () => {
  it('shows the elapsed time outside the announced status and keeps the button locked', async () => {
    let finish!: (r: Response) => void;
    fetchMock.mockResolvedValueOnce(json(200, inventory(NEXUS))).mockReturnValueOnce(new Promise<Response>((r) => (finish = r)));
    render();
    await reaches('never-scanned');
    vi.useFakeTimers();
    scanButton().click();
    flushSync();
    vi.advanceTimersByTime(65_000);
    flushSync();
    const timer = target.querySelector('[role="timer"]');
    expect(plain(timer)).toBe('Running for 65 s.');
    expect(timer?.closest('[aria-live]')).toBeNull();
    expect(scanButton().disabled).toBe(true);
    vi.useRealTimers();
    finish(json(200, scanned(NEXUS)));
    await reaches('results');
  });

  it('stops the clock when the page is left', async () => {
    fetchMock.mockResolvedValueOnce(json(200, inventory(NEXUS))).mockReturnValueOnce(new Promise<Response>(() => {}));
    render();
    await reaches('never-scanned');
    vi.useFakeTimers({ toFake: ['setInterval', 'clearInterval'] });
    scanButton().click();
    flushSync();
    const running = vi.getTimerCount();
    unmount(component!);
    component = null;
    expect([running, vi.getTimerCount()]).toEqual([1, 0]);
  });

  it('that another tab started is refused there, and its result is what the tab loads next', async () => {
    const message = "Operation 'vulnerabilities-scan' cannot start while 'vulnerabilities-scan' is in progress.";
    fetchMock.mockResolvedValueOnce(json(200, inventory(NEXUS))).mockResolvedValueOnce(json(409, { message }));
    render();
    await reaches('never-scanned');
    scanButton().click();
    await until(() => expect(plain(target.querySelector('header [role="status"]'))).toBe(message));
    unmount(component!);
    component = null;
    await show(scanned(NEXUS, {}, vulnerable('sonatype-1')));
    expect(text()).toContain('sonatype-1');
  });

  it("announces the server's message when it ends", async () => {
    fetchMock.mockResolvedValueOnce(json(200, inventory(NEXUS))).mockResolvedValueOnce(json(200, scanned(NEXUS)));
    render();
    await reaches('never-scanned');
    const region = target.querySelector('p.visually-hidden[aria-live="polite"]');
    expect(plain(region)).toBe('');
    scanButton().click();
    await reaches('results');
    expect(plain(region)).toBe(`Scan completed against ${NEXUS}.`);
  });
});
