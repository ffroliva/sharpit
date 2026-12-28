// @vitest-environment jsdom
import { describe, expect, it } from 'vitest';
import { canonicalHash, href, panelId, parse } from '../../src/lib/route';

describe('parse', () => {
  it('reads the panel and the filter', () => {
    expect(parse('#/loggers?q=app.db')).toEqual({ panel: 'loggers', q: 'app.db' });
  });
  it('redirects the old vulnerabilities route to the Dependencies route', () => {
    expect(parse('#/vulnerabilities?q=jinja')).toEqual({ panel: 'dependencies', q: 'jinja' });
    expect(canonicalHash('#/vulnerabilities?q=jinja')).toBe('#/dependencies?q=jinja');
    expect(href('vulnerabilities')).toBe('#/dependencies');
  });
  it('maps Dependencies to the server vulnerabilities panel id', () => {
    expect(panelId('dependencies')).toBe('vulnerabilities');
  });
  it('round-trips href', () => {
    expect(parse(href('a b', 'x&y'))).toEqual({ panel: 'a b', q: 'x&y' });
  });
  it('falls back to the raw text for a malformed escape instead of throwing', () => {
    expect(parse('#/%E0%A4%A?q=x')).toEqual({ panel: '%E0%A4%A', q: 'x' });
    expect(parse('#/%')).toEqual({ panel: '%', q: '' });
  });
  it('reads an explicit request query parameter without adding it when absent', () => {
    expect(parse('#/activity?request=req-left-out')).toEqual({ panel: 'activity', q: '', request: 'req-left-out' });
    expect(parse('#/activity?q=foo')).toEqual({ panel: 'activity', q: 'foo' });
  });
});
