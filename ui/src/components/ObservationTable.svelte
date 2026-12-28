<script lang="ts">
  // BootUI 2.8.0 MySqlTable.vue: the rows that one read retained, with named columns. Filter and order are local; an
  // unknown value is a dash and comes last. Rows and columns have no key of their own: two rows can be equal.
  import { display, sorted } from '../lib/oracleColumns';
  import type { Column, Row } from '../lib/oracleColumns';
  import { scrollable } from '../lib/scrollable';

  let {
    rows, columns, label, empty = 'No rows were observed within this read’s scope.',
  }: { rows: readonly Row[]; columns: readonly Column[]; label: string; empty?: string } = $props();

  let filter = $state('');
  let order = $state<{ column: Column; descending: boolean } | null>(null);

  const needle = $derived(filter.trim().toLocaleLowerCase());
  const matching = $derived(rows.filter((row) => columns.some((c) => display(row, c).toLocaleLowerCase().includes(needle))));
  const shown = $derived(order ? sorted(matching, order.column, order.descending) : matching);

  const direction = (column: Column) =>
    order?.column.key !== column.key ? 'none' : order.descending ? 'descending' : 'ascending';
  const sortBy = (column: Column) => (order = { column, descending: direction(column) === 'ascending' });
</script>

{#if rows.length}
  <div class="tools">
    <label class="sm">Filter <span class="visually-hidden">retained {label}</span>
      <input type="search" bind:value={filter} placeholder="Filter these rows…" /></label>
    <span class="sm muted" aria-live="polite">{shown.length} of {rows.length} retained rows · local filter only</span>
  </div>
  <div class="rows" role="region" aria-label={label} use:scrollable>
    <table>
      <caption class="visually-hidden">{label}: retained observations; a column heading sorts them</caption>
      <thead>
        <tr>
          {#each columns as column}
            <th scope="col" class:num={column.type !== 'text'} aria-sort={direction(column)}>
              <button class="sort" type="button" onclick={() => sortBy(column)}>
                {column.label}<span aria-hidden="true">{{ none: '', ascending: ' ↑', descending: ' ↓' }[direction(column)]}</span>
              </button>
            </th>
          {/each}
        </tr>
      </thead>
      <tbody>
        {#each shown as row}
          <tr>
            {#each columns as column}
              <td class={['sm', 'mono', column.type !== 'text' && 'num', column.wrap && 'long']}>{display(row, column)}</td>
            {/each}
          </tr>
        {/each}
      </tbody>
    </table>
  </div>
  {#if !shown.length}<p class="sm muted">No retained row matches the filter.</p>{/if}
{:else}
  <p class="sm muted">{empty}</p>
{/if}

<style>
  .tools { display: flex; flex-wrap: wrap; gap: var(--s1) var(--s3); align-items: center; padding: 0 var(--s4) var(--s2); }
  .rows { overflow-x: auto; }
  .sort { border: 0; background: none; padding: 0; height: 24px; font-weight: 600; }
  td { white-space: nowrap; }
  td.long { min-width: 24rem; white-space: normal; overflow-wrap: anywhere; }
  p { margin: 0; padding: var(--s2) var(--s4); }
</style>
