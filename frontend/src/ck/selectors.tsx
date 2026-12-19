// Selectores de contexto del chat del agente (port de `ProjectSelector` y `SpecSelector` del panel de dsh,
// `ck-web-panel/lib/client.js`): qué proyectos de Context Kernel consulta el chat y qué specs (openspec/) rigen sus
// cambios. En dsh vivían en la portada y encima de la entrada; en MicroHarness van encima de la caja de entrada del
// chat del agente (`ChatContextBar`). Leen el workspace del chat de `/chat-workspace/<sesión>` y si la sesión es
// confidencial de `/info`.
/* eslint-disable @typescript-eslint/no-explicit-any */
import React, { useCallback, useEffect, useRef, useState } from 'react'
import { hubGet, hubSend, type CkProject } from './api'
import { withBase } from '../base'
import { workspaceChip } from './chats'
import { CheckBox, DbIcon, LockIcon, PlusIcon, Svg, Tag } from './ui'

// Proyectos de Context Kernel de este chat, independientes del workspace: kag-context los añade como `projects` a
// las consultas al motor (que mezcla sus resultados). Sin selección, el del workspace.
/** Los proyectos que consulta el chat: los elegidos o, sin elegir ninguno, el del workspace (implícito). */
export function effectiveProjects(selected: string[] | null | undefined, owner: { project_id: string } | null | undefined): string[] {
  return (selected || []).length ? (selected as string[]) : owner ? [owner.project_id] : []
}

/** La selección tras marcar o desmarcar `id`. Sin elección, el proyecto del workspace cuenta como marcado: marcar otro
 * lo mantiene y añade el nuevo; desmarcar el último no deja el chat sin nada, vuelve al del workspace. */
export function toggleProject(selected: string[], owner: { project_id: string } | null | undefined, id: string): string[] {
  const current = effectiveProjects(selected, owner)
  const next = current.includes(id) ? current.filter((p) => p !== id) : [...current, id]
  return owner && next.length === 1 && next[0] === owner.project_id ? [] : next
}

/** Closes a menu on a click outside `root` or on Escape, like the app's own menus. */
function useDismiss(open: boolean, root: React.RefObject<HTMLDivElement | null>, close: () => void) {
  useEffect(() => {
    if (!open) return undefined
    const away = (e: MouseEvent) => {
      if (root.current && !root.current.contains(e.target as Node)) close()
    }
    const key = (e: KeyboardEvent) => {
      if (e.key === 'Escape') close()
    }
    document.addEventListener('mousedown', away)
    document.addEventListener('keydown', key)
    return () => {
      document.removeEventListener('mousedown', away)
      document.removeEventListener('keydown', key)
    }
  }, [open])
}

const Caret = ({ open }: { open: boolean }) => (
  <Svg size={12}>
    <path d={open ? 'M5 12.5l5-5 5 5' : 'M5 7.5l5 5 5-5'} />
  </Svg>
)

export interface ProjectSelectorProps {
  sessionId: string
  /** Opens the «Nuevo proyecto» flow with this folder; without it the menu points to the Context Kernel page. */
  onCreateProject?: (path: string) => unknown
}

// El selector de contexto del chat: un botón con lo que consulta el chat y, al abrirlo, la lista de proyectos (vaults
// de contexto) con una casilla cada uno.
export function ProjectSelector({ sessionId, onCreateProject }: ProjectSelectorProps) {
  const [projects, setProjects] = useState<CkProject[] | null>(null)
  const [selected, setSelected] = useState<string[]>([])
  const [workspace, setWorkspace] = useState<{ path: string; title?: string } | null>(null)
  const [open, setOpen] = useState(false)
  const [error, setError] = useState('')
  const [note, setNote] = useState('')
  const [busy, setBusy] = useState(false)
  // Whether this MicroHarness session is confidential: only then can a chat read confidential (NDA) projects.
  const [secure, setSecure] = useState(false)
  const root = useRef<HTMLDivElement>(null)
  const sid = encodeURIComponent(sessionId || '')
  const reload = useCallback(
    () =>
      Promise.all([
        hubGet('/api/projects'),
        hubGet(`/chat-projects/${sid}`),
        hubGet(`/chat-workspace/${sid}`).catch(() => ({ workspace: null })),
        hubGet('/info').catch(() => ({ confidential: false })),
      ]).then(([list, chat, ws, info]) => {
        setProjects(list.items || list.projects || [])
        setSelected(chat.projects || [])
        setWorkspace(ws.workspace || null)
        setSecure(!!info.confidential)
      }),
    [sid],
  )
  // Every chat has its own selection and workspace: re-read them when the chat changes.
  useEffect(() => {
    setProjects(null)
    setSelected([])
    setWorkspace(null)
    setError('')
    setNote('')
    setOpen(false)
    if (!sessionId) return undefined
    let alive = true
    reload().catch((e) => alive && setError(e.message))
    return () => {
      alive = false
    }
  }, [sessionId])
  useDismiss(open, root, () => setOpen(false))
  if (!sessionId) return null
  const save = async (next: string[]) => {
    setSelected(next)
    try {
      const saved = await hubSend('PUT', `/chat-projects/${sid}`, { projects: next })
      setSelected(saved.projects || [])
      setError(
        (saved.refused_confidential || []).length
          ? `No se pueden elegir proyectos confidenciales (${saved.refused_confidential.join(', ')}) desde una sesión que no es confidencial.`
          : '',
      )
    } catch (e) {
      setError((e as Error).message)
    }
  }
  const createHere = async () => {
    if (!workspace) return
    if (!onCreateProject) {
      setNote('Para crear un proyecto con esta carpeta, usa «Nuevo proyecto» en la página «Context Kernel».')
      return
    }
    setBusy(true)
    try {
      await onCreateProject(workspace.path)
      setError('')
      await reload()
    } catch (e) {
      setError((e as Error).message)
    } finally {
      setBusy(false)
    }
  }
  const list = projects || []
  const { owner, blocked, outside, summary, danger } = workspaceChip({ projects, selected, workspace, secure })
  const checked = effectiveProjects(selected, owner)
  // The workspace's project first, then the checked ones, then the rest by name.
  const ordered = [...list].sort((x, y) => {
    const rank = (p: CkProject) => (owner && p.project_id === owner.project_id ? 0 : checked.includes(p.project_id) ? 1 : 2)
    return rank(x) - rank(y) || String(x.name || x.project_id).localeCompare(String(y.name || y.project_id))
  })
  const notice = blocked
    ? {
        tone: 'danger',
        text: `«${blocked.name || blocked.project_id}» es confidencial (NDA) y esta sesión no: el motor no responde desde esta carpeta y el turno se bloquea. Ábrela desde una sesión confidencial de MicroHarness y un modelo local.`,
      }
    : outside
      ? { tone: 'info', text: `«${workspace!.title || workspace!.path}» no es un proyecto de Context Kernel: el chat sólo consulta los proyectos que marques (no edita).` }
      : owner && !selected.length
        ? { tone: 'info', text: 'Sin marcar otros, el chat consulta el proyecto de su workspace. Marca más para consultarlos a la vez.' }
        : null

  return (
    <div className="ckp-ctx" data-place="dock" ref={root} data-ck-projects={sessionId}>
      <button
        type="button"
        className="ckp-ctx-trigger"
        data-danger={!!danger}
        aria-haspopup="menu"
        aria-expanded={open}
        aria-label="Proyectos de Context Kernel que consulta este chat"
        title="Contexto de Context Kernel que consulta este chat"
        onClick={() => setOpen(!open)}
      >
        {blocked ? <LockIcon size={16} /> : <DbIcon size={16} />}
        <span className="ckp-ctx-label">{summary}</span>
        <Caret open={open} />
      </button>
      {open ? (
        <div className="ckp-ctx-menu" role="menu" aria-label="Proyectos de contexto">
          <div className="ckp-ctx-caption">Contexto de este chat</div>
          {notice ? (
            <div className="ckp-ctx-note" data-tone={notice.tone}>
              {notice.text}
            </div>
          ) : null}
          <div className="ckp-ctx-list">
            {projects === null ? (
              <div className="ckp-ctx-note">Cargando proyectos…</div>
            ) : !list.length ? (
              <div className="ckp-ctx-note">Sin proyectos: créalos en la página «Context Kernel».</div>
            ) : (
              ordered.map((p) => {
                const on = checked.includes(p.project_id)
                const locked = !!p.confidential && !secure && !on
                const isOwner = owner && p.project_id === owner.project_id
                return (
                  <button
                    key={p.project_id}
                    type="button"
                    role="menuitemcheckbox"
                    className="ckp-ctx-item"
                    aria-checked={on}
                    disabled={locked}
                    data-project={p.project_id}
                    title={locked ? 'Confidencial (NDA): sólo desde una sesión confidencial de MicroHarness y un modelo local' : p.repo_path}
                    onClick={() => save(toggleProject(selected, owner, p.project_id))}
                  >
                    <CheckBox on={on} locked={locked} />
                    <span className="ckp-ctx-main">
                      <span className="ckp-ctx-name">
                        {p.name || p.project_id}
                        {p.confidential ? <Tag tone="danger">NDA</Tag> : null}
                        {isOwner ? <Tag tone="info">este workspace</Tag> : null}
                      </span>
                      <span className="ckp-ctx-sub">{`${p.vault_exists ? `${p.vault_notes} notas` : 'sin ingesta'} · ${p.repo_path}`}</span>
                    </span>
                  </button>
                )
              })
            )}
          </div>
          {outside || selected.length || note || error ? (
            <div className="ckp-ctx-foot">
              {outside ? (
                <button type="button" role="menuitem" className="ckp-ctx-item" disabled={busy} onClick={createHere} title={workspace!.path}>
                  <span className="ckp-ctx-icon">
                    <PlusIcon />
                  </span>
                  {busy ? 'Creando…' : 'Crear proyecto con esta carpeta'}
                </button>
              ) : null}
              {selected.length ? (
                <button type="button" role="menuitem" className="ckp-ctx-item" onClick={() => save([])}>
                  <span className="ckp-ctx-icon">
                    <Svg size={16}>
                      <path d="M5 5l10 10M15 5L5 15" />
                    </Svg>
                  </span>
                  {outside ? 'Quitar la selección' : 'Usar sólo el del workspace'}
                </button>
              ) : null}
              {note ? <div className="ckp-ctx-note">{note}</div> : null}
              {error ? (
                <div className="ckp-ctx-note" data-tone="danger">
                  {error}
                </div>
              ) : null}
            </div>
          ) : null}
        </div>
      ) : null}
    </div>
  )
}

// Specs (requisitos de openspec/) que rigen los cambios de este chat. Sin nada marcado, automático: rigen todas, el
// harness destaca las de la petición y exige las del código que toque el plan. Marcadas, sólo esas más las
// transversales (`always`); un plan que toque código de otra la añade. Sólo en un workspace que es la raíz del
// repositorio de un proyecto con requisitos (de ahí los lee el harness).
export function specGroups(capabilities: any[] | null | undefined): Record<string, string[]> {
  const groups: Record<string, string[]> = {}
  for (const cap of capabilities || []) if (cap.group) (groups[cap.group] = groups[cap.group] || []).push(cap.id)
  return groups
}
export function toggleSpecs(selected: string[], ids: string[]): string[] {
  const all = ids.every((id) => selected.includes(id))
  return all ? selected.filter((id) => !ids.includes(id)) : [...new Set([...selected, ...ids])]
}
export function specsSummary(selected: string[], capabilities: any[] | null | undefined): string {
  if (!selected.length) return 'Specs: automático'
  const groups = specGroups(capabilities)
  const names: string[] = []
  const covered = new Set<string>()
  for (const [group, ids] of Object.entries(groups)) {
    if (ids.every((id) => selected.includes(id))) {
      names.push(group)
      ids.forEach((id) => covered.add(id))
    }
  }
  for (const id of selected) if (!covered.has(id)) names.push(id)
  return `Specs: ${names.join(', ')}`
}

const normPath = (p: unknown) =>
  String(p || '')
    .replace(/\\/g, '/')
    .replace(/\/+$/, '')
    .toLowerCase()

export function SpecSelector({ sessionId }: { sessionId: string }) {
  const [state, setState] = useState<any>(null)
  const [selected, setSelected] = useState<string[]>([])
  const [open, setOpen] = useState(false)
  const [error, setError] = useState('')
  const root = useRef<HTMLDivElement>(null)
  const sid = encodeURIComponent(sessionId || '')
  useEffect(() => {
    setState(null)
    setSelected([])
    setError('')
    setOpen(false)
    if (!sessionId) return undefined
    let alive = true
    Promise.all([
      hubGet('/api/projects'),
      hubGet(`/chat-workspace/${sid}`).catch(() => ({ workspace: null })),
      hubGet(`/chat-specs/${sid}`),
      hubGet('/info').catch(() => ({ confidential: false })),
    ])
      .then(async ([list, ws, chat, info]) => {
        const path = ws.workspace && normPath(ws.workspace.path)
        const owner = path ? (list.items || list.projects || []).find((p: CkProject) => normPath(p.repo_path) === path) : null
        if (!owner || (owner.confidential && !info.confidential)) {
          if (alive) setState({ none: true })
          return
        }
        const req = await hubGet(`/api/projects/${encodeURIComponent(owner.project_id)}/requirements`)
        if (!alive) return
        setState({ req, owner })
        setSelected(chat.capabilities || [])
      })
      .catch((e) => alive && setError(e.message))
    return () => {
      alive = false
    }
  }, [sessionId])
  useDismiss(open, root, () => setOpen(false))
  if (!sessionId || !state || state.none || !state.req || state.req.status === 'ausente') return null
  const req = state.req
  const capabilities: any[] = (req.capabilities || []).map((c: any) => ({ ...c, ...(c.meta || {}) }))
  const always = capabilities.filter((c) => c.always).map((c) => c.id as string)
  const groups = specGroups(capabilities)
  const save = async (next: string[]) => {
    const clean = next.filter((id) => !always.includes(id))
    setSelected(clean)
    try {
      const saved = await hubSend('PUT', `/chat-specs/${sid}`, { capabilities: clean })
      setSelected(saved.capabilities || [])
      setError('')
    } catch (e) {
      setError((e as Error).message)
    }
  }
  const invalid = req.status === 'no-valido'
  const item = (key: string, on: boolean, locked: boolean, label: string, sub: string, onClick: () => void, tag?: React.ReactNode) => (
    <button key={key} type="button" role="menuitemcheckbox" className="ckp-ctx-item" aria-checked={on} disabled={locked} onClick={onClick}>
      <CheckBox on={on} locked={locked} />
      <span className="ckp-ctx-main">
        <span className="ckp-ctx-name">
          {label}
          {tag || null}
        </span>
        {sub ? <span className="ckp-ctx-sub">{sub}</span> : null}
      </span>
    </button>
  )
  return (
    <div className="ckp-ctx" data-place="dock" ref={root} data-ck-specs={sessionId}>
      <button
        type="button"
        className="ckp-ctx-trigger"
        data-danger={invalid}
        aria-haspopup="menu"
        aria-expanded={open}
        aria-label="Specs (requisitos) que rigen los cambios de este chat"
        title="Requisitos de openspec/ que rigen los cambios de este chat"
        onClick={() => setOpen(!open)}
      >
        <Svg size={16}>
          <path d="M5 3.5h7l3 3v10H5z" />
          <path d="M7.5 9.5h5M7.5 12.5h5" />
        </Svg>
        <span className="ckp-ctx-label">{invalid ? 'Specs no válidas' : specsSummary(selected, capabilities)}</span>
        <Caret open={open} />
      </button>
      {open ? (
        <div className="ckp-ctx-menu" role="menu" aria-label="Specs del chat">
          <div className="ckp-ctx-caption">{`Specs de este chat · ${state.owner.name || state.owner.project_id}`}</div>
          {invalid ? (
            <div className="ckp-ctx-note" data-tone="danger">
              {`Los requisitos no son válidos y el harness rechazará los planes de cambio: ${(req.errors || []).slice(0, 2).join('; ')}`}
            </div>
          ) : (
            <div className="ckp-ctx-note" data-tone="info">
              {selected.length
                ? 'Rigen las marcadas y las transversales. Si un cambio toca código de otra, el harness la añade y lo avisa.'
                : 'Automático: rigen todas; el harness destaca las de tu petición y exige las del código que toque el plan.'}
            </div>
          )}
          {invalid ? null : (
            <div className="ckp-ctx-list">
              {item('auto', !selected.length, false, 'Automático', 'Que el harness elija según la petición y el código', () => save([]), <Tag tone="info">recomendado</Tag>)}
              {Object.entries(groups).map(([group, ids]) =>
                item(`g:${group}`, ids.every((id) => selected.includes(id)), false, `Grupo ${group}`, ids.join(', '), () => save(toggleSpecs(selected, ids))),
              )}
              {capabilities.map((c) => {
                const isAlways = always.includes(c.id)
                const count = (c.requirements || []).length
                return item(
                  c.id,
                  isAlways || selected.includes(c.id),
                  isAlways,
                  c.id,
                  [c.description, `${count} requisito${count === 1 ? '' : 's'}`, (c.paths || []).join(', ')].filter(Boolean).join(' · '),
                  () => save(toggleSpecs(selected, [c.id])),
                  isAlways ? <Tag>siempre</Tag> : c.group ? <Tag>{c.group}</Tag> : null,
                )
              })}
            </div>
          )}
          {error ? (
            <div className="ckp-ctx-foot">
              <div className="ckp-ctx-note" data-tone="danger">
                {error}
              </div>
            </div>
          ) : null}
        </div>
      ) : null}
    </div>
  )
}

export interface ChatModel {
  id: string
  backend: string
  privacy: string
}

export interface ChatModels {
  chosen: string
  default: string
  provider: string
  models: ChatModel[]
  error: string
  /** The NDA projects this chat consults: then only private models are listed (and accepted). */
  nda?: string[]
}

async function agentJson<T>(path: string, init?: RequestInit): Promise<T> {
  const res = await fetch(withBase(`/api/agent${path}`), {
    credentials: 'same-origin',
    ...init,
    headers: { 'Content-Type': 'application/json', ...(init?.headers || {}) },
  })
  if (!res.ok) {
    let detail = `HTTP ${res.status}`
    try {
      const body = await res.json()
      detail = body.detail || body.error || detail
    } catch {
      /* sin cuerpo JSON */
    }
    throw new Error(detail)
  }
  return res.json() as Promise<T>
}

/** The provider of a router model (`openai/gpt-x` → `openai`); a plain id is the engine's. */
export function modelGroup(m: ChatModel): string {
  if (m.backend) return m.backend
  const slash = m.id.indexOf('/')
  return slash > 0 ? m.id.slice(0, slash) : 'local'
}

/** Models matching every word of `query`, grouped by provider in the order they came. */
export function groupModels(models: ChatModel[], query: string): Array<[string, ChatModel[]]> {
  const words = query.trim().toLowerCase().split(/\s+/).filter(Boolean)
  const groups: Array<[string, ChatModel[]]> = []
  const index: Record<string, ChatModel[]> = {}
  for (const m of models) {
    const hay = `${m.id} ${modelGroup(m)}`.toLowerCase()
    if (!words.every((w) => hay.includes(w))) continue
    const g = modelGroup(m)
    if (!index[g]) {
      index[g] = []
      groups.push([g, index[g]])
    }
    index[g].push(m)
  }
  return groups
}

// El modelo de este chat: los del proveedor del agente (con el router de OmniLLm, los de todos sus backends como
// `backend/modelo`; en una sesión confidencial, sólo los privados). Sin elegir, el del agente.
export function ModelSelector({ sessionId }: { sessionId: string }) {
  const [data, setData] = useState<ChatModels | null>(null)
  const [open, setOpen] = useState(false)
  const [query, setQuery] = useState('')
  const [error, setError] = useState('')
  const root = useRef<HTMLDivElement>(null)
  const search = useRef<HTMLInputElement>(null)
  const sid = encodeURIComponent(sessionId || '')
  const load = useCallback(
    () =>
      agentJson<ChatModels>(`/sessions/${sid}/models`)
        .then((d) => {
          setData(d)
          setError(d.error || '')
        })
        .catch((e) => setError((e as Error).message)),
    [sid],
  )
  useEffect(() => {
    setData(null)
    setOpen(false)
    setQuery('')
    setError('')
    if (sessionId) load()
  }, [sessionId, load])
  useEffect(() => {
    if (open) {
      load()
      setTimeout(() => search.current?.focus(), 0)
    }
  }, [open, load])
  useDismiss(open, root, () => setOpen(false))
  if (!sessionId) return null

  const choose = async (model: string) => {
    try {
      await agentJson(`/sessions/${sid}/model`, { method: 'PUT', body: JSON.stringify({ model }) })
      setData((d) => (d ? { ...d, chosen: model } : d))
      setOpen(false)
      setQuery('')
    } catch (e) {
      setError((e as Error).message)
    }
  }
  const chosen = data?.chosen || ''
  const label = chosen || (data?.default ? `${data.default} · por defecto` : 'Modelo')
  const groups = groupModels(data?.models || [], query)
  const typed = query.trim()
  const nda = data?.nda || []

  return (
    <div className="ckp-ctx" data-place="dock" ref={root} data-chat-model={sessionId}>
      <button
        type="button"
        className="ckp-ctx-trigger"
        aria-haspopup="menu"
        aria-expanded={open}
        aria-label="Modelo de este chat"
        title={chosen ? `Modelo de este chat: ${chosen}` : `Modelo del agente: ${data?.default || '—'}`}
        onClick={() => setOpen(!open)}
      >
        <Svg size={16}>
          <path d="M10 3l6 3.5v7L10 17l-6-3.5v-7z M10 10l6-3.5 M10 10v7 M10 10L4 6.5" />
        </Svg>
        <span className="ckp-ctx-label">{label}</span>
        <Caret open={open} />
      </button>
      {open ? (
        <div className="ckp-ctx-menu" role="menu" aria-label="Modelos">
          <div className="ckp-ctx-caption">Modelo de este chat{data?.provider ? ` · ${data.provider}` : ''}</div>
          {nda.length ? (
            <div className="ckp-ctx-note" data-tone="danger">
              {`Proyecto NDA (${nda.join(', ')}): sólo modelos privados, que no salen de los equipos de la compañía.`}
            </div>
          ) : null}
          <input
            ref={search}
            className="input"
            style={{ margin: '4px 4px 6px', width: 'calc(100% - 8px)' }}
            placeholder="Buscar modelo o proveedor…"
            aria-label="Buscar modelo"
            value={query}
            onChange={(e) => setQuery(e.target.value)}
            onKeyDown={(e) => {
              if (e.key === 'Enter') {
                const first = groups[0]?.[1][0]
                if (first) choose(first.id)
                else if (typed && !nda.length) choose(typed)
              }
            }}
          />
          <div className="ckp-ctx-list" style={{ overflowY: 'auto' }}>
            <button type="button" role="menuitemradio" aria-checked={!chosen} className="ckp-ctx-item" onClick={() => choose('')}>
              <CheckBox on={!chosen} />
              <span className="ckp-ctx-main">
                <span className="ckp-ctx-name">Por defecto del agente</span>
                <span className="ckp-ctx-sub">{data?.default || '—'}</span>
              </span>
            </button>
            {data === null ? <div className="ckp-ctx-note">Cargando modelos…</div> : null}
            {groups.map(([group, list]) => (
              <React.Fragment key={group}>
                <div className="ckp-ctx-caption">{group}</div>
                {list.map((m) => (
                  <button
                    key={m.id}
                    type="button"
                    role="menuitemradio"
                    aria-checked={chosen === m.id}
                    className="ckp-ctx-item"
                    onClick={() => choose(m.id)}
                  >
                    <CheckBox on={chosen === m.id} />
                    <span className="ckp-ctx-main">
                      <span className="ckp-ctx-name">
                        {m.id}
                        {m.privacy === 'privado' ? <Tag tone="info">privado</Tag> : null}
                      </span>
                    </span>
                  </button>
                ))}
              </React.Fragment>
            ))}
            {data && !groups.length && typed && !nda.length ? (
              <button type="button" role="menuitem" className="ckp-ctx-item" onClick={() => choose(typed)}>
                <span className="ckp-ctx-icon">
                  <PlusIcon />
                </span>
                Usar «{typed}» (un modelo que no está en la lista)
              </button>
            ) : null}
          </div>
          {error ? (
            <div className="ckp-ctx-foot">
              <div className="ckp-ctx-note" data-tone="danger">
                {error}
              </div>
            </div>
          ) : null}
        </div>
      ) : null}
    </div>
  )
}

export interface ReinforcementProps {
  /** The agent's strict mode («refuerzo»), and how to change it (the agent page saves it in its config). */
  strictMode?: boolean
  onStrictMode?: (on: boolean) => unknown
}

// El refuerzo: modo ligero o estricto (el ciclo entender → plan → ejecutar → verificar → registrar). También es el
// contexto que pide al router de OmniLLm: ligero, las notas; estricto, además requisitos y perfil técnico.
export function ReinforcementSelector({ strictMode, onStrictMode }: ReinforcementProps) {
  const [open, setOpen] = useState(false)
  const [busy, setBusy] = useState(false)
  const root = useRef<HTMLDivElement>(null)
  useDismiss(open, root, () => setOpen(false))
  if (!onStrictMode) return null
  const choose = async (on: boolean) => {
    setBusy(true)
    try {
      await onStrictMode(on)
      setOpen(false)
    } finally {
      setBusy(false)
    }
  }
  const options: Array<[boolean, string, string]> = [
    [false, 'Ligero', 'Sin fases: el agente trabaja libre; el router añade las notas del proyecto.'],
    [true, 'Estricto', 'Entender → plan → ejecutar → verificar → registrar, con el plan citando notas y la verificación del harness; el router añade además requisitos y perfil técnico.'],
  ]
  return (
    <div className="ckp-ctx" data-place="dock" ref={root} data-reinforcement>
      <button
        type="button"
        className="ckp-ctx-trigger"
        aria-haspopup="menu"
        aria-expanded={open}
        aria-label="Refuerzo del agente"
        title="Refuerzo: modo ligero o estricto (para todos los chats del agente)"
        onClick={() => setOpen(!open)}
      >
        <Svg size={16}>
          <path d="M10 2.5l6 2.5v4.5c0 3.8-2.6 6.5-6 8-3.4-1.5-6-4.2-6-8V5z" />
        </Svg>
        <span className="ckp-ctx-label">{strictMode ? 'Estricto' : 'Ligero'}</span>
        <Caret open={open} />
      </button>
      {open ? (
        <div className="ckp-ctx-menu" role="menu" aria-label="Refuerzo">
          <div className="ckp-ctx-caption">Refuerzo (todos los chats del agente)</div>
          <div className="ckp-ctx-list">
            {options.map(([on, name, help]) => (
              <button
                key={name}
                type="button"
                role="menuitemradio"
                aria-checked={!!strictMode === on}
                className="ckp-ctx-item"
                disabled={busy}
                onClick={() => choose(on)}
              >
                <CheckBox on={!!strictMode === on} />
                <span className="ckp-ctx-main">
                  <span className="ckp-ctx-name">{name}</span>
                  <span className="ckp-ctx-sub" style={{ whiteSpace: 'normal' }}>{help}</span>
                </span>
              </button>
            ))}
          </div>
        </div>
      ) : null}
    </div>
  )
}

/** The model, reinforcement, project and spec selectors side by side, for the agent chat page (above its input). */
export function ChatContextBar({
  sessionId,
  onCreateProject,
  strictMode,
  onStrictMode,
}: ProjectSelectorProps & ReinforcementProps) {
  if (!sessionId) return null
  return (
    <div
      className="ckp-ctxbar"
      data-ck-context-bar={sessionId}
      style={{ display: 'flex', flexWrap: 'wrap', alignItems: 'center', gap: 4, minWidth: 0, color: 'var(--text-secondary)', fontSize: 13 }}
    >
      <ModelSelector sessionId={sessionId} />
      <ReinforcementSelector strictMode={strictMode} onStrictMode={onStrictMode} />
      <ProjectSelector sessionId={sessionId} onCreateProject={onCreateProject} />
      <SpecSelector sessionId={sessionId} />
    </div>
  )
}
