import type { ActivitySampling, RequestProfile } from './types';

export const NOT_SELECTED_PROFILE_WARNING =
  'Not selected by request sampling: the total SQL time and its share are unknown.';

export const UNKNOWN_SAMPLED_PROFILE_WARNING =
  'Whether request sampling selected this request is unknown: SQL can be missing here, so its total time and share are unknown.';

export const UNKNOWN_NOT_CHECKED_WARNING =
  'How many requests that request sampling did not select were not checked in full is unknown.';

const REQUEST_ID_RE = /^[0-9a-f]{16}$/i;

const validCount = (value: number | null | undefined): number | null =>
  typeof value === 'number' && Number.isFinite(value) && value >= 0 ? value : null;

const shown = (value: number | null): string => value?.toLocaleString() ?? 'unknown';

/** Whether some requests were not selected, or it is not known. `null` is the server's "sampling is off". */
export function hasNotSelectedRequests(sampling: ActivitySampling | null | undefined): boolean {
  return sampling !== null && validCount(sampling?.unsampledRequests) !== 0;
}

export interface SamplingBanner {
  state: 'active' | 'quiet' | 'unknown';
  summary: string;
}

function samplingState(above: boolean | null | undefined): SamplingBanner['state'] {
  if (above === true) return 'active';
  if (above === false) return 'quiet';
  return 'unknown';
}

/** The Live Activity sampling line, or `null` when sampling is off. What is missing reads "unknown", never `0`. */
export function samplingBanner(sampling: ActivitySampling | null | undefined): SamplingBanner | null {
  if (sampling === null) return null;
  const state = samplingState(sampling?.aboveThreshold);
  const selected = validCount(sampling?.sampledRequests);
  const notSelected = validCount(sampling?.unsampledRequests);
  const threshold = validCount(sampling?.thresholdPerSecond);
  const total = selected !== null && notSelected !== null ? selected + notSelected : null;

  const parts = [`Sampling: ${shown(selected)} of ${shown(total)} requests selected`];
  if (notSelected === null) parts.push('not-selected count unknown');
  else if (notSelected > 0) parts.push(`${shown(notSelected)} not selected`);
  if (threshold !== null) {
    const now = { active: 'now above', quiet: 'now at or below', unknown: 'threshold' }[state];
    parts.push(`${now} ${shown(threshold)} requests/s`);
  }
  return { state, summary: parts.join(' · ') };
}

export type RequestSamplingState = 'sampled' | 'not-selected' | 'unknown';

/** Reads `childrenSampled` from the request profile; missing or null reads as unknown, never as sampled. */
export function requestSamplingState(profile: RequestProfile | null | undefined): RequestSamplingState {
  if (profile?.childrenSampled === true) return 'sampled';
  if (profile?.childrenSampled === false) return 'not-selected';
  return 'unknown';
}

/** Whether filter text looks like a sharpit 16-hex request identifier. */
export function isRequestIdCandidate(text: string): boolean {
  return REQUEST_ID_RE.test(text.trim());
}

/**
 * Encodes a request id for a single path segment under `api/activity/request/`.
 * Dot segments (`.` and `..`) are double-encoded because WHATWG URL normalization collapses both `.` and `%2E`.
 */
export function encodeRequestIdPath(id: string): string {
  const encoded = encodeURIComponent(id);
  return encoded === '.' || encoded === '..' ? encoded.replaceAll('.', '%252E') : encoded;
}

/**
 * Formats the Side Effects not-checked warning from structured `requestsNotSampled`.
 * Known `0` hides the warning; positive counts name the count; null or missing reads as unknown and warns.
 */
export function requestsNotCheckedNotice(count: number | null | undefined): string | null {
  const valid = validCount(count);
  if (valid === null) return UNKNOWN_NOT_CHECKED_WARNING;
  if (valid === 0) return null;
  return valid === 1
    ? '1 request that request sampling did not select was not checked in full.'
    : `${valid.toLocaleString()} requests that request sampling did not select were not checked in full.`;
}
