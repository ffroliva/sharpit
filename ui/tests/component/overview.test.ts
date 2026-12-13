// @vitest-environment jsdom
import { expect, it } from 'vitest';
import Overview from '../../src/views/Overview.svelte';
import { harness, json, until } from './support';

const h = harness();

it('links the Dependencies tile to the canonical route', async () => {
  h.route((url) => url === 'api/overview' ? json(200, {
    bootUiVersion: '0.12.0', applicationName: 'Demo', frameworkName: 'FastAPI', frameworkVersion: null,
    javaVersion: null, javaVendor: null, activeProfiles: [], defaultProfiles: [], webApplicationType: 'ASGI',
    serverPort: null, managementPort: null, contextPath: null, startupTimeMillis: null,
    activation: { enabled: true, localhostOnly: true, reason: 'test', warnings: [] }, openApiUrl: null,
  }) : undefined);
  h.mount(Overview);
  await until(() => expect(h.target.querySelector('a[href="#/dependencies"]')).not.toBeNull());
});
