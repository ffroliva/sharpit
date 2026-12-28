// @vitest-environment jsdom
// What the Dependencies page says about the configured scanner: its name, what a scan sends, and what a result covers.
import { flushSync, mount, unmount } from 'svelte';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import Vulnerabilities from '../../src/views/Vulnerabilities.svelte';
import { scannedWhen } from '../../src/lib/format';
import type { Dependency, Panel, VulnReport } from '../../src/lib/types';
import golden from '../../../tests/fixtures/bootui/vulnerabilities.json';
// tests/engine/vulns/test_dependency_track_upload.py compares these texts with the server's
import texts from '../../../tests/fixtures/dependency_track_upload_texts.json';

const fetchMock = vi.fn<typeof fetch>();
const panel: Panel = {
  id: 'vulnerabilities', title: 'Dependencies', available: true, unavailableReason: null,
  enabled: true, readOnly: false, readOnlyReason: null,
};
const NEXUS = 'Sonatype Nexus IQ';
const TRACK = texts.scanner;
const SCANNED_AT = 1761811200000;
const UPLOAD = texts.announcement;
/** The same text for a server that was started with another project. */
const billing = (message: string) => message.replaceAll("'orders'", "'billing'");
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

type Answer = VulnReport | Response | Promise<Response>;
/** The server: every read answers `report`, a scan answers the next of `scans`; a report among them is the new `report`. */
const server = { report: null as Answer | null, scans: [] as Answer[] };
const answer = (value: Answer) => (value instanceof Response || value instanceof Promise ? value : json(200, value));
const never = () => new Promise<Response>(() => {});

beforeEach(() => {
  server.report = null;
  server.scans = [];
  fetchMock.mockReset();
  fetchMock.mockImplementation(async (url, init) => {
    if (String(url).endsWith('/triage')) return new Response(null, { status: 204 });
    if (init?.method !== 'POST') return (await answer(server.report!)).clone();
    const next = server.scans.shift()!;
    if (!(next instanceof Response || next instanceof Promise)) server.report = next;
    return answer(next);
  });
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
  server.report = report;
  render(p);
  await reaches(name);
}

/** Shows `report`, then answers one press of Scan with `result`. */
async function scanFrom(report: VulnReport, from: string, result: Answer, to: string) {
  await show(report, from);
  server.scans = [result];
  scanButton().click();
  await reaches(to);
}

// ported: Dependencies.test.js "adapts button, privacy, truncation, candidate, and fix copy to a non-OSV scanner name"
describe('the scanner of the report', () => {
  it('is named by the button before a scan', async () => {
    await show(inventory(NEXUS), 'never-scanned');
    expect(plain(scanButton())).toBe(`Scan with ${NEXUS}`);
  });

  it('is named while the scan runs', async () => {
    await scanFrom(inventory(NEXUS), 'never-scanned', never(), 'scanning');
    expect(plain(target.querySelector('header .grow'))).toContain(`packages with ${NEXUS}`);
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
    await scanFrom(inventory(TRACK), 'never-scanned', never(), 'scanning');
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
  const announced = () => inventory(TRACK, { message: texts.before });

  it("shows the server's text with the server, the project and the replacement before the scan", async () => {
    await show(announced(), 'never-scanned');
    expect(visible()).toContain(UPLOAD);
    expect(scanButton().disabled).toBe(false);
  });

  it('cannot start while the text is still loading', () => {
    server.report = never();
    render();
    expect(phase()).toBe('loading');
    scanButton().disabled = false; // a click that comes before the text must not count either
    scanButton().click();
    expect(posts()).toBe(0);
  });

  it('cannot start when the report could not be loaded', async () => {
    server.report = json(500, { error: 'Internal Server Error' });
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
    await scanFrom(announced(), 'never-scanned', json(500, { error: 'Internal Server Error' }), 'failed');
    expect(visible()).toContain('Internal Server Error');
    expect(visible()).toContain(UPLOAD);
  });

  it('shows the text of a failed scan once when another scan is running', async () => {
    await show(scanned(TRACK, { status: 'ERROR', message: texts.failed }), 'failed');
    server.scans = [json(409, { message: 'Already running.' })];
    scanButton().click();
    await until(() => expect(visible()).toContain('Already running.'));
    expect(times(texts.failed)).toBe(1);
  });

  it('keeps the text of a failed scan when the next request fails', async () => {
    await show(scanned(TRACK, { status: 'ERROR', message: texts.failed }), 'failed');
    expect(times(texts.failed)).toBe(1);
    server.scans = [json(500, { error: 'Internal Server Error' })];
    scanButton().click();
    await until(() => expect(visible()).toContain('Internal Server Error'));
    expect(times(texts.failed)).toBe(1);
  });

  it('shows the text beside the reason of a read-only panel', async () => {
    await show(announced(), 'never-scanned', { ...panel, readOnly: true, readOnlyReason: 'Read-only here.' });
    expect(visible()).toContain('Read-only here.');
    expect(visible()).toContain(UPLOAD);
  });
});

describe('the present target of an upload', () => {
  const uploaded = (message = texts.scanned) => scanned(TRACK, { status: 'PARTIAL', message }, vulnerable('GHSA-1'), ['Unconfirmed.']);
  const uploadFailed = (message = texts.failed) => scanned(TRACK, { status: 'ERROR', message });
  const refused = () => json(500, { error: 'Internal Server Error' });

  it('is on the page beside the result of an upload scan', async () => {
    await show(uploaded());
    expect(times(texts.scanned)).toBe(1);
    expect(scanButton().disabled).toBe(false);
  });

  it('stays below the reason of a failed request when an earlier result is on the page', async () => {
    await scanFrom(uploaded(), 'results', uploadFailed(billing(texts.failed)), 'failed');
    server.scans = [refused()];
    scanButton().click();
    await until(() => expect(visible()).toContain('Internal Server Error'));
    expect(times(billing(texts.failed))).toBe(1);
    expect(scanButton().disabled).toBe(false);
  });

  it('is on the page while the upload runs', async () => {
    await scanFrom(inventory(TRACK, { message: texts.before }), 'never-scanned', never(), 'scanning');
    await until(() => expect(visible()).toContain('Running for'));
    expect(times(UPLOAD)).toBe(1);
  });

  it('stays on the page once when the request fails over a result', async () => {
    await scanFrom(uploaded(), 'results', refused(), 'failed');
    expect(times(texts.scanned)).toBe(1);
  });
});

describe('a page that is out of date', () => {
  const upload = (message = texts.before) => inventory(TRACK, { message });
  const cases: [string, VulnReport, string, VulnReport][] = [
    ['another scanner', inventory('OSV.dev'), 'never-scanned', upload()],
    ['another scanner with the same text', inventory(NEXUS, { message: 'Ready.' }), 'never-scanned', inventory('Snyk', { message: 'Ready.' })],
    ['another project', upload(), 'never-scanned', upload(billing(texts.before))],
    ['an upload that was switched on', inventory(TRACK), 'never-scanned', upload()],
    ['another project than the one of the result', scanned(TRACK, { message: texts.scanned }), 'results', upload(billing(texts.before))],
    ['another project than the one of the failed scan', scanned(TRACK, { status: 'ERROR', message: texts.failed }), 'failed',
      upload(billing(texts.before))],
  ];

  it.each(cases)('shows %s first and scans after a second press', async (_what, before, from, now) => {
    await show(before, from);
    server.report = now;
    server.scans = [never()];
    scanButton().click();
    await until(() => expect(visible()).toContain('No scan was started'));
    expect(posts()).toBe(0);
    expect(visible()).toMatch(/settings .* changed/);
    expect(visible()).toContain(now.scan.message);
    expect(plain(scanButton())).toBe(`Scan with ${now.scan.scanner}`);
    scanButton().click();
    await until(() => expect(posts()).toBe(1));
    expect(visible()).not.toContain('No scan was started');
  });

  it('asks for no other press when the new settings switch scanning off', async () => {
    await show(upload(), 'never-scanned');
    const off = inventory(TRACK, { message: `${TRACK} scanning requires an API key.` });
    off.scanningEnabled = false;
    server.report = off;
    scanButton().click();
    await until(() => expect(visible()).toContain('No scan was started'));
    expect(visible()).toContain(off.scan.message);
    expect(visible()).not.toContain('Press the button again');
    expect(scanButton().disabled).toBe(true);
    expect(posts()).toBe(0);
  });

  it('does not scan when the report cannot be read again', async () => {
    await show(upload(), 'never-scanned');
    server.report = json(500, { error: 'Internal Server Error' });
    server.scans = [never()];
    scanButton().click();
    await reaches('failed');
    expect(posts()).toBe(0);
    expect(plain(target.querySelector('[role="alert"]'))).toContain('No scan was started');
    expect(plain(target.querySelector('[role="alert"]'))).toContain('Internal Server Error');
    expect(times(texts.before)).toBe(1);
  });

  it('does not scan when the page is left before the report is read again', async () => {
    let read!: (r: Response) => void;
    await show(upload(), 'never-scanned');
    server.report = new Promise<Response>((r) => (read = r));
    scanButton().click();
    unmount(component!);
    component = null;
    read(json(200, upload()));
    await new Promise((resolve) => setTimeout(resolve, 20));
    expect(posts()).toBe(0);
  });

  it('does not take the second click of a double click for the confirmation', async () => {
    await show(upload(), 'never-scanned');
    server.report = upload(billing(texts.before));
    server.scans = [never()];
    scanButton().click();
    await until(() => expect(visible()).toContain(billing(UPLOAD)));
    scanButton().dispatchEvent(new MouseEvent('click', { bubbles: true, detail: 2 }));
    await new Promise((resolve) => setTimeout(resolve, 20));
    expect(posts()).toBe(0);
  });

  it('says that packages are sent only after the report was read again', async () => {
    await show(inventory(NEXUS), 'never-scanned');
    server.report = never();
    scanButton().click();
    await reaches('scanning');
    expect(visible()).not.toContain('Sending the names');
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

  it.each(incomplete)('gives the score no green for a scan that is %s', async (_what, report) => {
    await show(report);
    const score = target.querySelector('section[aria-label="Score"]');
    expect(score?.querySelector('svg')?.classList.contains('ok')).toBe(false);
    expect(plain(score)).toContain('The evidence of this scan is incomplete');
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

  it('says that nothing is open, not that nothing is known, when every finding is triaged', async () => {
    const dep = vulnerable('GHSA-1');
    dep.vulnerabilities[0]!.dismissed = true;
    await show(scanned(NEXUS, {}, { ...dep, vulnerabilityCount: 0, highestSeverity: 'NONE' }));
    expect(plain(target.querySelector('.summary'))).toContain('No open vulnerabilities in 1 packages.');
    expect(text()).not.toContain('No known vulnerabilities');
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
  const heading = `Previous result of ${NEXUS}, scanned ${scannedWhen(SCANNED_AT)}`;

  const failAfterResult = () => scanFrom(scanned(NEXUS, {}, vulnerable('sonatype-1')), 'results', failed(), 'failed');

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
    server.scans = [again];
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
    server.scans = [scanned(NEXUS)];
    scanButton().click();
    await reaches('results');
    expect(text()).not.toContain('sonatype-1');
    expect(text()).not.toContain('Previous result');
  });

  it('shows no previous result when there was none', async () => {
    await show(failed(), 'failed');
    expect(text()).not.toContain('Previous result');
  });

  it('drops the result when the failed scan was not started from this page, because it can be of another project', async () => {
    await show(scanned(TRACK, { message: texts.scanned }, vulnerable('GHSA-1')));
    server.report = scanned(TRACK, { status: 'ERROR', message: billing(texts.failed), scannedAt: SCANNED_AT + 60_000 });
    scanButton().click();
    await reaches('failed');
    expect(visible()).toContain(billing(texts.failed));
    expect(text()).not.toContain('GHSA-1');
    expect(visible()).not.toContain(texts.scanned);
  });

  it('says that a decision was saved when the server no longer holds the result', async () => {
    await show(scanned(NEXUS, {}, vulnerable('sonatype-1')));
    server.report = failed();
    [...target.querySelectorAll<HTMLButtonElement>('tbody button')].find((b) => /Triage/.test(plain(b)))!.click();
    await until(() => expect(target.querySelector('form select')).not.toBeNull());
    const decision = target.querySelector<HTMLSelectElement>('form select')!;
    decision.value = 'FALSE_POSITIVE';
    decision.dispatchEvent(new Event('change', { bubbles: true }));
    flushSync();
    [...target.querySelectorAll<HTMLButtonElement>('form button')].find((b) => /Save/.test(plain(b)))!.click();
    await reaches('failed');
    expect(visible()).toContain('The decision was saved.');
    expect(text()).not.toContain('sonatype-1');
  });

  it('drops a result of another scanner, which the page would name wrongly', async () => {
    await scanFrom(scanned('Snyk', {}, vulnerable('SNYK-1')), 'results', failed(), 'failed');
    expect(text()).not.toContain('SNYK-1');
  });

  it('keeps the result when the request itself fails', async () => {
    await scanFrom(scanned(NEXUS, {}, vulnerable('sonatype-1')), 'results', json(500, { error: 'boom' }), 'failed');
    expect([...target.querySelectorAll('h2')].map(plain)).toContain(heading);
  });
});

describe('a long scan', () => {
  it('shows the elapsed time outside the announced status and keeps the button locked', async () => {
    let finish!: (r: Response) => void;
    await show(inventory(NEXUS), 'never-scanned');
    server.scans = [new Promise<Response>((r) => (finish = r))];
    vi.useFakeTimers();
    scanButton().click();
    await until(() => expect(target.querySelector('[role="timer"]')).not.toBeNull());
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
    await show(inventory(NEXUS), 'never-scanned');
    server.scans = [never()];
    vi.useFakeTimers({ toFake: ['setInterval', 'clearInterval'] });
    scanButton().click();
    await until(() => expect(target.querySelector('[role="timer"]')).not.toBeNull());
    const running = vi.getTimerCount();
    unmount(component!);
    component = null;
    expect([running, vi.getTimerCount()]).toEqual([1, 0]);
  });

  /** The live regions whose text is new; each of them is read out. */
  const regions = () => [...target.querySelectorAll('[aria-live], [role="status"], [role="alert"]')];
  async function announced(run: () => Promise<unknown>): Promise<string[]> {
    const before = new Map(regions().map((region) => [region, plain(region)]));
    await run();
    return regions().filter((region) => plain(region) && before.get(region) !== plain(region)).map(plain);
  }

  it.each([
    ['its result', scanned(NEXUS), 'results', `Scan completed against ${NEXUS}.`],
    ['its failure', scanned(NEXUS, { status: 'ERROR', message: 'Rate limit exceeded.' }), 'failed', 'Scan failed Rate limit exceeded.'],
  ])('is announced once at the start and once with %s', async (_what, result, end, words) => {
    let finish!: (r: Response) => void;
    await show(inventory(NEXUS), 'never-scanned');
    server.scans = [new Promise<Response>((r) => (finish = r))];
    const start = await announced(async () => {
      scanButton().click();
      await until(() => expect(visible()).toContain('Running for'));
    });
    expect(start).toEqual([`Scanning ${inventory(NEXUS).total} packages with ${NEXUS}.`]);
    const last = await announced(async () => {
      finish(json(200, result));
      await reaches(end);
    });
    expect(last).toEqual([words]);
  });

  async function scanWithFocus(meanwhile: () => void) {
    let finish!: (r: Response) => void;
    await show(inventory(NEXUS), 'never-scanned');
    server.scans = [new Promise<Response>((r) => (finish = r))];
    scanButton().focus();
    scanButton().click();
    await until(() => expect(posts()).toBe(1));
    scanButton().blur(); // a browser takes the focus from a button that becomes disabled; jsdom does not
    meanwhile();
    finish(json(200, scanned(NEXUS)));
    await reaches('results');
    await new Promise((resolve) => setTimeout(resolve, 0));
  }

  it('gives the focus back to the button', async () => {
    await scanWithFocus(() => {});
    expect(document.activeElement).toBe(scanButton());
  });

  it('leaves the focus where the user moved it', async () => {
    const other = document.createElement('input');
    document.body.append(other);
    await scanWithFocus(() => other.focus());
    expect(document.activeElement).toBe(other);
    other.remove();
  });
});

describe('a scan that is already running elsewhere', () => {
  const busy = (activeOperation = 'vulnerabilities-scan') => json(409, {
    error: 'sharpit action already in progress', operation: 'vulnerabilities-scan', activeOperation,
    message: `Operation 'vulnerabilities-scan' cannot start while '${activeOperation}' is in progress.`,
  });
  const reads = () => fetchMock.mock.calls.length - posts();

  async function follow(report: VulnReport, from: string) {
    await show(report, from);
    vi.useFakeTimers();
    server.scans = [busy()];
    scanButton().click();
    await vi.waitFor(() => expect(visible()).toContain('Another scan is already running'));
  }

  it('is shown, and its result without loading the page again', async () => {
    await follow(inventory(NEXUS), 'never-scanned');
    expect(phase()).toBe('scanning');
    expect(scanButton().disabled).toBe(true);
    expect(visible()).not.toContain('Sending the names');
    await vi.advanceTimersByTimeAsync(5_000);
    expect(phase()).toBe('scanning');
    server.report = scanned(NEXUS, {}, vulnerable('sonatype-1'));
    await vi.advanceTimersByTimeAsync(5_000);
    expect(phase()).toBe('results');
    expect(text()).toContain('sonatype-1');
    const after = reads();
    await vi.advanceTimersByTimeAsync(60_000);
    expect([reads(), posts()]).toEqual([after, 1]);
  });

  it('is read no more when the page is left', async () => {
    await follow(inventory(NEXUS), 'never-scanned');
    unmount(component!);
    component = null;
    const after = reads();
    await vi.advanceTimersByTimeAsync(60_000);
    expect([reads(), vi.getTimerCount()]).toEqual([after, 0]);
  });

  it('shows the reason when it fails, above the result that was on the page', async () => {
    await follow(scanned(NEXUS, {}, vulnerable('sonatype-1')), 'results');
    server.report = scanned(NEXUS, { status: 'ERROR', message: 'Rate limit exceeded.', scannedAt: SCANNED_AT + 1 });
    await vi.advanceTimersByTimeAsync(5_000);
    expect(phase()).toBe('failed');
    expect(visible()).toContain('Rate limit exceeded.');
    expect(text()).toContain('sonatype-1');
  });

  it('is given up when the application was restarted', async () => {
    await follow(scanned(TRACK, { message: texts.scanned }), 'results');
    server.report = inventory(TRACK, { message: billing(texts.before) });
    await vi.advanceTimersByTimeAsync(5_000);
    expect(phase()).toBe('never-scanned');
    expect(visible()).toContain('No scan was started');
    expect(visible()).toContain(billing(UPLOAD));
  });

  it('is given up when the report can no longer be read', async () => {
    await follow(inventory(TRACK, { message: texts.before }), 'never-scanned');
    server.report = json(500, { error: 'Internal Server Error' });
    await vi.advanceTimersByTimeAsync(5_000);
    expect(phase()).toBe('failed');
    expect(visible()).toContain('Internal Server Error');
    expect(times(texts.before)).toBe(1);
  });

  it('is given up after ten minutes', async () => {
    await follow(inventory(NEXUS), 'never-scanned');
    await vi.advanceTimersByTimeAsync(11 * 60_000);
    expect(phase()).toBe('failed');
    expect(visible()).toContain('did not end within 10 minutes');
  });

  it('is not followed when it is the scan of another page', async () => {
    await show(inventory(NEXUS), 'never-scanned');
    server.scans = [busy('architecture-scan')];
    scanButton().click();
    await until(() => expect(plain(target.querySelector('header [role="status"]'))).toContain("'architecture-scan' is in progress"));
    expect(phase()).toBe('never-scanned');
  });
});
