import { describe, expect, it } from 'vitest';
import {
  TIMELINE_PAGE_SIZE,
  emptyTimelineMessage,
  extraJournalNotes,
  formatMicros,
  gcPauseLabel,
  gcPauseTiming,
  isJournalProfile,
  ormSummary,
  routeStanding,
  sliceTimeline,
  timelineBar,
  timelineCountText,
  timelineTiming,
  touchedGroups,
} from '../../src/lib/requestTimeline';
import { isMachineColumn } from '../../src/lib/runtimeInsights';
import type { RequestOrmSummary } from '../../src/lib/types';

const baseOrm = (over: Partial<RequestOrmSummary> = {}): RequestOrmSummary => ({
  sessions: 1,
  statementsIncomplete: false,
  statements: 5,
  statementMicros: 1_500,
  connectionAcquisitions: 2,
  flushes: 1,
  autoFlushes: 1,
  unknownFlushes: 0,
  flushMicros: 1_500,
  autoFlushMicros: 1_500,
  unknownFlushMicros: 0,
  dirtyEntities: 0,
  entitiesInContext: 2,
  entitiesLowerBound: true,
  l2Hits: null,
  l2Misses: null,
  l2Puts: null,
  ...over,
});

describe('requestTimeline helpers', () => {
  it('recognizes RequestJournalProfile answers and rejects RequestProfile objects', () => {
    expect(isJournalProfile({ available: true, timeline: [], gcPauses: [] })).toBe(true);
    expect(isJournalProfile({ available: true, sqlGroups: [], notes: [] })).toBe(false);
    expect(isJournalProfile(null)).toBe(false);
  });

  it('formats microseconds and reports missing or negative durations as unknown', () => {
    expect(formatMicros(null)).toBe('unknown');
    expect(formatMicros(undefined)).toBe('unknown');
    expect(formatMicros(-5)).toBe('unknown');
    expect(formatMicros(250)).toBe('250 µs');
    expect(formatMicros(1_500)).toBe('1.5 ms');
    expect(formatMicros(45_000)).toBe('45 ms');
    expect(formatMicros(1_250_000)).toBe('1.25 s');
  });

  it('formats timeline item timing with and without a duration', () => {
    expect(
      timelineTiming({
        source: 'rest-client',
        label: 'GET host/v1 → 200',
        detail: 'httpx.Client',
        offsetMillis: 8,
        durationMicros: 2_000,
        severity: 'OK',
        thread: null,
        threadKind: null,
      }),
    ).toBe('at 8 ms · 2.0 ms');
    expect(
      timelineTiming({
        source: 'log',
        label: 'token=******',
        detail: 'app.auth',
        offsetMillis: 3,
        durationMicros: null,
        severity: 'WARN',
        thread: null,
        threadKind: null,
      }),
    ).toBe('at 3 ms');
  });

  it('formats GC pause labels with completed-during wording and handles evicted pauses', () => {
    expect(
      gcPauseLabel({
        collector: 'Generation 2',
        gcId: 8,
        retained: true,
        offsetMillis: 10,
        pauseMillis: 3,
        cause: 'allocation threshold',
      }),
    ).toBe('Generation 2 #8 completed during this request');
    expect(
      gcPauseTiming({
        collector: 'Generation 2',
        gcId: 8,
        retained: true,
        offsetMillis: 10,
        pauseMillis: 3,
        cause: null,
      }),
    ).toBe('3 ms pause');
    expect(
      gcPauseTiming({
        collector: 'Generation 2',
        gcId: 9,
        retained: false,
        offsetMillis: null,
        pauseMillis: null,
        cause: null,
      }),
    ).toBe('no longer retained');
    expect(
      gcPauseTiming({
        collector: 'Generation 2',
        gcId: 10,
        retained: true,
        offsetMillis: 1,
        pauseMillis: null,
        cause: null,
      }),
    ).toBe('pause time unknown');
  });

  it('formats ORM session summaries honestly without coercing null to zero', () => {
    const complete = ormSummary(baseOrm());
    expect(complete).toEqual({
      sessions: '1 session',
      details: '5 statements in 1.5 ms · 1 flush, 1 auto-flush before a query (3.0 ms flushing) · at least 2 entities in context',
      warn: false,
    });

    const incomplete = ormSummary(
      baseOrm({
        statementsIncomplete: true,
        statements: null,
        statementMicros: null,
        autoFlushes: null,
        unknownFlushes: 1,
        flushMicros: null,
        autoFlushMicros: null,
        unknownFlushMicros: null,
        entitiesInContext: null,
      }),
    );
    expect(incomplete?.details).toBe(
      'statements unknown · 1 flush, auto-flushes unknown, 1 flush of unknown origin (flush time unknown) · entities in context unknown',
    );
    expect(incomplete?.warn).toBe(false);

    const upperBound = ormSummary(baseOrm({ autoFlushes: 3, entitiesInContext: 1, entitiesLowerBound: false }));
    expect(upperBound?.warn).toBe(true);
    expect(upperBound?.details).toContain('up to 1 entity in context');
  });

  it('clamps timeline bars inside [0, 100] and returns null when request duration is unavailable', () => {
    expect(timelineBar(10, 20_000, 40_000)).toEqual({ left: 25, width: 50 });
    expect(timelineBar(10, null, 40_000)).toEqual({ left: 25, width: null });
    expect(timelineBar(50, 20_000, 40_000)).toEqual({ left: 100, width: 0 });
    expect(timelineBar(10, 2_000, null)).toBeNull();
  });

  it('formats route standing, touched groups, deduplicated notes, and honest empty timeline text', () => {
    expect(
      routeStanding({
        route: 'GET /items',
        requests: 2,
        p50Micros: 10_000,
        p95Micros: 20_000,
        durationMicros: 12_000,
        standing: null,
        minimumRequests: 5,
      }),
    ).toEqual({
      standing: 'Too few requests to compare (2 of 5)',
      figures: 'p50 10 ms · p95 20 ms over 2 requests',
      slow: false,
    });
    expect(
      routeStanding({
        route: 'GET /items',
        requests: 10,
        p50Micros: 10_000,
        p95Micros: 20_000,
        durationMicros: 45_000,
        standing: 'ABOVE_P95',
        minimumRequests: 5,
      })?.slow,
    ).toBe(true);

    expect(
      touchedGroups({
        tables: ['items'],
        dataSources: [],
        transactions: [],
        caches: [],
        messages: [],
        restCalls: ['inventory.example.test'],
        logTemplates: [],
        models: [],
      }),
    ).toEqual([
      { key: 'tables', label: 'Tables', values: ['items'] },
      { key: 'restCalls', label: 'Hosts called', values: ['inventory.example.test'] },
    ]);

    expect(extraJournalNotes(['shared note'], ['shared note', 'journal only'])).toEqual(['journal only']);
    expect(emptyTimelineMessage('sampled')).toBe(
      'No work of this request is available here. Work of a switched-off panel is not shown.',
    );
    expect(emptyTimelineMessage('not-selected')).toBe(
      'No failed or slow work of this request is available here. Work of a switched-off panel is not shown.',
    );
    expect(emptyTimelineMessage('unknown')).toBe(
      'No work of this request is available here. Whether request sampling selected this request is unknown, so recorded work may be missing. Work of a switched-off panel is not shown.',
    );
  });

  it('slices long timelines to 200 rows at a time and accounts for trailing GC pauses', () => {
    const items = Array.from({ length: 1_000 }, (_, i) => ({
      source: i % 2 === 0 ? 'rest-client' : 'log',
      label: i % 2 === 0 ? 'GET api.example.test/v1/items/{…} → 200' : 'token=******',
      detail: null,
      offsetMillis: i,
      durationMicros: i % 2 === 0 ? 2_000 : null,
      severity: 'OK',
      thread: null,
      threadKind: null,
    }));
    const pauses = [
      { collector: 'Generation 2', gcId: 1, retained: true, offsetMillis: 10, pauseMillis: 2, cause: null },
      { collector: 'Generation 2', gcId: 2, retained: false, offsetMillis: null, pauseMillis: null, cause: null },
    ];

    expect(TIMELINE_PAGE_SIZE).toBe(200);
    const first = sliceTimeline(items, [], TIMELINE_PAGE_SIZE);
    expect(first.shown).toBe(200);
    expect(first.total).toBe(1_000);
    expect(first.remaining).toBe(800);
    expect(first.nextBatch).toBe(200);
    expect(timelineCountText(first.shown, first.total)).toBe('200 of 1,000 shown');

    const withGc = sliceTimeline(items.slice(0, 205), pauses, 200);
    expect(withGc.timeline).toHaveLength(200);
    expect(withGc.gcPauses).toHaveLength(0);
    expect(withGc.total).toBe(207);
    expect(withGc.remaining).toBe(7);
    expect(withGc.nextBatch).toBe(7);

    const expanded = sliceTimeline(items.slice(0, 205), pauses, 400);
    expect(expanded.timeline).toHaveLength(205);
    expect(expanded.gcPauses).toHaveLength(2);
    expect(expanded.remaining).toBe(0);
    expect(expanded.nextBatch).toBe(0);
  });
});

describe('runtimeInsights machine columns', () => {
  it('identifies BootUI and Python-specific machine evidence columns', () => {
    for (const col of ['Request', 'Call site', 'Call sites after the first transaction', 'Statement', 'HTTP call', 'Route', 'Thread', 'Call']) {
      expect(isMachineColumn(col)).toBe(true);
    }
    for (const col of ['Flush time (ms)', 'Pauses', 'Entities at a flush', 'Outcome']) {
      expect(isMachineColumn(col)).toBe(false);
    }
  });
});
