import { describe, expect, it } from 'vitest';
import { isWindowSampled, windowSummaryLine } from '../../src/lib/runtimeInsights';
import {
  FALLBACK_NOT_SAMPLED_NOTE,
  hasLeftOutRequests,
  isLeftOutProfileReason,
  isSamplingEnabled,
  profileNotSampledNote,
  requestsNotCheckedSentence,
  samplingBanner,
} from '../../src/lib/sampling';
import type { RuntimeInsightWindow, RuntimeJournalStatus } from '../../src/lib/types';

const baseStatus = (over: Partial<RuntimeJournalStatus> = {}): RuntimeJournalStatus => ({
  enabled: true,
  runId: 'run-1',
  retainedEvents: 10,
  evictedEvents: 0,
  droppedEvents: 0,
  adaptiveSamplingActive: false,
  samplingThresholdPerSecond: 0,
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
  it('treats sampling as off when disabled or threshold and unsampled are 0', () => {
    expect(isSamplingEnabled(null)).toBe(false);
    expect(isSamplingEnabled(baseStatus({ enabled: false, samplingThresholdPerSecond: 100 }))).toBe(false);
    expect(isSamplingEnabled(baseStatus())).toBe(false);
    expect(samplingBanner(baseStatus())).toBeNull();
    expect(hasLeftOutRequests(baseStatus(), [])).toBe(false);
  });

  it('formats quiet, active, left-out, and missing-count sampling banners', () => {
    expect(samplingBanner(baseStatus({ samplingThresholdPerSecond: 100, sampledRequests: 42 }))).toEqual({
      active: false,
      label: 'quiet',
      summary: 'Sampling: 42 of 42 requests recorded since the application started · threshold 100 requests/s',
    });
    expect(
      samplingBanner(baseStatus({ adaptiveSamplingActive: true, samplingThresholdPerSecond: 100, sampledRequests: 150, unsampledRequests: 2850 })),
    ).toEqual({
      active: true,
      label: 'active',
      summary: 'Sampling: 150 of 3,000 requests recorded since the application started · 2,850 left out · above 100 requests/s',
    });
    expect(
      samplingBanner(baseStatus({ adaptiveSamplingActive: true, samplingThresholdPerSecond: 100, sampledRequests: null, unsampledRequests: null })),
    ).toEqual({
      active: true,
      label: 'active',
      summary: 'Sampling: unknown of unknown requests recorded since the application started · left-out count unknown · above 100 requests/s',
    });
  });

  it('detects left-out requests from journal counts or activity warnings', () => {
    expect(hasLeftOutRequests(baseStatus({ samplingThresholdPerSecond: 100, sampledRequests: 10, unsampledRequests: 0 }))).toBe(false);
    expect(hasLeftOutRequests(baseStatus({ samplingThresholdPerSecond: 100, sampledRequests: 10, unsampledRequests: 1 }))).toBe(true);
    expect(hasLeftOutRequests(baseStatus({ adaptiveSamplingActive: true, samplingThresholdPerSecond: 100, unsampledRequests: null }))).toBe(true);
    expect(hasLeftOutRequests(null, ['Adaptive sampling kept 5 of 10 requests since the application started; ...'])).toBe(true);
  });

  it('prefers the server unsampled note and falls back when childrenSampled is false', () => {
    const serverNote = 'Request sampling did not select this request: only its failed and slow work and its evidence were recorded.';
    expect(profileNotSampledNote({ available: true, unavailableReason: null, request: null, sqlGroups: [], sqlCorrelationApproximate: false, exceptions: [], timing: null, notes: [serverNote] })).toBe(serverNote);
    expect(profileNotSampledNote({ available: true, unavailableReason: null, request: { childrenSampled: false }, sqlGroups: [], sqlCorrelationApproximate: false, exceptions: [], timing: null, notes: [] })).toBe(FALLBACK_NOT_SAMPLED_NOTE);
    expect(profileNotSampledNote({ available: true, unavailableReason: null, request: { childrenSampled: true }, sqlGroups: [], sqlCorrelationApproximate: false, exceptions: [], timing: null, notes: [] })).toBeNull();
  });

  it('distinguishes left-out unavailable reasons from eviction reasons', () => {
    expect(isLeftOutProfileReason('Request was not recorded because adaptive sampling left it out')).toBe(true);
    expect(isLeftOutProfileReason('The runtime journal did not record request r1 because adaptive sampling left it out.')).toBe(true);
    expect(isLeftOutProfileReason('Request is no longer in the buffer')).toBe(false);
    expect(isLeftOutProfileReason(null)).toBe(false);
  });

  it('extracts the Side Effects not-checked sentence only when the count is above 0', () => {
    expect(requestsNotCheckedSentence(['Request-value matching: 5 requests held values, 10 sink checks ran.'])).toBeNull();
    expect(
      requestsNotCheckedSentence([
        'Request-value matching: 5 requests held values, 10 sink checks ran. 0 requests that the request sampling did not select were not checked in full.',
      ]),
    ).toBeNull();
    expect(
      requestsNotCheckedSentence([
        'Request-value matching: 4 requests held values, 9 sink checks ran. 7 requests that the request sampling did not select were not checked in full.',
      ]),
    ).toBe('7 requests that the request sampling did not select were not checked in full.');
  });
});

describe('runtimeInsights window helpers', () => {
  it('hides the window summary line when sampling is off or unsampledRequests is absent', () => {
    expect(isWindowSampled(baseWindow({ unsampledRequests: 0 }))).toBe(false);
    expect(isWindowSampled({ ...baseWindow(), unsampledRequests: undefined })).toBe(false);
    expect(windowSummaryLine(baseWindow({ unsampledRequests: 0 }))).toBeNull();
  });

  it('formats sampled, sampled-and-evicted, singular, and unknown-count window lines', () => {
    expect(windowSummaryLine(baseWindow({ unsampledRequests: 480 }))).toBe(
      'Sampled window: 20 recorded requests · 120 retained events · 480 unsampled',
    );
    expect(windowSummaryLine(baseWindow({ evictedEvents: 15, unsampledRequests: 480 }))).toBe(
      'Sampled and evicted window: 20 recorded requests · 120 retained events · 15 evicted · 480 unsampled',
    );
    expect(windowSummaryLine(baseWindow({ requests: 1, retainedEvents: 1, unsampledRequests: 3 }))).toBe(
      'Sampled window: 1 recorded request · 1 retained event · 3 unsampled',
    );
    expect(windowSummaryLine(baseWindow({ unsampledRequests: null }))).toBe(
      'Sampled window: 20 recorded requests · 120 retained events · unsampled count unknown',
    );
    expect(windowSummaryLine(baseWindow({ requests: null, retainedEvents: null, evictedEvents: 15, unsampledRequests: null }))).toBe(
      'Sampled and evicted window: unknown recorded requests · unknown retained events · 15 evicted · unsampled count unknown',
    );
  });
});
