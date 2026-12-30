import { describe, expect, it } from 'vitest';
import {
  durationLabel,
  elapsedPercent,
  formatBytes,
  formatDurationNanos,
  formatShare,
  formatSignedBytes,
  formatSignedCount,
  formatSignedMicros,
  formatSignedPoints,
  frameLabel,
  isResourceProfile,
  isValidResourceProfile,
  outsideShare,
  pinningSummary,
  profileDiffBadge,
  profileRows,
  remainingSeconds,
  requestShare,
  samplerLabel,
  stoppedEarly,
} from '../../src/lib/resourceProfile';

const baseProfile = {
  state: 'UNAVAILABLE',
  reason: 'sharpit has no resource sampler.',
  sampler: null,
  startedAt: null,
  endsAt: null,
  finishedAt: null,
  maxDurationSeconds: 30,
  cpuSamples: 0,
  outsideSamples: 0,
  requests: 0,
  virtualThreadPinningSupported: false,
  pinnedEvents: 0,
  outsidePinnedEvents: 0,
  pinnedDurationMicros: 0,
  routes: [],
  routesOmitted: 0,
  limitations: [],
  baselinePinned: false,
  baselineStartedAt: null,
  baselineFinishedAt: null,
  comparison: null,
};

describe('resource profile helpers', () => {
  // ported: resourceProfile.test.js "recognizes a profile and names its sampler"
  it('recognizes a profile and names its sampler without saying CPU time', () => {
    expect(isResourceProfile({ state: 'IDLE', routes: [] })).toBe(true);
    expect(isResourceProfile({ error: 'denied' })).toBe(false);
    expect(samplerLabel('jdk.ExecutionSample')).toBe('execution sampler');
    expect(samplerLabel('jdk.CPUTimeSample')).not.toMatch(/cpu[- ]time/i);
    expect(samplerLabel('sys._current_frames')).toBe('sys._current_frames');
    expect(samplerLabel('')).toBeNull();
    expect(samplerLabel(null)).toBeNull();
  });

  // ported: resourceProfile.test.js "sizes each route by its share of the samples joined to requests, never showing 0 % for a sampled route"
  it('sizes each route by its share of the samples joined to requests, never showing 0 % for a sampled route', () => {
    const rows = profileRows({
      routes: [
        { route: 'GET /a', requests: 5, cpuSamples: 297, allocatedBytes: null, virtualThreads: false, hotFrames: [], pinnedEvents: null, pinnedDurationMicros: null, pinnedFrames: [] },
        { route: 'GET /b', requests: 1, cpuSamples: 2, allocatedBytes: null, virtualThreads: false, hotFrames: [], pinnedEvents: null, pinnedDurationMicros: null, pinnedFrames: [] },
        { route: 'GET /c', requests: 1, cpuSamples: 0, allocatedBytes: null, virtualThreads: false, hotFrames: [], pinnedEvents: null, pinnedDurationMicros: null, pinnedFrames: [] },
      ],
    });
    expect(rows.map((row) => row.shareLabel)).toEqual(['99 %', '1 %', '0 %']);
    expect(rows.map((row) => row.top)).toEqual([true, false, false]);
    expect(profileRows(null)).toEqual([]);
  });

  // ported: resourceProfile.test.js "states the share of samples taken during requests"
  it('states the share of samples taken during and outside requests', () => {
    expect(requestShare({ cpuSamples: 200, outsideSamples: 50 })).toBe(75);
    expect(outsideShare({ cpuSamples: 200, outsideSamples: 50 })).toBe(25);
    expect(requestShare({ cpuSamples: 0, outsideSamples: 0 })).toBeNull();
    expect(outsideShare({ cpuSamples: 0, outsideSamples: 0 })).toBeNull();
  });

  // ported: resourceProfile.test.js "counts a running session down and never past its end"
  it('counts a running session down and never past its end', () => {
    const running = { state: 'RUNNING' as const, startedAt: 0, endsAt: 30_000 };
    expect(remainingSeconds(running, 10_500)).toBe(20);
    expect(elapsedPercent(running, 15_000)).toBe(50);
    expect(remainingSeconds(running, 40_000)).toBe(0);
    expect(elapsedPercent(running, 40_000)).toBe(100);
    expect(remainingSeconds({ state: 'COMPLETED', endsAt: 30_000 }, 0)).toBe(0);
  });

  // ported: resourceProfile.test.js "says a session length in words"
  it('says a session length in words across the 1 s to 600 s setting range', () => {
    expect(durationLabel(1)).toBe('1 second');
    expect(durationLabel(30)).toBe('30 seconds');
    expect(durationLabel(60)).toBe('1 minute');
    expect(durationLabel(120)).toBe('2 minutes');
    expect(durationLabel(90)).toBe('90 seconds');
    expect(durationLabel(600)).toBe('10 minutes');
  });

  // ported: resourceProfile.test.js "drops the package of a frame and keeps its class, method, and line"
  it('shortens both BootUI frames and Python module/function/file/line frames', () => {
    expect(frameLabel('com.example.orders.OrderService.price:42')).toBe('OrderService.price:42');
    expect(frameLabel('com.example.OrderService.price')).toBe('OrderService.price');
    expect(frameLabel('Main.run:3')).toBe('Main.run:3');
    expect(frameLabel('app.orders.service.price (service.py:42)')).toBe('service.price (service.py:42)');
    expect(frameLabel('app.orders.service:OrderService.price (service.py:42)')).toBe('service:OrderService.price (service.py:42)');
    expect(frameLabel('orders.price (orders.py:7)')).toBe('orders.price (orders.py:7)');
  });

  // ported: resourceProfile.test.js "summarizes virtual-thread pinning when the runtime supports jdk.VirtualThreadPinned"
  it('summarizes virtual-thread pinning only when supported and non-null', () => {
    expect(pinningSummary({ virtualThreadPinningSupported: false, pinnedEvents: 0 })).toBeNull();
    expect(pinningSummary({ virtualThreadPinningSupported: false, pinnedEvents: null })).toBeNull();
    expect(pinningSummary({ virtualThreadPinningSupported: true, pinnedEvents: null })).toBeNull();
    expect(pinningSummary({ virtualThreadPinningSupported: true, pinnedEvents: 0, outsidePinnedEvents: 0 })).toBe(
      '0 virtual-thread pinned events (≥ 1 ms threshold).',
    );
    expect(
      pinningSummary({
        virtualThreadPinningSupported: true,
        pinnedEvents: 1,
        outsidePinnedEvents: 0,
        pinnedDurationMicros: 4_500,
      }),
    ).toBe('1 virtual-thread pinned event (4.5 ms total, 0 outside requests).');
    expect(
      pinningSummary({
        virtualThreadPinningSupported: true,
        pinnedEvents: 3,
        outsidePinnedEvents: 1,
        pinnedDurationMicros: 18_200,
      }),
    ).toBe('3 virtual-thread pinned events (18.2 ms total, 1 outside requests).');
  });

  it('detects whether a completed session stopped early', () => {
    expect(stoppedEarly({ state: 'COMPLETED', startedAt: 1_000, endsAt: 31_000, finishedAt: 20_000 })).toBe(true);
    expect(stoppedEarly({ state: 'COMPLETED', startedAt: 1_000, endsAt: 31_000, finishedAt: 31_000 })).toBe(false);
    expect(stoppedEarly({ state: 'COMPLETED', startedAt: 1_000, endsAt: 31_000, finishedAt: 31_100 })).toBe(false);
    expect(stoppedEarly({ state: 'RUNNING', startedAt: 1_000, endsAt: 31_000, finishedAt: null })).toBe(false);
  });

  it('validates the UNAVAILABLE floor and Python DTOs with null allocation and pinning, rejecting malformed payloads', () => {
    expect(isValidResourceProfile(baseProfile)).toBe(true);
    expect(
      isValidResourceProfile({
        ...baseProfile,
        state: 'COMPLETED',
        reason: null,
        sampler: 'sys._current_frames',
        startedAt: 1_000,
        endsAt: 31_000,
        finishedAt: 31_050,
        cpuSamples: 100,
        outsideSamples: 20,
        requests: 4,
        pinnedEvents: null,
        outsidePinnedEvents: null,
        pinnedDurationMicros: null,
        routes: [
          {
            route: 'GET /orders',
            requests: 4,
            cpuSamples: 80,
            allocatedBytes: null,
            virtualThreads: false,
            hotFrames: [{ frame: 'app.orders.list (orders.py:12)', samples: 60 }],
            pinnedEvents: null,
            pinnedDurationMicros: null,
            pinnedFrames: [],
          },
        ],
        comparison: {
          baselineSource: 'PREVIOUS_RECORDING',
          baselineSampler: 'sys._current_frames',
          baselineStartedAt: 100,
          baselineFinishedAt: 900,
          baselineCpuSamples: 50,
          deltaCpuSamples: 50,
          baselineRequests: 2,
          deltaRequests: 2,
          baselinePinnedEvents: null,
          deltaPinnedEvents: null,
          baselinePinnedDurationMicros: null,
          deltaPinnedDurationMicros: null,
          routesOmitted: 0,
          routes: [
            {
              route: 'GET /orders',
              status: 'GREW',
              baselineRequests: 2,
              currentRequests: 4,
              deltaRequests: 2,
              baselineCpuSamples: 40,
              currentCpuSamples: 80,
              deltaCpuSamples: 40,
              baselineCpuShare: 80,
              currentCpuShare: 100,
              deltaCpuShare: 20,
              baselineAllocatedBytes: null,
              currentAllocatedBytes: null,
              deltaAllocatedBytes: null,
              baselinePinnedEvents: null,
              currentPinnedEvents: null,
              deltaPinnedEvents: null,
              baselinePinnedDurationMicros: null,
              currentPinnedDurationMicros: null,
              deltaPinnedDurationMicros: null,
              frameChanges: [
                {
                  frame: 'app.orders.list (orders.py:12)',
                  status: 'GREW',
                  baselineSamples: 20,
                  currentSamples: 60,
                  deltaSamples: 40,
                  baselineShare: 50,
                  currentShare: 75,
                  deltaShare: 25,
                },
              ],
            },
          ],
        },
      }),
    ).toBe(true);

    expect(isValidResourceProfile({ error: 'denied' })).toBe(false);
    expect(isValidResourceProfile({ ...baseProfile, state: 'SURPRISE' })).toBe(false);
    expect(isValidResourceProfile({ ...baseProfile, routes: [{ route: 'GET /incomplete' }] })).toBe(false);
  });

  it('formats badges, bytes, durations, shares, and signed deltas without turning null into zero', () => {
    expect(profileDiffBadge('GREW')).toEqual({ status: 'GREW', label: 'Grew', shortLabel: 'grew', tone: 'danger' });
    expect(profileDiffBadge('SHRANK')).toEqual({ status: 'SHRANK', label: 'Shrank', shortLabel: 'shrank', tone: 'ok' });
    expect(profileDiffBadge('NEW')).toEqual({ status: 'NEW', label: 'New', shortLabel: 'new', tone: 'warn' });
    expect(profileDiffBadge('GONE')).toEqual({ status: 'GONE', label: 'Gone', shortLabel: 'gone', tone: 'muted' });
    expect(profileDiffBadge('UNCHANGED')).toBeNull();

    expect(formatBytes(null)).toBe('—');
    expect(formatBytes(5 * 1024 * 1024)).toBe('5.0 MB');
    expect(formatDurationNanos(null)).toBe('—');
    expect(formatDurationNanos(12_000_000)).toBe('12.0 ms');
    expect(formatShare(90)).toBe('90 %');
    expect(formatShare(79.2)).toBe('79.2 %');
    expect(formatShare(null)).toBe('—');

    expect(formatSignedCount(36)).toBe('+36');
    expect(formatSignedCount(-12)).toBe('−12');
    expect(formatSignedCount(0)).toBe('0');
    expect(formatSignedCount(null)).toBe('—');

    expect(formatSignedPoints(24.5)).toBe('+24.5 pts');
    expect(formatSignedPoints(-10)).toBe('−10 pts');
    expect(formatSignedPoints(null)).toBe('—');

    expect(formatSignedBytes(4 * 1024 * 1024)).toBe('+4.0 MB');
    expect(formatSignedBytes(-1024)).toBe('−1.0 KB');
    expect(formatSignedBytes(null)).toBe('—');

    expect(formatSignedMicros(14_000)).toBe('+14.0 ms');
    expect(formatSignedMicros(-450)).toBe('−450.0 µs');
    expect(formatSignedMicros(null)).toBe('—');
  });
});
