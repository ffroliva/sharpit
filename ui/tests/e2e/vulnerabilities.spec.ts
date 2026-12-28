// Spec §10 check 6: every vulnerabilities state. Never-scanned is the real server; the scan states are stubbed with
// page.route on top of the server's own report, so no scan ever reaches OSV.dev and the shapes stay the contract's.
import { expect, test, type Page, type Route } from '@playwright/test';
import { dataRows, openPanel } from './support';

type Triage = { state: string; vexState: string | null; justification: string | null };

type Assessment = {
  queryComplete: boolean;
  detailAssessmentComplete: boolean;
  unassessedAdvisoryIds: string[];
  unassessedAdvisoryCount: number;
};

type Report = {
  scanningEnabled: boolean;
  total: number;
  vulnerable: number;
  severityCounts: { severity: string; count: number }[];
  scan: Record<string, unknown>;
  coverage: Record<string, unknown>;
  evidence: { usable: boolean; coverageComplete: boolean; limitations: string[] };
  dependencies: {
    packageName: string;
    vulnerabilityCount: number;
    highestSeverity: string;
    vulnerabilities: unknown[];
    assessment: Assessment;
  }[];
};

const ADVISORY = 'GHSA-e2e0-0000-0001';

/** The server's never-scanned report turned into a finished scan with one HIGH finding on its first package. */
function scanned(base: Report, triage: Triage | null = null): Report {
  const report = structuredClone(base);
  const suppressed = triage !== null && triage.state !== 'CONFIRMED';
  for (const dependency of report.dependencies) {
    dependency.assessment = {
      queryComplete: true,
      detailAssessmentComplete: true,
      unassessedAdvisoryIds: [],
      unassessedAdvisoryCount: 0,
    };
  }
  const dep = report.dependencies[0]!;
  dep.vulnerabilities = [
    {
      id: ADVISORY,
      summary: 'Example advisory for the end-to-end run',
      details: null,
      severity: 'HIGH',
      score: 7.5,
      cvssVersion: '3.1',
      aliases: ['CVE-2099-0001'],
      references: [`https://osv.dev/vulnerability/${ADVISORY}`],
      fixedVersions: ['99.0.0'],
      fixAvailable: true,
      epssScore: null,
      epssPercentile: null,
      dismissed: suppressed,
      triage,
      advisorySymbols: [],
      advisorySymbolSource: 'NONE',
      runtimeReach: null,
    },
  ];
  dep.vulnerabilityCount = suppressed ? 0 : 1;
  dep.highestSeverity = suppressed ? 'NONE' : 'HIGH';
  report.vulnerable = suppressed ? 0 : 1;
  report.severityCounts = report.severityCounts.map((c) => ({ ...c, count: !suppressed && c.severity === 'HIGH' ? 1 : 0 }));
  report.scan = {
    ...report.scan,
    status: 'SCANNED',
    message: `Scanned ${report.total} packages with OSV.dev.`,
    scannedAt: Date.now(),
    packagesScanned: report.total,
    packagesSkipped: 0,
    vulnerabilitiesFound: suppressed ? 0 : 1,
  };
  report.evidence = { usable: true, coverageComplete: true, limitations: [] };
  return report;
}

/** Serve `GET api/vulnerabilities` as `make(serverReport)`; returns the server's own report. */
async function stubReport(page: Page, make: (base: Report) => Report): Promise<void> {
  await page.route('**/api/vulnerabilities', async (route) => {
    const response = await route.fetch();
    await route.fulfill({ response, json: make((await response.json()) as Report) });
  });
}

async function serverReport(page: Page): Promise<Report> {
  return (await (await page.request.get('api/vulnerabilities')).json()) as Report;
}

const panel = (page: Page) => page.locator('main .panel');
const scanButton = (page: Page) => page.getByRole('button', { name: /^Scan/ });

test.describe('§10.6 vulnerabilities states', () => {
  test('never scanned (the real server): the inventory and a Scan button, nothing sent', async ({ page }) => {
    const posts: string[] = [];
    page.on('request', (r) => r.method() === 'POST' && posts.push(r.url()));
    await openPanel(page, 'vulnerabilities');
    await expect(panel(page)).toHaveAttribute('data-phase', 'never-scanned');
    await expect(page.locator('main')).toContainText('Not scanned yet');
    await expect(page.locator('main')).toContainText('Nothing leaves this machine until you press Scan.');
    const total = (await serverReport(page)).total;
    await expect(dataRows(page)).toHaveCount(total);
    await expect(scanButton(page)).toHaveText('Scan with OSV.dev');
    await expect(scanButton(page)).toBeEnabled();
    expect(posts).toEqual([]);
  });

  test('scanning, then results', async ({ page }) => {
    const base = await serverReport(page);
    let release!: () => void;
    const held = new Promise<void>((resolve) => (release = resolve));
    await page.route('**/api/vulnerabilities/scan', async (route: Route) => {
      await held;
      await route.fulfill({ json: scanned(base, null) });
    });
    await openPanel(page, 'vulnerabilities');
    await scanButton(page).click();
    await expect(panel(page)).toHaveAttribute('data-phase', 'scanning');
    await expect(scanButton(page)).toHaveText('Scanning…');
    await expect(scanButton(page)).toBeDisabled();
    await expect(page.locator('main')).toContainText(`Scanning ${base.total} packages with OSV.dev`);
    release();
    await expect(panel(page)).toHaveAttribute('data-phase', 'results');
    await expect(page.locator('main')).toContainText(`1 of ${base.total} packages have 1 known vulnerability`);
    await expect(page.locator('main tbody tr', { hasText: ADVISORY })).toContainText('HIGH');
    await expect(scanButton(page)).toHaveText('Scan again with OSV.dev');
    await expect(scanButton(page)).toBeFocused(); // the browser took the focus while the button was disabled
  });

  /** The server's answer to a scan while `activeOperation` holds the lock that every scan shares. */
  const busyWith = (activeOperation: string) => ({
    error: 'sharpit action already in progress',
    operation: 'vulnerabilities-scan',
    activeOperation,
    message: `Operation 'vulnerabilities-scan' cannot start while '${activeOperation}' is in progress.`,
  });

  test('settings changed under an open page: the new text first, the scan after a second press', async ({ page }) => {
    const base = await serverReport(page);
    const posts: string[] = [];
    await page.route('**/api/vulnerabilities/scan', (route) => {
      posts.push(route.request().url());
      return route.fulfill({ json: scanned(base) });
    });
    await openPanel(page, 'vulnerabilities');
    await expect(panel(page)).toHaveAttribute('data-phase', 'never-scanned');
    const message = 'A scan uploads the package list to dt.test.';
    await stubReport(page, (report) => ({ ...report, scan: { ...report.scan, scanner: 'OWASP Dependency-Track', message } }));
    await scanButton(page).dblclick();
    await expect(page.locator('main')).toContainText('No scan was started');
    await expect(page.locator('main')).toContainText(message);
    await expect(scanButton(page)).toHaveText('Scan with OWASP Dependency-Track');
    expect(posts).toEqual([]);
    await scanButton(page).click();
    await expect(panel(page)).toHaveAttribute('data-phase', 'results');
    expect(posts).toHaveLength(1);
  });

  test('a scan that another tab started: its result appears without a reload', async ({ page }) => {
    const busy = busyWith('vulnerabilities-scan');
    await page.route('**/api/vulnerabilities/scan', (route) => route.fulfill({ status: 409, json: busy }));
    await openPanel(page, 'vulnerabilities');
    await scanButton(page).click();
    await expect(page.locator('main')).toContainText('Another scan is already running.');
    await expect(panel(page)).toHaveAttribute('data-phase', 'scanning');
    await stubReport(page, (base) => scanned(base));
    await expect(panel(page)).toHaveAttribute('data-phase', 'results');
    await expect(page.locator('main tbody tr', { hasText: ADVISORY })).toContainText('HIGH');
  });

  test('busy: a 409 shows the server text and keeps the inventory', async ({ page }) => {
    const busy = busyWith('architecture-scan');
    await page.route('**/api/vulnerabilities/scan', (route) => route.fulfill({ status: 409, json: busy }));
    await openPanel(page, 'vulnerabilities');
    await scanButton(page).click();
    await expect(panel(page).locator('header').getByRole('status')).toHaveText(busy.message);
    await expect(panel(page)).toHaveAttribute('data-phase', 'never-scanned');
  });

  test('failed: an OSV error report shows the reason and Scan again', async ({ page }) => {
    const base = await serverReport(page);
    const failed = {
      ...base,
      scan: { ...base.scan, status: 'ERROR', message: 'OSV scan failed: connection refused', scannedAt: Date.now() },
    };
    await page.route('**/api/vulnerabilities/scan', (route) => route.fulfill({ json: failed }));
    await openPanel(page, 'vulnerabilities');
    await scanButton(page).click();
    await expect(panel(page)).toHaveAttribute('data-phase', 'failed');
    await expect(page.getByRole('alert')).toContainText('Scan failed');
    await expect(page.getByRole('alert')).toContainText('OSV scan failed: connection refused');
    await expect(scanButton(page)).toHaveText('Scan again with OSV.dev');
  });

  test('results, triaged, cleared', async ({ page }) => {
    let triage: Triage | null = null;
    const calls: { method: string; body: Record<string, unknown> }[] = [];
    await stubReport(page, (base) => scanned(base, triage));
    await page.route('**/api/vulnerabilities/triage', async (route) => {
      const body = route.request().postDataJSON() as Record<string, unknown>;
      calls.push({ method: route.request().method(), body });
      if (route.request().method() === 'POST') {
        const state = String(body.state);
        triage = {
          state,
          vexState: state === 'FALSE_POSITIVE' ? 'false_positive' : state === 'NOT_AFFECTED' ? 'not_affected' : 'exploitable',
          justification: typeof body.justification === 'string' ? body.justification : null,
        };
      } else {
        triage = null;
      }
      await route.fulfill({ status: 204 });
    });
    await openPanel(page, 'vulnerabilities');
    await expect(panel(page)).toHaveAttribute('data-phase', 'results');
    const row = page.locator('main tbody tr', { hasText: ADVISORY });
    await expect(row.getByRole('button', { name: /^(Dismiss|Restore)\b/ })).toHaveCount(0);

    await row.getByRole('button', { name: new RegExp(`^Triage ${ADVISORY} in `) }).click();
    const form = page.getByRole('form', { name: 'Vulnerability triage' });
    await form.getByLabel('Decision').selectOption('FALSE_POSITIVE');
    await form.getByRole('button', { name: 'Save decision' }).click();

    await expect(row).toHaveClass(/dismissed/);
    await expect(row.locator('.tag', { hasText: 'False positive' })).toBeVisible();
    await expect(row.getByRole('button', { name: /^(Dismiss|Restore)\b/ })).toHaveCount(0);
    const pkg = (await serverReport(page)).dependencies[0]!.packageName;
    expect(calls).toEqual([
      { method: 'POST', body: { key: `${ADVISORY}::pypi:${pkg}`, state: 'FALSE_POSITIVE', justification: null } },
    ]);
    await expect(page.locator('main')).toContainText('No open vulnerabilities');

    await row.getByRole('button', { name: new RegExp(`^Edit triage ${ADVISORY} in `) }).click();
    await page.getByRole('form', { name: 'Vulnerability triage' }).getByRole('button', { name: 'Clear triage' }).click();
    await expect(row).not.toHaveClass(/dismissed/);
    await expect(page.locator('main')).toContainText('have 1 known vulnerability');
    expect(calls).toEqual([
      { method: 'POST', body: { key: `${ADVISORY}::pypi:${pkg}`, state: 'FALSE_POSITIVE', justification: null } },
      { method: 'DELETE', body: { key: `${ADVISORY}::pypi:${pkg}` } },
    ]);
  });

  test('legacy dismissed finding is restored through Clear triage', async ({ page }) => {
    let triage: Triage | null = { state: 'DISMISSED', vexState: null, justification: null };
    const calls: { method: string; body: Record<string, unknown> }[] = [];
    await stubReport(page, (base) => scanned(base, triage));
    await page.route('**/api/vulnerabilities/triage', async (route) => {
      const body = route.request().postDataJSON() as Record<string, unknown>;
      calls.push({ method: route.request().method(), body });
      triage = null;
      await route.fulfill({ status: 204 });
    });
    await openPanel(page, 'vulnerabilities');
    await expect(panel(page)).toHaveAttribute('data-phase', 'results');
    const row = page.locator('main tbody tr', { hasText: ADVISORY });
    await expect(row).toHaveClass(/dismissed/);
    await expect(row.locator('.tag', { hasText: 'Dismissed' })).toBeVisible();
    await expect(row.getByRole('button', { name: /^(Dismiss|Restore)\b/ })).toHaveCount(0);
    await expect(page.locator('main')).toContainText('No open vulnerabilities');

    await row.getByRole('button', { name: new RegExp(`^Edit triage ${ADVISORY} in `) }).click();
    await page.getByRole('form', { name: 'Vulnerability triage' }).getByRole('button', { name: 'Clear triage' }).click();
    await expect(row).not.toHaveClass(/dismissed/);
    await expect(page.locator('main')).toContainText('have 1 known vulnerability');
    const pkg = (await serverReport(page)).dependencies[0]!.packageName;
    expect(calls).toEqual([{ method: 'DELETE', body: { key: `${ADVISORY}::pypi:${pkg}` } }]);
  });
});
