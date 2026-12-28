import { expect, type Page } from '@playwright/test';
import oracle from '../../../tests/fixtures/oracle/page_answers.json' with { type: 'json' };

/** The server's token (playwright.config.ts sets SHARPIT_AUTHENTICATION_TOKEN to it). */
export const TOKEN = 'e2e-token';

/** The example app's registry, in rail order: the groups of src/lib/nav.ts (spec 13.1), then the rail's "Other". */
export const PANELS = [
  { id: 'overview', title: 'Scorecard' }, // BootUI 2.2.0 renamed the panel; its id stays overview
  { id: 'activity', title: 'Live Activity' },
  { id: 'health', title: 'Health' },
  { id: 'threads', title: 'Threads' },
  { id: 'startup', title: 'Startup Timeline' },
  { id: 'scheduled', title: 'Scheduled Tasks' },
  { id: 'metrics', title: 'Metrics' },
  { id: 'log-tail', title: 'Log Tail' },
  { id: 'exceptions', title: 'Exceptions' },
  { id: 'http-exchanges', title: 'HTTP Exchanges' },
  { id: 'http-probe', title: 'HTTP Probe' },
  { id: 'traces', title: 'Traces' }, // 0.4.0; unavailable here unless the OpenTelemetry SDK is imported
  { id: 'security-logs', title: 'Security Logs' },
  { id: 'sql-trace', title: 'SQL Trace' }, // unavailable here: the example app does not import SQLAlchemy
  { id: 'database-connection-pools', title: 'Connection Pools' },
  { id: 'alembic', title: 'Alembic' },
  { id: 'data', title: 'Data' }, // 0.4.0
  { id: 'transactions', title: 'Transactions' },
  { id: 'postgresql', title: 'PostgreSQL' }, // 0.4.0; unavailable without a PostgreSQL engine
  { id: 'mysql', title: 'MySQL' },
  { id: 'oracle', title: 'Oracle' },
  { id: 'database-advisor', title: 'Database Advisor' },
  { id: 'sqlalchemy-statistics', title: 'SQLAlchemy Statistics' }, // 0.4.0
  { id: 'config', title: 'Configuration' },
  { id: 'mappings', title: 'Mappings' },
  { id: 'loggers', title: 'Loggers' },
  { id: 'beans', title: 'Providers' }, // the UI's label; the registry still says Beans
  { id: 'mcp-server', title: 'MCP Server' },
  { id: 'cli', title: 'CLI' },
  { id: 'rest-api', title: 'REST API' },
  { id: 'vulnerabilities', title: 'Dependencies' },
  { id: 'pentesting', title: 'Pentesting' },
  { id: 'runtime-insights', title: 'Runtime Insights' },
  { id: 'security', title: 'Security' },
  { id: 'architecture', title: 'Architecture' },
  { id: 'fastapi-security', title: 'FastAPI Security' },
  { id: 'fastapi', title: 'FastAPI' },
  { id: 'live-memory', title: 'Live Memory' },
  { id: 'profile-diff', title: 'Profile Diff' },
  { id: 'ai', title: 'AI Framework' },
  { id: 'java-agent', title: 'Java Agent' },
  { id: 'code-inventory', title: 'Code Inventory' },
  { id: 'code-paths', title: 'Code Paths' },
  { id: 'side-effects', title: 'Side Effects' },
  { id: 'email', title: 'Email' },
] as const;

/** The rail's link of a panel: Dependencies goes by BootUI's route name. */
export const railHref = (id: string) => `#/${id === 'vulnerabilities' ? 'dependencies' : id}`;

/** Open a panel by its hash route and wait until its data has rendered. */
export async function openPanel(page: Page, id: string, q = ''): Promise<void> {
  await page.goto(`./#/${id}${q ? `?q=${encodeURIComponent(q)}` : ''}`);
  // A change of hash keeps the document, and the panel it showed is settled too until the route has changed.
  await expect(page.locator(`nav.rail a[href="${railHref(id)}"]`)).toHaveAttribute('aria-current', 'page');
  await settled(page);
}

/** The Oracle panel with a recorded report. No sample application has an Oracle Database, so the panel is made available. */
export async function openOracle(page: Page): Promise<void> {
  await page.route('**/api/panels', async (route) => {
    const response = await route.fetch();
    const { panels, ...rest } = (await response.json()) as { panels: { id: string }[] };
    await route.fulfill({ response, json: { ...rest, panels: panels.map((p) => (p.id === 'oracle' ? oracle.panel : p)) } });
  });
  await page.route('**/api/oracle', (route) => route.fulfill({ json: oracle.read }));
  await openPanel(page, 'oracle');
  await page.reload(); // the panels are read once per page
  await expect(page.getByRole('region', { name: 'orders sessions' })).toBeVisible();
  await settled(page);
}

/** No skeleton rows, no busy region, no loading phase (a disabled panel shows its unavailable page instead). */
export async function settled(page: Page): Promise<void> {
  await expect(page.locator('main h1, main .empty .lead').first()).toBeVisible();
  await expect(page.locator('main .skeleton')).toHaveCount(0);
  await expect(page.locator('main [aria-busy="true"]')).toHaveCount(0);
  await expect(page.locator('main [data-phase="loading"]')).toHaveCount(0);
  await expect(page.locator('main', { hasText: 'Loading the dependency graph' })).toHaveCount(0);
}

/** Rows of the main data table (group header rows excluded); also used inside the page, hence the plain CSS. */
export const DATA_ROWS = 'main table tbody tr:not(.group):not(.skeleton)';
export const dataRows = (page: Page) => page.locator(DATA_ROWS);

/** The reasons the e2e server's registry gives (playwright.config.ts flags; strings from engine/panels.py). */
export const REASONS = {
  readOnly: 'Panel is read-only via SHARPIT_PANELS_MCP_SERVER_READ_ONLY=true', // read_only_reason('mcp-server', False)
  disabled: 'Panel is disabled via SHARPIT_PANELS_CLI_ENABLED=false', // disabled_reason('cli'), mirrored by App.svelte
};

/** Escape every regex metacharacter (.*+?^${}()|[]\ and /) for safe interpolation into a RegExp. */
export function escapeRegex(value: string): string {
  return value.replace(/[.*+?^${}()|[\]\\/]/g, '\\$&');
}
