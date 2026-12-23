// What the "Pool sizing" tab and its "Copy for AI" document say about one pool (BootUI 2.8.0 PoolSizingGuidance.vue and
// utils/markdownExport.js poolSizingMarkdown). A null is a value that was not measured: "not known", never 0. sharpit
// proposes no size, so the candidate, the replay and the configuration snippet are left out.
import { escapeMarkdown, INTRO, inlineCode } from './advisorExport';
import type { PoolSizing } from './types';

const UNKNOWN = 'not known';
const known = (value: number | null, unit = '') => (value === null ? UNKNOWN : `${value.toLocaleString()}${unit}`);
const millis = (value: number | null) => (value !== null && value >= 1000 ? known(value / 1000, ' s') : known(value, ' ms'));

const STATUS: Record<string, { label: string; tone: string }> = {
  INSUFFICIENT_EVIDENCE: { label: 'Insufficient evidence', tone: 'muted' },
  NO_RESIZE_NEEDED: { label: 'No resize needed', tone: 'ok' },
  SHORTEN_HOLD_TIME_FIRST: { label: 'Shorten hold time first', tone: 'warn' },
};
export const statusOf = (pool: PoolSizing) => STATUS[pool.status] ?? { label: pool.status, tone: 'muted' };

function recording({ captureActive, staleOrIncomplete }: PoolSizing['observed']): string {
  if (!captureActive) return 'not active';
  return staleOrIncomplete ? 'active, but the recorded window is incomplete' : 'active';
}

/** The pool's figures with their labels. A null maximum is left to the headline, which tells "none" from "unknown". */
export function figures(pool: PoolSizing): [label: string, value: string][] {
  const o = pool.observed;
  return [
    ...(pool.currentMaximumPoolSize === null ? [] : [['Current maximum', known(pool.currentMaximumPoolSize)] as [string, string]]),
    ['Checkout timeout', millis(pool.connectionTimeoutMs)],
    ['Recording', recording(o)],
    ['Completed checkouts', known(o.completedCheckouts)],
    ['Connections still in use', known(o.inFlightCheckouts)],
    ['Failed connects', known(o.connectionErrors)],
    ['Checkout timeouts of this pool', known(o.poolTimeoutFailures)],
    ['Most connections seen in use at once', o.peakActiveConnections === null ? UNKNOWN : `at least ${known(o.peakActiveConnections)}`],
    ['Connections in use, 99th percentile', known(o.p99ActiveConnections)],
    ['Connections in use, mean', known(o.meanActiveConnections)],
    ['Most callers waiting at once', known(o.peakQueuedWaiters)],
    ['Wait for a connection, 99th percentile', millis(o.p99QueueWaitMs)],
    ['Hold time outside SQL', known(o.nonSqlHoldPercent, '%')],
    ['Hold time in outbound calls', known(o.outboundCallHoldPercent, '%')],
    ['Most connections held by one request', known(o.maxConcurrentConnectionsPerRequest)],
  ];
}

const OMISSIONS = [
  'The host, port and database name of the pool are left out; its driver and its position on the page are named.',
  'SQL statements, request profiles and the evidence rows of Runtime Insights are not included.',
];

/** `position`: where the page lists the pool ("2 of 5"), which tells pools of one driver apart without an address. */
export function poolSizingMarkdown(pool: PoolSizing, framework: string, position: string): { markdown: string; omissions: string[] } {
  // a pool is named after its database address: "postgresql+asyncpg://host:5432/shop"
  const driver = pool.poolName.includes('://') ? inlineCode(pool.poolName.split('://', 1)[0]) : UNKNOWN;
  const list = (items: string[]) => items.map((item) => `- ${escapeMarkdown(item)}`).join('\n');
  const lines = [
    '# sharpit pool sizing',
    INTRO,
    'Reading this document never authorizes editing configuration, resizing a pool or restarting the application without explicit user approval.',
    '## Summary',
    [
      `- Pool: ${position}`,
      `- Driver: ${driver}`,
      `- Pool library: ${escapeMarkdown(pool.implementation)}`,
      `- Framework: ${escapeMarkdown(framework)}`,
      `- Status: ${escapeMarkdown(statusOf(pool).label)} (${inlineCode(pool.status)})`,
      ...(pool.runtimeInsightsObservationId ? [`- Runtime Insights observation: ${inlineCode(pool.runtimeInsightsObservationId)}`] : []),
    ].join('\n'),
    escapeMarkdown(pool.headline),
    ...(pool.explanation === null ? [] : [escapeMarkdown(pool.explanation)]),
    '## Measured checkouts',
    figures(pool).map(([label, value]) => `- ${label}: ${value}`).join('\n'),
    '## Where the limit is set',
    escapeMarkdown(`${pool.configuration.mappingNote} ${pool.configuration.reloadRequirement}`),
    '## Limitations',
    list(pool.limitations),
    '## Steps to verify',
    pool.validationSteps.map((step, i) => `${i + 1}. ${escapeMarkdown(step)}`).join('\n'),
    '## Left out of this export',
    list(OMISSIONS),
  ];
  return { markdown: lines.join('\n\n') + '\n', omissions: OMISSIONS };
}
