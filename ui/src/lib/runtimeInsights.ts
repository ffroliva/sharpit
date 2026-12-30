import type { RuntimeInsightObservation, RuntimeInsightWindow } from './types';

const MACHINE_COLUMNS = new Set([
  'Request',
  'Call site',
  'Call sites after the first transaction',
  'Statement',
  'HTTP call',
  'Route',
  'Thread',
  'Logger',
  'Exception group',
  'Call',
  'Models',
  'Collection',
]);

/** Whether an evidence column holds machine output, shown in monospace (BootUI `isMachineColumn`). */
export function isMachineColumn(column: string): boolean {
  return MACHINE_COLUMNS.has(column);
}

/**
 * Whether an observation is in the default list (BootUI `isDefaultObservation`). The same rule as `_matches` in
 * engine/collectors/insights/agent_view.py, so the panel, MCP and CLI show one list.
 */
export function isDefaultObservation(item: RuntimeInsightObservation): boolean {
  return item.listed && !(item.kind === 'repeated-selects' && item.limitations.some((line) => line.includes('under 50 ms of summed measured time')));
}

/**
 * Whether the capture window was affected by adaptive request sampling (or the count is missing/null).
 * Only a known `0` hides the sampled-window summary; null or missing reads as unknown and shows the warning.
 */
export function isWindowSampled(window: RuntimeInsightWindow | null | undefined): boolean {
  if (!window) return false;
  return window.unsampledRequests !== 0;
}

const plural = (n: number, one: string, many = `${one}s`) => `${n.toLocaleString()} ${n === 1 ? one : many}`;

/**
 * Window summary line for a sampled Runtime Insights capture window; returns `null` when `unsampledRequests === 0`.
 * Missing or null numeric fields read as "unknown", never as `0`.
 */
export function windowSummaryLine(window: RuntimeInsightWindow | null | undefined): string | null {
  if (!window || !isWindowSampled(window)) return null;
  const evicted = typeof window.evictedEvents === 'number' && Number.isFinite(window.evictedEvents) ? window.evictedEvents : null;
  const prefix = evicted !== null && evicted > 0 ? 'Sampled and evicted window' : 'Sampled window';
  const requests =
    typeof window.requests === 'number' && Number.isFinite(window.requests)
      ? plural(window.requests, 'recorded request')
      : 'unknown recorded requests';
  const retained =
    typeof window.retainedEvents === 'number' && Number.isFinite(window.retainedEvents)
      ? plural(window.retainedEvents, 'retained event')
      : 'unknown retained events';
  const parts = [requests, retained];
  if (evicted === null) {
    parts.push('evicted count unknown');
  } else if (evicted > 0) {
    parts.push(`${evicted.toLocaleString()} evicted`);
  }
  const notSelected =
    typeof window.unsampledRequests === 'number' && Number.isFinite(window.unsampledRequests) && window.unsampledRequests >= 0
      ? window.unsampledRequests
      : null;
  if (notSelected === null) {
    parts.push('not-selected count unknown');
  } else {
    parts.push(`${notSelected.toLocaleString()} not selected`);
  }
  return `${prefix}: ${parts.join(' · ')}`;
}
