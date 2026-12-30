import { describe, expect, test } from 'vitest';
import { exactInteger, formatCounter, formatMicros, formatNumber } from '../../src/lib/exact';
import { display, oracleColumns, scopeOf, sorted } from '../../src/lib/oracleColumns';
import type { Column } from '../../src/lib/oracleColumns';

const column = (table: keyof typeof oracleColumns, key: string): Column =>
  (oracleColumns[table] as Column[]).find((c) => c.key === key)!;

describe('exact numbers', () => {
  test.each([
    ['9007199254740993', '9,007,199,254,740,993'],
    ['18446744073709551610', '18,446,744,073,709,551,610'],
    ['0', '0'],
    [47, '47'],
  ])('the counter %s keeps every digit', (value, shown) => {
    expect(formatCounter(value)).toBe(shown);
  });

  test.each([null, undefined, '', '1.5', '1e3', 'NaN', 1.5, 2 ** 53, true])('%s is no counter and shows as unknown', (value) => {
    expect(formatCounter(value)).toBe('—');
  });

  test('two neighbours above 2^53 stay different', () => {
    expect(exactInteger('9007199254740992')).not.toBe(exactInteger('9007199254740993'));
  });

  test.each([
    ['10000000', '10,000'],
    ['250049', '250'],
    ['250050', '250.1'],
    ['9007199254740993000', '9,007,199,254,740,993'],
    ['0', '0'],
    [null, '—'],
  ])('%s microseconds are %s milliseconds', (value, shown) => {
    expect(formatMicros(value)).toBe(shown);
  });

  test.each([[0, '0 ms'], [12.345, '12.35 ms'], [null, '—'], [Number.NaN, '—'], ['5', '—']])('%s is shown as %s', (value, shown) => {
    expect(formatNumber(value, ' ms')).toBe(shown);
  });
});

describe('cells', () => {
  test('a statement without text says that the text is withheld', () => {
    expect(display({ sqlText: null }, column('statements', 'sqlText'))).toBe('Withheld');
  });

  test('a missing boolean is unknown, not No', () => {
    expect(display({ supportsForeignKey: null }, column('indexes', 'supportsForeignKey'))).toBe('—');
  });

  test('a known boolean reads as a word', () => {
    expect(display({ supportsForeignKey: false }, column('indexes', 'supportsForeignKey'))).toBe('No');
  });

  test('a percentage and a ratio keep their zero', () => {
    expect([
      display({ usedPercentOfMax: 0 }, column('storage', 'usedPercentOfMax')),
      display({ rowsPerFetch: 9.96 }, column('statements', 'rowsPerFetch')),
    ]).toEqual(['0%', '10']);
  });

  test.each([['SCHEMA_QUOTA', 'Schema quota (SESSION_USER)'], ['NEW_SCOPE', 'NEW_SCOPE'], [null, 'Scope not reported']])(
    'the scope %s reads %s',
    (scope, shown) => {
      expect(scopeOf(scope)).toBe(shown);
    },
  );
});

describe('sorting', () => {
  const gets = column('statements', 'bufferGets');
  const rows = [null, '9007199254740993', '10', '9007199254740992'].map((bufferGets) => ({ bufferGets }));

  test.each([
    [false, ['10', '9007199254740992', '9007199254740993', null]],
    [true, ['9007199254740993', '9007199254740992', '10', null]],
  ])('counters sort by value and unknown comes last (descending: %s)', (descending, order) => {
    expect(sorted(rows, gets, descending).map((r) => r.bufferGets)).toEqual(order);
  });

  test('percentages sort as numbers', () => {
    const used = column('storage', 'usedPercentOfMax');
    expect(sorted([{ usedPercentOfMax: 9 }, { usedPercentOfMax: 80 }], used, true).map((r) => r.usedPercentOfMax)).toEqual([80, 9]);
  });

  test('the rows of the report are not reordered in place', () => {
    sorted(rows, gets, true);
    expect(rows[0]!.bufferGets).toBeNull();
  });
});
