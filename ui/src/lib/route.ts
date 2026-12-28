import { readable } from 'svelte/store';

/** `#/<panel>?q=<filter>`: hash routing keeps every URL relative to the shell, whatever the mount path. */
export interface Route {
  panel: string;
  q: string;
  request?: string;
}

/** Server panel id for a canonical route, including the Dependencies rename. */
export const panelId = (panel: string): string => panel === 'dependencies' ? 'vulnerabilities' : panel;

export function parse(hash: string): Route {
  const [path = '', query = ''] = hash.replace(/^#\/?/, '').split('?', 2);
  const panel = decode(path) || 'overview';
  const params = new URLSearchParams(query);
  const req = params.get('request');
  const parsed: Route = {
    panel: panel === 'vulnerabilities' ? 'dependencies' : panel,
    q: params.get('q') ?? '',
  };
  if (req && req.trim()) parsed.request = req;
  return parsed;
}

/** A malformed escape (a lone `%`) is kept as typed instead of throwing out of routing. */
function decode(text: string): string {
  try {
    return decodeURIComponent(text);
  } catch {
    return text;
  }
}

export function href(panel: string, q = ''): string {
  if (panel === 'vulnerabilities') panel = 'dependencies';
  const search = q ? `?${new URLSearchParams({ q })}` : '';
  return `#/${encodeURIComponent(panel)}${search}`;
}

export function canonicalHash(hash: string): string {
  const rawPanel = decode(hash.replace(/^#\/?/, '').split('?', 1)[0] ?? '');
  return rawPanel === 'vulnerabilities' ? href('dependencies', parse(hash).q) : hash;
}

function currentRoute(): Route {
  const canonical = canonicalHash(location.hash);
  if (canonical !== location.hash) history.replaceState(null, '', `${location.pathname}${location.search}${canonical}`);
  return parse(canonical);
}

export const route = readable(currentRoute(), (set) => {
  const update = () => set(currentRoute());
  addEventListener('hashchange', update);
  update(); // the hash may have changed since the last read: nobody was listening
  return () => removeEventListener('hashchange', update);
});
