<script lang="ts">
  import AdvisorPanel from '../components/AdvisorPanel.svelte';
  import { del, errorText, get, post } from '../lib/api';
  import { scannedWhen } from '../lib/format';
  import type { Panel, RestApiExposure, RestApiExposureEndpoint, RestApiReport, ViolationsPage } from '../lib/types';

  let { panel }: { panel: Panel } = $props();

  let report = $state<RestApiReport | null>(null);
  let loadError = $state<string | null>(null);
  let exposureFilter = $state('all');

  const exposureEndpoints = $derived((Array.isArray(report?.exposure?.endpoints) ? report.exposure.endpoints : []).filter((endpoint) => {
    if (!endpoint || typeof endpoint !== 'object') return false;
    if (exposureFilter === 'undocumented') return endpoint.undocumented === true;
    if (exposureFilter === 'unauthenticated') return endpoint.unauthenticatedMutation === true;
    if (exposureFilter === 'unknown') return ['UNKNOWN', 'UNAVAILABLE'].includes(endpoint.documentation ?? '') || (endpoint.authentication ?? 'UNKNOWN') === 'UNKNOWN';
    return true;
  }));
  // A zero is a result only when every listed route has authentication evidence; sharpit never infers PUBLIC.
  const unauthenticatedCounted = (exposure: RestApiExposure) =>
    typeof exposure.unauthenticatedMutationCount === 'number' && (exposure.unauthenticatedMutationCount > 0 ||
      (exposure.truncated === false && exposure.unclassifiedRoutes === 0 && Array.isArray(exposure.endpoints) &&
        exposure.endpoints.every((endpoint) => ['RESTRICTED', 'PUBLIC'].includes(endpoint?.authentication))));
  const exposureStatus = (value: string | null | undefined) =>
    ({ NOT_SCANNED: 'Not scanned', UNAVAILABLE: 'Unavailable', PARTIAL: 'Partial', AVAILABLE: 'Available' }[value ?? ''] ?? 'Unknown');
  const exposureSource = (value: string | null | undefined) =>
    ({ LIVE: 'Runtime mappings', DECLARED: 'Declared application routes' }[value ?? ''] ?? 'Unknown source');
  const documentationLabel = (value: string | null | undefined) =>
    ({ DOCUMENTED: 'Documented', UNDOCUMENTED: 'Undocumented', UNAVAILABLE: 'Not available', UNKNOWN: 'Unknown' }[value ?? ''] ?? 'Unknown');
  const authenticationLabel = (value: string | null | undefined) =>
    ({ PUBLIC: 'No authentication observed', RESTRICTED: 'Restricted', UNKNOWN: 'Unknown' }[value ?? ''] ?? 'Unknown');

  // GET returns the last scan (or NOT_SCANNED); only the button scans
  async function load() {
    try {
      report = await get<RestApiReport>('rest-api');
      loadError = null;
    } catch (e) {
      loadError = errorText(e);
    }
  }
  load();

  const rule = (id: string) => `dismissed-rules/${encodeURIComponent(id)}`;
  const reload = async () => void (report = await get<RestApiReport>('rest-api')); // a failed reload keeps the old report
</script>

<AdvisorPanel
  title="REST API"
  {panel}
  {report}
  {loadError}
  before={exposureInventory}
  onretry={load}
  scanLabel={(phase) => (phase === 'scanning' ? 'Scanning…' : phase === 'results' || phase === 'failed' ? 'Scan again' : 'Run REST API checks')}
  onScan={async () => void (report = await post<RestApiReport>('rest-api/scan'))}
  onDismiss={async (id) => { await post(rule(id)); await reload(); }}
  onRestore={async (id) => { await del(rule(id)); await reload(); }}
  onDismissFinding={async (fingerprint) => { await post(rule(fingerprint)); await reload(); }}
  loadDismissed={async () => (await get<{ dismissed: string[] }>('dismissed-rules')).dismissed}
  loadViolations={(id, offset) =>
    get<ViolationsPage>(`rest-api/rules/${encodeURIComponent(id)}/violations`, { scanId: report?.violationDetails?.scanId, offset, limit: 100 })}
>
  {#snippet status(phase)}
    {#if phase === 'scanning'}Reading the route table…
    {:else if phase === 'results' && report?.scan.scannedAt}{report.handlersAnalyzed} routes scanned {scannedWhen(report.scan.scannedAt)}
    {/if}
  {/snippet}
</AdvisorPanel>

{#snippet exposureInventory()}
  {@const exposure: RestApiExposure | null | undefined = report?.exposure}
  {#if report}
    <section class="exposure" aria-labelledby="api-exposure-heading">
      <header><div><h2 id="api-exposure-heading">API exposure inventory</h2><p class="muted">Routes, OpenAPI documentation and authentication evidence from the last scan.</p></div><span class="tag muted">{exposureStatus(exposure?.status)}</span></header>
      {#if !exposure}
        <p role="status">Exposure evidence is unavailable.</p>
      {:else if exposure.status === 'NOT_SCANNED'}
        <p>Run REST API checks to inspect API exposure.</p>
      {:else if exposure.status === 'UNAVAILABLE'}
        <p role="status">{exposure.message || 'Application route mappings are not available.'}</p>
      {:else if !['AVAILABLE', 'PARTIAL'].includes(exposure.status)}
        <p role="status">Exposure evidence status is unknown.</p>
      {:else}
        <p><strong>{exposureSource(exposure.source)}.</strong> {exposure.message || 'Evidence is incomplete.'}</p>
        {@const undocumented = typeof exposure.undocumentedCount === 'number' ? exposure.undocumentedCount : 'Unknown'}
        <p>{#if unauthenticatedCounted(exposure)}{undocumented} undocumented and {exposure.unauthenticatedMutationCount} state-changing without authentication in the available evidence.{:else}{undocumented} undocumented in the available evidence. State-changing endpoints without authentication cannot be counted, because the authentication evidence is incomplete.{/if} These observations do not affect the advisor score.</p>
        {#if typeof exposure.unclassifiedRoutes === 'number' && exposure.unclassifiedRoutes > 0}<p>{exposure.unclassifiedRoutes} route(s) could not be classified as application endpoints.</p>{/if}
        {#if exposure.truncated === true}<p role="status">The inventory reached its inspection or display limit and is incomplete.</p>{/if}
        {#if !Array.isArray(exposure.endpoints)}
          <p role="status">Endpoint evidence is unavailable.</p>
        {:else if exposure.endpoints.length}
          <label>Show endpoints
            <select aria-label="Filter API exposure endpoints" value={exposureFilter} onchange={(event) => (exposureFilter = event.currentTarget.value)}>
              <option value="all">All endpoints</option><option value="undocumented">Undocumented</option>
              <option value="unauthenticated">State-changing without authentication</option><option value="unknown">Unknown or unavailable evidence</option>
            </select>
          </label>
          {#if exposureEndpoints.length}
            <div class="table-wrap" role="region" aria-label="API exposure endpoints">
              <table><thead><tr><th>Method</th><th>Path</th><th>OpenAPI</th><th>Authentication</th><th>Observations</th></tr></thead>
                <tbody>{#each exposureEndpoints as endpoint: RestApiExposureEndpoint, index (`${index}-${endpoint.method}-${endpoint.path}`)}
                  <tr><td><code>{endpoint.method || 'Unknown'}</code></td><td><code>{endpoint.path || 'Unknown'}</code></td><td>{documentationLabel(endpoint.documentation)}</td><td>{authenticationLabel(endpoint.authentication)}</td>
                    <td>{#if endpoint.undocumented === true}Undocumented{/if}{#if endpoint.undocumented === true && endpoint.unauthenticatedMutation === true} · {/if}{#if endpoint.unauthenticatedMutation === true}State-changing without authentication{/if}{#if endpoint.undocumented !== true && endpoint.unauthenticatedMutation !== true}—{/if}</td></tr>
                {/each}</tbody>
              </table>
            </div>
          {:else}<p>No endpoints match this filter.</p>{/if}
        {:else if exposure.status === 'PARTIAL'}
          <p>No endpoint rows are available in the partial evidence.</p>
        {:else}
          <p>No application endpoints were identified.</p>
        {/if}
      {/if}
    </section>
  {/if}
{/snippet}

<style>
  .exposure { padding: var(--s3) var(--s4); border-top: 1px solid var(--line); }
  .exposure header { display: flex; justify-content: space-between; gap: var(--s3); }
  .exposure h2 { margin: 0 0 var(--s1); }
  .exposure p { margin: var(--s2) 0; }
  .exposure label { display: block; margin: var(--s2) 0; }
  .exposure select { margin-left: var(--s2); }
  .table-wrap { max-height: 24rem; overflow: auto; }
</style>
