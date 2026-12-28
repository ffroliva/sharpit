import type { RuntimeInsightObservation, RuntimeInsightWindow } from './types';

/**
 * Whether an observation is in the default list (BootUI `isDefaultObservation`). The same rule as `_matches` in
 * engine/collectors/insights/agent_view.py, so the panel, MCP and CLI show one list.
 */
export function isDefaultObservation(item: RuntimeInsightObservation): boolean {
  return item.listed && !(item.kind === 'repeated-selects' && item.limitations.some((line) => line.includes('under 50 ms of summed measured time')));
}

/**
 * Whether the capture window was affected by adaptive request sampling: either some requests were unsampled, or
 * `unsampledRequests` is explicitly `null` (unknown while sampling is enabled). When sampling is off the server emits
 * `0` (and older fixtures omit the key), so this returns `false`.
 */
export function isWindowSampled(window: RuntimeInsightWindow | null | undefined): boolean {
  if (!window) return false;
  if (window.unsampledRequests === null) return true;
  return typeof window.unsampledRequests === 'number' && window.unsampledRequests > 0;
}

const plural = (n: number, one: string, many = `${one}s`) => `${n.toLocaleString()} ${n === 1 ? one : many}`;

/**
 * Window summary line for a sampled Runtime Insights capture window; returns `null` when sampling is off. Missing
 * numeric fields read as "unknown", never as `0`.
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
  if (window.unsampledRequests === null) {
    parts.push('unsampled count unknown');
  } else if (typeof window.unsampledRequests === 'number' && Number.isFinite(window.unsampledRequests)) {
    parts.push(`${window.unsampledRequests.toLocaleString()} unsampled`);
  }
  return `${prefix}: ${parts.join(' · ')}`;
}
