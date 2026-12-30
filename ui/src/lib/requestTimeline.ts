import { PAGE_SIZE } from './paging';
import type { RequestSamplingState } from './sampling';
import type {
  RequestGcPause,
  RequestJournalProfile,
  RequestOrmSummary,
  RequestRouteComparison,
  RequestTimelineItem,
  RequestTouchedResources,
} from './types';

/** Rows shown per progressive reveal in the request timeline; matches the console's paged list size. */
export const TIMELINE_PAGE_SIZE = PAGE_SIZE;

export interface TimelineWindow {
  timeline: readonly RequestTimelineItem[];
  gcPauses: readonly RequestGcPause[];
  shown: number;
  total: number;
  remaining: number;
  nextBatch: number;
}

const STANDINGS: Record<string, string> = {
  AT_OR_BELOW_P50: 'At or below the route median',
  ABOVE_P50: 'Slower than the route median',
  ABOVE_P95: 'Slower than 95% of the route',
};

const TOUCHED_LABELS: readonly [keyof RequestTouchedResources, string][] = [
  ['tables', 'Tables'],
  ['dataSources', 'Data sources'],
  ['transactions', 'Transactions'],
  ['caches', 'Caches'],
  ['messages', 'Messages sent'],
  ['restCalls', 'Hosts called'],
  ['logTemplates', 'Log events'],
  ['models', 'AI models'],
];

const plural = (n: number, one: string, many = `${one}s`) => `${n.toLocaleString()} ${n === 1 ? one : many}`;

/** Runtime type guard for `/api/activity/request/{id}/journal` answers. */
export function isJournalProfile(value: unknown): value is RequestJournalProfile {
  if (!value || typeof value !== 'object') return false;
  const candidate = value as Record<string, unknown>;
  return (
    typeof candidate.available === 'boolean' &&
    Array.isArray(candidate.timeline) &&
    Array.isArray(candidate.gcPauses)
  );
}

/** Formats microseconds for request timeline rows; missing or null values read as "unknown", never 0. */
export function formatMicros(micros: number | null | undefined): string {
  if (typeof micros !== 'number' || !Number.isFinite(micros) || micros < 0) return 'unknown';
  if (micros < 1_000) return `${Math.round(micros).toLocaleString()} µs`;
  if (micros < 1_000_000) {
    const ms = micros / 1_000;
    return `${ms < 10 ? ms.toFixed(1) : Math.round(ms).toLocaleString()} ms`;
  }
  return `${(micros / 1_000_000).toFixed(2)} s`;
}

/** Timing label for one timeline item. */
export function timelineTiming(item: RequestTimelineItem): string {
  const when = `at ${item.offsetMillis.toLocaleString()} ms`;
  return item.durationMicros == null ? when : `${when} · ${formatMicros(item.durationMicros)}`;
}

/** Text for a GC pause row (states overlap only, never causation). */
export function gcPauseLabel(pause: RequestGcPause): string {
  return `${pause.collector} #${pause.gcId} completed during this request`;
}

/** Timing label for a GC pause row. */
export function gcPauseTiming(pause: RequestGcPause): string {
  if (!pause.retained) return 'no longer retained';
  if (pause.pauseMillis == null) return 'pause time unknown';
  return `${pause.pauseMillis.toLocaleString()} ms pause`;
}

/** Horizontal track placement as left/width percentages clamped to [0, 100]. */
export function timelineBar(
  offsetMillis: number | null | undefined,
  durationMicros: number | null | undefined,
  requestDurationMicros: number | null | undefined,
): { left: number; width: number | null } | null {
  if (
    typeof offsetMillis !== 'number' ||
    !Number.isFinite(offsetMillis) ||
    typeof requestDurationMicros !== 'number' ||
    !Number.isFinite(requestDurationMicros) ||
    requestDurationMicros <= 0
  ) {
    return null;
  }
  const totalMillis = Math.max(1, requestDurationMicros / 1_000);
  const left = Math.min(100, Math.max(0, (offsetMillis / totalMillis) * 100));
  if (durationMicros == null || !Number.isFinite(durationMicros)) {
    return { left, width: null };
  }
  const rawWidth = Math.max(0.8, (Math.max(0, durationMicros) / 1_000 / totalMillis) * 100);
  return { left, width: Math.min(rawWidth, 100 - left) };
}

/** Null-safe summary of a request's SQLAlchemy ORM sessions; unmeasured counts or timings read as "unknown". */
export function ormSummary(
  orm: RequestOrmSummary | null | undefined,
): { sessions: string; details: string; warn: boolean } | null {
  if (!orm) return null;
  const parts: string[] = [];

  if (orm.statementsIncomplete || orm.statements == null) {
    parts.push('statements unknown');
  } else if (orm.statementMicros == null) {
    parts.push(`${plural(orm.statements, 'statement')} (time unknown)`);
  } else {
    parts.push(`${plural(orm.statements, 'statement')} in ${formatMicros(orm.statementMicros)}`);
  }

  const flushCounts: string[] = [
    orm.flushes == null ? 'flushes unknown' : plural(orm.flushes, 'flush', 'flushes'),
    orm.autoFlushes == null
      ? 'auto-flushes unknown'
      : `${plural(orm.autoFlushes, 'auto-flush', 'auto-flushes')} before a query`,
  ];
  if (orm.unknownFlushes != null && orm.unknownFlushes > 0) {
    flushCounts.push(plural(orm.unknownFlushes, 'flush of unknown origin', 'flushes of unknown origin'));
  }

  const unknownTimingMissing = (orm.unknownFlushes ?? 0) > 0 && orm.unknownFlushMicros == null;
  const flushTimeKnown = orm.flushMicros != null && orm.autoFlushMicros != null && !unknownTimingMissing;
  const flushTime = flushTimeKnown
    ? `${formatMicros((orm.flushMicros ?? 0) + (orm.autoFlushMicros ?? 0) + (orm.unknownFlushMicros ?? 0))} flushing`
    : 'flush time unknown';
  parts.push(`${flushCounts.join(', ')} (${flushTime})`);

  if (orm.entitiesInContext == null || orm.entitiesInContext < 0) {
    parts.push('entities in context unknown');
  } else {
    const bound = orm.entitiesLowerBound ? 'at least' : 'up to';
    parts.push(`${bound} ${plural(orm.entitiesInContext, 'entity', 'entities')} in context`);
  }

  return {
    sessions: plural(orm.sessions, 'session'),
    details: parts.join(' · '),
    warn: (orm.autoFlushes ?? 0) >= 3,
  };
}

/** Route comparison text ported from BootUI `RequestJournalProfile.vue`. */
export function routeStanding(
  cmp: RequestRouteComparison | null | undefined,
): { standing: string; figures: string; slow: boolean } | null {
  if (!cmp) return null;
  const standing = cmp.standing
    ? (STANDINGS[cmp.standing] ?? cmp.standing)
    : `Too few requests to compare (${cmp.requests.toLocaleString()} of ${cmp.minimumRequests})`;
  const figures = `p50 ${formatMicros(cmp.p50Micros)} · p95 ${formatMicros(cmp.p95Micros)} over ${plural(cmp.requests, 'request')}`;
  return { standing, figures, slow: cmp.standing === 'ABOVE_P95' };
}

/** Non-empty touched-resource groups in display order. */
export function touchedGroups(
  touched: RequestTouchedResources | null | undefined,
): { key: string; label: string; values: string[] }[] {
  if (!touched) return [];
  return TOUCHED_LABELS.map(([key, label]) => ({ key, label, values: touched[key] ?? [] })).filter(
    (group) => group.values.length > 0,
  );
}

/** Journal notes not already shown on the main request profile. */
export function extraJournalNotes(profileNotes: readonly string[], journalNotes: readonly string[]): string[] {
  const seen = new Set(profileNotes);
  return journalNotes.filter((note) => !seen.has(note));
}

/** Slices timeline items followed by GC pauses to `limit` rows, preserving order and reporting exact counts. */
export function sliceTimeline(
  timeline: readonly RequestTimelineItem[],
  gcPauses: readonly RequestGcPause[],
  limit: number,
): TimelineWindow {
  const cap = Math.max(0, limit);
  const shownTimeline = timeline.slice(0, cap);
  const shownGc = gcPauses.slice(0, Math.max(0, cap - shownTimeline.length));
  const total = timeline.length + gcPauses.length;
  const shown = shownTimeline.length + shownGc.length;
  const remaining = total - shown;
  return {
    timeline: shownTimeline,
    gcPauses: shownGc,
    shown,
    total,
    remaining,
    nextBatch: Math.min(TIMELINE_PAGE_SIZE, remaining),
  };
}

/** Count summary for a partially revealed timeline (e.g. "200 of 1,000 shown"). */
export function timelineCountText(shown: number, total: number): string {
  return `${shown.toLocaleString('en-US')} of ${total.toLocaleString('en-US')} shown`;
}

/** Empty-timeline text that stays honest when sampling left the request out, sampling is unknown, or a source panel is switched off. */
export function emptyTimelineMessage(sampleState: RequestSamplingState): string {
  if (sampleState === 'not-selected') {
    return 'No failed or slow work of this request is available here. Work of a switched-off panel is not shown.';
  }
  if (sampleState === 'unknown') {
    return 'No work of this request is available here. Whether request sampling selected this request is unknown, so recorded work may be missing. Work of a switched-off panel is not shown.';
  }
  return 'No work of this request is available here. Work of a switched-off panel is not shown.';
}
