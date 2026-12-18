// Pestaña «Agentes»: qué agentes (software) usa el proyecto, si consultan su contexto y cómo se conecta cada uno a su
// motor. Port de `ck-web-panel/lib/client.js`; el agente integrado ya no es dsh sino MicroHarness.
/* eslint-disable @typescript-eslint/no-explicit-any */
import React, { useCallback, useEffect, useState } from 'react'
import { CkProject, TabProps, copyText, hubGet, hubPost, hubSend } from './api'
import { LEVEL_COLORS, Level, LevelIcon, ago } from './shared'
import { Button, CONFIDENTIAL_TEXT, ConfidentialNotice, LockIcon, PlusIcon, S, T, Tag, Tone, amount } from './ui'

type Style = React.CSSProperties & Record<string, unknown>

export interface AgentTool {
  id: string
  label: string
  mark: string
  cloud: boolean
  chats: boolean
  link: 'repo' | 'builtin' | 'manual'
  file?: string
  about: string
  how: string
  /** Sólo se muestra si el proyecto lo eligió o tiene chats suyos (dsh, de antes de MicroHarness). */
  legacy?: boolean
}

// Los agentes (software) que pueden usar el contexto de un proyecto. `cloud`: su modelo es un servicio en la nube, así
// que un proyecto confidencial no los asocia. `chats`: el hub importa sus chats del repositorio. `link` dice cómo se
// conectan a su motor: `repo` escribe su fichero en el repositorio (el hub lo hace con «Conectar»), `builtin` ya lo usa
// (MicroHarness) y `manual` lee una configuración global que hay que copiar a mano.
export const AGENT_TOOLS: AgentTool[] = [
  {
    id: 'claude-code', label: 'Claude Code', mark: 'CC', cloud: true, chats: true, link: 'repo', file: '.mcp.json',
    about: 'CLI de Anthropic.',
    how: '«Conectar» escribe el servidor context-kernel en .mcp.json del repositorio. La primera vez que abras «claude» ahí te pedirá aprobarlo; el panel nunca lo aprueba por ti.',
  },
  {
    id: 'codex', label: 'Codex', mark: 'CX', cloud: true, chats: true, link: 'repo', file: '.codex/config.toml',
    about: 'CLI de OpenAI.',
    how: '«Conectar» escribe el servidor en .codex/config.toml del repositorio, conservando lo demás que tenga. Codex sólo lee la configuración de un proyecto en el que confías.',
  },
  {
    id: 'micro-harness', label: 'MicroHarness', mark: 'MH', cloud: false, chats: true, link: 'builtin',
    about: 'Esta aplicación. Con un modelo local sirve también para proyectos confidenciales.',
    how: 'No hay nada que conectar: el agente de MicroHarness lee el proyecto por el servidor MCP «context-kernel» configurado en MicroHarness y, con «Modo estricto» activado, sigue el ciclo estricto (entender, planificar, ejecutar, verificar y registrar).',
  },
  {
    id: 'dsh', label: 'dsh', mark: 'DS', cloud: false, chats: true, link: 'manual', legacy: true,
    about: 'DeepSeek Harness, el anterior anfitrión del panel.',
    how: 'Su harness se retiró de Context Kernel (el modo estricto está ahora en MicroHarness), así que el hub ya no genera su configuración. Sus chats de antes se siguen importando al hub.',
  },
  {
    id: 'opencode', label: 'OpenCode', mark: 'OC', cloud: false, chats: true, link: 'repo', file: 'opencode.json',
    about: 'Agente de código abierto; admite modelos locales.',
    how: '«Conectar» escribe el servidor en opencode.json, conservando lo demás que tenga (y quita el plugin de fases opencode-bridge, que se retiró con el harness de dsh).',
  },
  {
    id: 'kimi-code', label: 'Kimi Code', mark: 'KC', cloud: true, chats: false, link: 'repo', file: '.kimi-code/mcp.json',
    about: 'CLI de Moonshot.',
    how: '«Conectar» escribe el servidor en .kimi-code/mcp.json. Kimi Code pide aprobarlo la primera vez; /mcp muestra si está conectado.',
  },
  {
    id: 'antigravity', label: 'Antigravity', mark: 'AG', cloud: true, chats: true, link: 'manual',
    about: 'IDE de Google.',
    how: 'Antigravity lee sus servidores MCP de una configuración global, no del repositorio: copia esta en su mcp_config.json (Agent → MCP Servers → Manage → View raw config).',
  },
]

export const LINK_STATES: Record<string, { tone: Tone; label: string }> = {
  conectado: { tone: 'success', label: 'Conectado' },
  desactualizado: { tone: 'warning', label: 'Configuración desactualizada' },
  desconectado: { tone: 'neutral', label: 'Sin conectar' },
  integrado: { tone: 'success', label: 'Integrado' },
  manual: { tone: 'neutral', label: 'Configuración manual' },
}

export interface ToolLink {
  state: string | null
  uses: boolean | null
  action: string | null
  error?: string | null
}

/** Si un agente usa el contexto del proyecto: su estado de conexión, qué decir de él y la acción principal. */
export function toolLink(tool: { id: string; link: string }, agents: any): ToolLink {
  if (tool.link === 'builtin') return { state: 'integrado', uses: true, action: null }
  if (tool.link === 'manual') return { state: 'manual', uses: null, action: null }
  const info = (agents || {})[tool.id]
  if (!info) return { state: null, uses: null, action: null }
  const state = info.state || 'desconectado'
  return {
    state,
    uses: state === 'conectado',
    error: info.error || null,
    action: state === 'desconectado' ? 'Conectar' : state === 'desactualizado' ? 'Actualizar' : null,
  }
}

/** «12 chats · el último hace 3 días», o lo que haya. */
export function chatLine(tool: { id: string; chats: boolean }, project: any, agents: any): string {
  if (!tool.chats) return 'Sus chats no se importan al hub'
  const n = ((project || {}).sessions_by_agent || {})[tool.id] || 0
  if (!n) return 'Sin chats en este proyecto'
  const last = ((agents || {}).last_chat || {})[tool.id]
  return `${amount(n, 'chat', 'chats')}${last ? ` · el último ${ago(last)}` : ''}`
}

/** Los agentes asociados al proyecto: los elegidos o, si aún no se eligió ninguno, todos los que admite (dsh sólo
 *  si el proyecto tiene chats suyos). Un id que el panel no conoce se ignora. */
export function associatedTools(project: any): string[] {
  const p = project || {}
  const allowed = AGENT_TOOLS.filter((a) => !(p.confidential && a.cloud)).map((a) => a.id)
  if (Array.isArray(p.agent_tools)) return p.agent_tools.filter((id: string) => allowed.includes(id))
  const sessions = p.sessions_by_agent || {}
  return allowed.filter((id) => {
    const tool = AGENT_TOOLS.find((a) => a.id === id)
    return !(tool && tool.legacy) || (sessions[id] || 0) > 0
  })
}

export const agentLabel = (id: string) => (AGENT_TOOLS.find((a) => a.id === id) || { label: id }).label
export const listLabels = (ids: string[]) => {
  const names = ids.map(agentLabel)
  return names.length > 1 ? `${names.slice(0, -1).join(', ')} y ${names[names.length - 1]}` : names[0] || ''
}

const errorText = (e: unknown) => (e instanceof Error ? e.message : String(e))

// Lo que hace falta para conectar un agente al motor del proyecto: su fichero de configuración, para copiar.
export function SetupConfig({ project, agent, notify }: { project: CkProject; agent: string; notify: (t: string) => void }) {
  const pid = encodeURIComponent(project.project_id)
  const [setup, setSetup] = useState<any>(null)
  useEffect(() => {
    setSetup(null)
    hubGet(`/api/projects/${pid}/setup/${agent}`).then(setSetup, (e) => setSetup({ error: errorText(e) }))
  }, [pid, agent])
  if (!setup) return <p style={S.muted}>Generando la configuración…</p>
  if (setup.error) return <div style={S.warn}>{setup.error}</div>
  const copy = (text: string) => async () => notify((await copyText(text || '')) ? 'Configuración copiada' : 'No se pudo copiar')
  return (
    <div>
      <div style={S.row}>
        <span style={S.muted}>Fichero:</span>
        <span style={S.mono}>{setup.target_file}</span>
        <Button onClick={copy(setup.rendered)}>Copiar</Button>
      </div>
      {setup.warning ? <div style={S.warn}>{setup.warning}</div> : null}
      {setup.note ? <div style={S.muted}>{setup.note}</div> : null}
      <pre style={S.pre}>{setup.rendered || ''}</pre>
      {(setup.extra_files || []).map((f: any) => (
        <div key={f.target_file}>
          <div style={S.row}>
            <span style={S.mono}>{f.target_file}</span>
            {f.optional ? <span style={S.muted}>(opcional)</span> : null}
            <Button onClick={copy(f.rendered)}>Copiar</Button>
          </div>
          {f.description ? <div style={S.muted}>{f.description}</div> : null}
          <pre style={S.pre}>{f.rendered || ''}</pre>
        </div>
      ))}
    </div>
  )
}

// Lo propio de Claude Code: la comprobación de que el motor arranca y el aviso de los hooks retirados.
export function ClaudeCodeExtras({ project, cc, notify }: { project: CkProject; cc: any; notify: (t: string) => void }) {
  const pid = encodeURIComponent(project.project_id)
  const [check, setCheck] = useState<any>(null)
  const [checking, setChecking] = useState(false)
  return (
    <div style={{ display: 'flex', flexDirection: 'column', gap: 8 }}>
      {cc.legacy_hooks ? (
        <div style={S.warn}>
          .claude/settings.local.json tiene los hooks de fases del harness de dsh, que ya no existe: «Volver a escribir» o «Desconectar» los quita.
        </div>
      ) : null}
      <div style={S.row}>
        <Button
          disabled={cc.state === 'desconectado' || checking}
          onClick={async () => {
            setChecking(true)
            try {
              setCheck(await hubPost(`/api/projects/${pid}/agents/claude-code/check`))
            } catch (e) {
              notify(errorText(e))
            }
            setChecking(false)
          }}
        >
          {checking ? 'Comprobando…' : 'Comprobar que arranca'}
        </Button>
      </div>
      {cc.claude_cli === false ? <div style={S.warn}>La CLI «claude» no está en el PATH: no se puede comprobar si aprobaste el servidor.</div> : null}
      {check ? (
        <div style={S.box}>
          <div>
            <Tag tone={check.ok ? 'success' : 'danger'}>{check.ok ? 'el motor arranca' : 'el motor no responde'}</Tag>{' '}
            <span style={S.muted}>{`aprobación en Claude Code: ${check.approval}${check.probe && check.probe.tools ? ` · ${check.probe.tools.length} herramientas` : ''}`}</span>
          </div>
          {check.output ? <pre style={S.pre}>{check.output}</pre> : null}
        </div>
      ) : null}
    </div>
  )
}

export function ChatGptConnector({
  project,
  gpt,
  act,
}: {
  project: CkProject
  gpt: any
  act: (fn: () => Promise<any>, done: (r: any) => string) => Promise<void>
}) {
  const pid = encodeURIComponent(project.project_id)
  const [publicHost, setPublicHost] = useState<string>(project.public_host || '')
  return (
    <div>
      <div style={S.muted}>
        ChatGPT sólo acepta servidores MCP remotos por HTTPS: el motor corre aquí en modo HTTP de solo lectura y llega a ChatGPT por un túnel que abres tú (p. ej. cloudflared). Después da de alta el conector en ChatGPT (modo desarrollador) con la URL pública. Mientras el túnel esté abierto, el vault es accesible desde fuera: ciérralo al terminar.
      </div>
      <div style={S.row}>
        <input
          style={{ ...S.input, ...S.mono }}
          placeholder="Host público del túnel (ej. abc.trycloudflare.com)"
          value={publicHost}
          onChange={(e) => setPublicHost(e.target.value)}
        />
        {gpt.state === 'parado' ? (
          <Button
            variant="primary"
            onClick={() => act(() => hubPost(`/api/projects/${pid}/agents/chatgpt/start`, { public_host: publicHost.trim() }), () => 'Motor HTTP arrancado')}
          >
            Arrancar motor HTTP
          </Button>
        ) : (
          <Button onClick={() => act(() => hubPost(`/api/projects/${pid}/agents/chatgpt/stop`), () => 'Motor HTTP parado')}>Parar motor HTTP</Button>
        )}
      </div>
      {gpt.local_url ? (
        <div style={S.row}>
          <span style={S.muted}>Local:</span>
          <code style={S.mono}>{gpt.local_url}</code>
        </div>
      ) : null}
      {gpt.tunnel_command ? (
        <div style={S.row}>
          <span style={S.muted}>Túnel:</span>
          <code style={S.mono}>{gpt.tunnel_command}</code>
          <Button onClick={async () => act(async () => copyText(gpt.tunnel_command), (ok) => (ok ? 'Comando copiado' : 'No se pudo copiar'))}>Copiar</Button>
        </div>
      ) : null}
      {gpt.public_url ? (
        <div style={S.row}>
          <span style={S.muted}>URL del conector:</span>
          <code style={S.mono}>{gpt.public_url}</code>
        </div>
      ) : null}
      <div style={S.warn}>
        {gpt.token_configured
          ? 'CK_HTTP_TOKEN está definido: ChatGPT no envía cabeceras propias, así que no podrá conectar.'
          : 'Sin credencial: quien tenga la URL del túnel lee las notas sin ACL mientras esté abierto (ChatGPT no puede enviar CK_HTTP_TOKEN).'}
      </div>
    </div>
  )
}

// Agentes (software) del proyecto: cuáles usa, si consultan su contexto y cómo se conecta cada uno a su motor.
export function AgentsTab({ project, notify, reloadProjects, onTab }: TabProps & { onTab?: (tab: string) => void }) {
  const pid = encodeURIComponent(project.project_id)
  const [agents, setAgents] = useState<any>(null)
  const [open, setOpen] = useState<string | null>(null)
  const [raw, setRaw] = useState<string | null>(null)
  const [picking, setPicking] = useState(false)
  const [busy, setBusy] = useState<string | null>(null)
  const confidential = !!project.confidential
  const load = useCallback(
    () =>
      hubGet(`/api/projects/${pid}/agents`).then(
        (a) => setAgents(a),
        (e) => notify(errorText(e)),
      ),
    [pid],
  )
  useEffect(() => {
    setAgents(null)
    setOpen(null)
    setRaw(null)
    setPicking(false)
    load()
  }, [pid])
  const act = async (key: string, fn: () => Promise<any>, done?: (r: any) => string) => {
    setBusy(key)
    try {
      const r = await fn()
      if (done) notify(done(r))
      await load()
      reloadProjects()
    } catch (e) {
      notify(errorText(e))
    }
    setBusy(null)
  }
  const mine = associatedTools(project)
  const tools = AGENT_TOOLS.filter((a) => mine.includes(a.id))
  const free = AGENT_TOOLS.filter((a) => !mine.includes(a.id) && !(confidential && a.cloud) && !a.legacy)
  const save = (ids: string[], done: string) => act('save', () => hubSend('PUT', `/api/projects/${pid}`, { agent_tools: ids }), () => done)
  const connect = (tool: AgentTool) =>
    act(
      tool.id,
      () => hubPost(`/api/projects/${pid}/agents/${tool.id}/connect`, {}),
      () => `${tool.label} conectado (${tool.file})`,
    )
  const disconnect = (tool: { id: string; label: string }) =>
    act(tool.id, () => hubPost(`/api/projects/${pid}/agents/${tool.id}/disconnect`), () => `${tool.label} desconectado`)
  const gpt = (agents && agents.chatgpt) || {}

  const links: Array<[AgentTool, ToolLink]> = tools.map((tool) => [tool, toolLink(tool, agents)])
  const using = links.filter(([, l]) => l.uses).length
  const pending = links.filter(([, l]) => l.action)
  const leftovers =
    confidential && agents
      ? AGENT_TOOLS.filter((a) => a.cloud && a.link === 'repo' && ['conectado', 'desactualizado'].includes((agents[a.id] || {}).state))
      : []
  const level: Level = !agents ? 'unknown' : leftovers.length ? 'bad' : !tools.length ? 'warn' : pending.length ? 'warn' : 'ok'
  const heroTitle = !agents
    ? 'Consultando los agentes…'
    : leftovers.length
      ? `${listLabels(leftovers.map((a) => a.id))} ${leftovers.length === 1 ? 'sigue configurado' : 'siguen configurados'} en este proyecto NDA`
      : !tools.length
        ? 'Ningún agente asociado a este proyecto'
        : `${using} de ${amount(tools.length, 'agente usa', 'agentes usan')} el contexto del proyecto`
  const heroSub = leftovers.length
    ? 'El motor confidencial no les devuelve nada, pero su configuración sigue en el repositorio: quítala abajo, en «Bloqueados por ser confidencial».'
    : !tools.length
      ? 'Asocia los agentes con los que trabajas en este repositorio para conectarlos a su contexto.'
      : pending.length
        ? `Sin conectar: ${pending.map(([t]) => t.label).join(', ')}. Un agente conectado consulta las notas y el índice de este proyecto (Context Kernel, por MCP); los demás trabajan sin ellos.`
        : 'Todos consultan las notas y el índice de este proyecto (Context Kernel, por MCP) cuando trabajan en su repositorio.'

  const card = (tool: AgentTool, link: ToolLink) => {
    const st = LINK_STATES[link.state || ''] || { tone: 'neutral' as Tone, label: '…' }
    const isOpen = open === tool.id
    const chats = (project.sessions_by_agent || {})[tool.id] || 0
    return (
      <li key={tool.id} data-agent={tool.id}>
        <div className="ckp-row" data-open={isOpen}>
          <span className="ckp-icon">
            <span className="ckp-icon-text">{tool.mark}</span>
          </span>
          <span className="ckp-card-main">
            <span className="ckp-card-title">
              {tool.label}
              <Tag tone={st.tone}>{st.label}</Tag>
            </span>
            <span className="ckp-card-desc">{[tool.about, chatLine(tool, project, agents)].join(' · ')}</span>
          </span>
          <span className="ckp-row-actions">
            {link.action ? (
              <Button variant="primary" disabled={busy === tool.id} onClick={() => connect(tool)}>
                {busy === tool.id ? 'Conectando…' : link.action}
              </Button>
            ) : null}
            {tool.chats && chats && onTab ? (
              <Button variant="ghost" onClick={() => onTab('chats')}>
                Ver chats
              </Button>
            ) : null}
            <Button
              variant="ghost"
              onClick={() => {
                setOpen(isOpen ? null : tool.id)
                setRaw(null)
              }}
            >
              {isOpen ? 'Cerrar' : 'Detalles'}
            </Button>
          </span>
        </div>
        {isOpen ? (
          <div className="ckp-detail" style={{ display: 'flex', flexDirection: 'column', gap: 10 }}>
            <p style={{ ...S.muted, margin: 0 }}>{tool.how}</p>
            {link.error ? <div style={S.warn}>{link.error}</div> : null}
            {tool.file ? (
              <div style={S.row}>
                <span style={S.muted}>Fichero:</span>
                <span style={S.mono}>{tool.file}</span>
              </div>
            ) : null}
            {tool.id === 'claude-code' && agents ? (
              <ClaudeCodeExtras project={project} cc={agents['claude-code'] || {}} notify={notify} />
            ) : null}
            <div style={S.row}>
              {link.state === 'conectado' && tool.id === 'claude-code' ? (
                <Button disabled={busy === tool.id} onClick={() => connect(tool)}>
                  Volver a escribir
                </Button>
              ) : null}
              {link.state === 'conectado' || link.state === 'desactualizado' ? (
                <Button disabled={busy === tool.id} onClick={() => disconnect(tool)}>
                  Desconectar
                </Button>
              ) : null}
              {(tool.link !== 'builtin' || tool.id === 'micro-harness') && tool.id !== 'dsh' ? (
                <Button variant="ghost" onClick={() => setRaw(raw === tool.id ? null : tool.id)}>
                  {raw === tool.id ? 'Ocultar la configuración' : 'Ver la configuración'}
                </Button>
              ) : null}
              <Button
                variant="ghost"
                title="Deja de mostrarlo en este proyecto; no toca sus ficheros"
                onClick={() => {
                  setOpen(null)
                  save(
                    mine.filter((id) => id !== tool.id),
                    `${tool.label} quitado del proyecto`,
                  )
                }}
              >
                Quitar del proyecto
              </Button>
            </div>
            {raw === tool.id ? <SetupConfig project={project} agent={tool.id} notify={notify} /> : null}
          </div>
        ) : null}
      </li>
    )
  }

  // Un agente en la nube de un proyecto NDA: visible pero bloqueado, y si dejó su configuración en el repositorio
  // (de antes de marcarlo confidencial, o copiada a mano), la opción de quitarla.
  const blockedCard = (tool: { id: string; label: string; link: string; file?: string }) => {
    const info = (agents || {})[tool.id] || {}
    const leftover = tool.link === 'repo' && (info.state === 'conectado' || info.state === 'desactualizado')
    return (
      <li key={tool.id} data-agent={tool.id} data-blocked>
        <div className="ckp-row">
          <span className="ckp-icon" style={{ color: T.label3 }}>
            <LockIcon size={20} />
          </span>
          <span className="ckp-card-main">
            <span className="ckp-card-title" style={{ color: T.label2 }}>
              {tool.label}
              <Tag tone="danger">Bloqueado (NDA)</Tag>
            </span>
            <span className="ckp-card-desc" style={leftover ? { color: T.warn, whiteSpace: 'normal' } : undefined}>
              {leftover
                ? `Su configuración sigue en ${tool.file}: el motor confidencial no le responde, pero quítala para que no lo intente.`
                : tool.id === 'chatgpt'
                  ? 'Serviría el vault por HTTP a ChatGPT: no se arranca para un proyecto confidencial.'
                  : 'Envía el código a un modelo en la nube: no se puede conectar a este proyecto.'}
            </span>
          </span>
          <span className="ckp-row-actions">
            {leftover ? (
              <Button variant="danger" disabled={busy === tool.id} onClick={() => disconnect(tool)}>
                Quitar su configuración
              </Button>
            ) : null}
          </span>
        </div>
      </li>
    )
  }

  return (
    <div>
      {confidential ? <ConfidentialNotice text={CONFIDENTIAL_TEXT.agents} /> : null}
      <div className="ckp-hero" style={{ '--ckp-level': LEVEL_COLORS[level], marginTop: confidential ? 16 : 0 } as Style}>
        <span className="ckp-hero-icon">
          <LevelIcon level={level} size={24} />
        </span>
        <div style={{ flex: 1 }}>
          <div className="ckp-hero-title">{heroTitle}</div>
          <div className="ckp-hero-sub">{heroSub}</div>
        </div>
        {free.length ? (
          <Button onClick={() => setPicking(!picking)}>
            <PlusIcon />
            Asociar agente
          </Button>
        ) : null}
      </div>
      {picking && free.length ? (
        <div className="ckp-picker" style={{ marginTop: 10 }}>
          <span style={S.muted}>Agentes que puedes asociar:</span>
          {free.map((a) => (
            <Button
              key={a.id}
              onClick={async () => {
                setPicking(false)
                await save([...mine, a.id], `${a.label} asociado al proyecto`)
              }}
            >
              {a.label}
            </Button>
          ))}
        </div>
      ) : null}
      <section className="ckp-group">
        <h3 className="ckp-group-title">Agentes del proyecto</h3>
        {tools.length ? <ul className="ckp-list">{links.map(([tool, link]) => card(tool, link))}</ul> : <p style={S.muted}>Ninguno: pulsa «Asociar agente».</p>}
      </section>
      {confidential ? (
        <section className="ckp-group">
          <h3 className="ckp-group-title">Bloqueados por ser confidencial (NDA)</h3>
          <p style={{ ...S.muted, margin: '-4px 0 10px', maxWidth: 680 }}>
            Estos agentes envían el código a un modelo en la nube, así que no se pueden usar con este proyecto. Y si alguien los conecta a mano, el motor confidencial no les devuelve nada: sólo responde a MicroHarness, dsh y OpenCode.
          </p>
          <ul className="ckp-list">
            {[...AGENT_TOOLS.filter((a) => a.cloud), { id: 'chatgpt', label: 'ChatGPT (motor HTTP)', link: 'http' }].map(blockedCard)}
          </ul>
        </section>
      ) : null}
      {confidential ? null : (
        <section className="ckp-group">
          <h3 className="ckp-group-title">Conector para ChatGPT</h3>
          <ul className="ckp-list">
            <li>
              <div className="ckp-row" data-open={open === 'chatgpt'}>
                <span className="ckp-icon">
                  <span className="ckp-icon-text">GPT</span>
                </span>
                <span className="ckp-card-main">
                  <span className="ckp-card-title">
                    Motor HTTP de solo lectura
                    <Tag tone={gpt.state === 'en marcha' ? 'success' : 'neutral'}>{gpt.state || '…'}</Tag>
                  </span>
                  <span className="ckp-card-desc">ChatGPT consulta el vault del proyecto por un túnel HTTPS que abres tú.</span>
                </span>
                <span className="ckp-row-actions">
                  <Button variant="ghost" onClick={() => setOpen(open === 'chatgpt' ? null : 'chatgpt')}>
                    {open === 'chatgpt' ? 'Cerrar' : 'Detalles'}
                  </Button>
                </span>
              </div>
              {open === 'chatgpt' ? (
                <div className="ckp-detail">
                  {agents ? (
                    <ChatGptConnector project={project} gpt={gpt} act={(fn, done) => act('chatgpt', fn, done)} />
                  ) : (
                    <p style={S.muted}>Consultando…</p>
                  )}
                </div>
              ) : null}
            </li>
          </ul>
        </section>
      )}
    </div>
  )
}
