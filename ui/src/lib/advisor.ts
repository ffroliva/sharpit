import type { AdvisorRule } from './types';

/**
 * Case-insensitive substring search over a rule's visible text and loaded rows.
 * Ported from BootUI `utils/advisorFindings.js` (`matchesAdvisorRule`).
 */
export function matchesAdvisorRule(rule: AdvisorRule, search: string, severity: string, rows: string[] = []): boolean {
  if (severity && rule.severity !== severity) return false;
  const needle = search.trim().toLocaleLowerCase();
  if (!needle) return true;
  const text = [
    rule.id,
    rule.name,
    rule.description,
    rule.recommendation,
    ...(rule.sampleViolations ?? []),
    ...rows,
  ]
    .filter(Boolean)
    .join(' ')
    .toLocaleLowerCase();
  return text.includes(needle);
}
