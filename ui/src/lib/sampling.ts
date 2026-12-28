import type { RequestProfile, RuntimeJournalStatus } from './types';

export const FALLBACK_NOT_SAMPLED_NOTE = 'Kept because it failed or was slow. Its SQL was not recorded.';

const NOT_SAMPLED_PREFIX = 'Request sampling did not select this request';
const ADAPTIVE_WARNING_PREFIX = 'Adaptive sampling kept ';
const LEFT_OUT_MARKER = 'adaptive sampling left it out';
const NOT_CHECKED_RE = /\b(\d[\d,]*)\s+requests?\s+that the request sampling did not select were not checked in full\./;

const validCount = (value: number | null | undefined): number | null =>
  typeof value === 'number' && Number.isFinite(value) && value >= 0 ? value : null;

/** Whether the runtime journal status indicates adaptive sampling is enabled. */
export function isSamplingEnabled(status: RuntimeJournalStatus | null | undefined): boolean {
  if (!status || !status.enabled) return false;
  const threshold = validCount(status.samplingThresholdPerSecond);
  const unsampled = validCount(status.unsampledRequests);
  return (
    status.adaptiveSamplingActive === true ||
    (threshold !== null && threshold > 0) ||
    (unsampled !== null && unsampled > 0)
  );
}

/** Whether adaptive sampling has left out requests (or the left-out count is unknown while sampling is on). */
export function hasLeftOutRequests(
  status: RuntimeJournalStatus | null | undefined,
  warnings: readonly string[] | null | undefined = [],
): boolean {
  if ((warnings ?? []).some((w) => w.startsWith(ADAPTIVE_WARNING_PREFIX))) return true;
  if (!isSamplingEnabled(status)) return false;
  const unsampled = validCount(status?.unsampledRequests);
  return unsampled === null || unsampled > 0;
}

export interface SamplingBanner {
  active: boolean;
  label: 'active' | 'quiet';
  summary: string;
}

/**
 * Formats the Live Activity sampling status line from `/activity/journal`, covering the whole run since the
 * application started. Returns `null` when sampling is off. Missing counts render as "unknown", never as `0`.
 */
export function samplingBanner(status: RuntimeJournalStatus | null | undefined): SamplingBanner | null {
  if (!status || !isSamplingEnabled(status)) return null;
  const active = status.adaptiveSamplingActive === true;
  const sampled = validCount(status.sampledRequests);
  const unsampled = validCount(status.unsampledRequests);
  const total = sampled !== null && unsampled !== null ? sampled + unsampled : null;
  const threshold = validCount(status.samplingThresholdPerSecond);

  const keptText = sampled !== null ? sampled.toLocaleString() : 'unknown';
  const totalText = total !== null ? total.toLocaleString() : 'unknown';
  const parts = [`Sampling: ${keptText} of ${totalText} requests recorded since the application started`];

  if (unsampled === null) {
    parts.push('left-out count unknown');
  } else if (unsampled > 0) {
    parts.push(`${unsampled.toLocaleString()} left out`);
  }

  if (threshold !== null && threshold > 0) {
    parts.push(`${active ? 'above' : 'threshold'} ${threshold.toLocaleString()} requests/s`);
  }

  return { active, label: active ? 'active' : 'quiet', summary: parts.join(' · ') };
}

/** Returns the server's unsampled-request note from a request profile, or `null` when the request was sampled. */
export function profileNotSampledNote(profile: RequestProfile | null | undefined): string | null {
  if (!profile) return null;
  const serverNote = (profile.notes ?? []).find((n) => n.startsWith(NOT_SAMPLED_PREFIX));
  if (serverNote) return serverNote;
  if (profile.request?.childrenSampled === false) return FALLBACK_NOT_SAMPLED_NOTE;
  return null;
}

/** Whether an unavailable profile reason explains that adaptive sampling left the request out. */
export function isLeftOutProfileReason(reason: string | null | undefined): boolean {
  return typeof reason === 'string' && reason.toLowerCase().includes(LEFT_OUT_MARKER);
}

/** Extracts the server's "N requests ... were not checked in full." sentence when N > 0, else `null` (hidden at 0). */
export function requestsNotCheckedSentence(limitations: readonly string[] | null | undefined): string | null {
  for (const line of limitations ?? []) {
    const match = NOT_CHECKED_RE.exec(line);
    if (!match) continue;
    const count = Number(match[1]!.replaceAll(',', ''));
    if (Number.isFinite(count) && count > 0) return match[0];
  }
  return null;
}
