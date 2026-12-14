// A list keyed on host data leaves its view on "Loading..." (`each_key_duplicate`) when two rows look the same,
// which masking makes easy. Prefix the index (`${i}:${row.name}`), or key on an `id` the server generates; any
// other key needs an entry below that says why it may stay.
import { readdirSync, readFileSync } from 'node:fs';
import { join, relative } from 'node:path';
import { fileURLToPath } from 'node:url';
import { parse } from 'svelte/compiler';
import { expect, it } from 'vitest';

const SRC = fileURLToPath(new URL('../../src', import.meta.url));
const FIXED = 'a set the server or the view defines, or the keys of one object';
const UNIQUE = 'the server removes repeats (dependency and advisory ids, meter tags)';
// Older than this test and not checked. Prefix the index when you touch one; do not add to this group.
const UNCHECKED = 'not checked';
const ALLOWED: Record<string, string> = {
  "App.svelte group.title": FIXED,
  "components/AdvisorPanel.svelte c.severity": FIXED,
  "components/Palette.svelte kind": FIXED,
  "views/MySql.svelte c.metric": FIXED,
  "views/MySql.svelte key": FIXED,
  "views/MySql.svelte title": FIXED,
  "views/Pentesting.svelte item.category": FIXED,
  "views/Pentesting.svelte item.severity": FIXED,
  "views/PostgreSql.svelte c.metric": FIXED,
  "views/PostgreSql.svelte key": FIXED,
  "views/PostgreSql.svelte title": FIXED,
  "views/RuntimeInsights.svelte check.kind": FIXED,
  "views/RuntimeInsights.svelte item.source": FIXED,
  "views/SqlalchemyStatistics.svelte key": FIXED,
  "views/Metrics.svelte tag.key": UNIQUE,
  "views/Vulnerabilities.svelte JSON.stringify([dep.packageName, dep.version])": UNIQUE,
  "views/Vulnerabilities.svelte triageRow(dep, v)": UNIQUE,
  "components/BeanGraph.svelte e.from + '>' + e.to": UNCHECKED,
  "components/Palette.svelte hit.entry.kind + hit.entry.id": UNCHECKED,
  "views/Alembic.svelte db.name": UNCHECKED,
  "views/Alembic.svelte m.version": UNCHECKED,
  "views/Beans.svelte b.name": UNCHECKED,
  "views/Config.svelte p.name": UNCHECKED,
  "views/Config.svelte r.kind + name(r)": UNCHECKED,
  "views/ConnectionPools.svelte p.poolName": UNCHECKED,
  "views/Data.svelte m.name": UNCHECKED,
  "views/Data.svelte rel.name": UNCHECKED,
  "views/DatabaseAdvisor.svelte source.name": UNCHECKED,
  "views/FastapiSecurity.svelte chain.order": UNCHECKED,
  "views/FastapiSecurity.svelte r": UNCHECKED,
  "views/HttpProbe.svelte route.key": UNCHECKED,
  "views/Loggers.svelte row.name": UNCHECKED,
  "views/MySql.svelte ds.name": UNCHECKED,
  "views/PostgreSql.svelte db.name": UNCHECKED,
  "views/SecurityLogs.svelte row.name": UNCHECKED,
  "views/SecurityLogs.svelte summary.type": UNCHECKED,
  "views/ServerStatus.svelte t.name": UNCHECKED,
  "views/SideEffects.svelte rowKey(row)": UNCHECKED,
  "views/SqlalchemyStatistics.svelte warning": UNCHECKED,
  "views/Startup.svelte `${step.id}-${tag.key}-${tag.value}`": UNCHECKED,
  "views/Traces.svelte `${e.name}:${a.key}`": UNCHECKED,
  "views/Traces.svelte `${s.spanId}:${e.timeOffsetNanos}:${e.name}`": UNCHECKED,
  "views/Traces.svelte a.key": UNCHECKED,
  "views/Traces.svelte s.spanId": UNCHECKED,
  "views/Traces.svelte t.traceId": UNCHECKED,
};

type Each = { type?: string; key?: { start: number; end: number }; index?: string; context?: { name?: string } };

// Safe: the block's own index is in the key, or the key is the `id` of the row itself.
function safe(key: string, { index, context }: Each): boolean {
  if (index && (key === index || key.includes(`\${${index}}`))) return true;
  return !!context?.name && new RegExp(`^${context.name}(\\.\\w+)*\\.id$`).test(key);
}

function unsafeKeys(node: unknown, source: string, found: string[]): string[] {
  if (!node || typeof node !== 'object') return found;
  const each = node as Each;
  if (each.type === 'EachBlock' && each.key) {
    const key = source.slice(each.key.start, each.key.end);
    if (!safe(key, each)) found.push(key);
  }
  for (const child of Object.values(node)) unsafeKeys(child, source, found);
  return found;
}

it('keys every list on something that cannot repeat', () => {
  const unsafe = new Set<string>();
  for (const name of readdirSync(SRC, { recursive: true, encoding: 'utf-8' })) {
    if (!name.endsWith('.svelte')) continue;
    const source = readFileSync(join(SRC, name), 'utf-8');
    const file = relative(SRC, join(SRC, name)).replaceAll('\\', '/');
    for (const key of unsafeKeys(parse(source, { modern: true }), source, [])) unsafe.add(`${file} ${key}`);
  }
  expect([...unsafe].sort()).toEqual(Object.keys(ALLOWED).sort());
});
