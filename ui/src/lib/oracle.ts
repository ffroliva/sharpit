// BootUI 2.8.0 Oracle.vue: what the statuses of a report mean. Nothing here turns "not read" into a good word.
import { formatCounter, formatMicros, UNKNOWN } from './exact';
import { sourceLabels } from './format';
import type { Row } from './oracleColumns';

export interface Section {
  id: string; title: string; status: string; scope: string | null; reason: string | null; hint: string | null;
  rowCount: number; truncated: boolean;
}
export interface Metric { id: string; label: string; value: string | null; unit: string | null; scope: string; source: string }
export interface Change {
  metric: string; scope: string; unit: string | null; delta: string | null; previousReadAt: number; readAt: number;
  qualification: string | null;
}
export interface Source {
  name: string; status: string; message: string | null; truncated: boolean; readAt: number | null;
  schemaName: string | null; sessionUser: string | null; containerName: string | null; containerId: string | null;
  instanceName: string | null; instanceNumber: string | null; serviceName: string | null; databaseRole: string | null;
  serverVersion: string | null; statisticsLevel: string | null; racCluster: boolean | null; probeSid: string | null;
  sections: Section[]; vitalSigns: Metric[]; timeModel: Metric[]; changes: Change[]; capabilities: Row[];
  sessions: Row[]; lockWaits: Row[]; statements: Row[]; waitEvents: Row[]; tables: Row[]; indexes: Row[];
  tablespaces: Row[]; undoIntervals: Row[]; settings: Row[];
}
export interface Report {
  disclaimer: string; status: string; message: string | null; readStartedAt: number | null; readAt: number | null;
  dataSourcesRead: number; dataSources: Source[]; limitations: string[]; truncated: boolean;
  diagnostics: { source: string; level: string; message: string | null }[];
}

const LABELS: Record<string, string> = {
  READ: 'Read', LIMITED: 'Limited', PARTIAL: 'Partly read', ERROR: 'Unreadable', DISABLED: 'Unavailable',
  AVAILABLE: 'Available', SKIPPED: 'Skipped', FAILED: 'Failed', NOT_READ: 'Not read',
};
export const statusLabel = (status: string): string => LABELS[status] ?? status;

export function statusClass(status: string): 'ok' | 'warn' | 'danger' | 'muted' {
  if (status === 'READ' || status === 'AVAILABLE') return 'ok';
  if (status === 'PARTIAL' || status === 'SKIPPED') return 'warn';
  return status === 'ERROR' || status === 'FAILED' ? 'danger' : 'muted';
}

/** A section with a reason was read in part; one that only met its row limit is limited, not faulty. */
export function sectionStatus(part: Section): string {
  if (part.status !== 'AVAILABLE') return part.status;
  if (part.reason) return 'PARTIAL';
  return part.truncated ? 'LIMITED' : 'AVAILABLE';
}

const complete = (source: Source): boolean =>
  !source.message && source.sections.length > 0 && source.sections.every((part) => part.status === 'AVAILABLE' && !part.reason);

export const sourceStatus = (source: Source): string =>
  source.status === 'PARTIAL' && source.truncated && complete(source) ? 'LIMITED' : source.status;

export const rowLimitMessage = (part: Section): string =>
  part.id === 'statements' && !part.reason
    ? `Showing the top ${part.rowCount} statements by total elapsed time. Additional statements are not shown.`
    : `Showing ${part.rowCount} retained rows. Additional rows are not shown because this section reached sharpit's row limit.`;

/** Whether row limits are the only thing that keeps the report from being complete. */
export function onlyRowLimits(report: Report): boolean {
  const caps = report.dataSources.flatMap((source) =>
    source.sections
      .filter((part) => part.truncated)
      .map((part) => `${source.name}: ${part.title} retained ${part.rowCount} rows; additional rows were omitted by sharpit caps.`),
  );
  return (
    report.status === 'PARTIAL' && report.truncated && caps.length > 0 &&
    report.limitations.every((item) => caps.includes(item)) &&
    report.diagnostics.every((item) => item.level === 'INFO') &&
    report.dataSources.every((source) => (source.status === 'READ' || source.truncated) && complete(source))
  );
}

/** Every reason why the report is incomplete, each once. */
export function incompleteReasons(report: Report, labels = sourceLabels(report.dataSources)): string[] {
  const reasons = report.dataSources.flatMap((source, index) => {
    const label = labels[index] ?? source.name;
    return [
      source.message && `${label}: ${source.message}`,
      ...source.sections.flatMap((part) => [
        part.reason && `${label} / ${part.title}: ${part.reason}`,
        part.truncated && `${label} / ${part.title}: ${rowLimitMessage(part)}`,
      ]),
    ];
  });
  return [...new Set([report.message, ...reasons, ...report.limitations].filter((reason) => !!reason))] as string[];
}

function measured(value: string | null, unit: string | null): string {
  if (value === 'UNLIMITED') return 'Unlimited';
  const shown = unit === 'us' ? formatMicros(value) : formatCounter(value);
  if (shown === UNKNOWN || !unit) return shown;
  return `${shown} ${unit === 'us' ? 'ms' : unit}`;
}
export const metricValue = (metric: Metric): string => measured(metric.value, metric.unit);

export function changeDelta(change: Change): string {
  const delta = measured(change.delta, change.unit);
  return delta === UNKNOWN ? delta : `+${delta}`;
}
export const changeOf = (source: Source, metric: Metric): Change | undefined =>
  source.changes.find((change) => change.metric === metric.id && change.scope === metric.scope);

/** The eight metrics of the first row, with DB time and DB CPU when they are known, and all the others. */
export function vitalMetrics(source: Source): [first: Metric[], others: Metric[]] {
  const time = source.timeModel.filter((metric) => metric.id === 'DB time' || metric.id === 'DB CPU');
  const first = [...source.vitalSigns.slice(0, 8 - time.length), ...time];
  return [first, [...source.vitalSigns, ...source.timeModel].filter((metric) => !first.includes(metric))];
}

/** The retained sessions by state; what is neither active nor inactive is counted and not left out. */
export function sessionCohort({ sessions }: Source) {
  const count = (matches: (row: Row) => boolean) => sessions.filter(matches).length;
  const active = count((row) => row.status === 'ACTIVE');
  const inactive = count((row) => row.status === 'INACTIVE');
  return {
    active,
    inactive,
    other: sessions.length - active - inactive,
    openTransactions: count((row) => row.transactionStatus != null),
    blocked: count((row) => row.blockingStatus != null),
  };
}
