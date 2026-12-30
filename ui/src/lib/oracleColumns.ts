// BootUI 2.8.0 oracleColumns.js: the columns of the Oracle tables. They are named here and never taken from the keys of
// a row, so a field that a later server adds is not shown by accident.
import { exactInteger, formatCounter, formatNumber, UNKNOWN } from './exact';

export type Row = Readonly<Record<string, unknown>>;
export interface Column {
  key: string;
  label: string;
  type: 'text' | 'counter' | 'ms' | 's' | 'percent' | 'decimal';
  wrap?: boolean;
  /** Shown for a value that is missing. */
  empty?: string;
}

const SCOPES: Record<string, string> = {
  INSTANCE: 'Instance-wide',
  CONTAINER: 'Current container (PDB)',
  SELECTED_SCHEMA: 'Selected schema',
  SCHEMA_QUOTA: 'Schema quota (SESSION_USER)',
  SESSION: 'Connected session',
};
export const scopeOf = (scope: unknown): string =>
  typeof scope === 'string' && scope ? (SCOPES[scope] ?? scope) : 'Scope not reported';

const text = (key: string, label: string, extra: Partial<Column> = {}): Column => ({ key, label, type: 'text', ...extra });
const wrapped = (key: string, label: string) => text(key, label, { wrap: true });
const counter = (key: string, label: string): Column => ({ key, label, type: 'counter' });
const duration = (key: string, label: string, type: 'ms' | 's' = 'ms'): Column => ({ key, label, type });

export const oracleColumns = {
  sessions: [
    counter('sid', 'SID'), counter('serialNumber', 'Serial#'), text('bootUiProbe', 'Probe'), text('status', 'Status'),
    text('waitClass', 'Wait class'), wrapped('event', 'Wait event'), duration('waitTimeMs', 'Wait time'),
    counter('openCursors', 'Open cursors'), text('transactionStatus', 'Transaction'),
    duration('transactionAgeSeconds', 'Tx age', 's'), text('blockingStatus', 'Blocker state'),
    counter('blockingSid', 'Blocking SID'), text('sqlId', 'SQL ID'), text('username', 'User'),
  ],
  lockWaits: [
    counter('sid', 'SID'), text('lockType', 'Enqueue'), text('heldMode', 'Held mode'),
    text('requestedMode', 'Requested mode'), text('blockState', 'Blocking scope'),
    duration('secondsInMode', 'Time in mode', 's'), text('objectOwner', 'Object owner'), text('objectName', 'Object'),
    counter('id1', 'ID1'), counter('id2', 'ID2'),
  ],
  statements: [
    text('sqlText', 'Literal-redacted SQL', { wrap: true, empty: 'Withheld' }), counter('executions', 'Executions'),
    counter('parseCalls', 'Parses'), { key: 'rowsPerFetch', label: 'Rows/fetch', type: 'decimal' },
    counter('literalVariantCount', 'Variants'), duration('totalElapsedMs', 'Total time'),
    duration('averageElapsedMs', 'Average'), duration('userIoWaitMs', 'User I/O'), counter('bufferGets', 'Buffer gets'),
    counter('planHashValue', 'Plan hash'), counter('forceMatchingSignature', 'Force sig'), text('sqlId', 'SQL ID'),
  ],
  waits: [
    text('waitClass', 'Wait class'), wrapped('event', 'Wait event'), counter('totalWaits', 'Total waits'),
    counter('totalTimeouts', 'Timeouts'), duration('timeWaitedMs', 'Total waited'),
    duration('averageWaitMs', 'Average wait'), counter('deltaWaits', 'Delta waits'),
    duration('deltaTimeWaitedMs', 'Delta waited'), text('scope', 'Scope'),
  ],
  tables: [
    text('schemaName', 'Schema'), text('tableName', 'Table'), counter('estimatedRows', 'Estimated rows'),
    counter('segmentBytes', 'Table bytes'), counter('lobBytes', 'LOB bytes'), text('lastAnalyzed', 'Last analyzed'),
    counter('insertsSinceAnalyze', 'Inserts'), counter('updatesSinceAnalyze', 'Updates'),
    counter('deletesSinceAnalyze', 'Deletes'), counter('logicalReads', 'Logical reads'),
    counter('rowLockWaits', 'Row-lock waits'),
  ],
  indexes: [
    text('schemaName', 'Schema'), text('tableName', 'Table'), text('indexName', 'Index'),
    text('uniqueness', 'Uniqueness'), text('status', 'Status'), text('visibility', 'Visibility'),
    text('supportsForeignKey', 'FK'), counter('blevel', 'B-level'), counter('clusteringFactor', 'Clustering factor'),
    counter('segmentBytes', 'Bytes'), counter('totalAccessCount', 'Sampled accesses'), text('lastUsed', 'Last used'),
  ],
  storage: [
    text('tablespaceName', 'Tablespace'), text('contents', 'Contents'), text('scope', 'Scope'), text('status', 'Status'),
    counter('usedBytes', 'Used (bytes)'), counter('allocatedBytes', 'Allocated (bytes)'),
    counter('maxBytes', 'Max / quota (bytes)'), { key: 'usedPercentOfMax', label: 'Used %', type: 'percent' },
    text('unlimitedQuota', 'Unlimited quota'), text('autoextensible', 'Autoextensible'),
    counter('blockSizeBytes', 'Block size'),
  ],
  undoIntervals: [
    text('beginTime', 'Window start'), text('endTime', 'Window end'), counter('snapshotTooOldCount', 'ORA-01555 count'),
    counter('noSpaceErrorCount', 'No-space errors'), duration('maxQuerySeconds', 'Longest query', 's'),
    text('maxQuerySqlId', 'Longest SQL ID'), duration('tunedUndoRetentionSeconds', 'Tuned retention', 's'),
    counter('undoBlocks', 'Undo blocks'), counter('txCount', 'Transactions'),
  ],
  settings: [
    text('name', 'Setting / NLS parameter'), wrapped('value', 'Session / active value'),
    text('databaseValue', 'Database default (NLS)'), text('modified', 'Modified / differs'), text('scope', 'Scope'),
    wrapped('source', 'Source'),
  ],
  capabilities: [
    wrapped('source', 'Source'), text('scope', 'Scope'), text('readability', 'Readability'),
    text('collection', 'Collection'), wrapped('reason', 'Qualification'),
  ],
} satisfies Record<string, Column[]>;

function textValue(raw: unknown): string {
  if (typeof raw === 'string') return raw;
  if (typeof raw === 'number' || typeof raw === 'bigint') return String(raw);
  return JSON.stringify(raw) ?? UNKNOWN;
}

/** What a cell shows; unknown is a dash, never a zero. */
export function display(row: Row, column: Column): string {
  const raw = row[column.key];
  switch (column.type) {
    case 'counter': return formatCounter(raw);
    case 'ms':
    case 's': return formatNumber(raw, ` ${column.type}`);
    case 'percent': return formatNumber(raw, '%');
    case 'decimal': return formatNumber(raw, '', 1);
  }
  if (raw === null || raw === undefined || raw === '') return column.empty ?? UNKNOWN;
  if (typeof raw === 'boolean') return raw ? 'Yes' : 'No';
  return column.key === 'scope' ? scopeOf(raw) : textValue(raw);
}

type SortValue = bigint | number | string;

function sortValue(row: Row, column: Column): SortValue | null {
  const raw = row[column.key];
  if (column.type === 'counter') return exactInteger(raw);
  if (column.type === 'text') {
    return raw === null || raw === undefined || raw === '' ? null : display(row, column);
  }
  return typeof raw === 'number' ? raw : null;
}

function compareSortValues(a: SortValue, b: SortValue): number {
  if (typeof a === 'string' || typeof b === 'string') return String(a).localeCompare(String(b));
  if (a < b) return -1;
  return a > b ? 1 : 0;
}

function compareRows(a: SortValue | null, b: SortValue | null, descending: boolean): number {
  if (a === null && b === null) return 0;
  if (a === null) return 1;
  if (b === null) return -1;
  const order = compareSortValues(a, b);
  return descending ? -order : order;
}

/** `rows` sorted by `column`; an unknown value comes last in both directions. */
export function sorted(rows: readonly Row[], column: Column, descending: boolean): Row[] {
  return [...rows].sort((left, right) => compareRows(sortValue(left, column), sortValue(right, column), descending));
}
