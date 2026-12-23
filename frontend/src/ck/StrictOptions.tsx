// Ajustes del modo estricto y de Context Kernel (pestaña Opciones del agente) y el indicador de fase del chat.
import React, { useEffect, useState } from 'react'
import type { AgentConfig } from '../types'

export interface StrictState {
  phase: string
  read_only: boolean
  context_loaded: boolean
  scope_files: string[]
  citations: string[]
  requirements: string[]
  confidential_lock: boolean
  no_project: boolean
  request_kind: string | null
}

const PHASES: Array<[string, string]> = [
  ['understand', 'Entender'],
  ['plan', 'Plan'],
  ['execute', 'Ejecutar'],
  ['verify', 'Verificar'],
  ['register', 'Registrar'],
  ['done', 'Hecho'],
]

/** Where the strict cycle is in the current turn: the phases, the mode and what the plan covers. */
export function StrictPhaseBar({ state }: { state: StrictState | null }) {
  if (!state) return null
  const at = PHASES.findIndex(([id]) => id === state.phase)
  const mode = state.read_only ? 'consulta (sólo lectura)' : 'cambio'
  return (
    <div
      role="status"
      aria-label="Modo estricto"
      style={{ display: 'flex', flexWrap: 'wrap', alignItems: 'center', gap: 6, fontSize: 11.5, color: 'var(--text-secondary)', margin: '0 0 6px' }}
    >
      <span style={{ fontWeight: 600, color: 'var(--text-primary)' }}>Estricto</span>
      {(state.read_only ? PHASES.filter(([id]) => id !== 'execute' && id !== 'verify' && id !== 'register') : PHASES).map(([id, label]) => {
        const idx = PHASES.findIndex(([p]) => p === id)
        const current = id === state.phase
        return (
          <span
            key={id}
            className="pill"
            style={{
              padding: '1px 8px',
              opacity: idx < at ? 0.75 : current ? 1 : 0.45,
              borderColor: current ? 'var(--cyan)' : undefined,
              color: current ? 'var(--cyan)' : undefined,
            }}
          >
            {idx < at ? '✓ ' : ''}
            {label}
          </span>
        )
      })}
      <span>· {mode}</span>
      {state.no_project ? <span style={{ color: 'var(--amber)' }}>· fuera de todo proyecto</span> : null}
      {state.confidential_lock ? <span style={{ color: 'var(--rose)' }}>· bloqueado (confidencial)</span> : null}
      {state.scope_files.length ? <span title={state.scope_files.join('\n')}>· alcance: {state.scope_files.length} ficheros</span> : null}
      {state.requirements.length ? <span title={state.requirements.join('\n')}>· requisitos: {state.requirements.join(', ')}</span> : null}
    </div>
  )
}

/** The injected context of a strict turn, folded (the model sees it; the person rarely needs to). */
export function InjectedMessage({ content }: { content: string }) {
  const first = (content.split('\n')[0] || '').slice(0, 120)
  return (
    <details className="msg-bubble" style={{ opacity: 0.75, fontSize: 12 }}>
      <summary style={{ cursor: 'pointer', color: 'var(--text-muted)' }}>Contexto del modo estricto · {first}</summary>
      <div className="mono" style={{ whiteSpace: 'pre-wrap', marginTop: 6 }}>
        {content}
      </div>
    </details>
  )
}

type Cfg = AgentConfig & {
  strict_mode?: boolean
  strict_turn_mode?: 'auto' | 'consulta' | 'cambio'
  strict_checks?: Array<Record<string, unknown>>
  strict_allowed_scope?: string[]
  ck_server_name?: string
  ck_confidential?: boolean
  ck_hub_url?: string
  ck_hub_autostart?: boolean
  ck_repo_dir?: string
  omnillm_router_ports?: number[]
  omnillm_remote_routers?: string[]
}

export function StrictOptions({ config, onChange }: { config: AgentConfig; onChange: (next: AgentConfig) => void }) {
  const cfg = config as Cfg
  const set = (patch: Partial<Cfg>) => onChange({ ...cfg, ...patch } as AgentConfig)
  const [checksDraft, setChecksDraft] = useState(JSON.stringify(cfg.strict_checks || [], null, 2))
  const [checksError, setChecksError] = useState('')
  const portsKey = (cfg.omnillm_router_ports || []).join(', ')
  const [portsDraft, setPortsDraft] = useState(portsKey)
  useEffect(() => setPortsDraft(portsKey), [portsKey])
  const remoteKey = (cfg.omnillm_remote_routers || []).join('\n')
  const [remoteDraft, setRemoteDraft] = useState(remoteKey)
  useEffect(() => setRemoteDraft(remoteKey), [remoteKey])
  useEffect(() => setChecksDraft(JSON.stringify(cfg.strict_checks || [], null, 2)), [JSON.stringify(cfg.strict_checks || [])])

  return (
    <div className="card" style={{ marginTop: 14 }}>
      <div className="card-header">
        <div>
          <h3 className="card-title">Context Kernel y modo estricto</h3>
          <p className="section-subtitle">
            El modo estricto obliga al ciclo entender → plan → ejecutar → verificar → registrar sobre el servidor MCP de Context Kernel: el plan cita
            notas, las escrituras se limitan a su alcance y la verificación la ejecuta el harness. Pulsa «Guardar opciones» arriba para aplicarlo.
          </p>
        </div>
      </div>
      <div className="form-grid" style={{ gap: 14 }}>
        <label className="toggle-row">
          <input type="checkbox" checked={!!cfg.strict_mode} onChange={(e) => set({ strict_mode: e.target.checked })} />
          <span>Modo estricto</span>
        </label>
        <div className="field">
          <label>Tipo de turno</label>
          <select
            className="input"
            value={cfg.strict_turn_mode || 'auto'}
            onChange={(e) => set({ strict_turn_mode: e.target.value as Cfg['strict_turn_mode'] })}
          >
            <option value="auto">Automático (pregunta o cambio según el mensaje; /consulta y /cambio lo fuerzan)</option>
            <option value="consulta">Siempre consulta (sólo lectura)</option>
            <option value="cambio">Siempre cambio</option>
          </select>
        </div>
        <div className="field">
          <label>Servidor MCP de Context Kernel</label>
          <input className="input mono" value={cfg.ck_server_name ?? 'context-kernel'} onChange={(e) => set({ ck_server_name: e.target.value })} />
        </div>
        <label className="toggle-row" title="Sólo cuenta con un modelo local verificado: una URL loopback de un proveedor marcado «motor local, no un proxy» o el router de OmniLLm (127.0.0.1:7870 u otro puerto suyo indicado abajo, que recibe X-OmniLLm-Confidencial: 1). Con cualquier otro la sesión nunca es confidencial">
          <input type="checkbox" checked={!!cfg.ck_confidential} onChange={(e) => set({ ck_confidential: e.target.checked })} />
          <span>
            Sesión confidencial (NDA): sólo con un modelo local verificado. Los chats que se usen con ella quedan marcados para
            siempre, aunque después la quites: ni un modelo público ni el vault de un proyecto normal los recibe
          </span>
        </label>
        <div className="field">
          <label title="El router de OmniLLm en 127.0.0.1 cuenta como modelo local verificado sólo en estos puertos (7870, el suyo por defecto, siempre cuenta). Pon aquí el puerto si lo cambiaste en OmniLLm.">
            Otros puertos del router de OmniLLm (además de 7870)
          </label>
          <input
            className="input mono"
            placeholder="p. ej. 7871"
            value={portsDraft}
            onChange={(e) => setPortsDraft(e.target.value)}
            onBlur={() =>
              set({
                omnillm_router_ports: portsDraft
                  .split(/[,\s]+/)
                  .map((v) => Number(v))
                  .filter((n) => Number.isInteger(n) && n > 0 && n < 65536),
              })
            }
          />
        </div>
        <div className="field" style={{ gridColumn: '1 / -1' }}>
          <label title="Un OmniLLm en otro equipo de la compañía (un servidor). Una sesión confidencial lo usa sólo si su clave omk_ es de un cliente marcado NDA en ese router, que entonces sólo la envía a backends privados. Las peticiones viajan sin cifrar por la red local.">
            Routers de OmniLLm en otros equipos (una URL por línea, p. ej. http://192.168.1.10:7870)
          </label>
          <textarea
            className="textarea mono"
            rows={2}
            value={remoteDraft}
            onChange={(e) => setRemoteDraft(e.target.value)}
            onBlur={() =>
              set({
                omnillm_remote_routers: remoteDraft
                  .split('\n')
                  .map((s) => s.trim())
                  .filter(Boolean),
              })
            }
          />
        </div>
        <div className="field" style={{ gridColumn: '1 / -1' }}>
          <label>Alcance máximo que un plan puede editar (una ruta por línea; vacío = lo decide el plan)</label>
          <textarea
            className="textarea mono"
            rows={3}
            value={(cfg.strict_allowed_scope || []).join('\n')}
            onChange={(e) =>
              set({
                strict_allowed_scope: e.target.value
                  .split('\n')
                  .map((s) => s.trim())
                  .filter(Boolean),
              })
            }
          />
        </div>
        <div className="field" style={{ gridColumn: '1 / -1' }}>
          <label>Comprobaciones de verificación (JSON: name, command, args, cwd, timeout_ms; ck-standards.yml añade las suyas)</label>
          <textarea
            className="textarea mono"
            rows={5}
            value={checksDraft}
            onChange={(e) => {
              setChecksDraft(e.target.value)
              try {
                const parsed = JSON.parse(e.target.value)
                if (!Array.isArray(parsed)) throw new Error('debe ser una lista')
                setChecksError('')
                set({ strict_checks: parsed })
              } catch (err) {
                setChecksError(err instanceof Error ? err.message : 'JSON no válido')
              }
            }}
          />
          {checksError ? <span style={{ color: 'var(--rose)', fontSize: 12 }}>{checksError}</span> : null}
        </div>
        <div className="field">
          <label>URL del hub (ck-hub serve)</label>
          <input className="input mono" value={cfg.ck_hub_url ?? 'http://127.0.0.1:8765'} onChange={(e) => set({ ck_hub_url: e.target.value })} />
        </div>
        <div className="field">
          <label>Carpeta de Context Kernel (para arrancar el hub)</label>
          <input className="input mono" value={cfg.ck_repo_dir ?? ''} placeholder="C:\ruta\context-kernel" onChange={(e) => set({ ck_repo_dir: e.target.value })} />
        </div>
        <label className="toggle-row">
          <input type="checkbox" checked={cfg.ck_hub_autostart ?? true} onChange={(e) => set({ ck_hub_autostart: e.target.checked })} />
          <span>Arrancar el hub si no responde (sólo en este equipo)</span>
        </label>
      </div>
    </div>
  )
}
