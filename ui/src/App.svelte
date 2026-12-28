<script lang="ts">
  import { tick } from 'svelte';
  import Palette from './components/Palette.svelte';
  import TokenPrompt from './components/TokenPrompt.svelte';
  import { ApiError, authRequired, get } from './lib/api';
  import { describeLoadError } from './lib/loadError';
  import { groupPanels, notBuilt } from './lib/nav';
  import { routePanelState } from './lib/panelState';
  import { href, panelId, route } from './lib/route';
  import { applyTheme, loadTheme, nextTheme, type Theme } from './lib/theme';
  import type { Panel } from './lib/types';
  import Activity from './views/Activity.svelte';
  import Alembic from './views/Alembic.svelte';
  import Beans from './views/Beans.svelte';
  import Config from './views/Config.svelte';
  import ConnectionPools from './views/ConnectionPools.svelte';
  import Exceptions from './views/Exceptions.svelte';
  import Health from './views/Health.svelte';
  import HttpExchanges from './views/HttpExchanges.svelte';
  import HttpProbe from './views/HttpProbe.svelte';
  import Loggers from './views/Loggers.svelte';
  import LogTail from './views/LogTail.svelte';
  import Metrics from './views/Metrics.svelte';
  import Mappings from './views/Mappings.svelte';
  import Overview from './views/Overview.svelte';
  import RestApi from './views/RestApi.svelte';
  import RuntimeInsights from './views/RuntimeInsights.svelte';
  import ServerStatus from './views/ServerStatus.svelte';
  import Scheduled from './views/Scheduled.svelte';
  import SqlTrace from './views/SqlTrace.svelte';
  import Startup from './views/Startup.svelte';
  import Pentesting from './views/Pentesting.svelte';
  import Threads from './views/Threads.svelte';
  import Vulnerabilities from './views/Vulnerabilities.svelte';
  // 0.4 placeholders: each routes only while its lib/panels04 flag is true; the owning lane replaces the view file
  import { panelImplemented } from './lib/panels04';
  import Architecture from './views/Architecture.svelte';
  import Data from './views/Data.svelte';
  import DatabaseAdvisor from './views/DatabaseAdvisor.svelte';
  import Fastapi from './views/Fastapi.svelte';
  import FastapiSecurity from './views/FastapiSecurity.svelte';
  import MySql from './views/MySql.svelte';
  import Oracle from './views/Oracle.svelte';
  import PostgreSql from './views/PostgreSql.svelte';
  import Security from './views/Security.svelte';
  import SecurityLogs from './views/SecurityLogs.svelte';
  import SqlalchemyStatistics from './views/SqlalchemyStatistics.svelte';
  import Traces from './views/Traces.svelte';
  import Transactions from './views/Transactions.svelte';
  import SideEffects from './views/SideEffects.svelte';

  let panels = $state<Panel[] | null>(null);
  let shellError = $state<string | null>(null);
  let paletteOpen = $state(false);
  let theme = $state<Theme>(loadTheme());
  /** Bumped after the token prompt succeeds, so the current view reloads its data. */
  let epoch = $state(0);

  const isMac = /Mac|iPhone|iPad/.test(navigator.platform);

  async function loadPanels() {
    try {
      // Python has providers, not Spring beans: only the label changes; the id, URL and API stay `beans`
      panels = (await get<{ panels: Panel[] }>('panels')).panels.map((p) => (p.id === 'beans' ? { ...p, title: 'Providers' } : p));
      shellError = null;
    } catch (e) {
      if (!(e instanceof ApiError && e.status === 401)) {
        shellError = describeLoadError(e);
      }
    }
  }
  loadPanels();

  const usable = (p: Panel) => p.available && p.enabled;
  const current = $derived(panels?.find((p) => p.id === panelId($route.panel)) ?? null);
  const selected = (p: Panel) => p.id === panelId($route.panel);

  function authenticated() {
    epoch++;
    loadPanels();
  }

  /** Focus the panel's filter, else its heading: after a navigation the old focus target no longer exists. */
  function focusPanel() {
    const target =
      document.querySelector<HTMLElement>('main .panel-filter') ?? document.querySelector<HTMLElement>('main h1, main .empty .lead');
    if (!target) return document.getElementById('main')?.focus();
    if (!(target instanceof HTMLInputElement)) target.tabIndex = -1;
    target.focus();
  }

  async function paletteClosed(picked: boolean) {
    const lost = (el: Element | null) => !el || el === document.body || el.classList.contains('skip') || !el.isConnected;
    if (!picked && !lost(document.activeElement)) return; // Esc: the dialog put focus back where it was
    await new Promise((resolve) => setTimeout(resolve)); // after the hashchange the pick queued
    await tick(); // and after the new view mounted
    focusPanel();
  }

  function cycleTheme() {
    theme = nextTheme(theme);
    applyTheme(theme);
  }

  $effect(() => {
    if (!panels?.some((panel) => panel.id === panelId($route.panel))) return;
    tick().then(() => {
      const currentLink = document.querySelector<HTMLElement>('nav.rail a[aria-current="page"]');
      if (currentLink) {
        currentLink.scrollIntoView({ block: 'nearest', inline: 'nearest' });
      }
    });
  });

  function onkeydown(event: KeyboardEvent) {
    if ((event.ctrlKey || event.metaKey) && event.key.toLowerCase() === 'k') {
      event.preventDefault();
      if (!$authRequired && panels) paletteOpen = !paletteOpen;
      return;
    }
    const typing = event.target instanceof HTMLElement && event.target.closest('input, select, textarea, [contenteditable]');
    if (event.key === '/' && !typing && !paletteOpen) {
      const filter = document.querySelector<HTMLInputElement>('.panel-filter');
      if (filter) {
        event.preventDefault();
        filter.focus();
        filter.select();
      }
    }
  }
</script>

<svelte:window {onkeydown} />

<a class="skip" href="#main">Skip to panel</a>
<div class="shell">
  <nav class="rail" aria-label="Panels">
    <div class="brand">sharpit</div>
    {#if panels}
      {#each groupPanels(panels) as group (group.title)}
        <div class="group">{group.title}</div>
        <ul aria-label={group.title}>
          {#each group.panels as p (p.id)}
            {@const navState = routePanelState(p)}
            <li>
              <a
                href={href(p.id)}
                class:muted={!usable(p) || p.readOnly}
                aria-current={selected(p) ? 'page' : undefined}
                aria-describedby={navState ? `why-${p.id}` : undefined}
              >
                {p.title}
              </a>
              {#if navState}<div class="why sm" id="why-{p.id}">{navState.reason}</div>{/if}
            </li>
          {/each}
        </ul>
      {/each}
    {:else if !$authRequired && !shellError}
      <ul aria-hidden="true">{#each { length: 7 } as _}<li class="ghost"></li>{/each}</ul>
    {/if}
    <div class="tools">
      <button onclick={() => (paletteOpen = true)} disabled={!panels || $authRequired} aria-keyshortcuts={isMac ? 'Meta+K' : 'Control+K'}>
        Go to… <kbd>{isMac ? '⌘' : 'Ctrl'} K</kbd>
      </button>
      <button onclick={cycleTheme} aria-label="Theme: {theme}. Switch theme">Theme: {theme}</button>
    </div>
  </nav>

  <main id="main" tabindex="-1">
    {#if $authRequired}
      <TokenPrompt onauthenticated={authenticated} />
    {:else if shellError}
      <div class="empty" role="alert">
        <p class="lead danger">sharpit could not load</p>
        <p>{shellError}</p>
        <button onclick={loadPanels}>Retry</button>
      </div>
    {:else if panels}
      {#if !current}
        <div class="empty">
          <h1>No panel called <code>{$route.panel}</code></h1>
          <p><a href={href('overview')}>Open the overview</a> or press {isMac ? '⌘' : 'Ctrl'} K to search.</p>
        </div>
      {:else if !usable(current)}
        <div class="empty">
          <h1>{current.title} is unavailable</h1>
          <p>{routePanelState(current)?.reason}</p>
        </div>
      {:else}
        {#key `${current.id}|${$route.q}|${$route.request ?? ''}|${epoch}`}
          {#if current.id === 'overview'}<Overview {panels} />
          {:else if current.id === 'config'}<Config q={$route.q} />
          {:else if current.id === 'mappings'}<Mappings q={$route.q} />
          {:else if current.id === 'loggers'}<Loggers panel={current} q={$route.q} />
          {:else if current.id === 'beans'}<Beans q={$route.q} />
          {:else if current.id === 'vulnerabilities'}<Vulnerabilities panel={current} />
          {:else if current.id === 'activity'}<Activity q={$route.q} request={$route.request ?? ''} />
          {:else if current.id === 'http-exchanges'}<HttpExchanges q={$route.q} />
          {:else if current.id === 'exceptions'}<Exceptions panel={current} />
          {:else if current.id === 'log-tail'}<LogTail />
          {:else if current.id === 'threads'}<Threads />
          {:else if current.id === 'startup'}<Startup />
          {:else if current.id === 'scheduled'}<Scheduled />
          {:else if current.id === 'metrics'}<Metrics panel={current} />
          {:else if current.id === 'runtime-insights'}<RuntimeInsights panel={current} />
          {:else if current.id === 'pentesting'}<Pentesting panel={current} />
          {:else if current.id === 'health'}<Health panel={current} />
          {:else if current.id === 'http-probe'}<HttpProbe panel={current} q={$route.q} />
          {:else if current.id === 'sql-trace'}<SqlTrace panel={current} />
          {:else if current.id === 'database-connection-pools'}<ConnectionPools />
          {:else if current.id === 'alembic'}<Alembic panel={current} />
          {:else if current.id === 'rest-api'}<RestApi panel={current} />
          {:else if current.id === 'mcp-server' || current.id === 'cli'}<ServerStatus panel={current} kind={current.id} />
          {:else if current.id === 'data' && panelImplemented('data')}<Data panel={current} />
          {:else if current.id === 'transactions' && panelImplemented('transactions')}<Transactions panel={current} />
          {:else if current.id === 'postgresql' && panelImplemented('postgresql')}<PostgreSql panel={current} />
          {:else if current.id === 'mysql' && panelImplemented('mysql')}<MySql panel={current} />
          {:else if current.id === 'oracle' && panelImplemented('oracle')}<Oracle panel={current} />
          {:else if current.id === 'traces' && panelImplemented('traces')}<Traces panel={current} />
          {:else if current.id === 'security' && panelImplemented('security')}<Security panel={current} />
          {:else if current.id === 'security-logs' && panelImplemented('security-logs')}<SecurityLogs panel={current} />
          {:else if current.id === 'database-advisor' && panelImplemented('database-advisor')}<DatabaseAdvisor panel={current} />
          {:else if current.id === 'architecture' && panelImplemented('architecture')}<Architecture panel={current} />
          {:else if current.id === 'sqlalchemy-statistics' && panelImplemented('sqlalchemy-statistics')}<SqlalchemyStatistics panel={current} />
          {:else if current.id === 'fastapi-security' && panelImplemented('fastapi-security')}<FastapiSecurity panel={current} />
          {:else if current.id === 'fastapi' && panelImplemented('fastapi')}<Fastapi panel={current} />
          {:else if current.id === 'side-effects'}<SideEffects panel={current} />
          {:else}
            <div class="empty"><h1>{current.title}</h1><p>This version of the console has no view for this panel yet.</p></div>
          {/if}
        {/key}
      {/if}
    {/if}
  </main>
</div>

{#if panels}<Palette bind:open={paletteOpen} panels={panels.filter((p) => !notBuilt(p))} onclosed={paletteClosed} />{/if}

<style>
  .shell { display: grid; grid-template-columns: var(--rail-w) 1fr; height: 100%; }
  .rail {
    display: flex; flex-direction: column; background: var(--rail); border-right: 1px solid var(--line);
    overflow: auto; min-height: 0; min-width: 0;
  }
  .brand { height: var(--head); display: flex; align-items: center; padding: 0 var(--s4); font-weight: 600; font-size: 14.5px; }
  ul { list-style: none; margin: 0; padding: 0 0 var(--s3); }
  .group { padding: var(--s2) var(--s4) var(--s1); color: var(--muted); font-size: 12px; line-height: 16px; }
  li a {
    display: flex; align-items: center; min-height: var(--row); padding: 0 var(--s4); color: var(--ink);
    text-decoration: none; transition: background-color var(--dur) var(--ease);
  }
  li a.muted { color: var(--muted); }
  li a:hover { background: var(--sel); }
  li a[aria-current='page'] { background: var(--sel); box-shadow: inset 0 0 0 1px var(--accent); }
  li a:focus-visible { outline-offset: -2px; }
  .why { padding: 0 var(--s4) var(--s1); color: var(--muted); }
  .ghost { height: var(--row); margin: 0 var(--s4) var(--s1); background: var(--line); opacity: 0.4; border-radius: 2px; }
  .tools { margin-top: auto; display: flex; flex-direction: column; gap: var(--s2); padding: var(--s3) var(--s4); border-top: 1px solid var(--line); }
  .tools button { display: flex; justify-content: space-between; align-items: center; text-align: left; }
  kbd { font: 12px var(--ui); color: var(--muted); }
  main { min-width: 0; min-height: 0; overflow: hidden; }
  main:focus { outline: none; }
  .skip { position: absolute; left: var(--s2); top: 0; transform: translateY(-100%); z-index: var(--z-palette); background: var(--bg); padding: var(--s1) var(--s2); }
  .skip:focus { transform: none; }

  /* Below 720px the rail is one scrolling row above the panel (DESIGN.md) */
  @media (max-width: 720px) {
    .shell { grid-template-columns: 1fr; grid-template-rows: auto 1fr; }
    .rail { flex-direction: row; align-items: stretch; border-right: 0; border-bottom: 1px solid var(--line); overflow-x: auto; }
    .brand { flex: none; }
    ul { display: flex; flex: none; padding: 0; }
    .group { display: none; }
    li { flex: none; }
    li a { height: 100%; }
    .why { display: none; }
    .tools { flex-direction: row; margin: 0; border-top: 0; border-left: 1px solid var(--line); padding: var(--s1) var(--s2); align-items: center; }
  }
</style>
