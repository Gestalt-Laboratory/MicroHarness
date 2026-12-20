// Pestaña «Skills»: especializaciones de IA del proyecto (SKILL.md con nombre, descripción e instrucciones) en las
// carpetas que lee cada agente. Las del usuario o de otros proyectos se asocian copiándolas al repositorio.
// Port de `ck-web-panel/lib/client.js`.
/* eslint-disable @typescript-eslint/no-explicit-any */
import React, { useCallback, useEffect, useState } from 'react'
import { TabProps, hubGet, hubPost } from './api'
import { AGENT_TOOLS, agentLabel, associatedTools, listLabels } from './agents'
import { LEVEL_COLORS, Level, LevelIcon } from './shared'
import { Button, Field, PlusIcon, S, SearchBox, Svg, Tag, amount, foldText } from './ui'

export { agentLabel, listLabels }

type Style = React.CSSProperties & Record<string, unknown>

// Qué carpeta de skills del repositorio lee cada agente (las de `skills.py` del hub, PROJECT_ROOTS).
export const SKILL_ROOTS = [
  { key: 'agents', path: '.agents/skills', agents: ['dsh', 'codex'] },
  { key: 'claude', path: '.claude/skills', agents: ['claude-code', 'kimi-code'] },
  { key: 'dsh', path: '.dsh/skills', agents: ['dsh'] },
  { key: 'microharness', path: '.microharness/skills', agents: ['micro-harness'] },
]

const rootPath = (key: string) => (SKILL_ROOTS.find((r) => r.key === key) || { path: key }).path

export interface SkillGroup {
  folder: string
  name: string
  description?: string
  when_to_use?: string
  valid: boolean
  copies: any[]
  agents: string[]
}

/** Las skills del proyecto agrupadas por carpeta: la misma skill copiada en `.agents/skills` y `.claude/skills` es una. */
export function skillGroups(items: any[]): SkillGroup[] {
  const groups = new Map<string, SkillGroup>()
  for (const item of items || []) {
    const g: SkillGroup = groups.get(item.folder) || {
      folder: item.folder, name: item.name, description: item.description, when_to_use: item.when_to_use, valid: true, copies: [], agents: [],
    }
    g.copies.push(item)
    g.valid = g.valid && item.valid !== false
    for (const a of item.agents || []) if (!g.agents.includes(a)) g.agents.push(a)
    groups.set(item.folder, g)
  }
  return [...groups.values()].sort((x, y) => String(x.name).localeCompare(String(y.name)))
}

/** Las carpetas a las que copiar una skill para que la lean `agents` (por defecto, todas las que hacen falta). */
export function skillTargets(agents: string[]): string[] {
  // dsh-only `.dsh/skills` is never a target: `.agents/skills` serves dsh too.
  const roots = SKILL_ROOTS.filter((r) => r.key !== 'dsh')
    .filter((r) => r.agents.some((a) => (agents || []).includes(a)))
    .map((r) => r.key)
  return roots.length ? roots : ['agents', 'claude']
}

/** De los agentes del proyecto, los que no leen la skill, y a qué carpetas copiarla para que la lean. */
export function skillGaps(group: { agents: string[]; copies: any[] }, projectAgents: string[]): { missing: string[]; roots: string[] } {
  const missing = (projectAgents || []).filter((a) => !group.agents.includes(a) && SKILL_ROOTS.some((r) => r.agents.includes(a)))
  const have = new Set(group.copies.map((c) => c.root))
  const roots = skillTargets(missing).filter((k) => !have.has(k) && missing.length)
  return { missing, roots }
}

interface SkillFormState {
  name: string
  description: string
  when_to_use: string
  instructions: string
  agents: boolean
  claude: boolean
}

export function SkillForm({ defaults, onSubmit, onCancel }: { defaults: string[]; onSubmit: (body: any) => Promise<void>; onCancel: () => void }) {
  const [form, setForm] = useState<SkillFormState>({
    name: '', description: '', when_to_use: '', instructions: '', agents: defaults.includes('agents'), claude: defaults.includes('claude'),
  })
  const [error, setError] = useState('')
  const set = (key: keyof SkillFormState) => (e: React.ChangeEvent<HTMLInputElement | HTMLTextAreaElement>) =>
    setForm({ ...form, [key]: e.target.type === 'checkbox' ? (e.target as HTMLInputElement).checked : e.target.value })
  const field = (key: 'name' | 'description' | 'when_to_use', label: string, placeholder: string, mono?: boolean) => (
    <Field label={label}>
      <input style={{ ...S.input, flex: 'none', ...(mono ? S.mono : {}) }} value={form[key]} placeholder={placeholder} onChange={set(key)} />
    </Field>
  )
  const check = (key: 'agents' | 'claude', root: (typeof SKILL_ROOTS)[number]) => (
    <label style={{ ...S.muted, display: 'flex', gap: 6, alignItems: 'center' }}>
      <input type="checkbox" checked={form[key]} onChange={set(key)} />
      <span style={S.mono}>{root.path}</span>
      {`: ${listLabels(root.agents)}`}
    </label>
  )
  return (
    <div className="ckp-form" style={{ ...S.box, maxWidth: 720, marginTop: 12 }}>
      <div className="ckp-hero-title" style={{ fontSize: 15 }}>
        Nueva skill
      </div>
      {field('name', 'Nombre (minúsculas y guiones)', 'revisor-sql', true)}
      {field('description', 'Descripción: qué hace y cuándo la debe elegir el agente', 'Revisa consultas SQL: índices, transacciones y bloqueos')}
      {field('when_to_use', 'Cuándo usarla (opcional)', 'Al tocar repositorios de datos o migraciones')}
      <Field label="Instrucciones">
        <textarea
          style={{ ...S.input, flex: 'none', height: 'auto', minHeight: 160, padding: 10, resize: 'vertical', fontFamily: 'inherit', lineHeight: '20px' }}
          value={form.instructions}
          placeholder="Pasos, criterios y ejemplos que el agente debe seguir…"
          onChange={set('instructions')}
        />
      </Field>
      <div style={S.fieldLabel}>Qué agentes la leerán</div>
      {check('agents', SKILL_ROOTS[0])}
      {check('claude', SKILL_ROOTS[1])}
      {error ? <div style={S.warn}>{error}</div> : null}
      <div style={S.row}>
        <Button
          variant="primary"
          size="md"
          disabled={!form.agents && !form.claude}
          onClick={async () => {
            setError('')
            const targets = [form.agents ? 'agents' : null, form.claude ? 'claude' : null].filter(Boolean)
            try {
              await onSubmit({ name: form.name.trim(), description: form.description, when_to_use: form.when_to_use, instructions: form.instructions, targets })
            } catch (e) {
              setError(e instanceof Error ? e.message : String(e))
            }
          }}
        >
          Crear skill
        </Button>
        <Button size="md" onClick={onCancel}>
          Cancelar
        </Button>
      </div>
    </div>
  )
}

export const STAR = 'M10 2.75l1.9 4.1 4.35.5-3.2 3 .85 4.4L10 12.6l-3.9 2.15.85-4.4-3.2-3 4.35-.5z'
export const clamp = (lines: number): React.CSSProperties => ({
  display: '-webkit-box', WebkitLineClamp: lines, WebkitBoxOrient: 'vertical', overflow: 'hidden', whiteSpace: 'normal',
})

// Lo que dice una skill: su descripción, cuándo usarla y sus instrucciones, leídas del SKILL.md.
export function SkillBody({ content }: { content: any }) {
  if (!content) return <p style={S.muted}>Leyendo…</p>
  if (content.error) return <div style={S.warn}>{content.error}</div>
  const meta = content.meta || {}
  const when = meta.whenToUse || meta.when_to_use
  return (
    <div style={{ display: 'flex', flexDirection: 'column', gap: 8 }}>
      {meta.description ? (
        <div>
          <div style={S.fieldLabel}>Descripción</div>
          <div style={{ fontSize: 13, lineHeight: '20px' }}>{meta.description}</div>
        </div>
      ) : null}
      {when ? (
        <div>
          <div style={S.fieldLabel}>Cuándo usarla</div>
          <div style={{ fontSize: 13, lineHeight: '20px' }}>{when}</div>
        </div>
      ) : null}
      <div>
        <div style={S.fieldLabel}>Instrucciones</div>
        <pre style={{ ...S.pre, whiteSpace: 'pre-wrap', maxHeight: 360 }}>{(content.instructions || '').trim() || '(vacías)'}</pre>
      </div>
    </div>
  )
}

const StarIcon = ({ size }: { size: number }) => (
  <Svg size={size}>
    <path d={STAR} />
  </Svg>
)

// Skills: especializaciones de IA del proyecto. Una tarjeta por skill (aunque esté copiada en varias carpetas), con
// los agentes del proyecto que la leen y, si alguno no, el botón que la copia a la carpeta que lee.
export function SkillsTab({ project, notify }: TabProps) {
  const pid = encodeURIComponent(project.project_id)
  const [data, setData] = useState<any>(null)
  const [mode, setMode] = useState<null | 'new' | 'pick'>(null)
  const [open, setOpen] = useState<string | null>(null)
  const [content, setContent] = useState<any>(null)
  const [query, setQuery] = useState('')
  const [busy, setBusy] = useState<string | null>(null)
  const load = useCallback(() => hubGet(`/api/projects/${pid}/skills`).then(setData, (e) => setData({ error: e instanceof Error ? e.message : String(e) })), [pid])
  useEffect(() => {
    setData(null)
    setMode(null)
    setOpen(null)
    setQuery('')
    load()
  }, [pid])
  const projectAgents = associatedTools(project)
  const defaults = skillTargets(projectAgents)
  const view = async (key: string, path: string) => {
    if (open === key) {
      setOpen(null)
      return
    }
    setOpen(key)
    setContent(null)
    try {
      setContent(await hubGet(`/api/projects/${pid}/skills/file?path=${encodeURIComponent(path)}`))
    } catch (e) {
      setContent({ error: e instanceof Error ? e.message : String(e) })
    }
  }
  const act = async (key: string, fn: () => Promise<any>, done: (r: any) => string) => {
    setBusy(key)
    try {
      const r = await fn()
      notify(done(r))
      setMode(null)
      await load()
    } catch (e) {
      notify(e instanceof Error ? e.message : String(e))
    }
    setBusy(null)
  }
  const copyTo = (path: string, targets: string[]) => hubPost(`/api/projects/${pid}/skills/import`, { path, targets })
  if (!data) return <p style={S.muted}>Buscando las skills del repositorio…</p>
  if (data.error) return <div style={S.warn}>{data.error}</div>

  const groups = skillGroups(data.items)
  const gaps = groups.map((g) => [g, skillGaps(g, projectAgents)] as const)
  const lacking = gaps.filter(([, gap]) => gap.missing.length)
  const available: any[] = (data.available || []).filter((s: any) => !s.associated)
  const level: Level = !groups.length ? 'unknown' : lacking.length ? 'warn' : 'ok'
  const heroTitle = !groups.length
    ? 'Este proyecto aún no tiene skills'
    : lacking.length
      ? `${amount(lacking.length, 'skill no la ven', 'skills no las ven')} todos los agentes del proyecto`
      : `${amount(groups.length, 'skill', 'skills')}, todas al alcance de los agentes del proyecto`
  const heroSub = !groups.length
    ? 'Una skill es una especialización para los agentes: un SKILL.md con su nombre, cuándo usarla e instrucciones. Cada agente la carga cuando la tarea encaja.'
    : lacking.length
      ? `${lacking.map(([g, gap]) => `«${g.name}» no la ve ${listLabels(gap.missing)}`).join('; ')}. Cada agente lee su carpeta del repositorio: cópiala para que la tenga.`
      : `Se guardan en el repositorio, así que viajan con él. Los agentes del proyecto: ${listLabels(projectAgents) || 'ninguno asociado'}.`

  const card = (g: SkillGroup, gap: { missing: string[]; roots: string[] }) => {
    const key = `own:${g.folder}`
    const isOpen = open === key
    return (
      <li key={key} data-skill={g.folder}>
        <div className="ckp-row" data-open={isOpen}>
          <span className="ckp-icon">
            <StarIcon size={22} />
          </span>
          <span className="ckp-card-main">
            <span className="ckp-card-title">
              {g.name}
              {g.valid ? null : (
                <Tag tone="warning" title="Le falta name o description en el encabezado del SKILL.md">
                  incompleta
                </Tag>
              )}
            </span>
            <span className="ckp-card-desc" style={clamp(2)} title={g.description}>
              {g.description || 'Sin descripción'}
            </span>
            <span style={{ display: 'flex', flexWrap: 'wrap', gap: 4, marginTop: 4 }}>
              {g.agents.map((a) => (
                <Tag key={a} tone={projectAgents.includes(a) ? 'success' : 'neutral'}>
                  {agentLabel(a)}
                </Tag>
              ))}
              {gap.missing.map((a) => (
                <Tag key={`no-${a}`} tone="warning" title="Agente del proyecto que no lee esta skill">
                  {`sin ${agentLabel(a)}`}
                </Tag>
              ))}
            </span>
          </span>
          <span className="ckp-row-actions">
            {gap.roots.length ? (
              <Button
                variant="primary"
                disabled={busy === key}
                title={`La copia a ${gap.roots.map(rootPath).join(' y ')}`}
                onClick={() => act(key, () => copyTo(g.copies[0].path, gap.roots), () => `«${g.name}» copiada para ${listLabels(gap.missing)}`)}
              >
                {busy === key ? 'Copiando…' : `Dar a ${listLabels(gap.missing)}`}
              </Button>
            ) : null}
            <Button variant="ghost" onClick={() => view(key, g.copies[0].path)}>
              {isOpen ? 'Cerrar' : 'Ver'}
            </Button>
          </span>
        </div>
        {isOpen ? (
          <div className="ckp-detail" style={{ display: 'flex', flexDirection: 'column', gap: 12 }}>
            <SkillBody content={content} />
            <div>
              <div style={S.fieldLabel}>Dónde está</div>
              {g.copies.map((c) => (
                <div key={c.path} style={{ ...S.row, marginTop: 4 }}>
                  <span style={S.mono}>{`${c.root_path}/${c.folder}`}</span>
                  <span style={S.muted}>{`: ${c.readers}`}</span>
                  <Button
                    variant="ghost"
                    disabled={busy === key}
                    title="Borra esta copia del repositorio"
                    onClick={() => {
                      if (
                        !window.confirm(
                          `¿Quitar la copia de «${g.name}» de ${c.root_path}? Se borra su carpeta del repositorio${g.copies.length === 1 ? ' y la skill deja de estar en el proyecto' : ''}.`,
                        )
                      )
                        return
                      return act(key, () => hubPost(`/api/projects/${pid}/skills/remove`, { path: c.path }), () => `Copia de «${g.name}» quitada de ${c.root_path}`)
                    }}
                  >
                    Quitar
                  </Button>
                </div>
              ))}
            </div>
            {g.copies.length > 1 ? (
              <div>
                <Button
                  variant="danger"
                  disabled={busy === key}
                  onClick={async () => {
                    if (!window.confirm(`¿Quitar «${g.name}» del proyecto? Se borran sus ${g.copies.length} carpetas del repositorio.`)) return
                    await act(
                      key,
                      async () => {
                        for (const c of g.copies) await hubPost(`/api/projects/${pid}/skills/remove`, { path: c.path })
                      },
                      () => `Skill «${g.name}» quitada del proyecto`,
                    )
                  }}
                >
                  Quitar del proyecto
                </Button>
              </div>
            ) : null}
          </div>
        ) : null}
      </li>
    )
  }

  // Catálogo para asociar: las del usuario y las de otros proyectos, con buscador.
  const q = foldText(query.trim())
  const shown = available.filter((s) => !q || q.split(/\s+/).every((w) => foldText(`${s.name} ${s.description} ${s.project_id || ''}`).includes(w)))
  const origins = (
    [
      ['Tuyas', shown.filter((s) => s.scope === 'user')],
      ['De otros proyectos', shown.filter((s) => s.scope !== 'user')],
    ] as Array<[string, any[]]>
  ).filter(([, list]) => list.length)
  const pickRow = (s: any) => {
    const key = `pick:${s.path}`
    const isOpen = open === key
    return (
      <li key={key}>
        <div className="ckp-row" data-open={isOpen}>
          <span className="ckp-icon">
            <StarIcon size={22} />
          </span>
          <span className="ckp-card-main">
            <span className="ckp-card-title">
              {s.name}
              {s.project_id ? <Tag tone="info">{`proyecto ${s.project_id}`}</Tag> : <Tag>{s.root_path}</Tag>}
            </span>
            <span className="ckp-card-desc" style={clamp(2)} title={s.description}>
              {s.description || 'Sin descripción'}
            </span>
          </span>
          <span className="ckp-row-actions">
            <Button variant="ghost" onClick={() => view(key, s.path)}>
              {isOpen ? 'Cerrar' : 'Ver'}
            </Button>
            <Button
              disabled={busy === key}
              title={`La copia a ${defaults.map(rootPath).join(' y ')}`}
              onClick={() => act(key, () => copyTo(s.path, defaults), () => `Skill «${s.name}» asociada al proyecto`)}
            >
              {busy === key ? 'Copiando…' : 'Asociar'}
            </Button>
          </span>
        </div>
        {isOpen ? (
          <div className="ckp-detail">
            <SkillBody content={content} />
          </div>
        ) : null}
      </li>
    )
  }

  return (
    <div>
      <div className="ckp-hero" style={{ '--ckp-level': LEVEL_COLORS[level] } as Style}>
        <span className="ckp-hero-icon">{groups.length ? <LevelIcon level={level} size={24} /> : <StarIcon size={24} />}</span>
        <div style={{ flex: 1 }}>
          <div className="ckp-hero-title">{heroTitle}</div>
          <div className="ckp-hero-sub">{heroSub}</div>
        </div>
        <span className="ckp-row-actions">
          <Button
            disabled={!available.length}
            title={available.length ? undefined : 'No hay skills tuyas ni de otros proyectos por asociar'}
            onClick={() => {
              setMode(mode === 'pick' ? null : 'pick')
              setOpen(null)
            }}
          >
            Asociar skill
          </Button>
          <Button
            variant="primary"
            onClick={() => {
              setMode(mode === 'new' ? null : 'new')
              setOpen(null)
            }}
          >
            <PlusIcon />
            Nueva skill
          </Button>
        </span>
      </div>
      {mode === 'new' ? (
        <SkillForm
          defaults={defaults}
          onCancel={() => setMode(null)}
          onSubmit={async (body) => {
            const r = await hubPost(`/api/projects/${pid}/skills`, body)
            notify(`Skill creada en ${amount(r.written.length, 'carpeta', 'carpetas')}`)
            setMode(null)
            await load()
          }}
        />
      ) : null}
      {mode === 'pick' ? (
        <section className="ckp-group">
          <div className="ckp-group-head">
            <h3 className="ckp-group-title">{`Asociar una skill (${available.length})`}</h3>
            <Button variant="ghost" onClick={() => setMode(null)}>
              Cerrar
            </Button>
          </div>
          <p style={{ ...S.muted, margin: '0 0 10px' }}>
            {`Se copia al repositorio, en ${defaults.map(rootPath).join(' y ')}, para que la lean ${
              listLabels(projectAgents.filter((a) => SKILL_ROOTS.some((r) => defaults.includes(r.key) && r.agents.includes(a)))) || 'los agentes'
            }.`}
          </p>
          <SearchBox value={query} onChange={setQuery} placeholder="Buscar skills por nombre o descripción" />
          {origins.length ? (
            origins.map(([title, list]) => (
              <div key={title} style={{ marginTop: 12 }}>
                <div style={S.fieldLabel}>{`${title} (${list.length})`}</div>
                <ul className="ckp-list" style={{ marginTop: 4 }}>
                  {list.map(pickRow)}
                </ul>
              </div>
            ))
          ) : (
            <p style={S.muted}>{`Ninguna skill coincide con «${query}».`}</p>
          )}
        </section>
      ) : null}
      <section className="ckp-group">
        <h3 className="ckp-group-title">{`Skills del proyecto (${groups.length})`}</h3>
        {groups.length ? (
          <ul className="ckp-list">{gaps.map(([g, gap]) => card(g, gap))}</ul>
        ) : (
          <div className="ckp-empty" style={{ padding: '32px 20px' }}>
            Crea una con «Nueva skill» o trae una tuya con «Asociar skill».
          </div>
        )}
      </section>
      <p style={{ ...S.muted, marginTop: 16 }}>Las skills viven en el repositorio: crear, copiar, leer o quitar una sólo con MicroHarness abierto en este equipo.</p>
    </div>
  )
}

// AGENT_TOOLS sigue siendo la fuente de las etiquetas (re-exportada para quien importe sólo esta pestaña).
export { AGENT_TOOLS }
