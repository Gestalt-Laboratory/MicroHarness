// Chats de la página «Context Kernel» (port del panel de dsh, `ck-web-panel/lib/client.js`): la pestaña Chats de un
// proyecto, «Todos los chats», un chat importado (SessionView, con relevo y copia propia) y el agente unificado
// (ThreadPane: conversaciones cuyos turnos atiende Claude Code o Codex con la cuenta del usuario).
/* eslint-disable @typescript-eslint/no-explicit-any */
import React, { useCallback, useEffect, useRef, useState } from 'react'
import { copyText, hubGet, hubPost, hubSend, type CkProject, type TabProps } from './api'
import {
  AGENT_LABELS,
  AGENTS,
  Button,
  Chevron,
  CONFIDENTIAL_TEXT,
  ConfidentialNotice,
  Field,
  LOCAL_AGENTS,
  LockIcon,
  PlusIcon,
  RefreshIcon,
  S,
  SearchBox,
  T,
  Tag,
  amount,
  foldText,
  plural,
} from './ui'

// --- Utilidades ---------------------------------------------------------------------------------------------

export const clipText = (text: string | null | undefined, n: number): string => (text && text.length > n ? `${text.slice(0, n - 1)}…` : text || '')

export function seconds(from?: string | null, to?: string | null): string {
  const a = Date.parse(from || ''),
    b = Date.parse(to || '')
  return Number.isFinite(a) && Number.isFinite(b) ? `${Math.max(0, Math.round((b - a) / 1000))} s` : ''
}

export function readPref(key: string, fallback: string): string {
  try {
    return window.localStorage.getItem(`ck-agent-${key}`) || fallback
  } catch {
    return fallback
  }
}
export function writePref(key: string, value: string): void {
  try {
    window.localStorage.setItem(`ck-agent-${key}`, value)
  } catch {
    /* sin almacenamiento */
  }
}

// --- Chat y relevo ----------------------------------------------------------------------------------------------

export const SHOWN_MESSAGES = 200

export function Handoff({ projectId, sessionId, notify, confidential }: { projectId: string; sessionId: string; notify: (t: string) => void; confidential?: boolean }) {
  const targets = AGENTS
  const [target, setTarget] = useState('micro-harness')
  const [budget, setBudget] = useState<string | number>(2000)
  const [bundle, setBundle] = useState<any>(null)
  const run = async (writeBridge: boolean) => {
    try {
      const res = await hubPost(`/api/projects/${encodeURIComponent(projectId)}/sessions/${encodeURIComponent(sessionId)}/handoff`, {
        target_agent: target,
        token_budget: Number(budget) || 2000,
        write_bridge: writeBridge,
      })
      setBundle(res)
      if (writeBridge) notify(`Relevo escrito en ${res.bridge_file}`)
    } catch (e) {
      notify((e as Error).message)
    }
  }
  return (
    <div style={S.box}>
      <strong>Relevo a otro agente</strong>
      <div style={S.muted}>
        Resume este chat para que otro agente lo continúe. «Escribir bridge-state.json» lo deja en el repositorio, donde lo recoge el puente del harness.
      </div>
      <div style={S.row}>
        <select
          style={S.select}
          value={target}
          onChange={(e) => setTarget(e.target.value)}
          title={confidential ? 'Proyecto confidencial: sólo agentes que pueden ir con un modelo local' : undefined}
        >
          {targets.map((a) => {
            const locked = !!confidential && !LOCAL_AGENTS.includes(a)
            return (
              <option key={a} value={a} disabled={locked}>
                {`${AGENT_LABELS[a]}${locked ? ' (bloqueado: NDA)' : ''}`}
              </option>
            )
          })}
        </select>
        <input
          style={{ ...S.input, flex: 'none', width: 90, minWidth: 0 }}
          type="number"
          min={64}
          step={100}
          value={budget}
          onChange={(e) => setBudget(e.target.value)}
          title="Presupuesto de tokens"
        />
        <Button onClick={() => run(false)}>Previsualizar</Button>
        <Button onClick={() => run(true)}>Escribir bridge-state.json</Button>
      </div>
      {bundle && (
        <div>
          <div style={S.row}>
            <span style={S.muted}>
              {`${AGENT_LABELS[bundle.source_agent] || bundle.source_agent} → ${AGENT_LABELS[bundle.target_agent] || bundle.target_agent} · ~${bundle.estimated_tokens} tokens · ${(bundle.files_touched || []).length} archivos`}
            </span>
            <Button onClick={async () => notify((await copyText(bundle.prompt_briefing || '')) ? 'Briefing copiado' : 'No se pudo copiar')}>Copiar briefing</Button>
          </div>
          <pre style={S.pre}>{bundle.prompt_briefing || ''}</pre>
        </div>
      )}
    </div>
  )
}

// The hub's lossless copy of the agent's own log (it survives the agent deleting it).
export function ArchiveInfo({ archive, agent }: { archive: any; agent: string }) {
  if (!archive) return <div style={S.muted}>Sin copia propia todavía: se guarda en la próxima sincronización.</div>
  const mb = (archive.bytes / 1048576).toFixed(1)
  const normalized = archive.kind === 'normalizada'
  return (
    <div style={{ ...S.box, padding: '6px 10px' }}>
      <div>
        {normalized
          ? `Copia propia (normalizada) · ${new Date(archive.archived_at).toLocaleString()}`
          : `Copia propia: ${archive.files} archivos · ${mb} MB · ${new Date(archive.archived_at).toLocaleString()}`}
      </div>
      {normalized ? <div style={S.muted}>Sin el registro original del agente: guarda los mensajes, con las salidas de herramientas recortadas.</div> : null}
      {archive.source_exists || normalized ? null : <div style={S.muted}>{`${AGENT_LABELS[agent] || agent} ya no conserva el original: esta copia es la única.`}</div>}
      <div style={S.mono}>{archive.path}</div>
    </div>
  )
}

export type MessageBlock = { kind: 'msg'; m: any; key: string } | { kind: 'tools'; items: any[]; key: string }

/** Los mensajes de un chat en bloques: los de texto, uno a uno; los que sólo llaman a herramientas o traen su
 * resultado, juntos en un bloque plegado («3 herramientas: Read ×2, Grep»). */
export function messageBlocks(messages: any[] | null | undefined): MessageBlock[] {
  const blocks: MessageBlock[] = []
  for (const m of messages || []) {
    const text = String(m.content || '').trim()
    const toolOnly = m.role === 'tool' || (!text && (m.tool_calls || []).length)
    if (toolOnly) {
      const last = blocks[blocks.length - 1]
      if (last && last.kind === 'tools') last.items.push(m)
      else blocks.push({ kind: 'tools', items: [m], key: `t${m.seq}` })
    } else if (text) {
      blocks.push({ kind: 'msg', m, key: `m${m.seq}` })
      if ((m.tool_calls || []).length) blocks.push({ kind: 'tools', items: [{ ...m, content: '' }], key: `c${m.seq}` })
    }
  }
  return blocks
}

/** «Read ×2, Grep»: las herramientas de un bloque, en el orden en que aparecen. */
export function toolSummary(items: any[]): string {
  const counts = new Map<string, number>()
  for (const m of items) for (const c of m.tool_calls || []) counts.set(c.name || '?', (counts.get(c.name || '?') || 0) + 1)
  return [...counts].map(([name, n]) => (n > 1 ? `${name} ×${n}` : name)).join(', ')
}

const callArgs = (c: any): string => {
  const a = c.arguments || c.input
  return a ? `: ${clipText(typeof a === 'string' ? a : JSON.stringify(a), 240)}` : ''
}

export function ToolBlock({ items }: { items: any[] }) {
  const calls = items.reduce((n, m) => n + (m.tool_calls || []).length, 0)
  if (!calls) return null
  return (
    <details className="ckp-tools">
      <summary>{`${amount(calls, 'herramienta', 'herramientas')}: ${toolSummary(items)}`}</summary>
      {items.flatMap((m) =>
        m.role === 'tool'
          ? String(m.content || '').trim()
            ? [
                <div key={`${m.seq}-r`} style={{ ...S.mono, margin: '0 0 4px 14px', whiteSpace: 'pre-wrap', opacity: 0.8 }}>
                  {clipText(String(m.content), 400)}
                </div>,
              ]
            : []
          : (m.tool_calls || []).map((c: any, i: number) => (
              <div key={`${m.seq}-${i}`} style={{ ...S.mono, margin: '2px 0' }}>
                {`▸ ${c.name || 'herramienta'}${callArgs(c)}`}
              </div>
            )),
      )}
    </details>
  )
}

export function Bubble({ role, meta, children }: { role: string; meta?: React.ReactNode; children?: React.ReactNode }) {
  return (
    <div className="ckp-bubble" data-role={role === 'user' ? 'user' : 'assistant'}>
      {meta ? <div className="ckp-bubble-meta">{meta}</div> : null}
      {children}
    </div>
  )
}

export function ChatMessages({ messages }: { messages: any[] }) {
  return (
    <>
      {messageBlocks(messages).map((b) =>
        b.kind === 'tools' ? (
          <ToolBlock key={b.key} items={b.items} />
        ) : (
          <Bubble key={b.key} role={b.m.role}>
            {b.m.content}
          </Bubble>
        ),
      )}
    </>
  )
}

// Un chat de un agente (importado al hub): cabecera con lo que es, el relevo a otro agente y la copia propia, y la
// conversación con las herramientas plegadas.
export function SessionView({
  sessionId,
  projectId,
  onBack,
  notify,
  confidential,
}: {
  sessionId: string
  projectId?: string | null
  onBack?: () => void
  notify: (t: string) => void
  confidential?: boolean
}) {
  const [s, setS] = useState<any>(null)
  const [err, setErr] = useState('')
  const [all, setAll] = useState(false)
  const [handoff, setHandoff] = useState(false)
  useEffect(() => {
    setS(null)
    setErr('')
    setAll(false)
    setHandoff(false)
    hubGet(`/api/sessions/${encodeURIComponent(sessionId)}`).then(setS, (e) => setErr(e.message))
  }, [sessionId])
  const back = onBack ? (
    <Button variant="ghost" onClick={onBack}>
      <Chevron left />
      Volver
    </Button>
  ) : null
  if (err)
    return (
      <div className="ckp-chat-pane">
        <div className="ckp-chat-head">
          {back}
          <div style={S.warn}>{err}</div>
        </div>
      </div>
    )
  if (!s)
    return (
      <div className="ckp-chat-pane">
        <div className="ckp-chat-empty">Cargando el chat…</div>
      </div>
    )
  const messages: any[] = s.messages || []
  const shown = all ? messages : messages.slice(-SHOWN_MESSAGES)
  const files = (s.files_touched || []).length
  return (
    <div className="ckp-chat-pane">
      <div className="ckp-chat-head">
        {back}
        <div style={{ display: 'flex', alignItems: 'flex-start', gap: 12 }}>
          <div style={{ flex: 1, minWidth: 0 }}>
            <div className="ckp-chat-title">{s.title || s.session_id}</div>
            <div style={{ display: 'flex', flexWrap: 'wrap', gap: 6, marginTop: 6 }}>
              <Tag>{AGENT_LABELS[s.agent] || s.agent}</Tag>
              <Tag>{amount(messages.length, 'mensaje', 'mensajes')}</Tag>
              {s.updated_at ? <Tag title={s.updated_at}>{new Date(s.updated_at).toLocaleString()}</Tag> : null}
              {files ? <Tag title={(s.files_touched || []).join('\n')}>{amount(files, 'fichero tocado', 'ficheros tocados')}</Tag> : null}
              {s.governance && s.governance.phase ? <Tag>{`fase ${s.governance.phase}`}</Tag> : null}
            </div>
          </div>
          {projectId ? <Button onClick={() => setHandoff(!handoff)}>{handoff ? 'Cerrar relevo' : 'Relevo a otro agente'}</Button> : null}
        </div>
        {handoff && projectId ? <Handoff projectId={projectId} sessionId={s.session_id} notify={notify} confidential={confidential} /> : null}
        <details className="ckp-details" style={{ marginTop: 8 }}>
          <summary>Copia propia del chat</summary>
          <ArchiveInfo archive={s.archive} agent={s.agent} />
        </details>
      </div>
      <div className="ckp-chat-body">
        {messages.length > shown.length ? (
          <div style={{ alignSelf: 'center' }}>
            <Button variant="ghost" onClick={() => setAll(true)}>{`Mostrar los ${messages.length - shown.length} mensajes anteriores`}</Button>
          </div>
        ) : null}
        {shown.length ? <ChatMessages messages={shown} /> : <div className="ckp-chat-empty">Este chat no tiene mensajes.</div>}
      </div>
    </div>
  )
}

// --- Lista de chats ------------------------------------------------------------------------------------------------

export interface ChatEntry {
  key: string
  kind: 'thread' | 'session'
  id: string
  title: string
  agent: string
  when: string
  running?: boolean
  sub: string
}

/** Los chats de un proyecto en una sola lista: las conversaciones unificadas y los chats de cada agente, del más
 * reciente al más antiguo. Un chat de Claude Code o Codex que es la sesión de un turno unificado no se repite. */
export function chatEntries(threads: any[] | null | undefined, sessions: any[] | null | undefined): ChatEntry[] {
  const natives: string[] = []
  for (const th of threads || []) for (const v of Object.values(th.native || {})) if (v) natives.push(String(v).toLowerCase())
  const linked = (sid: string) => {
    const s = String(sid).toLowerCase()
    return natives.some((n) => s === n || s.endsWith(`-${n}`) || s.endsWith(n))
  }
  const out: ChatEntry[] = (threads || []).map((th) => ({
    key: `t:${th.thread_id}`,
    kind: 'thread',
    id: th.thread_id,
    title: th.title || 'Conversación',
    agent: th.last_agent || '',
    when: th.updated_at || th.created_at || '',
    running: !!th.running,
    sub: [amount(th.turn_count || 0, 'turno', 'turnos'), th.running ? 'en curso' : TURN_STATUS[th.last_status] || ''].filter(Boolean).join(' · '),
  }))
  for (const s of sessions || []) {
    if (linked(s.session_id)) continue
    out.push({
      key: `s:${s.session_id}`,
      kind: 'session',
      id: s.session_id,
      title: s.title || s.session_id,
      agent: s.agent,
      when: s.updated_at || '',
      sub: s.snippet ? clipText(String(s.snippet).replace(/\s+/g, ' '), 90) : amount(s.message_count || 0, 'mensaje', 'mensajes'),
    })
  }
  return out.sort((x, y) => String(y.when).localeCompare(String(x.when)))
}

/** El grupo de fecha de un chat: Hoy, Ayer, Últimos 7 días, Últimos 30 días o el mes. */
export function chatDay(iso: string, now: Date): string {
  const d = new Date(iso)
  if (!iso || Number.isNaN(d.getTime())) return 'Sin fecha'
  const start = (x: Date) => new Date(x.getFullYear(), x.getMonth(), x.getDate()).getTime()
  const days = Math.round((start(now) - start(d)) / 86400000)
  if (days <= 0) return 'Hoy'
  if (days === 1) return 'Ayer'
  if (days < 7) return 'Últimos 7 días'
  if (days < 30) return 'Últimos 30 días'
  const month = d.toLocaleDateString('es-ES', { month: 'long', year: 'numeric' })
  return month.charAt(0).toUpperCase() + month.slice(1)
}

export function groupChats(entries: ChatEntry[], now: Date): Array<[string, ChatEntry[]]> {
  const groups: Array<[string, ChatEntry[]]> = []
  for (const e of entries) {
    const day = chatDay(e.when, now)
    const last = groups[groups.length - 1]
    if (last && last[0] === day) last[1].push(e)
    else groups.push([day, [e]])
  }
  return groups
}

export function chatTime(iso: string, now: Date): string {
  const d = new Date(iso)
  if (!iso || Number.isNaN(d.getTime())) return ''
  return chatDay(iso, now) === 'Hoy'
    ? d.toLocaleTimeString('es-ES', { hour: '2-digit', minute: '2-digit' })
    : d.toLocaleDateString('es-ES', { day: 'numeric', month: 'short' })
}

export const AGENT_MARKS: Record<string, string> = {
  'claude-code': 'CC',
  codex: 'CX',
  opencode: 'OC',
  antigravity: 'AG',
  dsh: 'DS',
  'kimi-code': 'KC',
  'micro-harness': 'MH',
}

// Una fila de la lista de chats: la marca del agente (∞ para una conversación unificada), el título, la hora o el
// día y una línea con el extracto o los turnos (con el proyecto delante en la vista de todos los proyectos).
export function ChatItem({ entry: e, now, active, onOpen, project }: { entry: ChatEntry; now: Date; active?: boolean; onOpen: () => void; project?: string }) {
  const sub = [project, e.kind === 'thread' ? 'Unificada' : '', e.sub].filter(Boolean).join(' · ')
  return (
    <button type="button" className="ckp-chat-item" data-active={!!active} data-chat={e.key} onClick={onOpen}>
      <span className="ckp-chat-mark" data-kind={e.kind} title={e.kind === 'thread' ? 'Conversación unificada' : AGENT_LABELS[e.agent] || e.agent}>
        {e.kind === 'thread' ? '∞' : AGENT_MARKS[e.agent] || '?'}
      </span>
      <span className="ckp-chat-main">
        <span className="ckp-chat-line">
          <span className="ckp-chat-name" title={e.title}>
            {e.title}
          </span>
          <span className="ckp-chat-when">{e.running ? 'en curso' : chatTime(e.when, now)}</span>
        </span>
        <span className="ckp-chat-sub" title={sub}>
          {sub}
        </span>
      </span>
    </button>
  )
}

export function ImportPane({ project, notify, onImported }: { project: CkProject; notify: (t: string) => void; onImported: (sid: string) => void }) {
  const pid = encodeURIComponent(project.project_id)
  const [path, setPath] = useState('')
  const [agent, setAgent] = useState('auto')
  const [force, setForce] = useState(false)
  return (
    <div className="ckp-chat-pane">
      <div className="ckp-chat-head">
        <div className="ckp-chat-title">Importar un chat desde un archivo</div>
        <div style={{ ...S.muted, marginTop: 4 }}>
          Los chats del repositorio se importan solos al abrir el proyecto y cada pocos minutos. Esto es para un archivo suelto: un .jsonl de Claude Code, Codex o
          MicroHarness, el events.jsonl de dsh o la base opencode.db. Sólo con MicroHarness abierto en este equipo.
        </div>
      </div>
      <div className="ckp-chat-body ckp-form">
        <Field label="Ruta del archivo">
          <input style={{ ...S.input, ...S.mono, flex: 'none' }} value={path} placeholder="/ruta/al/chat.jsonl" onChange={(e) => setPath(e.target.value)} />
        </Field>
        <Field label="Agente">
          <select style={S.select} value={agent} onChange={(e) => setAgent(e.target.value)}>
            {['auto', ...AGENTS].map((a) => (
              <option key={a} value={a}>
                {a === 'auto' ? 'Detectarlo' : AGENT_LABELS[a]}
              </option>
            ))}
          </select>
        </Field>
        <label style={{ ...S.muted, display: 'flex', gap: 6, alignItems: 'center' }}>
          <input type="checkbox" checked={force} onChange={(e) => setForce(e.target.checked)} />
          Asignarlo al proyecto aunque se abriera en otra carpeta
        </label>
        <div>
          <Button
            variant="primary"
            size="md"
            disabled={!path.trim()}
            onClick={async () => {
              try {
                const r = await hubPost(`/api/projects/${pid}/sessions/import`, { path: path.trim(), agent, force })
                notify(`Chat importado: ${r.title || r.session_id}`)
                setPath('')
                onImported(r.session_id)
              } catch (e) {
                notify((e as Error).message)
              }
            }}
          >
            Importar
          </Button>
        </div>
      </div>
    </div>
  )
}

type Selection = null | { kind: 'thread' | 'session'; id: string } | { kind: 'import' }

export interface ChatsTabProps extends TabProps {
  version: number
  syncing: boolean
  onSync: (quiet?: boolean) => unknown
}

// Chats del proyecto, como un cliente de correo: a la izquierda una sola lista (conversaciones unificadas y chats de
// cada agente) agrupada por fecha, con buscador y filtros; a la derecha el chat abierto o una conversación nueva.
export function ChatsTab({ project, notify, version, syncing, onSync }: ChatsTabProps) {
  const pid = encodeURIComponent(project.project_id)
  const confidential = !!project.confidential
  const [threads, setThreads] = useState<any[] | null>(null)
  const [sessions, setSessions] = useState<any[] | null>(null)
  const [query, setQuery] = useState('')
  const [filter, setFilter] = useState('')
  const [selected, setSelected] = useState<Selection>(null) // null (conversación nueva) | { kind, id } | { kind: "import" }
  const timer = useRef<ReturnType<typeof setTimeout> | undefined>(undefined)
  const loadThreads = useCallback(
    () =>
      hubGet(`/api/projects/${pid}/threads`).then(
        (d) => {
          setThreads(d.items || [])
          return d.items || []
        },
        (e) => {
          notify(e.message)
          setThreads([])
          return []
        },
      ),
    [pid],
  )
  const loadSessions = useCallback(
    (q: string) => {
      const qs = new URLSearchParams({ limit: '300' })
      if (q) qs.set('q', q)
      return hubGet(`/api/projects/${pid}/sessions?${qs}`).then(
        (d) => setSessions(d.items || []),
        (e) => {
          notify(e.message)
          setSessions([])
        },
      )
    },
    [pid],
  )
  useEffect(() => {
    setSelected(null)
    setQuery('')
    setFilter('')
    setThreads(null)
    setSessions(null)
    loadThreads()
  }, [pid])
  useEffect(() => {
    loadSessions(query.trim())
  }, [pid, version])
  const onQuery = (v: string) => {
    setQuery(v)
    clearTimeout(timer.current)
    timer.current = setTimeout(() => loadSessions(v.trim()), 250)
  }

  const now = new Date()
  const words = foldText(query).split(/\s+/).filter(Boolean)
  const entries = chatEntries(
    (threads || []).filter((th) => !words.length || words.every((w) => foldText(th.title).includes(w))),
    sessions || [],
  )
  const counts: Record<string, number> = { unified: entries.filter((e) => e.kind === 'thread').length }
  for (const e of entries) if (e.kind === 'session') counts[e.agent] = (counts[e.agent] || 0) + 1
  const filters: Array<[string, string]> = [['', `Todos (${entries.length})`]]
  if (counts.unified || !confidential) filters.push(['unified', `Unificadas (${counts.unified})`])
  for (const a of AGENTS) if (counts[a]) filters.push([a, `${AGENT_LABELS[a]} (${counts[a]})`])
  const shown = entries.filter((e) => !filter || (filter === 'unified' ? e.kind === 'thread' : e.kind === 'session' && e.agent === filter))
  const loading = threads === null || sessions === null
  const isSel = (e: ChatEntry) => !!selected && selected.kind === e.kind && 'id' in selected && selected.id === e.id

  const item = (e: ChatEntry) => <ChatItem key={e.key} entry={e} now={now} active={isSel(e)} onOpen={() => setSelected({ kind: e.kind, id: e.id })} />

  let pane: React.ReactNode
  if (selected && selected.kind === 'session') {
    pane = <SessionView key={selected.id} sessionId={selected.id} projectId={project.project_id} notify={notify} confidential={confidential} />
  } else if (selected && selected.kind === 'import') {
    pane = (
      <ImportPane
        project={project}
        notify={notify}
        onImported={(sid) => {
          loadSessions(query.trim())
          setSelected({ kind: 'session', id: sid })
        }}
      />
    )
  } else if (confidential && !(selected && selected.kind === 'thread')) {
    pane = (
      <div className="ckp-chat-pane">
        <div className="ckp-chat-empty">
          {entries.length ? 'Elige un chat de la lista.' : 'Este proyecto aún no tiene chats. Los de MicroHarness, dsh y OpenCode abiertos en su repositorio aparecerán aquí solos.'}
        </div>
      </div>
    )
  } else {
    const threadId = selected && selected.kind === 'thread' ? selected.id : null
    pane = (
      <ThreadPane
        key={threadId || 'new'}
        project={project}
        notify={notify}
        threadId={threadId}
        onCreated={(tid) => {
          loadThreads()
          setSelected({ kind: 'thread', id: tid })
        }}
        onChanged={() => loadThreads()}
        onDeleted={() => {
          loadThreads()
          setSelected(null)
        }}
        onOpenSession={(sid) => setSelected({ kind: 'session', id: sid })}
      />
    )
  }

  return (
    <div>
      {confidential ? (
        <div style={{ marginBottom: 12 }}>
          <ConfidentialNotice text={CONFIDENTIAL_TEXT.agent} />
        </div>
      ) : null}
      <div className="ckp-chats">
        <div className="ckp-chat-side">
          <div className="ckp-chat-side-head">
            <div style={{ display: 'flex', gap: 6 }}>
              {confidential ? (
                <Button disabled title="Bloqueado (NDA): las conversaciones unificadas usan Claude Code y Codex, que envían el código a la nube" onClick={() => {}}>
                  <LockIcon size={14} />
                  Nueva conversación
                </Button>
              ) : (
                <Button variant="primary" onClick={() => setSelected(null)}>
                  <PlusIcon />
                  Nueva conversación
                </Button>
              )}
              <Button
                variant="ghost"
                title="Buscar chats nuevos del repositorio en Claude Code, Codex, OpenCode, Antigravity, MicroHarness y dsh"
                disabled={syncing}
                onClick={() => onSync(false)}
              >
                <RefreshIcon />
                {syncing ? 'Sincronizando…' : confidential ? 'Sincronizar chats' : null}
              </Button>
            </div>
            <SearchBox value={query} onChange={onQuery} placeholder="Buscar en los chats" />
            <div className="ckp-chat-filters">
              {filters.map(([id, label]) => (
                <button key={id || 'all'} type="button" className="ckp-tab" aria-selected={filter === id} onClick={() => setFilter(id)}>
                  {label}
                </button>
              ))}
            </div>
          </div>
          <div className="ckp-chat-list">
            {loading ? (
              <div className="ckp-chat-day">{syncing ? 'Buscando los chats del repositorio…' : 'Cargando…'}</div>
            ) : shown.length ? (
              groupChats(shown, now).map(([day, list]) => (
                <div key={day}>
                  <div className="ckp-chat-day">{day}</div>
                  {list.map(item)}
                </div>
              ))
            ) : (
              <div className="ckp-chat-day">{query ? `Ningún chat coincide con «${query}».` : 'Sin chats todavía.'}</div>
            )}
          </div>
          <div className="ckp-chat-side-foot">
            <Button variant="ghost" onClick={() => setSelected({ kind: 'import' })}>
              Importar un chat desde un archivo
            </Button>
          </div>
        </div>
        {pane}
      </div>
    </div>
  )
}

// --- Agente unificado: una conversación cuyos turnos atiende Claude Code o Codex --------------------------------
// Cada turno lo ejecuta el CLI oficial del agente con la cuenta del usuario; el hub guarda el hilo y, al
// cambiar de agente (porque uno llegó a su límite o por elección), le pasa los turnos que no vio.

export const RUN_AGENTS = ['claude-code', 'codex']
export const RUN_MODES: Array<[string, string]> = [
  ['consulta', 'Consulta (sólo lee)'],
  ['cambio', 'Cambio (edita el repositorio)'],
]
export const TURN_STATUS: Record<string, string> = {
  running: 'en curso',
  ok: 'hecho',
  error: 'error',
  limit: 'límite de uso',
  auth: 'sin sesión',
  cancelled: 'cancelado',
  session: 'sesión perdida',
}
export const SHOWN_LIVE_EVENTS = 60

export function RunEvent({ e }: { e: any }) {
  if (e.kind === 'tool') {
    return <div style={{ ...S.mono, margin: '2px 0' }}>{`▸ ${e.name || 'herramienta'}: ${clipText(e.text, 300)}`}</div>
  }
  if (e.kind === 'tool_result') {
    return <div style={{ ...S.mono, ...S.muted, margin: '0 0 4px 14px', whiteSpace: 'pre-wrap', ...(e.error ? { color: T.danger } : {}) }}>{clipText(e.text, 400)}</div>
  }
  if (e.kind === 'thinking') return <div style={{ ...S.muted, fontStyle: 'italic', margin: '2px 0' }}>{clipText(e.text, 400)}</div>
  if (e.kind === 'warning') return <div style={{ ...S.warn, margin: '2px 0' }}>{e.text}</div>
  if (e.kind === 'info') return <div style={{ ...S.muted, margin: '2px 0' }}>{e.text}</div>
  return <div style={{ whiteSpace: 'pre-wrap', margin: '4px 0' }}>{e.text}</div>
}

export function TurnView({
  turn,
  live,
  onContinue,
  onOpenSession,
}: {
  turn: any
  live: any
  onContinue: (agent: string, turn: any) => void
  onOpenSession: (sid: string) => void
}) {
  const label = AGENT_LABELS[turn.agent] || turn.agent
  const status = live ? 'running' : turn.status
  const events: any[] = live ? live.events : turn.events || []
  const other = RUN_AGENTS.find((a) => a !== turn.agent)
  const meta = [
    label,
    turn.mode,
    turn.model || '',
    TURN_STATUS[status] || status,
    live ? '' : seconds(turn.started_at, turn.finished_at),
    turn.briefed ? `con el contexto de ${plural(turn.briefed, 'turno')}` : '',
  ]
    .filter(Boolean)
    .join(' · ')
  const retryable = turn.status === 'limit' || turn.status === 'auth' || turn.status === 'session'
  return (
    <div className="ckp-turn" style={{ display: 'contents' }}>
      <Bubble role="user">{turn.prompt}</Bubble>
      {events.length ? (
        <details className="ckp-tools" open={!!live}>
          <summary>{live ? `Trabajando… ${amount(events.length, 'paso', 'pasos')}` : amount(events.length, 'paso', 'pasos')}</summary>
          {(live ? events.slice(-SHOWN_LIVE_EVENTS) : events).map((e, i) => (
            <RunEvent key={e.n || i} e={e} />
          ))}
        </details>
      ) : null}
      {live ? (
        events.length ? null : (
          <div className="ckp-tools">{`${label} está trabajando…`}</div>
        )
      ) : (
        <Bubble role="assistant" meta={meta}>
          {turn.answer ? turn.answer : null}
          {turn.error ? <div style={{ color: T.danger, marginTop: turn.answer ? 6 : 0 }}>{clipText(turn.error, 1500)}</div> : null}
          {turn.hint ? <div style={{ ...S.muted, marginTop: 6 }}>{turn.hint}</div> : null}
          {turn.hub_session_id || (retryable && other) ? (
            <div style={{ ...S.row, marginTop: 8, marginBottom: 0 }}>
              {turn.status === 'session' ? <Button onClick={() => onContinue(turn.agent, turn)}>Repetir</Button> : null}
              {retryable && other ? (
                <Button variant="primary" onClick={() => onContinue(other, turn)}>
                  {`Repetir con ${AGENT_LABELS[other]}`}
                </Button>
              ) : null}
              {turn.hub_session_id ? (
                <Button variant="ghost" onClick={() => onOpenSession(turn.hub_session_id)}>
                  Transcripción completa
                </Button>
              ) : null}
            </div>
          ) : null}
        </Bubble>
      )}
    </div>
  )
}

export interface ThreadPaneProps {
  project: CkProject
  notify: (t: string) => void
  threadId: string | null
  onCreated: (tid: string) => void
  onChanged: () => void
  onDeleted: () => void
  onOpenSession: (sid: string) => void
}

// Una conversación unificada: turnos que atiende Claude Code o Codex con la cuenta del usuario, conectados a Context
// Kernel; al cambiar de agente, el nuevo recibe el resumen de los turnos que no vio. Sin `threadId`, una nueva.
export function ThreadPane({ project, notify, threadId, onCreated, onChanged, onDeleted, onOpenSession }: ThreadPaneProps) {
  const pid = encodeURIComponent(project.project_id)
  const [runtimes, setRuntimes] = useState<any>(null)
  const [thread, setThread] = useState<any>(null)
  const [live, setLive] = useState<any>(null)
  const [prompt, setPrompt] = useState('')
  const [agent, setAgentState] = useState(() => readPref('agent', 'claude-code'))
  const [mode, setModeState] = useState(() => readPref('mode', 'consulta'))
  const [models, setModels] = useState<Record<string, string>>({})
  const [sending, setSending] = useState(false)
  const setAgent = (a: string) => {
    setAgentState(a)
    writePref('agent', a)
  }
  const setMode = (m: string) => {
    setModeState(m)
    writePref('mode', m)
  }
  const showing = useRef<string | null>(threadId)
  showing.current = threadId || showing.current
  const body = useRef<HTMLDivElement>(null)

  const show = useCallback((data: any) => {
    if (showing.current !== data.thread_id) return
    setThread(data)
    setLive((prev: any) => {
      const run = data.running
      if (!run) return null
      if (prev && prev.turn_id === run.turn_id) return { ...run, events: [...prev.events, ...run.events].slice(-400) }
      return { ...run, events: run.events }
    })
  }, [])
  useEffect(() => {
    hubGet(`/api/projects/${pid}/runtimes`).then(setRuntimes, (e) => notify(e.message))
  }, [pid])
  useEffect(() => {
    setThread(null)
    setLive(null)
    if (threadId) hubGet(`/api/projects/${pid}/threads/${threadId}`).then(show, (e) => notify(e.message))
  }, [pid, threadId])
  // While a turn runs, ask for the events after the last one seen; when it ends, the stored turn replaces it.
  useEffect(() => {
    if (!live || !threadId) return undefined
    const t = setTimeout(async () => {
      try {
        const data = await hubGet(`/api/projects/${pid}/threads/${threadId}?since=${live.last_event || 0}`)
        if (data.running && data.running.turn_id !== live.turn_id) {
          setLive({ ...data.running, events: [], last_event: 0 })
          return
        }
        show(data)
        if (!data.running) {
          onChanged()
          // The hub stores the agent's session right after the turn: then «Transcripción completa» appears.
          setTimeout(() => hubGet(`/api/projects/${pid}/threads/${threadId}`).then(show, () => {}), 5000)
        }
      } catch (e) {
        notify((e as Error).message)
      }
    }, 1000)
    return () => clearTimeout(t)
  }, [live, threadId, pid])
  const turnsCount = thread ? (thread.turns || []).length : 0
  useEffect(() => {
    if (body.current) body.current.scrollTop = body.current.scrollHeight
  }, [turnsCount, live && live.events.length])

  const runtime = runtimes && runtimes.agents ? runtimes.agents[agent] : null
  const modelOptions: string[] = runtime ? runtime.models || [] : []
  const model = models[agent] ?? (runtime ? runtime.default_model || '' : '')

  // `retryMode`: a repeated turn keeps its own mode, not the selector's (a query must not come back as a change).
  const send = async (who?: string, text?: string, retryMode?: string) => {
    const textBody = (text ?? prompt).trim()
    if (!textBody) return
    setSending(true)
    try {
      let tid = threadId
      if (!tid) {
        const t = await hubPost(`/api/projects/${pid}/threads`, {})
        tid = t.thread_id as string
        showing.current = tid
      }
      const target = who || agent
      await hubPost(`/api/projects/${pid}/threads/${tid}/turns`, {
        prompt: textBody,
        agent: target,
        mode: retryMode || mode,
        model: target === agent ? model : models[target] || '',
      })
      if (text === undefined) setPrompt('')
      if (!threadId) {
        onCreated(tid)
        return
      }
      show(await hubGet(`/api/projects/${pid}/threads/${tid}`))
      onChanged()
    } catch (e) {
      notify((e as Error).message)
    } finally {
      setSending(false)
    }
  }
  const cancel = async () => {
    try {
      await hubPost(`/api/projects/${pid}/threads/${threadId}/cancel`)
    } catch (e) {
      notify((e as Error).message)
    }
  }
  const remove = async () => {
    if (!thread || !window.confirm(`¿Borrar la conversación «${thread.title}»? Las sesiones de Claude Code y Codex no se borran.`)) return
    try {
      await hubSend('DELETE', `/api/projects/${pid}/threads/${thread.thread_id}`)
      onDeleted()
    } catch (e) {
      notify((e as Error).message)
    }
  }

  const turns: any[] = thread ? thread.turns || [] : []
  const last = turns[turns.length - 1]
  const switching = last && last.agent !== agent
  const used = [...new Set(turns.map((t) => t.agent as string))]
  return (
    <div className="ckp-chat-pane">
      <div className="ckp-chat-head">
        {threadId ? (
          <div style={{ display: 'flex', alignItems: 'flex-start', gap: 12 }}>
            <div style={{ flex: 1, minWidth: 0 }}>
              <div className="ckp-chat-title">{thread ? thread.title : 'Cargando…'}</div>
              <div style={{ display: 'flex', flexWrap: 'wrap', gap: 6, marginTop: 6 }}>
                <Tag tone="info">Unificada</Tag>
                {used.map((a) => (
                  <Tag key={a}>{AGENT_LABELS[a] || a}</Tag>
                ))}
                {thread && thread.vault_note ? <Tag title={thread.vault_note}>guardada en el vault</Tag> : null}
              </div>
            </div>
            <Button variant="ghost" onClick={remove} disabled={!thread || !!live}>
              Borrar
            </Button>
          </div>
        ) : (
          <div>
            <div className="ckp-chat-title">Nueva conversación unificada</div>
            <div style={{ ...S.muted, marginTop: 4 }}>
              La atiende Claude Code o Codex con tu cuenta, conectado al contexto de este proyecto. Si uno llega a su límite, el otro sigue con el resumen de lo que no
              vio. Cada turno se guarda en el hub y la conversación en el vault.
            </div>
          </div>
        )}
      </div>
      <div className="ckp-chat-body" ref={body}>
        {threadId && !thread ? (
          <div className="ckp-chat-empty">Cargando la conversación…</div>
        ) : !turns.length ? (
          <div className="ckp-chat-empty">Escribe abajo para empezar.</div>
        ) : (
          turns.map((t) => (
            <TurnView
              key={t.turn_id}
              turn={t}
              live={live && live.turn_id === t.turn_id ? live : null}
              onContinue={(other, failed) => {
                setAgent(other)
                send(other, failed.prompt, failed.mode)
              }}
              onOpenSession={onOpenSession}
            />
          ))
        )}
      </div>
      <div className="ckp-chat-foot">
        <textarea
          className="ckp-composer"
          placeholder={`Escribe a ${AGENT_LABELS[agent]}… (Ctrl+Enter para enviar)`}
          value={prompt}
          disabled={sending}
          onChange={(e) => setPrompt(e.target.value)}
          onKeyDown={(e) => {
            if (e.key === 'Enter' && (e.ctrlKey || e.metaKey) && !live && !sending) {
              e.preventDefault()
              send()
            }
          }}
        />
        <div style={{ ...S.row, marginBottom: 0 }}>
          <select style={S.select} value={agent} onChange={(e) => setAgent(e.target.value)} title="Agente que atiende el turno">
            {RUN_AGENTS.map((a) => {
              const rt = runtimes && runtimes.agents ? runtimes.agents[a] : null
              return (
                <option key={a} value={a} disabled={rt ? !rt.available : false}>
                  {`${AGENT_LABELS[a]}${rt && !rt.available ? ' (no instalado)' : ''}`}
                </option>
              )
            })}
          </select>
          <select style={S.select} value={model} onChange={(e) => setModels({ ...models, [agent]: e.target.value })} title="Modelo">
            {[...(agent === 'claude-code' || !modelOptions.length ? [''] : []), ...modelOptions].map((m) => (
              <option key={m || 'default'} value={m}>
                {m || 'modelo por defecto'}
              </option>
            ))}
          </select>
          <select style={S.select} value={mode} onChange={(e) => setMode(e.target.value)} title="Qué puede hacer el agente">
            {RUN_MODES.map(([v, l]) => (
              <option key={v} value={v}>
                {l}
              </option>
            ))}
          </select>
          <span style={{ flex: 1 }} />
          {live ? (
            <Button onClick={cancel}>Cancelar</Button>
          ) : (
            <Button variant="primary" onClick={() => send()} disabled={sending || !prompt.trim() || (runtime && !runtime.available)}>
              {sending ? 'Enviando…' : 'Enviar'}
            </Button>
          )}
        </div>
        {[
          switching && !live ? `${AGENT_LABELS[agent]} recibirá el resumen de los turnos que no vio.` : '',
          mode === 'cambio'
            ? agent === 'claude-code'
              ? 'Claude Code podrá editar archivos; los comandos de shell sólo si tu configuración de Claude Code los permite.'
              : 'Codex podrá editar y ejecutar comandos dentro del repositorio (sandbox workspace-write).'
            : '',
          runtime && !runtime.available ? runtime.error : '',
        ]
          .filter(Boolean)
          .map((line, i) => (
            <div key={i} style={{ ...S.muted, fontSize: 12, marginTop: 6 }}>
              {line}
            </div>
          ))}
      </div>
    </div>
  )
}

// --- El workspace del chat y «Todos los chats» ---------------------------------------------------------------------

export interface WorkspaceChip {
  owner: CkProject | null
  blocked: CkProject | null
  outside: boolean
  names: string[]
  summary: string
  danger: boolean
}

// What the chip says of the chat's workspace: its project, the chosen ones, or none. In a session that isn't
// confidential, a folder of a confidential project (its repo, vault or index) or one that holds it is `blocked`: the
// engine refuses every tool called from there, whatever the chat chose, and the turn locks.
export function workspaceChip({
  projects,
  selected,
  workspace,
  secure,
}: {
  projects: CkProject[] | null
  selected: string[]
  workspace: { path: string; title?: string } | null
  secure: boolean
}): WorkspaceChip {
  const list = projects || []
  const path = workspace ? workspace.path : ''
  const blocked = !secure && path ? confidentialHolder(list, path) : null
  const owner = path && !blocked ? workspaceProject(list, path) || null : null
  const outside = !!workspace && projects !== null && !owner && !blocked
  const names = list.filter((p) => (selected || []).includes(p.project_id)).map((p) => p.name || p.project_id)
  const summary = blocked
    ? `${blocked.name || blocked.project_id} (NDA): bloqueado en esta sesión`
    : names.length
      ? `${names.join(', ')}${outside ? ' · sólo consulta' : ''}`
      : owner
        ? `${owner.name || owner.project_id} (este workspace)`
        : outside
          ? 'sin proyecto'
          : 'el del workspace'
  return { owner, blocked, outside, names, summary, danger: !!blocked || (outside && !names.length) }
}

const normPath = (p: unknown) =>
  String(p || '')
    .replace(/\\/g, '/')
    .replace(/\/+$/, '')
    .toLowerCase()

// The confidential project a folder is in (the most specific of its repo, vault and index folders) or, failing that,
// one whose folders it holds: the engine's rule (`projects.confidential_owner`), without resolving links.
export function confidentialHolder(projects: CkProject[] | null | undefined, workspace: string): CkProject | null {
  const under = (path: string, root: string) => path === root || path.startsWith(`${root}/`)
  const ws = normPath(workspace)
  let inside: CkProject | null = null
  let depth = -1
  let holding: CkProject | null = null
  for (const p of projects || []) {
    if (!p.confidential) continue
    const index = normPath(p.index_db_path)
    const roots = [normPath(p.repo_path), normPath(p.vault_path), index.includes('/') ? index.slice(0, index.lastIndexOf('/')) : '']
    for (const root of roots.filter(Boolean)) {
      if (under(ws, root)) {
        if (root.length > depth) {
          inside = p
          depth = root.length
        }
      } else if (under(root, ws) && !holding) holding = p
    }
  }
  return inside || holding
}

// The most specific project holding the folder (longest repository): a chat of a project nested in another is
// the inner one's, which may be confidential (its handoff is refused through the outer one).
export function workspaceProject(projects: CkProject[] | null | undefined, workspace: string | null | undefined): CkProject | undefined {
  const ws = normPath(workspace)
  let best: CkProject | undefined
  for (const p of projects || []) {
    const root = normPath(p.repo_path)
    if (ws && root && (ws === root || ws.startsWith(`${root}/`)) && (!best || root.length > normPath(best.repo_path).length)) best = p
  }
  return best
}

// Los chats de todos los proyectos, con el mismo diseño que la pestaña Chats de un proyecto: la lista a la izquierda
// (por fecha, con buscador, filtro por agente y por proyecto) y el chat abierto a la derecha.
export function AllChats({ projects, notify, reloadProjects }: { projects: CkProject[] | null; notify: (t: string) => void; reloadProjects: () => unknown }) {
  const [sessions, setSessions] = useState<any[] | null>(null)
  const [query, setQuery] = useState('')
  const [agent, setAgent] = useState('')
  const [projectId, setProjectId] = useState('')
  const [open, setOpen] = useState<string | null>(null)
  const [syncing, setSyncing] = useState(false)
  const timer = useRef<ReturnType<typeof setTimeout> | undefined>(undefined)
  const load = useCallback(async (q: string) => {
    const qs = new URLSearchParams({ limit: '500' })
    if (q) qs.set('q', q)
    try {
      setSessions((await hubGet(`/api/sessions?${qs}`)).items || [])
    } catch (e) {
      notify((e as Error).message)
      setSessions([])
    }
  }, [])
  useEffect(() => {
    load('')
  }, [])
  const onQuery = (v: string) => {
    setQuery(v)
    clearTimeout(timer.current)
    timer.current = setTimeout(() => load(v.trim()), 250)
  }
  const syncAll = async () => {
    setSyncing(true)
    let found = 0
    try {
      for (const p of projects || []) found += ((await hubPost(`/api/projects/${encodeURIComponent(p.project_id)}/sessions/sync`)).session_ids || []).length
      notify(`Chats sincronizados: ${found} nuevos o actualizados en ${amount((projects || []).length, 'proyecto', 'proyectos')}`)
      await load(query.trim())
      reloadProjects()
    } catch (e) {
      notify((e as Error).message)
    } finally {
      setSyncing(false)
    }
  }

  const now = new Date()
  const owners = new Map<string, CkProject | null>()
  const ownerOf = (s: any): CkProject | null => {
    if (!owners.has(s.session_id)) owners.set(s.session_id, workspaceProject(projects || [], s.workspace) || null)
    return owners.get(s.session_id) ?? null
  }
  const inProject = (sessions || []).filter((s) => !projectId || (projectId === '-' ? !ownerOf(s) : (ownerOf(s) || ({} as any)).project_id === projectId))
  const entries = chatEntries([], inProject)
  const counts: Record<string, number> = {}
  for (const e of entries) counts[e.agent] = (counts[e.agent] || 0) + 1
  const filters: Array<[string, string]> = [['', `Todos (${entries.length})`], ...AGENTS.filter((a) => counts[a]).map((a): [string, string] => [a, `${AGENT_LABELS[a]} (${counts[a]})`])]
  const shown = entries.filter((e) => !agent || e.agent === agent)
  const bySession = new Map((sessions || []).map((s) => [s.session_id as string, s]))
  const orphans = (sessions || []).some((s) => !ownerOf(s))

  let pane: React.ReactNode
  if (open) {
    const owner = bySession.has(open) ? ownerOf(bySession.get(open)) : null
    pane = <SessionView key={open} sessionId={open} projectId={owner ? owner.project_id : null} notify={notify} confidential={!!(owner && owner.confidential)} />
  } else {
    pane = (
      <div className="ckp-chat-pane">
        <div className="ckp-chat-empty">
          {sessions && !sessions.length
            ? 'Sin chats todavía: abre un proyecto o sincronízalos todos.'
            : 'Elige un chat de la lista. Cada proyecto importa los suyos al abrirlo; aquí puedes sincronizarlos todos a la vez.'}
        </div>
      </div>
    )
  }
  return (
    <div className="ckp-chats">
      <div className="ckp-chat-side">
        <div className="ckp-chat-side-head">
          <Button disabled={syncing || !(projects || []).length} onClick={syncAll}>
            <RefreshIcon />
            {syncing ? 'Sincronizando…' : 'Sincronizar todos los proyectos'}
          </Button>
          <SearchBox value={query} onChange={onQuery} placeholder="Buscar en todos los chats" />
          {(projects || []).length > 1 || orphans ? (
            <select style={S.select} value={projectId} aria-label="Proyecto" onChange={(e) => setProjectId(e.target.value)}>
              <option value="">Todos los proyectos</option>
              {(projects || []).map((p) => (
                <option key={p.project_id} value={p.project_id}>
                  {p.name || p.project_id}
                </option>
              ))}
              {orphans ? <option value="-">Sin proyecto</option> : null}
            </select>
          ) : null}
          <div className="ckp-chat-filters">
            {filters.map(([id, label]) => (
              <button key={id || 'all'} type="button" className="ckp-tab" aria-selected={agent === id} onClick={() => setAgent(id)}>
                {label}
              </button>
            ))}
          </div>
        </div>
        <div className="ckp-chat-list">
          {sessions === null ? (
            <div className="ckp-chat-day">Cargando…</div>
          ) : shown.length ? (
            groupChats(shown, now).map(([day, list]) => (
              <div key={day}>
                <div className="ckp-chat-day">{day}</div>
                {list.map((e) => {
                  const owner = ownerOf(bySession.get(e.id) || {})
                  return (
                    <ChatItem
                      key={e.key}
                      entry={e}
                      now={now}
                      active={open === e.id}
                      onOpen={() => setOpen(e.id)}
                      project={owner ? owner.name || owner.project_id : 'sin proyecto'}
                    />
                  )
                })}
              </div>
            ))
          ) : (
            <div className="ckp-chat-day">{query ? `Ningún chat coincide con «${query}».` : 'Sin chats.'}</div>
          )}
        </div>
      </div>
      {pane}
    </div>
  )
}
