// @vitest-environment jsdom
import { expect, it } from 'vitest';
import RestApi from '../../src/views/RestApi.svelte';
import { harness, json, panel, readOnly, until } from './support';

const SEVERITIES = ['CRITICAL', 'HIGH', 'MEDIUM', 'LOW', 'INFO'];
const rule = (id: string, severity: string, dismissed: boolean) => ({
  id, name: `${id} name`, category: 'Naming', severity, description: `${id} description`, status: 'FAILED',
  violationCount: 1, sampleViolations: ['GET /getOwners'], recommendation: 'Use nouns', learnMoreUrl: null, dismissed,
});
const report = (status: string, dismissed = false) => ({
  localOnly: true, disclaimer: 'Heuristic rules.', basePackages: [], controllersAnalyzed: 1, handlersAnalyzed: 3,
  rulesEvaluated: 20, violationsFound: dismissed ? 0 : 1,
  severityCounts: SEVERITIES.map((severity) => ({ severity, count: severity === 'HIGH' && !dismissed && status === 'SCANNED' ? 1 : 0 })),
  scan: { analyzer: 'sharpit rest-api', status, message: status === 'NOT_SCANNED' ? 'REST API rules have not run yet.' : 'done', scannedAt: status === 'NOT_SCANNED' ? null : 1_761_811_200_000 },
  results: status === 'NOT_SCANNED' ? [] : [rule('RAPI-NAME-001', 'HIGH', dismissed)],
  evidence: { usable: status !== 'NOT_SCANNED', coverageComplete: true, limitations: [] },
  violationDetails: { scanId: 'scan1', total: 1, retained: 1, retentionLimit: 10000, truncated: false },
});
const h = harness();
const button = (name: RegExp) => [...h.target.querySelectorAll('button')].find((b) => name.test(b.getAttribute('aria-label') ?? b.textContent ?? ''))!;
const text = () => h.text().replace(/\s+/g, ' ');
const score = () => h.target.querySelector('[data-score]')?.getAttribute('data-score');

it('before the first scan: "Not scanned yet" and nothing is scanned on open', async () => {
  h.route((url) => (url === 'api/rest-api' ? json(200, report('NOT_SCANNED')) : undefined));
  h.mount(RestApi, { panel: panel('rest-api') });
  await until(() => expect(text()).toContain('Not scanned yet'));
  expect(h.calls('POST')).toEqual([]);
  expect(button(/^(Scan|Run REST API checks)/).disabled).toBe(false);
});

it('shows the exposure inventory without reconstructing endpoint paths', async () => {
  const masked = '/api/users/{id}/••••';
  h.route((url) => url === 'api/rest-api' ? json(200, {
    ...report('SCANNED'),
    exposure: {
      status: 'PARTIAL', source: 'DECLARED', message: 'Authentication is unknown for some endpoints.',
      undocumentedCount: 1, unauthenticatedMutationCount: 0, unclassifiedRoutes: 1, truncated: false,
      endpoints: [
        { method: 'GET', path: masked, documentation: 'DOCUMENTED', authentication: 'UNKNOWN', undocumented: false, unauthenticatedMutation: false },
        { method: 'POST', path: '/api/admin', documentation: 'UNDOCUMENTED', authentication: 'RESTRICTED', undocumented: true, unauthenticatedMutation: false },
      ],
    },
  }) : undefined);
  h.mount(RestApi, { panel: panel('rest-api') });
  await until(() => expect(text()).toContain('API exposure inventory'));
  expect(text()).toContain('Partial');
  expect(text()).toContain('Declared application routes');
  expect(text()).toContain(masked);
  expect(text()).toContain('Unknown');
  expect(h.target.querySelector(`a[href*="${encodeURIComponent(masked)}"]`)).toBeNull();
  expect(h.target.querySelectorAll('a[href^="http"]')).toHaveLength(0);
  expect(text().indexOf('API exposure inventory')).toBeLessThan(text().indexOf('RAPI-NAME-001'));
  const filter = h.target.querySelector<HTMLSelectElement>('select[aria-label="Filter API exposure endpoints"]')!;
  filter.value = 'unknown';
  filter.dispatchEvent(new Event('change', { bubbles: true }));
  await until(() => expect(h.target.querySelector('[aria-label="API exposure endpoints"]')?.textContent).toContain(masked));
  expect(h.target.querySelector('[aria-label="API exposure endpoints"]')?.textContent).not.toContain('/api/admin');
});

it('does not present unavailable exposure evidence as a clean inventory', async () => {
  h.route((url) => url === 'api/rest-api' ? json(200, {
    ...report('SCANNED'), exposure: {
      status: 'UNAVAILABLE', source: 'UNKNOWN', message: 'Application route mappings are not available.',
      undocumentedCount: null, unauthenticatedMutationCount: null, unclassifiedRoutes: null, truncated: null, endpoints: null,
    },
  }) : undefined);
  h.mount(RestApi, { panel: panel('rest-api') });
  await until(() => expect(text()).toContain('Application route mappings are not available.'));
  expect(text()).toContain('Unavailable');
  expect(text()).not.toContain('0 undocumented');
  expect(text()).not.toContain('No application endpoints were identified.');
});

it('labels a missing exposure DTO as unavailable', async () => {
  h.route((url) => url === 'api/rest-api' ? json(200, { ...report('SCANNED'), exposure: null }) : undefined);
  h.mount(RestApi, { panel: panel('rest-api') });
  await until(() => expect(text()).toContain('Exposure evidence is unavailable.'));
  expect(text()).toContain('Unknown');
  expect(text()).not.toContain('No application endpoints were identified.');
});

it('does not call missing endpoint rows an empty inventory', async () => {
  h.route((url) => url === 'api/rest-api' ? json(200, { ...report('SCANNED'), exposure: {
    status: 'AVAILABLE', source: 'DECLARED', message: '', undocumentedCount: null,
    unauthenticatedMutationCount: null, unclassifiedRoutes: null, truncated: null, endpoints: null,
  } }) : undefined);
  h.mount(RestApi, { panel: panel('rest-api') });
  await until(() => expect(text()).toContain('Endpoint evidence is unavailable.'));
  expect(text()).not.toContain('No application endpoints were identified.');
});

it('does not call an empty partial inventory a complete route set', async () => {
  h.route((url) => url === 'api/rest-api' ? json(200, { ...report('SCANNED'), exposure: {
    status: 'PARTIAL', source: 'DECLARED', message: 'Some route evidence is unknown.', undocumentedCount: 0,
    unauthenticatedMutationCount: 0, unclassifiedRoutes: 1, truncated: false, endpoints: [],
  } }) : undefined);
  h.mount(RestApi, { panel: panel('rest-api') });
  await until(() => expect(text()).toContain('No endpoint rows are available in the partial evidence.'));
  expect(text()).not.toContain('No application endpoints were identified.');
});

it('Scan posts rest-api/scan and shows the findings with the score', async () => {
  h.route((url, init) => {
    if (url === 'api/rest-api') return json(200, report('NOT_SCANNED'));
    if (url === 'api/rest-api/scan' && init?.method === 'POST') return json(200, report('SCANNED'));
    return undefined;
  });
  h.mount(RestApi, { panel: panel('rest-api') });
  await until(() => expect(text()).toContain('Not scanned yet'));
  button(/^(Scan|Run REST API checks)/).click();
  await until(() => expect(text()).toContain('RAPI-NAME-001'));
  expect(score()).toBe('90');
});

// ported: RestApi.vue:294 (`v-if="panel.dismissedResults.length > 0"`)
it('dismiss and restore go through dismissed-rules and the reloaded report changes the score', async () => {
  let dismissed = false;
  h.route((url, init) => {
    if (url === 'api/rest-api') return json(200, report('SCANNED', dismissed));
    if (url === 'api/dismissed-rules/RAPI-NAME-001') {
      dismissed = init?.method === 'POST';
      return json(200, { dismissed: dismissed ? ['RAPI-NAME-001'] : [] });
    }
    return undefined;
  });
  h.mount(RestApi, { panel: panel('rest-api') });
  await until(() => expect(score()).toBe('90'));
  button(/^Dismiss RAPI-NAME-001/).click();
  await until(() => expect(score()).toBe('100'));
  const dismissedSection = h.target.querySelector('section[aria-label="Dismissed rules"]');
  expect(dismissedSection).not.toBeNull();
  expect(dismissedSection?.textContent).toContain('Dismissed rules (1)');
  await until(() => expect(button(/^Restore RAPI-NAME-001/)).toBeTruthy());
  button(/^Restore RAPI-NAME-001/).click();
  await until(() => expect(score()).toBe('90'));
  expect(h.calls('DELETE')).toEqual(['api/dismissed-rules/RAPI-NAME-001']);
});

it('View violations reads the paged endpoint with the scan id', async () => {
  h.route((url) => {
    if (url === 'api/rest-api') return json(200, report('SCANNED'));
    if (url.startsWith('api/rest-api/rules/RAPI-NAME-001/violations')) {
      return json(200, { scanId: 'scan1', ruleId: 'RAPI-NAME-001', violationCount: 1, retainedCount: 1, truncated: false,
        violations: ['GET /getOwners (main.get_owners)'], page: { total: 1, matched: 1, offset: 0, limit: 100, returned: 1, hasMore: false } });
    }
    return undefined;
  });
  h.mount(RestApi, { panel: panel('rest-api') });
  await until(() => expect(text()).toContain('RAPI-NAME-001'));
  button(/^View violations for RAPI-NAME-001/).click();
  await until(() => expect(text()).toContain('main.get_owners'));
  expect(h.calls('GET')).toContain('api/rest-api/rules/RAPI-NAME-001/violations?scanId=scan1&offset=0&limit=100');
});

it('read-only: Scan and Dismiss disabled with the reason', async () => {
  h.route((url) => (url === 'api/rest-api' ? json(200, report('SCANNED')) : undefined));
  h.mount(RestApi, { panel: readOnly('rest-api') });
  await until(() => expect(text()).toContain('RAPI-NAME-001'));
  expect(text()).toContain('Read-only: SHARPIT_READ_ONLY=true');
  expect(button(/^(Scan|Run REST API checks)/).disabled).toBe(true);
  expect(button(/^Dismiss RAPI-NAME-001/).disabled).toBe(true);
});

it('shows the error state', async () => {
  h.route(() => json(500, { error: 'Internal Server Error' }));
  h.mount(RestApi, { panel: panel('rest-api') });
  await until(() => expect(h.target.querySelector('[role="alert"]')?.textContent).toContain('Internal Server Error'));
});

it('dismisses one finding', async () => {
  const fingerprint = 'rest-api:RAPI-NAME-001:0123456789abcdef';
  let reloads = 0;
  h.route((url, init) => {
    if (url === 'api/rest-api') { reloads++; return json(200, report('SCANNED')); }
    if (url.startsWith('api/rest-api/rules/RAPI-NAME-001/violations')) {
      return json(200, { scanId: 'scan1', ruleId: 'RAPI-NAME-001', violationCount: 1, retainedCount: 1, truncated: false,
        violations: ['GET /getOwners (main.get_owners)'], fingerprints: [fingerprint],
        page: { total: 1, matched: 1, offset: 0, limit: 100, returned: 1, hasMore: false } });
    }
    if (url === `api/dismissed-rules/${encodeURIComponent(fingerprint)}` && init?.method === 'POST') return json(200, { dismissed: [fingerprint] });
    return undefined;
  });
  h.mount(RestApi, { panel: panel('rest-api') });
  await until(() => expect(text()).toContain('RAPI-NAME-001'));
  button(/^View violations for RAPI-NAME-001/).click();
  await until(() => expect(button(/^Dismiss finding/)).toBeTruthy());
  button(/^Dismiss finding/).click();
  await until(() => expect(h.calls('POST')).toContain(`api/dismissed-rules/${encodeURIComponent(fingerprint)}`));
  await until(() => expect(reloads).toBe(2)); // the report is reloaded so the panel counts follow
});

it('read-only: the finding action is disabled', async () => {
  h.route((url) => {
    if (url === 'api/rest-api') return json(200, report('SCANNED'));
    if (url.startsWith('api/rest-api/rules/RAPI-NAME-001/violations')) {
      return json(200, { scanId: 'scan1', ruleId: 'RAPI-NAME-001', violationCount: 1, retainedCount: 1, truncated: false,
        violations: ['GET /getOwners'], fingerprints: ['rest-api:RAPI-NAME-001:0123456789abcdef'],
        page: { total: 1, matched: 1, offset: 0, limit: 100, returned: 1, hasMore: false } });
    }
    return undefined;
  });
  h.mount(RestApi, { panel: readOnly('rest-api') });
  await until(() => expect(text()).toContain('RAPI-NAME-001'));
  button(/^View violations for RAPI-NAME-001/).click();
  await until(() => expect(button(/^Dismiss finding/)).toBeTruthy());
  expect(button(/^Dismiss finding/).disabled).toBe(true);
});

it('restores a dismissed finding', async () => {
  const fingerprint = 'rest-api:RAPI-NAME-001:0123456789abcdef';
  h.route((url, init) => {
    if (url === 'api/rest-api') return json(200, report('SCANNED'));
    if (url.startsWith('api/rest-api/rules/RAPI-NAME-001/violations')) {
      return json(200, { scanId: 'scan1', ruleId: 'RAPI-NAME-001', violationCount: 1, retainedCount: 1, truncated: false,
        violations: ['GET /getOwners (main.get_owners)'], fingerprints: [fingerprint],
        page: { total: 1, matched: 1, offset: 0, limit: 100, returned: 1, hasMore: false } });
    }
    if (url === `api/dismissed-rules/${encodeURIComponent(fingerprint)}`) return json(200, { dismissed: init?.method === 'POST' ? [fingerprint] : [] });
    return undefined;
  });
  h.mount(RestApi, { panel: panel('rest-api') });
  await until(() => expect(text()).toContain('RAPI-NAME-001'));
  button(/^View violations for RAPI-NAME-001/).click();
  await until(() => expect(button(/^Dismiss finding/)).toBeTruthy());
  button(/^Dismiss finding/).click();
  await until(() => expect(button(/^Restore finding/)).toBeTruthy());
  button(/^Restore finding/).click();
  await until(() => expect(h.calls('DELETE')).toEqual([`api/dismissed-rules/${encodeURIComponent(fingerprint)}`]));
  await until(() => expect(button(/^Dismiss finding/)).toBeTruthy());
});

it('remembers dismissed findings after reopening the drawer', async () => {
  const fingerprint = 'rest-api:RAPI-NAME-001:0123456789abcdef';
  let dismissed: string[] = [];
  h.route((url, init) => {
    if (url === 'api/rest-api') return json(200, report('SCANNED'));
    if (url.startsWith('api/rest-api/rules/RAPI-NAME-001/violations')) {
      return json(200, { scanId: 'scan1', ruleId: 'RAPI-NAME-001', violationCount: 1, retainedCount: 1, truncated: false,
        violations: ['GET /getOwners (main.get_owners)'], fingerprints: [fingerprint],
        page: { total: 1, matched: 1, offset: 0, limit: 100, returned: 1, hasMore: false } });
    }
    if (url === `api/dismissed-rules/${encodeURIComponent(fingerprint)}` && init?.method === 'POST') return json(200, { dismissed: (dismissed = [fingerprint]) });
    if (url === 'api/dismissed-rules') return json(200, { dismissed });
    return undefined;
  });
  h.mount(RestApi, { panel: panel('rest-api') });
  await until(() => expect(text()).toContain('RAPI-NAME-001'));
  button(/^View violations for RAPI-NAME-001/).click();
  await until(() => expect(button(/^Dismiss finding/)).toBeTruthy());
  button(/^Dismiss finding/).click();
  await until(() => expect(button(/^Restore finding/)).toBeTruthy());
  button(/^View violations for RAPI-NAME-001/).click(); // close
  await until(() => expect(button(/^Restore finding/)).toBeFalsy());
  button(/^View violations for RAPI-NAME-001/).click(); // reopen
  await until(() => expect(button(/^Restore finding/)).toBeTruthy());
});

const exposureWith = (authentication: string, count = 0) => ({
  ...report('SCANNED'),
  exposure: {
    status: authentication === 'UNKNOWN' ? 'PARTIAL' : 'AVAILABLE', source: 'DECLARED', message: '',
    undocumentedCount: 0, unauthenticatedMutationCount: count, unclassifiedRoutes: 0, truncated: false,
    endpoints: [{ method: 'POST', path: '/api/orders', documentation: 'DOCUMENTED', authentication, undocumented: false, unauthenticatedMutation: false }],
  },
});

it('does not report a zero unauthenticated count while authentication is unknown', async () => {
  h.route((url) => (url === 'api/rest-api' ? json(200, exposureWith('UNKNOWN')) : undefined));
  h.mount(RestApi, { panel: panel('rest-api') });
  await until(() => expect(text()).toContain('API exposure inventory'));
  expect(text()).not.toContain('0 state-changing without authentication');
  expect(text()).toContain('State-changing endpoints without authentication cannot be counted');
});

it('reports the unauthenticated count when every endpoint has authentication evidence', async () => {
  h.route((url) => (url === 'api/rest-api' ? json(200, exposureWith('RESTRICTED')) : undefined));
  h.mount(RestApi, { panel: panel('rest-api') });
  await until(() => expect(text()).toContain('0 state-changing without authentication'));
  expect(text()).not.toContain('cannot be counted');
});
