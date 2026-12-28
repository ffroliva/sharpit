// @vitest-environment jsdom
import { expect, it } from 'vitest';
import { route } from '../../src/lib/route';

// The console first reads the route when the panel list arrives, some time after the module has read the hash.
it('gives the first subscriber a hash that changed while nobody listened', () => {
  location.hash = '#/mcp-server';
  let panel = '';
  route.subscribe((current) => (panel = current.panel))();
  expect(panel).toBe('mcp-server');
});
