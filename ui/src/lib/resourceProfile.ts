/**
 * Helpers for Runtime Insights' Profile resources session (ported from BootUI `utils/resourceProfile.js`):
 * an opt-in session whose samples of threads that were not waiting are joined to the requests that ran during it.
 */
import type {
  ResourceProfileState,
  RuntimeResourceProfile,
  RuntimeResourceProfileRoute,
} from './types';

export interface ResourceProfileRow extends RuntimeResourceProfileRoute {
  share: number;
  shareLabel: string;
  top: boolean;
}

export interface ProfileDiffBadge {
  status: 'GREW' | 'SHRANK' | 'NEW' | 'GONE';
  label: string;
  shortLabel: string;
  tone: 'danger' | 'ok' | 'warn' | 'muted';
}

const VALID_STATES = new Set<ResourceProfileState>(['IDLE', 'RUNNING', 'COMPLETED', 'FAILED', 'UNAVAILABLE']);

const DIFF_BADGES: Record<string, ProfileDiffBadge> = {
  GREW: { status: 'GREW', label: 'Grew', shortLabel: 'grew', tone: 'danger' },
  SHRANK: { status: 'SHRANK', label: 'Shrank', shortLabel: 'shrank', tone: 'ok' },
  NEW: { status: 'NEW', label: 'New', shortLabel: 'new', tone: 'warn' },
  GONE: { status: 'GONE', label: 'Gone', shortLabel: 'gone', tone: 'muted' },
};

function isRecord(value: unknown): value is Record<string, unknown> {
  return typeof value === 'object' && value !== null && !Array.isArray(value);
}

function isFiniteNumber(value: unknown): value is number {
  return typeof value === 'number' && Number.isFinite(value);
}

function isNonNegNumber(value: unknown): value is number {
  return isFiniteNumber(value) && value >= 0;
}

function isNullableNonNeg(value: unknown): boolean {
  return value === null || isNonNegNumber(value);
}

function isOptionalNullableNumber(value: unknown): boolean {
  return value === undefined || value === null || isFiniteNumber(value);
}

function isValidFrame(value: unknown): boolean {
  return isRecord(value) && typeof value.frame === 'string' && isNonNegNumber(value.samples);
}

function isValidRoute(value: unknown): boolean {
  return (
    isRecord(value) &&
    typeof value.route === 'string' &&
    isNonNegNumber(value.requests) &&
    isNonNegNumber(value.cpuSamples) &&
    isNullableNonNeg(value.allocatedBytes) &&
    isNullableNonNeg(value.pinnedEvents) &&
    isNullableNonNeg(value.pinnedDurationMicros) &&
    typeof value.virtualThreads === 'boolean' &&
    Array.isArray(value.hotFrames) &&
    value.hotFrames.every(isValidFrame) &&
    Array.isArray(value.pinnedFrames) &&
    value.pinnedFrames.every(isValidFrame)
  );
}

function isValidFrameDiff(value: unknown): boolean {
  return (
    isRecord(value) &&
    typeof value.frame === 'string' &&
    typeof value.status === 'string' &&
    ['baselineSamples', 'currentSamples', 'deltaSamples', 'baselineShare', 'currentShare', 'deltaShare'].every((k) =>
      isFiniteNumber(value[k]),
    )
  );
}

function isValidRouteDiff(value: unknown): boolean {
  return (
    isRecord(value) &&
    typeof value.route === 'string' &&
    typeof value.status === 'string' &&
    [
      'baselineRequests',
      'currentRequests',
      'deltaRequests',
      'baselineCpuSamples',
      'currentCpuSamples',
      'deltaCpuSamples',
      'baselineCpuShare',
      'currentCpuShare',
      'deltaCpuShare',
    ].every((k) => isFiniteNumber(value[k])) &&
    [
      'baselineAllocatedBytes',
      'currentAllocatedBytes',
      'deltaAllocatedBytes',
      'baselinePinnedEvents',
      'currentPinnedEvents',
      'deltaPinnedEvents',
      'baselinePinnedDurationMicros',
      'currentPinnedDurationMicros',
      'deltaPinnedDurationMicros',
    ].every((k) => isOptionalNullableNumber(value[k])) &&
    Array.isArray(value.frameChanges) &&
    value.frameChanges.every(isValidFrameDiff)
  );
}

function isValidComparison(value: unknown): boolean {
  if (value === undefined || value === null) return true;
  if (!isRecord(value)) return false;
  if (value.baselineSource !== 'PINNED' && value.baselineSource !== 'PREVIOUS_RECORDING') return false;
  if (value.baselineSampler !== undefined && value.baselineSampler !== null && typeof value.baselineSampler !== 'string') {
    return false;
  }
  if (!isOptionalNullableNumber(value.baselineStartedAt) || !isOptionalNullableNumber(value.baselineFinishedAt)) {
    return false;
  }
  if (!['baselineCpuSamples', 'deltaCpuSamples', 'baselineRequests', 'deltaRequests'].every((k) => isFiniteNumber(value[k]))) {
    return false;
  }
  if (
    !['baselinePinnedEvents', 'deltaPinnedEvents', 'baselinePinnedDurationMicros', 'deltaPinnedDurationMicros'].every((k) =>
      isOptionalNullableNumber(value[k]),
    )
  ) {
    return false;
  }
  if (value.routesOmitted !== undefined && !isNonNegNumber(value.routesOmitted)) return false;
  return Array.isArray(value.routes) && value.routes.every(isValidRouteDiff);
}

/** Whether a response looks like a resource profile rather than an error body. */
export function isResourceProfile(value: unknown): value is Pick<RuntimeResourceProfile, 'state' | 'routes'> {
  return isRecord(value) && typeof value.state === 'string' && Array.isArray(value.routes);
}

/** Structural guard for a full RuntimeResourceProfile DTO, allowing null allocation and pinning fields for Python. */
export function isValidResourceProfile(value: unknown): value is RuntimeResourceProfile {
  if (!isRecord(value) || !isResourceProfile(value)) return false;
  const record: Record<string, unknown> = value;
  if (!VALID_STATES.has(record.state as ResourceProfileState)) return false;
  if (!['reason', 'sampler'].every((k) => record[k] === null || typeof record[k] === 'string')) return false;
  if (!['startedAt', 'endsAt', 'finishedAt'].every((k) => record[k] === null || isFiniteNumber(record[k]))) return false;
  if (record.baselinePinned !== undefined && typeof record.baselinePinned !== 'boolean') return false;
  if (!['baselineStartedAt', 'baselineFinishedAt'].every((k) => isOptionalNullableNumber(record[k]))) return false;
  if (!isValidComparison(record.comparison)) return false;
  if (typeof record.virtualThreadPinningSupported !== 'boolean') return false;
  if (!Array.isArray(record.limitations) || !record.limitations.every((item) => typeof item === 'string')) return false;
  if (!['maxDurationSeconds', 'cpuSamples', 'outsideSamples', 'requests', 'routesOmitted'].every((k) => isNonNegNumber(record[k]))) {
    return false;
  }
  if (!['pinnedEvents', 'outsidePinnedEvents', 'pinnedDurationMicros'].every((k) => isNullableNonNeg(record[k]))) {
    return false;
  }
  return Array.isArray(record.routes) && record.routes.every(isValidRoute);
}

/** The sampler that ran, in words; never says "CPU time". */
export function samplerLabel(sampler: string | null | undefined): string | null {
  if (!sampler || !sampler.trim()) return null;
  if (sampler === 'jdk.ExecutionSample') return 'execution sampler';
  if (sampler === 'jdk.CPUTimeSample') return 'sampling profiler';
  return sampler.trim();
}

/** The share, in whole percent, of the session's samples taken while a request ran, or null without samples. */
export function requestShare(
  profile: Pick<RuntimeResourceProfile, 'cpuSamples' | 'outsideSamples'> | null | undefined,
): number | null {
  const total = profile?.cpuSamples ?? 0;
  if (total <= 0) return null;
  return Math.round((100 * Math.max(0, total - (profile?.outsideSamples ?? 0))) / total);
}

/** The share, in whole percent, of the session's samples taken outside requests, or null without samples. */
export function outsideShare(
  profile: Pick<RuntimeResourceProfile, 'cpuSamples' | 'outsideSamples'> | null | undefined,
): number | null {
  const total = profile?.cpuSamples ?? 0;
  if (total <= 0) return null;
  return Math.round((100 * Math.min(total, Math.max(0, profile?.outsideSamples ?? 0))) / total);
}

/** Whether a completed session ended before its scheduled end time. */
export function stoppedEarly(
  profile: Pick<RuntimeResourceProfile, 'state' | 'startedAt' | 'endsAt' | 'finishedAt'> | null | undefined,
): boolean {
  if (profile?.state !== 'COMPLETED') return false;
  if (profile.startedAt == null || profile.endsAt == null || profile.finishedAt == null) return false;
  return profile.endsAt > profile.startedAt && profile.finishedAt < profile.endsAt;
}

/** Formats a locale-grouped integer, or "—" when missing. */
export function formatNumber(n: number | null | undefined): string {
  if (n == null || !Number.isFinite(n)) return '—';
  return n.toLocaleString();
}

/** Formats bytes cleanly; null or invalid reads as "—", never as 0 B. */
export function formatBytes(bytes: number | null | undefined): string {
  if (bytes == null || !Number.isFinite(bytes) || bytes < 0) return '—';
  if (bytes < 1024) return `${Math.round(bytes)} B`;
  if (bytes < 1024 ** 2) return `${(bytes / 1024).toFixed(1)} KB`;
  if (bytes < 1024 ** 3) return `${(bytes / 1024 ** 2).toFixed(1)} MB`;
  if (bytes < 1024 ** 4) return `${(bytes / 1024 ** 3).toFixed(2)} GB`;
  return `${(bytes / 1024 ** 4).toFixed(2)} TB`;
}

/** Formats nanoseconds cleanly; null or invalid reads as "—". */
export function formatDurationNanos(nanos: number | null | undefined): string {
  if (nanos == null || !Number.isFinite(nanos) || nanos < 0) return '—';
  const ms = nanos / 1_000_000;
  if (ms < 1) return `${(nanos / 1000).toFixed(1)} µs`;
  if (ms < 1000) return `${ms.toFixed(1)} ms`;
  return `${(ms / 1000).toFixed(2)} s`;
}

/**
 * Summarizes virtual-thread carrier-pinning events when supported and measured, or returns null when unsupported
 * (always null in Python).
 */
export function pinningSummary(
  profile:
    | Partial<Pick<RuntimeResourceProfile, 'virtualThreadPinningSupported' | 'pinnedEvents' | 'outsidePinnedEvents' | 'pinnedDurationMicros'>>
    | null
    | undefined,
): string | null {
  if (!profile?.virtualThreadPinningSupported || profile.pinnedEvents == null) return null;
  const events = profile.pinnedEvents;
  if (events <= 0) return '0 virtual-thread pinned events (≥ 1 ms threshold).';
  const outside = profile.outsidePinnedEvents ?? 0;
  const duration =
    profile.pinnedDurationMicros == null ? 'unknown duration' : formatDurationNanos(profile.pinnedDurationMicros * 1000);
  const noun = events === 1 ? 'virtual-thread pinned event' : 'virtual-thread pinned events';
  return `${formatNumber(events)} ${noun} (${duration} total, ${formatNumber(outside)} outside requests).`;
}

/**
 * Each route with its share of the samples joined to requests, which sizes its bar, and whether it took the most.
 * Shares are rounded, and a route with samples never shows 0 %.
 */
export function profileRows(
  profile: Pick<RuntimeResourceProfile, 'routes'> | null | undefined,
): ResourceProfileRow[] {
  const routes = profile?.routes ?? [];
  const joined = routes.reduce((sum, route) => sum + (route.cpuSamples ?? 0), 0);
  const most = Math.max(0, ...routes.map((route) => route.cpuSamples ?? 0));
  return routes.map((route) => {
    const share = joined > 0 ? (100 * (route.cpuSamples ?? 0)) / joined : 0;
    return {
      ...route,
      share,
      shareLabel: route.cpuSamples > 0 ? `${Math.max(1, Math.round(share))} %` : '0 %',
      top: most > 0 && route.cpuSamples === most,
    };
  });
}

/** The whole seconds left before a running session ends on its own, never negative. */
export function remainingSeconds(
  profile: Partial<Pick<RuntimeResourceProfile, 'state' | 'endsAt'>> | null | undefined,
  now = Date.now(),
): number {
  if (profile?.state !== 'RUNNING' || profile.endsAt == null) return 0;
  return Math.max(0, Math.ceil((profile.endsAt - now) / 1000));
}

/** How far a running session has gone, in percent. */
export function elapsedPercent(
  profile: Partial<Pick<RuntimeResourceProfile, 'state' | 'startedAt' | 'endsAt'>> | null | undefined,
  now = Date.now(),
): number {
  if (profile?.state !== 'RUNNING' || profile.startedAt == null || profile.endsAt == null) return 0;
  const span = profile.endsAt - profile.startedAt;
  if (span <= 0) return 100;
  return Math.min(100, Math.max(0, Math.round((100 * (now - profile.startedAt)) / span)));
}

/** A session length in words, such as "30 seconds" or "2 minutes". */
export function durationLabel(seconds: number | null | undefined): string {
  const value = Number(seconds) || 0;
  if (value >= 60 && value % 60 === 0) {
    const minutes = value / 60;
    return `${minutes} ${minutes === 1 ? 'minute' : 'minutes'}`;
  }
  return `${value} ${value === 1 ? 'second' : 'seconds'}`;
}

/**
 * Shortens a frame by dropping leading package segments while keeping the innermost module/type, function, line,
 * and file basename when present; hover text carries the full frame string.
 */
export function frameLabel(frame: string | null | undefined): string {
  const value = String(frame ?? '');
  const suffixMatch = /^(.*?)(\s+\([^()]+\))$/.exec(value);
  const head = suffixMatch ? suffixMatch[1]! : value;
  const suffix = suffixMatch ? suffixMatch[2]! : '';
  let shortHead = head;
  const colonIdx = head.indexOf(':');
  if (colonIdx >= 0) {
    const lastColon = head.lastIndexOf(':');
    const afterLastColon = head.slice(lastColon + 1);
    if (colonIdx === lastColon && /^\d+$/.test(afterLastColon)) {
      const method = head.lastIndexOf('.', colonIdx);
      const type = method > 0 ? head.lastIndexOf('.', method - 1) : -1;
      shortHead = type >= 0 ? head.substring(type + 1) : head;
    } else {
      const modDot = head.lastIndexOf('.', colonIdx);
      shortHead = modDot >= 0 ? head.substring(modDot + 1) : head;
    }
  } else {
    const method = head.lastIndexOf('.');
    const type = method > 0 ? head.lastIndexOf('.', method - 1) : -1;
    shortHead = type >= 0 ? head.substring(type + 1) : head;
  }
  return `${shortHead}${suffix}`;
}

/** Accessible badge metadata for a route or hot-frame change, or null when unchanged. */
export function profileDiffBadge(status: string | null | undefined): ProfileDiffBadge | null {
  if (!status) return null;
  return DIFF_BADGES[status] ?? null;
}

/** Formats a share percentage, or "—" when missing. */
export function formatShare(value: number | null | undefined): string {
  if (value == null || !Number.isFinite(value)) return '—';
  return Number.isInteger(value) ? `${value} %` : `${value.toFixed(1)} %`;
}

/** Formats a signed integer count delta, such as "+36" or "−12", or "—" when missing. */
export function formatSignedCount(delta: number | null | undefined): string {
  if (delta == null || !Number.isFinite(delta)) return '—';
  if (delta === 0) return '0';
  return `${delta > 0 ? '+' : '−'}${formatNumber(Math.abs(delta))}`;
}

/** Formats a signed percentage-point delta, such as "+24.5 pts" or "−10 pts", or "—" when missing. */
export function formatSignedPoints(delta: number | null | undefined): string {
  if (delta == null || !Number.isFinite(delta)) return '—';
  if (delta === 0) return '0 pts';
  const abs = Math.abs(delta);
  const text = Number.isInteger(abs) ? String(abs) : abs.toFixed(1);
  return `${delta > 0 ? '+' : '−'}${text} pts`;
}

/** Formats a signed byte-count delta, such as "+512.0 KB" or "−1.2 MB", or "—" when missing. */
export function formatSignedBytes(delta: number | null | undefined): string {
  if (delta == null || !Number.isFinite(delta)) return '—';
  if (delta === 0) return '0 B';
  return `${delta > 0 ? '+' : '−'}${formatBytes(Math.abs(delta))}`;
}

/** Formats a signed microsecond duration delta, such as "+12.0 ms" or "−450.0 µs", or "—" when missing. */
export function formatSignedMicros(deltaMicros: number | null | undefined): string {
  if (deltaMicros == null || !Number.isFinite(deltaMicros)) return '—';
  if (deltaMicros === 0) return '0 ms';
  return `${deltaMicros > 0 ? '+' : '−'}${formatDurationNanos(Math.abs(deltaMicros) * 1000)}`;
}
