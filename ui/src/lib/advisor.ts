import type { AdvisorRule } from './types';

// Ported from BootUI `utils/advisorFindings.js` (`matchesAdvisorRule`).
export function matchesAdvisorRule(_rule: AdvisorRule, _search: string, _severity: string, _rows?: string[]): boolean {
  return true;
}
