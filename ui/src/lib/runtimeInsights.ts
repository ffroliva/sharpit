import type { RuntimeInsightObservation } from './types';

/**
 * Whether an observation is in the default list (BootUI `isDefaultObservation`). The same rule as `_matches` in
 * engine/collectors/insights/agent_view.py, so the panel, MCP and CLI show one list.
 */
export function isDefaultObservation(item: RuntimeInsightObservation): boolean {
  return item.listed && !(item.kind === 'repeated-selects' && item.limitations.some((line) => line.includes('under 50 ms of summed measured time')));
}
