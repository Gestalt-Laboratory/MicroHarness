// Where this UI's API lives. Standalone, MicroHarness serves UI and API at the root; the Plataforma serves both under a
// prefix (`/agent/`) and forwards them without rewriting anything, so every request is made relative to the folder the
// page was loaded from. `?api_base=/x` (a path on this same origin) overrides it: OmniLLm serves this UI at
// `/micro-harness/` but its agent API at its root.

type Where = Pick<Location, 'href' | 'search'>

/** The path `ref` leads to from this page, without its last slashes; null if requests under it would leave this origin.
 *  Asked to the browser's own parser, which drops tabs and line breaks (`/\t/host` is `//host`) and dots (`/.//host`). */
function ownPath(ref: string, where: Where): string | null {
  try {
    const url = new URL(ref, where.href)
    const path = url.pathname.replace(/\/+$/, '')
    return url.origin === new URL(where.href).origin && !path.startsWith('//') ? path : null
  } catch {
    return null
  }
}

export function apiBase(where: Where = window.location): string {
  const param = new URLSearchParams(where.search).get('api_base')
  const asked = param?.startsWith('/') ? ownPath(param, where) : null
  return asked ?? ownPath('.', where) ?? ''
}

let cached: string | null = null

/** This page's base, worked out on first use (no `window` outside a browser: the root). */
export function currentBase(): string {
  if (cached === null) cached = typeof window === 'undefined' ? '' : apiBase()
  return cached
}

/** `path` (`/api/...`, `/ws/...`) under this UI's base; anything else is returned as is. */
export function withBase(path: string, base: string = currentBase()): string {
  return /^\/(?!\/)/.test(path) ? `${base}${path}` : path
}
