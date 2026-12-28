// BootUI 2.8.0 mysqlFormat.js. Counters of a database travel as decimal strings and never pass through Number: two
// neighbours above 2^53 must still look and sort differently. What is not a whole number is unknown, never zero.
export const UNKNOWN = '—';

export function exactInteger(value: unknown): bigint | null {
  if (typeof value === 'number') return Number.isSafeInteger(value) ? BigInt(value) : null;
  if (typeof value !== 'string' || !/^-?\d+$/.test(value)) return null;
  return BigInt(value);
}

export function formatCounter(value: unknown): string {
  return exactInteger(value)?.toLocaleString('en-US') ?? UNKNOWN;
}

/** Microseconds as milliseconds with one decimal, rounded half up, without leaving whole numbers. */
export function formatMicros(value: unknown): string {
  const micros = exactInteger(value);
  if (micros === null) return UNKNOWN;
  const tenths = (micros + 50n) / 100n;
  const rest = tenths % 10n;
  const whole = (tenths / 10n).toLocaleString('en-US');
  return rest ? `${whole}.${rest}` : whole;
}

export function formatNumber(value: unknown, unit: string, digits = 2): string {
  return typeof value === 'number' && Number.isFinite(value)
    ? `${value.toLocaleString('en-US', { maximumFractionDigits: digits })}${unit}`
    : UNKNOWN;
}
