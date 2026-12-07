// @vitest-environment jsdom
import { expect, it } from 'vitest';
import { matchesAdvisorRule } from '../../src/lib/advisor';
import type { AdvisorRule } from '../../src/lib/types';

const rule: AdvisorRule = {
  id: 'TEST-1',
  name: 'Check captured code',
  category: 'CAT_HIDDEN_FIELD',
  severity: 'HIGH',
  description: 'Inspect schema details',
  status: 'STATUS_HIDDEN_FIELD',
  violationCount: 4,
  sampleViolations: ['password=******'],
  recommendation: 'Review indexes',
  learnMoreUrl: 'https://example.invalid/hidden-learn-more',
  dismissed: false,
};

// ported: advisorFindings.test.js::matches only available rule text and the supplied current rows, never raw hidden fields
it('matches only available rule text and the supplied current rows, never raw hidden fields', () => {
  expect(matchesAdvisorRule(rule, '   ', '')).toBe(true);
  expect(matchesAdvisorRule(rule, '  CAPTURED ', 'HIGH')).toBe(true);
  expect(matchesAdvisorRule(rule, 'TEST-1', '')).toBe(true);
  expect(matchesAdvisorRule(rule, 'schema', '')).toBe(true);
  expect(matchesAdvisorRule(rule, 'indexes', '')).toBe(true);
  expect(matchesAdvisorRule(rule, 'password', '')).toBe(true);
  expect(matchesAdvisorRule(rule, 'password', 'LOW')).toBe(false);
  expect(matchesAdvisorRule(rule, 'hidden-learn-more', '', ['current loaded page'])).toBe(false);
  expect(matchesAdvisorRule(rule, 'CAT_HIDDEN_FIELD', '', ['current loaded page'])).toBe(false);
  expect(matchesAdvisorRule(rule, 'STATUS_HIDDEN_FIELD', '', ['current loaded page'])).toBe(false);
  expect(matchesAdvisorRule(rule, 'current loaded', '', ['current loaded page'])).toBe(true);
  expect(matchesAdvisorRule(rule, 'password', '', ['current loaded page'])).toBe(true);
});
