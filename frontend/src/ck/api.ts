// Datos de la página «Context Kernel»: todo pasa por `/api/ck` de MicroHarness (micro_harness/ck_hub.py), que arranca
// `ck-hub serve` si hace falta y sólo reenvía las rutas del hub de su lista blanca.
//
// `hubGet` / `hubSend` aceptan las mismas rutas que el panel de dsh (`/api/projects/...` del hub, `/info`,
// `/chat-projects/<id>`, `/chat-specs/<id>`, `/chat-workspace/<id>`, `/specs-draft`), así que el código portado no cambia.

/* eslint-disable @typescript-eslint/no-explicit-any */

import { withBase } from '../base'

const OWN = /^\/(info|chat-projects\/|chat-specs\/|chat-workspace\/|specs-draft)/

/** The MicroHarness URL for a panel path. */
export function ckUrl(path: string): string {
  if (OWN.test(path)) return withBase(`/api/ck${path}`)
  if (path.startsWith('/api/')) return withBase(`/api/ck/hub${path}`)
  throw new Error(`Ruta del hub no válida: ${path}`)
}

async function parse(res: Response): Promise<any> {
  const data = await res.json().catch(() => ({}))
  if (!res.ok) throw new Error((data && (data.error || data.detail)) || `HTTP ${res.status}`)
  return data
}

export async function hubGet(path: string): Promise<any> {
  return parse(await fetch(ckUrl(path), { credentials: 'same-origin' }))
}

export async function hubSend(method: string, path: string, body?: unknown): Promise<any> {
  const init: RequestInit = { method, credentials: 'same-origin' }
  if (method !== 'GET') {
    init.headers = { 'content-type': 'application/json' }
    init.body = JSON.stringify(body ?? {})
  }
  return parse(await fetch(ckUrl(path), init))
}

export const hubPost = (path: string, body?: unknown) => hubSend('POST', path, body)

export async function copyText(text: string): Promise<boolean> {
  try {
    await navigator.clipboard.writeText(text)
    return true
  } catch {
    return false
  }
}

/** `GET /info`: the hub service and this MicroHarness session. */
export interface CkInfo {
  hubUrl: string
  local: boolean
  confidential: boolean
  running: boolean
  error: string
}

/** A project as `GET /api/projects` lists it (only the fields the page reads are typed). */
export interface CkProject {
  project_id: string
  name: string
  repo_path: string
  vault_path?: string
  index_db_path?: string
  domain?: string
  description?: string
  confidential?: boolean
  session_count: number
  vault_exists?: boolean
  vault_notes?: number
  last_sync?: string | null
  agents?: Record<string, string>
  [key: string]: any
}

/** Props every project tab receives. */
export interface TabProps {
  project: CkProject
  notify: (text: string) => void
  reloadProjects: () => Promise<void> | void
}

/** Polls a hub job (`/api/jobs/<job_id>`) while it is `running`; returns its last state. */
export async function waitForJob(job: any): Promise<any> {
  let current = job
  while (current && current.status === 'running') {
    await new Promise((r) => setTimeout(r, 1000))
    current = await hubGet(`/api/jobs/${current.job_id}`)
  }
  return current
}
