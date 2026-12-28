// @vitest-environment jsdom
import { flushSync, mount, unmount } from 'svelte';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import Vulnerabilities from '../../src/views/Vulnerabilities.svelte';
import type { Panel, VulnReport } from '../../src/lib/types';
import golden from '../../../tests/fixtures/bootui/vulnerabilities.json';

const fetchMock = vi.fn<typeof fetch>();
const panel: Panel = {
  id: 'vulnerabilities', title: 'Dependencies', available: true, unavailableReason: null,
  enabled: true, readOnly: false, readOnlyReason: null,
};

function json(status: number, body: unknown): Response {
  return new Response(JSON.stringify(body), { status, headers: { 'content-type': 'application/json' } });
}

const inventory = (): VulnReport => {
  const r = structuredClone(golden) as unknown as VulnReport;
  r.scan = { ...r.scan, status: 'NOT_SCANNED', scannedAt: null };
  return r;
};

function scanned(dismissed = false): VulnReport {
  const r = inventory();
  r.scan = { ...r.scan, status: 'SCANNED', message: 'Scan completed against OSV.dev.', scannedAt: 1761811200000,
    packagesScanned: 1, packagesSkipped: 0, vulnerabilitiesFound: dismissed ? 0 : 1 };
  r.vulnerable = dismissed ? 0 : 1;
  r.total = 1;
  r.dependencies = [
    {
      packageName: 'jinja2', version: '3.1.2', vulnerabilityCount: dismissed ? 0 : 1, highestSeverity: dismissed ? 'NONE' : 'HIGH',
      vulnerabilities: [
        { id: 'GHSA-h5c8-rqwp-cp95', summary: 'Jinja sandbox breakout', severity: 'HIGH', score: 8.8, cvssVersion: null, aliases: [],
          references: [], fixedVersions: ['3.1.3'], fixAvailable: true, dismissed },
      ],
      assessment: { queryComplete: true, detailAssessmentComplete: true, unassessedAdvisoryIds: [], unassessedAdvisoryCount: 0 },
    },
  ];
  r.evidence = { usable: true, coverageComplete: true, limitations: [] };
  r.coverage = { status: 'COMPLETE', archivesFound: r.total, archivesIdentified: r.total, archivesUnidentified: 0,
    unidentifiedArchives: [], unidentifiedArchivesTruncated: false, archivesFirstParty: 0, firstPartyArchives: [], firstPartyArchivesTruncated: false };
  return r;
}

let target: HTMLElement;
let component: ReturnType<typeof mount> | null = null;

function render(p: Panel = panel) {
  component = mount(Vulnerabilities, { target, props: { panel: p } });
  flushSync();
}
const phase = () => target.querySelector('[data-phase]')?.getAttribute('data-phase');
const button = (name: RegExp) => [...target.querySelectorAll('button')].find((b) => name.test((b.textContent ?? '').trim()))!;
const text = () => target.textContent!.replace(/\s+/g, ' ');
const summaryText = () => target.querySelector('.summary')!.textContent!.replace(/\s+/g, ' ').trim();
const until = (fn: () => void) => vi.waitFor(fn, { timeout: 1000, interval: 5 });

beforeEach(() => {
  fetchMock.mockReset();
  vi.stubGlobal('fetch', fetchMock);
  target = document.createElement('div');
  document.body.append(target);
});
afterEach(() => {
  if (component) unmount(component);
  component = null;
  target.remove();
  vi.unstubAllGlobals();
});

describe('Vulnerabilities state machine', () => {
  it('uses the Dependencies advisor title', () => {
    render();

    expect(target.querySelector('h1')?.textContent).toBe('Dependencies');
  });

  it('loading, then never-scanned when scannedAt is null; nothing is scanned on render', async () => {
    fetchMock.mockResolvedValue(json(200, inventory()));
    render();
    expect(phase()).toBe('loading');
    await until(() => expect(phase()).toBe('never-scanned'));
    expect(target.textContent).toContain('Not scanned yet');
    expect(fetchMock).toHaveBeenCalledTimes(1);
    expect(fetchMock.mock.calls[0]![0]).toBe('api/vulnerabilities');
    expect(button(/Scan with OSV.dev/).disabled).toBe(false);
  });

  it('scanning while the POST is in flight, then results', async () => {
    let finish!: (r: Response) => void;
    fetchMock
      .mockResolvedValueOnce(json(200, inventory()))
      .mockResolvedValueOnce(json(200, inventory())) // a press of Scan reads the report again
      .mockReturnValueOnce(new Promise<Response>((resolve) => (finish = resolve)));
    render();
    await until(() => expect(phase()).toBe('never-scanned'));
    button(/Scan/).click();
    await until(() => expect(fetchMock).toHaveBeenCalledTimes(3));
    expect(phase()).toBe('scanning');
    const [url, init] = fetchMock.mock.calls[2]!;
    expect(url).toBe('api/vulnerabilities/scan');
    expect(init?.method).toBe('POST');
    expect(button(/Scanning/).disabled).toBe(true);
    finish(json(200, scanned()));
    await until(() => expect(phase()).toBe('results'));
    expect(target.textContent).toContain('GHSA-h5c8-rqwp-cp95');
    expect(target.textContent).toContain('HIGH');
    expect(button(/^Triage$/)).toBeTruthy();
    expect(button(/^(Dismiss|Restore)$/)).toBeUndefined();
  });

  it('Vulnerabilities renders no rule search', async () => {
    fetchMock.mockResolvedValueOnce(json(200, scanned()));
    render();
    await until(() => expect(phase()).toBe('results'));
    expect(target.querySelector('input[type="search"]')).toBeNull();
  });

  it('counts clustered vulnerabilities instead of advisory rows', async () => {
    const r = scanned();
    r.scan.vulnerabilitiesFound = 1;
    r.dependencies[0]!.vulnerabilityCount = 1;
    r.dependencies[0]!.vulnerabilities.push({
      id: 'GHSA-alias', summary: 'Same CVE', severity: 'HIGH', score: 8.8, cvssVersion: null,
      aliases: ['CVE-2026-1234'], references: [], fixedVersions: [], fixAvailable: false, dismissed: false,
    });
    r.dependencies[0]!.vulnerabilities[0]!.aliases = ['CVE-2026-1234'];
    fetchMock.mockResolvedValueOnce(json(200, r));
    render();
    await until(() => expect(phase()).toBe('results'));
    expect(summaryText()).toContain('1 known vulnerability.');
    const packageRow = [...target.querySelectorAll('table')].at(-1)?.querySelector('tbody tr');
    expect(packageRow?.textContent).toContain('1 known vulnerability');
  });

  it('busy (409) shows the server text next to the button and keeps the previous state', async () => {
    fetchMock
      .mockResolvedValueOnce(json(200, inventory()))
      .mockResolvedValueOnce(json(200, inventory())) // a press of Scan reads the report again
      .mockResolvedValueOnce(json(409, {
        error: 'sharpit action already in progress', operation: 'vulnerability-scan',
        activeOperation: 'vulnerability-scan', message: "Operation 'vulnerability-scan' cannot start while 'vulnerability-scan' is in progress.",
      }));
    render();
    await until(() => expect(phase()).toBe('never-scanned'));
    button(/Scan/).click();
    await until(() =>
      expect(target.querySelector('[role="status"]')?.textContent).toBe(
        "Operation 'vulnerability-scan' cannot start while 'vulnerability-scan' is in progress.",
      ),
    );
    expect(phase()).toBe('never-scanned');
    expect(button(/Scan/).disabled).toBe(false);
  });

  it('failed when the POST errors', async () => {
    fetchMock.mockResolvedValueOnce(json(200, inventory())).mockResolvedValueOnce(json(200, inventory())).mockResolvedValueOnce(json(500, { error: 'Internal Server Error' }));
    render();
    await until(() => expect(phase()).toBe('never-scanned'));
    button(/Scan/).click();
    await until(() => expect(phase()).toBe('failed'));
    expect(target.querySelector('[role="alert"]')?.textContent).toContain('Internal Server Error');
    expect(button(/Scan again/).disabled).toBe(false);
  });

  it('failed when the scan reports ERROR (OSV unreachable)', async () => {
    const error = scanned();
    error.scan = { ...error.scan, status: 'ERROR', message: 'OSV.dev could not be reached.' };
    fetchMock.mockResolvedValue(json(200, error));
    render();
    await until(() => expect(phase()).toBe('failed'));
    expect(target.textContent).toContain('OSV.dev could not be reached.');
  });

  it('triage: saving a suppressing decision posts to triage, reloads, and Clear triage restores it', async () => {
    const suppressed = scanned(true);
    suppressed.dependencies[0]!.vulnerabilities[0]!.triage = {
      state: 'FALSE_POSITIVE', vexState: 'false_positive', justification: null,
    };
    fetchMock
      .mockResolvedValueOnce(json(200, scanned()))
      .mockResolvedValueOnce(new Response(null, { status: 204 }))
      .mockResolvedValueOnce(json(200, suppressed))
      .mockResolvedValueOnce(new Response(null, { status: 204 }))
      .mockResolvedValueOnce(json(200, scanned()));
    render();
    await until(() => expect(phase()).toBe('results'));
    expect(button(/^(Dismiss|Restore)$/)).toBeUndefined();
    button(/^Triage$/).click();
    await until(() => expect(target.querySelector('form[aria-label="Vulnerability triage"]')).not.toBeNull());
    const decision = target.querySelector<HTMLSelectElement>('form select')!;
    decision.value = 'FALSE_POSITIVE';
    decision.dispatchEvent(new Event('change', { bubbles: true }));
    flushSync();
    button(/^Save decision$/).click();
    await until(() => expect(target.querySelector('tbody .tag')?.textContent).toBe('False positive'));
    expect(target.querySelector('form[aria-label="Vulnerability triage"]')).toBeNull();
    expect(fetchMock.mock.calls[1]![0]).toBe('api/vulnerabilities/triage');
    expect(fetchMock.mock.calls[1]![1]?.method).toBe('POST');
    expect(JSON.parse(String(fetchMock.mock.calls[1]![1]?.body))).toEqual({
      key: 'GHSA-h5c8-rqwp-cp95::pypi:jinja2', state: 'FALSE_POSITIVE', justification: null,
    });
    expect(fetchMock.mock.calls[2]![0]).toBe('api/vulnerabilities');
    expect(target.textContent).toContain('No known vulnerabilities');
    expect(target.querySelector('tbody tr')?.classList.contains('dismissed')).toBe(true);
    expect(button(/^(Dismiss|Restore)$/)).toBeUndefined();
    button(/^Edit triage$/).click();
    await until(() => expect(button(/^Clear triage$/)).toBeTruthy());
    button(/^Clear triage$/).click();
    await until(() => expect(button(/^Triage$/)).toBeTruthy());
    expect(fetchMock.mock.calls[3]![0]).toBe('api/vulnerabilities/triage');
    expect(fetchMock.mock.calls[3]![1]?.method).toBe('DELETE');
    expect(JSON.parse(String(fetchMock.mock.calls[3]![1]?.body))).toEqual({
      key: 'GHSA-h5c8-rqwp-cp95::pypi:jinja2',
    });
    expect(target.querySelector('tbody tr')?.classList.contains('dismissed')).toBe(false);
    expect(target.textContent).toContain('1 known vulnerability');
  });

  it('read-only: Scan and Triage are disabled and the reason is shown', async () => {
    fetchMock.mockResolvedValue(json(200, scanned()));
    const reason = 'Panel is read-only via SHARPIT_PANELS_VULNERABILITIES_READ_ONLY=true';
    render({ ...panel, readOnly: true, readOnlyReason: reason });
    await until(() => expect(phase()).toBe('results'));
    expect(target.textContent).toContain(reason);
    expect(button(/Scan/).disabled).toBe(true);
    expect(button(/^Triage$/).disabled).toBe(true);
    expect(button(/^(Dismiss|Restore)$/)).toBeUndefined();
  });

  it('scanning disabled by configuration shows the server message', async () => {
    const off = inventory();
    off.scanningEnabled = false;
    off.scan = { ...off.scan, status: 'DISABLED', message: 'OSV scanning is disabled.' };
    fetchMock.mockResolvedValue(json(200, off));
    render();
    await until(() => expect(target.textContent).toContain('OSV scanning is disabled.'));
    expect(phase()).toBe('never-scanned'); // scannedAt null decides it, whatever the status says
    expect(button(/Scan/).disabled).toBe(true);
  });

  it('results whenever scannedAt is set, even if the status still says NOT_SCANNED', async () => {
    const r = scanned();
    r.scan = { ...r.scan, status: 'NOT_SCANNED' };
    fetchMock.mockResolvedValue(json(200, r));
    render();
    await until(() => expect(phase()).toBe('results'));
  });

  it('a failed reload after saving triage keeps the report and reports the action error', async () => {
    fetchMock
      .mockResolvedValueOnce(json(200, scanned()))
      .mockResolvedValueOnce(new Response(null, { status: 204 }))
      .mockResolvedValueOnce(json(500, { error: 'Internal Server Error' }));
    render();
    await until(() => expect(phase()).toBe('results'));
    button(/^Triage$/).click();
    await until(() => expect(target.querySelector('form[aria-label="Vulnerability triage"]')).not.toBeNull());
    const decision = target.querySelector<HTMLSelectElement>('form select')!;
    decision.value = 'FALSE_POSITIVE';
    decision.dispatchEvent(new Event('change', { bubbles: true }));
    flushSync();
    button(/^Save decision$/).click();
    await until(() => expect(target.querySelector('[role="alert"]')?.textContent).toContain('Internal Server Error'));
    expect(phase()).toBe('results');
    expect(target.textContent).toContain('GHSA-h5c8-rqwp-cp95');
    expect(target.querySelector<HTMLSelectElement>('form select')!.value).toBe('FALSE_POSITIVE');
  });
});

describe('Vulnerabilities copy and next steps', () => {
  it('shows Not assessed for a dependency whose scanned query is incomplete', async () => {
    const r = scanned(true);
    r.vulnerable = 0;
    r.dependencies = [
      {
        packageName: 'incomplete-query',
        version: '1.0',
        vulnerabilityCount: 0,
        highestSeverity: 'NONE',
        vulnerabilities: [],
        assessment: { queryComplete: false, detailAssessmentComplete: false, unassessedAdvisoryIds: [], unassessedAdvisoryCount: 0 },
      },
    ];
    fetchMock.mockResolvedValue(json(200, r));
    render();
    await until(() => expect(phase()).toBe('results'));
    const row = [...target.querySelectorAll('tbody tr')].find((tr) => tr.textContent?.includes('incomplete-query'));
    expect(row?.textContent).toContain('Not assessed');
  });

  it('while scanning, says what is being sent instead of "nothing leaves this machine"', async () => {
    fetchMock.mockResolvedValueOnce(json(200, inventory())).mockResolvedValueOnce(json(200, inventory())).mockReturnValueOnce(new Promise<Response>(() => {}));
    render();
    await until(() => expect(phase()).toBe('never-scanned'));
    expect(text()).toContain('Nothing leaves this machine until you press Scan.');
    button(/Scan/).click();
    const total = inventory().total;
    await until(() => expect(text()).toContain(`Sending the names and versions of ${total} packages to OSV.dev`));
    expect(phase()).toBe('scanning');
    expect(text()).not.toContain('Nothing leaves this machine');
  });

  it('a clean result still lists what was scanned', async () => {
    const clean = scanned(true);
    const dependencies = inventory().dependencies.map((dep) => ({
      ...dep,
      assessment: { queryComplete: true, detailAssessmentComplete: true, unassessedAdvisoryIds: [], unassessedAdvisoryCount: 0 },
    }));
    clean.total = dependencies.length;
    clean.scan.packagesScanned = dependencies.length;
    clean.coverage = {
      ...clean.coverage!, status: 'COMPLETE', archivesFound: dependencies.length,
      archivesIdentified: dependencies.length, archivesUnidentified: 0,
    };
    fetchMock.mockResolvedValue(json(200, { ...clean, dependencies }));
    render();
    await until(() => expect(phase()).toBe('results'));
    expect(text()).toContain('No known vulnerabilities');
    const listed = [...target.querySelectorAll('tbody tr td:first-child')].map((td) => td.textContent);
    expect(listed).toEqual(inventory().dependencies.map((d) => d.packageName));
  });

  it('a finding links to OSV.dev and says how to upgrade', async () => {
    const r = scanned();
    r.dependencies[0]!.vulnerabilities[0]!.aliases = ['CVE-2024-22195'];
    fetchMock.mockResolvedValue(json(200, r));
    render();
    await until(() => expect(phase()).toBe('results'));
    const link = target.querySelector<HTMLAnchorElement>('a[href="https://osv.dev/vulnerability/GHSA-h5c8-rqwp-cp95"]');
    expect(link?.textContent).toBe('GHSA-h5c8-rqwp-cp95');
    expect(text()).toContain('CVE-2024-22195');
    expect(text()).toContain('8.8');
    expect(text()).toContain('pip install "jinja2>=3.1.3"');
  });

  it('shows the CVSS version in the severity badge with BootUI scoring guidance', async () => {
    const r = scanned();
    r.dependencies[0]!.vulnerabilities[0]!.cvssVersion = '4.0';
    fetchMock.mockResolvedValue(json(200, r));
    render();
    await until(() => expect(phase()).toBe('results'));
    const severityBadge = target.querySelector<HTMLElement>('table tbody tr td:nth-child(3) span')!;
    expect(severityBadge.textContent?.replace(/\s+/g, ' ')).toContain('· CVSS v4.0');
    expect(severityBadge.title).toBe('Scored from CVSS v4.0 vector (8.8).');
  });

  // the server sends only fixed versions above the installed one, so the hint is refused only for unsafe text
  it('offers no command when the fixed version has characters a shell would interpret', async () => {
    const r = scanned();
    r.dependencies[0]!.vulnerabilities[0]!.fixedVersions = ['3.1.3"; touch x; "'];
    fetchMock.mockResolvedValue(json(200, r));
    render();
    await until(() => expect(phase()).toBe('results'));
    expect(text()).toContain('No fix listed above your version');
    expect(text()).not.toContain('pip install');
  });

  it('shows Not assessed and candidate details without triage actions or No known vulnerabilities', async () => {
    const r = scanned(true);
    r.vulnerable = 0;
    r.scan = { ...r.scan, status: 'PARTIAL', message: 'Scan completed against OSV.dev, but 3 advisory fetches failed.' };
    r.dependencies = [
      {
        packageName: 'candidate',
        version: '1.0',
        vulnerabilityCount: 0,
        highestSeverity: 'NONE',
        vulnerabilities: [],
        assessment: {
          queryComplete: true,
          detailAssessmentComplete: false,
          unassessedAdvisoryIds: ['MAL-UNFETCHED', 'CVE-2026-1234'],
          unassessedAdvisoryCount: 3,
        },
      },
    ];
    fetchMock.mockResolvedValue(json(200, r));
    render();
    await until(() => expect(phase()).toBe('results'));
    expect(text()).toContain('Not assessed');
    expect(text()).not.toContain('No known vulnerabilities');
    expect(text()).toContain('Unassessed candidates: 3');
    expect(text()).toContain('OSV returned these IDs, but their details were not assessed. Not counted as vulnerabilities.');
    expect(text()).toContain('2 of 3 candidate IDs shown.');
    expect(target.querySelectorAll('tbody button')).toHaveLength(0);
  });

  it('summary shows Assessment incomplete for SCANNED with unassessed candidates', async () => {
    const r = scanned(true);
    r.vulnerable = 0;
    r.dependencies = [
      {
        packageName: 'candidate',
        version: '1.0',
        vulnerabilityCount: 0,
        highestSeverity: 'NONE',
        vulnerabilities: [],
        assessment: {
          queryComplete: true,
          detailAssessmentComplete: false,
          unassessedAdvisoryIds: ['V-UNFETCHED'],
          unassessedAdvisoryCount: 1,
        },
      },
    ];
    fetchMock.mockResolvedValue(json(200, r));
    render();
    await until(() => expect(phase()).toBe('results'));
    expect(summaryText()).toContain('Assessment incomplete');
    expect(summaryText()).not.toContain('No known vulnerabilities');
  });

  it('summary shows Assessment incomplete for PARTIAL with unassessed candidates', async () => {
    const r = scanned(true);
    r.vulnerable = 0;
    r.scan = { ...r.scan, status: 'PARTIAL', message: 'Scan completed against OSV.dev, but 1 advisory fetch failed.' };
    r.dependencies = [
      {
        packageName: 'candidate',
        version: '1.0',
        vulnerabilityCount: 0,
        highestSeverity: 'NONE',
        vulnerabilities: [],
        assessment: {
          queryComplete: true,
          detailAssessmentComplete: false,
          unassessedAdvisoryIds: ['V-UNFETCHED'],
          unassessedAdvisoryCount: 1,
        },
      },
    ];
    fetchMock.mockResolvedValue(json(200, r));
    render();
    await until(() => expect(phase()).toBe('results'));
    expect(summaryText()).toContain('Assessment incomplete');
    expect(summaryText()).not.toContain('No known vulnerabilities');
  });

  it('summary stays incomplete for PARTIAL with no candidates', async () => {
    const r = scanned(true);
    r.vulnerable = 0;
    r.scan = { ...r.scan, status: 'PARTIAL', message: 'Scan completed against OSV.dev, but 1 package was skipped.' };
    r.dependencies = [
      {
        packageName: 'clean',
        version: '1.0',
        vulnerabilityCount: 0,
        highestSeverity: 'NONE',
        vulnerabilities: [],
        assessment: {
          queryComplete: true,
          detailAssessmentComplete: true,
          unassessedAdvisoryIds: [],
          unassessedAdvisoryCount: 0,
        },
      },
    ];
    fetchMock.mockResolvedValue(json(200, r));
    render();
    await until(() => expect(phase()).toBe('results'));
    expect(summaryText()).toContain('Assessment incomplete');
    expect(summaryText()).not.toContain('No known vulnerabilities');
    expect(summaryText()).not.toContain('Not assessed');
  });

  it('summary shows No known vulnerabilities for SCANNED with 0 candidates', async () => {
    const r = scanned(true);
    r.vulnerable = 0;
    r.dependencies = [
      {
        packageName: 'clean',
        version: '1.0',
        vulnerabilityCount: 0,
        highestSeverity: 'NONE',
        vulnerabilities: [],
        assessment: {
          queryComplete: true,
          detailAssessmentComplete: true,
          unassessedAdvisoryIds: [],
          unassessedAdvisoryCount: 0,
        },
      },
    ];
    fetchMock.mockResolvedValue(json(200, r));
    render();
    await until(() => expect(phase()).toBe('results'));
    expect(summaryText()).toContain('No known vulnerabilities');
    expect(summaryText()).not.toContain('Assessment incomplete');
    expect(summaryText()).not.toContain('Not assessed');
  });
});

describe('Dependencies licence and VEX evidence', () => {
  it('names the VEX storage file and setting', async () => {
    fetchMock.mockResolvedValue(json(200, scanned()));
    render();
    await until(() => expect(phase()).toBe('results'));
    expect(text()).toContain('sharpit-vex.cdx.json');
    expect(text()).toContain('SHARPIT_VULNERABILITIES_VEX_FILE');
  });

  it('shows the licence disclaimer and counts dependencies in every category', async () => {
    const r = scanned();
    r.dependencies[0]!.license = { entries: [{ value: 'MIT', spdxId: 'MIT', category: 'PERMISSIVE', source: 'License-Expression' }], incomplete: false };
    fetchMock.mockResolvedValue(json(200, r));
    render();
    await until(() => expect(phase()).toBe('results'));
    expect(text()).toContain('Categories are informational, not legal advice.');
    expect(text()).toContain('Permissive');
    expect(text()).toContain('Other / unknown');
    expect(target.querySelector('dl')?.textContent).toMatch(/Permissive\s*1/);
  });

  it('provides source details for installed licence metadata fields', async () => {
    const r = scanned();
    r.dependencies[0]!.license = { entries: [
      { value: 'MIT', spdxId: 'MIT', category: 'PERMISSIVE', source: 'License-Expression' },
      { value: 'Apache', spdxId: 'Apache-2.0', category: 'PERMISSIVE', source: 'License' },
      { value: 'Classifier', spdxId: null, category: 'OTHER_UNKNOWN', source: 'License ::' },
    ], incomplete: false };
    fetchMock.mockResolvedValue(json(200, r));
    render();
    await until(() => expect(phase()).toBe('results'));
    expect([...target.querySelectorAll('[title]')].map((el) => el.getAttribute('title')).join(' ')).toContain('License-Expression');
    expect([...target.querySelectorAll('[title]')].map((el) => el.getAttribute('title')).join(' ')).toContain('License ::');
  });

  it('filters dependencies by license text and reports the filtered count', async () => {
    const r = scanned();
    r.dependencies.push({ packageName: 'other', version: '1', vulnerabilityCount: 0, highestSeverity: 'NONE', vulnerabilities: [], license: { entries: [{ value: 'MIT', spdxId: 'MIT', category: 'PERMISSIVE', source: 'License' }], incomplete: false } });
    r.total = 2;
    fetchMock.mockResolvedValue(json(200, r));
    render();
    await until(() => expect(phase()).toBe('results'));
    const filter = target.querySelector<HTMLInputElement>('input[aria-label="Filter runtime dependencies"]')!;
    expect(filter).not.toBeNull();
    filter.value = 'jinja'; filter.dispatchEvent(new Event('input', { bubbles: true }));
    await until(() => expect(text()).toContain('1 of 2 dependencies'));
    expect(text()).not.toContain('other1');
  });

  it('reports a completed clean dependency as assessed beside a vulnerable package', async () => {
    const r = scanned();
    const clean = {
      packageName: 'clean-package', version: '2.0', vulnerabilityCount: 0, highestSeverity: 'NONE', vulnerabilities: [],
      assessment: { queryComplete: true, detailAssessmentComplete: true, unassessedAdvisoryIds: [], unassessedAdvisoryCount: 0 },
    };
    r.dependencies.push(clean);
    r.total = 2;
    r.scan.packagesScanned = 2;
    fetchMock.mockResolvedValue(json(200, r));
    render();
    await until(() => expect(phase()).toBe('results'));
    const row = [...target.querySelectorAll('tbody tr')].find((tr) => tr.textContent?.includes('clean-package'));
    expect(row?.textContent).toContain('None found in the assessed evidence');
  });

  it('keeps a package with missing severity unassessed', async () => {
    const r = scanned(true);
    delete (r.dependencies[0] as Partial<typeof r.dependencies[number]>).highestSeverity;
    fetchMock.mockResolvedValue(json(200, r));
    render();
    await until(() => expect(phase()).toBe('results'));
    const inventoryTable = target.querySelectorAll('table').item(target.querySelectorAll('table').length - 1);
    const row = inventoryTable.querySelector('tbody tr');
    expect(row?.textContent).toContain('Not assessed');
  });

  it('shows licence evidence and filters packages by licence category', async () => {
    const r = scanned();
    r.dependencies[0]!.license = {
      entries: [{ value: 'MIT', spdxId: 'MIT', category: 'PERMISSIVE', source: 'License-Expression' }],
      incomplete: false,
    };
    r.dependencies.push({
      packageName: 'other', version: '1.0', vulnerabilityCount: 0, highestSeverity: 'NONE', vulnerabilities: [],
      license: { entries: [{ value: 'GNU GPLv3', spdxId: 'GPL-3.0-only', category: 'STRONG_COPYLEFT', source: 'License' }], incomplete: false },
    });
    fetchMock.mockResolvedValue(json(200, r));
    render();
    await until(() => expect(phase()).toBe('results'));

    expect(text()).toContain('MIT');
    expect(text()).toContain('Permissive');
    const filter = target.querySelector<HTMLSelectElement>('select[aria-label="Filter by licence category"]')!;
    filter.value = 'STRONG_COPYLEFT';
    filter.dispatchEvent(new Event('change', { bubbles: true }));
    await until(() => expect(text()).toContain('other'));
    expect(target.querySelectorAll('table').item(target.querySelectorAll('table').length - 1)?.textContent).not.toContain('jinja2');
  });

  it('keeps missing licence and incomplete scan evidence unknown', async () => {
    const r = scanned(true);
    r.scan.status = 'PARTIAL';
    r.dependencies[0]!.assessment = { queryComplete: false, detailAssessmentComplete: false, unassessedAdvisoryIds: [], unassessedAdvisoryCount: 0 };
    r.dependencies[0]!.license = { entries: [], incomplete: true };
    fetchMock.mockResolvedValue(json(200, r));
    render();
    await until(() => expect(phase()).toBe('results'));
    expect(text()).toContain('Unknown');
    expect(text()).toContain('Evidence incomplete');
    expect(text()).not.toContain('PERMISSIVE');
    expect(text()).not.toContain('No known vulnerabilities');
  });

  it('writes triage only after an explicit save and preserves the server reason on failure', async () => {
    const r = scanned();
    r.dependencies[0]!.license = { entries: [], incomplete: false };
    r.dependencies[0]!.vulnerabilities[0]!.triage = { state: 'CONFIRMED', vexState: 'exploitable', justification: null };
    fetchMock.mockImplementation(async (_input, init) => {
      if (init?.method === 'POST') return json(400, { error: 'A valid vulnerability triage state is required.' });
      return json(200, r);
    });
    render();
    await until(() => expect(phase()).toBe('results'));
    expect(fetchMock.mock.calls.filter(([, init]) => ['POST', 'DELETE'].includes(init?.method ?? ''))).toHaveLength(0);
    expect([...target.querySelectorAll('button')].some((b) => /triage/i.test(b.textContent ?? ''))).toBe(true);
    button(/triage/i).click();
    await until(() => expect(target.querySelector('form[aria-label="Vulnerability triage"]')).not.toBeNull());
    const decision = target.querySelector<HTMLSelectElement>('form select')!;
    decision.value = 'ACCEPTED_RISK';
    decision.dispatchEvent(new Event('change', { bubbles: true }));
    button(/Save decision/).click();
    await until(() => expect(target.querySelector('[role="alert"]')?.textContent).toContain('Unable to save triage: A valid vulnerability triage state is required.'));
    expect(target.querySelector<HTMLSelectElement>('form select')!.value).toBe('ACCEPTED_RISK');
    expect(target.querySelector('tbody .tag')?.textContent).toBe('Confirmed');
    const [saveUrl, saveRequest] = fetchMock.mock.calls.find(([, init]) => init?.method === 'POST')!;
    expect(saveUrl).toBe('api/vulnerabilities/triage');
    expect(JSON.parse(String(saveRequest?.body))).toEqual({
      key: 'GHSA-h5c8-rqwp-cp95::pypi:jinja2', state: 'ACCEPTED_RISK', justification: null,
    });
    expect(fetchMock.mock.calls.filter(([, init]) => init?.method === 'DELETE')).toHaveLength(0);
  });

  it('lists packages whose name and version concatenate to the same text', async () => {
    const r = scanned();
    const clean = (packageName: string, version: string) => ({ ...r.dependencies[0]!, packageName, version, vulnerabilityCount: 0, highestSeverity: 'NONE', vulnerabilities: [] });
    r.dependencies = [clean('jinja2', '1'), clean('jinja', '21')];
    r.total = 2;
    r.scan.vulnerabilitiesFound = 0;
    fetchMock.mockResolvedValue(json(200, r));
    render();
    await until(() => expect(text()).toContain('2 of 2 dependencies'));
  });

  it('keeps the announcement region in the page before there is anything to announce', async () => {
    fetchMock.mockResolvedValue(json(200, scanned()));
    render();
    await until(() => expect(phase()).toBe('results'));
    expect(target.querySelector('p.visually-hidden[aria-live="polite"]')?.textContent).toBe('');
  });

  it('labels dismissed triage without exposing the raw enum', async () => {
    const r = scanned();
    r.dependencies[0]!.vulnerabilities[0]!.triage = { state: 'DISMISSED', vexState: null, justification: null };
    fetchMock.mockResolvedValue(json(200, r));
    render();
    await until(() => expect(phase()).toBe('results'));
    expect(text()).toContain('Dismissed');
    expect(text()).not.toContain('DISMISSED');
  });

  it('focuses the decision select and closes on a second trigger press', async () => {
    const r = scanned();
    fetchMock.mockResolvedValue(json(200, r));
    render();
    await until(() => expect(phase()).toBe('results'));
    const edit = button(/triage/i);
    edit.click();
    await until(() => expect(document.activeElement?.tagName).toBe('SELECT'));
    edit.click();
    await until(() => expect(target.querySelector('form[aria-label="Vulnerability triage"]')).toBeNull());
    expect(document.activeElement).toBe(edit);
  });

  it('returns focus to the triage button after a saved decision', async () => {
    fetchMock.mockImplementation(async (_url: unknown, init?: RequestInit) =>
      init?.method === 'POST' ? new Response(null, { status: 204 }) : json(200, scanned()),
    );
    render();
    await until(() => expect(phase()).toBe('results'));
    const edit = button(/triage/i);
    edit.click();
    await until(() => expect(target.querySelector('form select')).not.toBeNull());
    const decision = target.querySelector<HTMLSelectElement>('form select')!;
    decision.value = 'CONFIRMED';
    decision.dispatchEvent(new Event('change', { bubbles: true }));
    await until(() => expect(button(/save/i).disabled).toBe(false));
    button(/save/i).click();
    await until(() => expect(target.querySelector('form[aria-label="Vulnerability triage"]')).toBeNull());
    await until(() => expect(document.activeElement).toBe(edit));
  });

  it('renders justification labels with their submitted values', async () => {
    const r = scanned();
    fetchMock.mockResolvedValue(json(200, r));
    render();
    await until(() => expect(phase()).toBe('results'));
    button(/triage/i).click();
    await until(() => expect(target.querySelector('form select')).not.toBeNull());
    const decision = target.querySelector<HTMLSelectElement>('form select')!;
    decision.value = 'NOT_AFFECTED'; decision.dispatchEvent(new Event('change', { bubbles: true }));
    await until(() => expect([...target.querySelectorAll('option')].some((option) => option.textContent === 'Code not present (code_not_present)')).toBe(true));
  });

  it('sorts dismissed findings last, then by severity and advisory id', async () => {
    const r = scanned();
    const dep = r.dependencies[0]!;
    dep.vulnerabilities.push(
      { ...dep.vulnerabilities[0]!, id: 'B-ADVISORY', severity: 'CRITICAL' },
      { ...dep.vulnerabilities[0]!, id: 'A-ADVISORY', severity: 'CRITICAL', dismissed: true },
      { ...dep.vulnerabilities[0]!, id: 'A-CRITICAL', severity: 'CRITICAL' },
    );
    fetchMock.mockResolvedValue(json(200, r));
    render();
    await until(() => expect(phase()).toBe('results'));
    const ids = [...target.querySelectorAll('table tbody tr td:nth-child(2) a')].map((a) => a.textContent);
    expect(ids).toEqual(['A-CRITICAL', 'B-ADVISORY', 'GHSA-h5c8-rqwp-cp95', 'A-ADVISORY']);
  });

  it('keeps same-advisory versions as distinct rows with only one editor open', async () => {
    const r = scanned();
    r.dependencies.push({ ...structuredClone(r.dependencies[0]!), version: '3.0.0' });
    r.total = 2;
    fetchMock.mockResolvedValue(json(200, r));
    render();
    await until(() => expect(phase()).toBe('results'));
    const triageButtons = [...target.querySelectorAll('button')].filter((b) => /triage/i.test(b.textContent ?? ''));
    expect(triageButtons).toHaveLength(2);
    triageButtons[0]!.click();
    await until(() => expect(target.querySelectorAll('form[aria-label="Vulnerability triage"]')).toHaveLength(1));
  });

  it('leaves a missing scan timestamp null', async () => {
    const r = scanned();
    delete (r.scan as Partial<typeof r.scan>).scannedAt;
    fetchMock.mockResolvedValue(json(200, r));
    render();
    await until(() => expect(phase()).not.toBe('loading'));
    expect(text()).not.toContain('1970');
  });

  it('disables triage writes on read-only panels and explains VEX', async () => {
    const r = scanned();
    r.dependencies[0]!.vulnerabilities[0]!.triage = { state: 'CONFIRMED', vexState: 'exploitable', justification: null };
    fetchMock.mockResolvedValue(json(200, r));
    render({ ...panel, readOnly: true, readOnlyReason: 'Read-only panel' });
    await until(() => expect(phase()).toBe('results'));
    const edit = [...target.querySelectorAll('button')].find((b) => /triage/i.test(b.textContent ?? ''));
    expect(edit).toBeDefined();
    expect(edit!.disabled).toBe(true);
    expect(text()).toContain('VEX (Vulnerability Exploitability eXchange)');
    expect(fetchMock.mock.calls.filter(([, init]) => ['POST', 'DELETE'].includes(init?.method ?? ''))).toHaveLength(0);
  });

  it('clears saved triage only when Clear triage is pressed', async () => {
    const r = scanned();
    r.dependencies[0]!.vulnerabilities[0]!.triage = { state: 'CONFIRMED', vexState: 'exploitable', justification: null };
    fetchMock.mockImplementation(async (_input, init) => init?.method === 'DELETE'
      ? new Response(null, { status: 204 }) : json(200, r));
    render();
    await until(() => expect(phase()).toBe('results'));
    const edit = [...target.querySelectorAll('button')].find((b) => /Edit triage/.test(b.textContent ?? ''));
    expect(edit).toBeDefined();
    edit!.click();
    await until(() => expect(button(/Clear triage/)).toBeTruthy());
    expect(fetchMock.mock.calls.filter(([, init]) => init?.method === 'DELETE')).toHaveLength(0);
    button(/Clear triage/).click();
    await until(() => expect(fetchMock.mock.calls.filter(([, init]) => init?.method === 'DELETE')).toHaveLength(1));
    await until(() => expect(target.querySelector('[role="status"]')?.textContent).toBe('Triage cleared; the finding is active.'));
    expect(target.querySelector('[role="status"]')?.getAttribute('aria-live')).toBe('polite');
    const [url, init] = fetchMock.mock.calls.find(([, request]) => request?.method === 'DELETE')!;
    expect(url).toBe('api/vulnerabilities/triage');
    expect(JSON.parse(String(init?.body))).toEqual({ key: 'GHSA-h5c8-rqwp-cp95::pypi:jinja2' });
  });

  it('renders nullable and missing fields without treating the report as complete', async () => {
    const r = scanned(true);
    r.evidence = undefined;
    r.coverage = null;
    r.dependencies[0]!.license = null;
    fetchMock.mockResolvedValue(json(200, r));
    render();
    await until(() => expect(phase()).toBe('results'));
    expect(text()).toContain('Assessment incomplete');
    expect(text()).toContain('Unknown');
  });

  it('clears a legacy dismissed finding through Clear triage even without a triage payload', async () => {
    const legacyOnlyDismissed = scanned(true);
    delete legacyOnlyDismissed.dependencies[0]!.vulnerabilities[0]!.triage;
    fetchMock
      .mockResolvedValueOnce(json(200, legacyOnlyDismissed))
      .mockResolvedValueOnce(new Response(null, { status: 204 }))
      .mockResolvedValueOnce(json(200, scanned()));
    render();
    await until(() => expect(phase()).toBe('results'));
    expect(button(/^(Dismiss|Restore)$/)).toBeUndefined();
    expect(target.querySelector('tbody tr')?.classList.contains('dismissed')).toBe(true);
    expect(target.querySelector('tbody .tag')?.textContent).toBe('Dismissed');
    const edit = button(/^Edit triage$/);
    expect(edit).toBeTruthy();
    edit.click();
    await until(() => expect(button(/^Clear triage$/)).toBeTruthy());
    button(/^Clear triage$/).click();
    await until(() => expect(button(/^Triage$/)).toBeTruthy());
    const [url, init] = fetchMock.mock.calls.find(([, request]) => request?.method === 'DELETE')!;
    expect(url).toBe('api/vulnerabilities/triage');
    expect(JSON.parse(String(init?.body))).toEqual({ key: 'GHSA-h5c8-rqwp-cp95::pypi:jinja2' });
    expect(target.querySelector('tbody tr')?.classList.contains('dismissed')).toBe(false);
    expect(target.textContent).toContain('1 known vulnerability');
  });

  it('offers no Dismiss or Restore button alongside confirmed or suppressed triage decisions', async () => {
    const r = scanned();
    r.dependencies[0]!.vulnerabilities[0]!.triage = { state: 'CONFIRMED', vexState: 'exploitable', justification: null };
    r.dependencies[0]!.vulnerabilities.push({
      id: 'GHSA-fp', summary: 'False positive advisory', severity: 'MEDIUM', score: 5.0, cvssVersion: '3.1',
      aliases: [], references: [], fixedVersions: [], fixAvailable: false, dismissed: true,
      triage: { state: 'FALSE_POSITIVE', vexState: 'false_positive', justification: null },
    });
    fetchMock.mockResolvedValue(json(200, r));
    render();
    await until(() => expect(phase()).toBe('results'));
    expect(button(/^(Dismiss|Restore)$/)).toBeUndefined();
    const editButtons = [...target.querySelectorAll('tbody button')].map((b) => b.textContent?.trim());
    expect(editButtons).toEqual(['Edit triage', 'Edit triage']);
  });

  it('keeps missing advisory identifiers and fix evidence unknown', async () => {
    const r = scanned() as unknown as { dependencies: { vulnerabilities: { id: string | null; fixedVersions: string[] | null }[] }[] };
    r.dependencies[0]!.vulnerabilities[0]!.id = null;
    r.dependencies[0]!.vulnerabilities[0]!.fixedVersions = null;
    fetchMock.mockResolvedValue(json(200, r));
    render();
    await until(() => expect(phase()).toBe('results'));
    expect(text()).toContain('Advisory ID unavailable');
    expect(text()).toContain('Fix information unavailable');
    expect(text()).not.toContain('No known vulnerabilities');
    expect(target.querySelector('a[href="https://osv.dev/vulnerability/null"]')).toBeNull();
  });
});

describe('Dependencies with every advisory triaged', () => {
  it('reports no open vulnerabilities rather than an unassessed package', async () => {
    fetchMock.mockResolvedValue(json(200, scanned(true)));
    render();
    await until(() => expect(phase()).toBe('results'));
    const row = [...target.querySelectorAll('tbody tr')].find((tr) => tr.querySelector('td.mono')?.textContent === 'jinja2' && tr.textContent?.includes('Unknown'));
    expect(row?.textContent).toContain('No open vulnerabilities');
    expect(row?.textContent).not.toContain('Not assessed');
  });
});
