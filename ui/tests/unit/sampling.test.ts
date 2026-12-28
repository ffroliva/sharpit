import { describe, expect, it } from 'vitest';
import { isWindowSampled, windowSummaryLine } from '../../src/lib/runtimeInsights';
import {
  UNKNOWN_NOT_CHECKED_WARNING,
  encodeRequestIdPath,
  hasNotSelectedRequests,
  isRequestIdCandidate,
  requestSamplingState,
  requestsNotCheckedNotice,
  samplingBanner,
} from '../../src/lib/sampling';
import type { ActivitySampling, RuntimeInsightWindow } from '../../src/lib/types';

const baseSampling = (over: Partial<ActivitySampling> = {}): ActivitySampling => ({
  aboveThreshold: false,
  thresholdPerSecond: 100,
  sampledRequests: 0,
  unsampledRequests: 0,
  ...over,
});

const baseWindow = (over: Partial<RuntimeInsightWindow> = {}): RuntimeInsightWindow => ({
  runId: 'run-1',
  firstEventAt: 1_700_000_000_000,
  lastEventAt: 1_700_000_060_000,
  retainedEvents: 120,
  requests: 20,
  evictedEvents: 0,
  droppedEvents: 0,
  unsampledRequests: 0,
  ...over,
});

describe('sampling helpers', () => {
  it('reads null as sampling off and a missing value as unknown', () => {
    expect(samplingBanner(null)).toBeNull();
    expect(hasNotSelectedRequests(null)).toBe(false);
    expect(samplingBanner(undefined)).toEqual({
      state: 'unknown',
      summary: 'Sampling: unknown of unknown requests selected · not-selected count unknown',
    });
    expect(hasNotSelectedRequests(undefined)).toBe(true);
  });

  it('formats quiet, active, load-fallen, and unknown sampling banners using selected and not selected', () => {
    expect(samplingBanner(baseSampling({ sampledRequests: 42 }))).toEqual({
      state: 'quiet',
      summary: 'Sampling: 42 of 42 requests selected · now at or below 100 requests/s',
    });
    expect(samplingBanner(baseSampling({ aboveThreshold: true, sampledRequests: 150, unsampledRequests: 2850 }))).toEqual({
      state: 'active',
      summary: 'Sampling: 150 of 3,000 requests selected · 2,850 not selected · now above 100 requests/s',
    });
    expect(samplingBanner(baseSampling({ aboveThreshold: false, sampledRequests: 170, unsampledRequests: 2850 }))).toEqual({
      state: 'quiet',
      summary: 'Sampling: 170 of 3,020 requests selected · 2,850 not selected · now at or below 100 requests/s',
    });
    expect(
      samplingBanner(baseSampling({ aboveThreshold: null, sampledRequests: null, unsampledRequests: null })),
    ).toEqual({
      state: 'unknown',
      summary: 'Sampling: unknown of unknown requests selected · not-selected count unknown · threshold 100 requests/s',
    });
  });

  it('detects not-selected requests from structured unsampledRequests only', () => {
    expect(hasNotSelectedRequests(baseSampling({ sampledRequests: 10, unsampledRequests: 0 }))).toBe(false);
    expect(hasNotSelectedRequests(baseSampling({ sampledRequests: 10, unsampledRequests: 1 }))).toBe(true);
    expect(hasNotSelectedRequests(baseSampling({ sampledRequests: 10, unsampledRequests: null }))).toBe(true);
  });

  it('reads childrenSampled directly and treats missing or null as unknown', () => {
    const base = {
      available: true,
      unavailableReason: null,
      request: null,
      sqlGroups: [],
      sqlCorrelationApproximate: false,
      exceptions: [],
      timing: null,
      notes: [],
    };
    expect(requestSamplingState({ ...base, childrenSampled: true })).toBe('sampled');
    expect(requestSamplingState({ ...base, childrenSampled: false })).toBe('not-selected');
    expect(requestSamplingState({ ...base, childrenSampled: null })).toBe('unknown');
    expect(requestSamplingState(base)).toBe('unknown');
  });

  it('recognizes only 16-hex request ids and encodes dot-segment ids safely', () => {
    expect(isRequestIdCandidate('0123456789abcdef')).toBe(true);
    expect(isRequestIdCandidate('  ABCDEF0123456789  ')).toBe(true);
    expect(isRequestIdCandidate('SELECT * FROM owners')).toBe(false);
    expect(isRequestIdCandidate('/owners/1')).toBe(false);
    expect(isRequestIdCandidate('..')).toBe(false);

    expect(encodeRequestIdPath('0123456789abcdef')).toBe('0123456789abcdef');
    expect(encodeRequestIdPath('..')).toBe('%252E%252E');
    expect(encodeRequestIdPath('.')).toBe('%252E');
    expect(new URL(`api/activity/request/${encodeRequestIdPath('..')}`, 'http://localhost/sharpit/').pathname).toBe(
      '/sharpit/api/activity/request/%252E%252E',
    );
  });

  it('formats Side Effects not-checked warning from structured requestsNotSampled and warns on null or missing', () => {
    expect(requestsNotCheckedNotice(0)).toBeNull();
    expect(requestsNotCheckedNotice(1)).toBe('1 request that request sampling did not select was not checked in full.');
    expect(requestsNotCheckedNotice(7)).toBe('7 requests that request sampling did not select were not checked in full.');
    expect(requestsNotCheckedNotice(null)).toBe(UNKNOWN_NOT_CHECKED_WARNING);
    expect(requestsNotCheckedNotice(undefined)).toBe(UNKNOWN_NOT_CHECKED_WARNING);
    expect(requestsNotCheckedNotice(-1)).toBe(UNKNOWN_NOT_CHECKED_WARNING);
  });
});

describe('runtimeInsights window helpers', () => {
  it('hides the window summary line only when unsampledRequests is known 0', () => {
    expect(isWindowSampled(baseWindow({ unsampledRequests: 0 }))).toBe(false);
    expect(windowSummaryLine(baseWindow({ unsampledRequests: 0 }))).toBeNull();
    expect(isWindowSampled({ ...baseWindow(), unsampledRequests: undefined })).toBe(true);
    expect(isWindowSampled(baseWindow({ unsampledRequests: null }))).toBe(true);
  });

  it('formats sampled, sampled-and-evicted, singular, and unknown-count window lines', () => {
    expect(windowSummaryLine(baseWindow({ unsampledRequests: 480 }))).toBe(
      'Sampled window: 20 recorded requests · 120 retained events · 480 not selected',
    );
    expect(windowSummaryLine(baseWindow({ evictedEvents: 15, unsampledRequests: 480 }))).toBe(
      'Sampled and evicted window: 20 recorded requests · 120 retained events · 15 evicted · 480 not selected',
    );
    expect(windowSummaryLine(baseWindow({ requests: 1, retainedEvents: 1, unsampledRequests: 3 }))).toBe(
      'Sampled window: 1 recorded request · 1 retained event · 3 not selected',
    );
    expect(windowSummaryLine(baseWindow({ unsampledRequests: null }))).toBe(
      'Sampled window: 20 recorded requests · 120 retained events · not-selected count unknown',
    );
    expect(windowSummaryLine(baseWindow({ requests: null, retainedEvents: null, evictedEvents: 15, unsampledRequests: null }))).toBe(
      'Sampled and evicted window: unknown recorded requests · unknown retained events · 15 evicted · not-selected count unknown',
    );
  });
});
