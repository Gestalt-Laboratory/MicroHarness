// Pestaña «Gobernanza»: el perfil técnico del repositorio, las normas que reciben los agentes, los requisitos del
// proyecto (openspec/) con su asistente y el relevo pendiente. Port de `ck-web-panel/lib/client.js`.
/* eslint-disable @typescript-eslint/no-explicit-any */
import React, { useCallback, useEffect, useState } from 'react'
import { TabProps, copyText, hubGet, hubPost, hubSend } from './api'
import { LEVEL_COLORS, Level, LevelIcon, NoteIcon } from './shared'
import { AGENT_LABELS, Button, S, Svg, T, Tag, amount } from './ui'

type Style = React.CSSProperties & Record<string, unknown>

export const NAMING_KINDS: Record<string, string> = {
  function: 'funciones', class: 'clases', interface: 'interfaces', module_file: 'ficheros', method: 'métodos',
  variable: 'variables', constant: 'constantes', type: 'tipos', component: 'componentes', enum: 'enumeraciones',
  property: 'propiedades', event: 'eventos', field: 'campos', parameter: 'parámetros',
}

/** Estado de cada fichero de instrucciones: `[[ruta, "al día" | "con deriva" | "actualizado"]]`. */
export function instructionFiles(rules: any): Array<[string, string]> {
  const out: Array<[string, string]> = []
  for (const [key, label] of [['drifted', 'con deriva'], ['updated', 'actualizado'], ['unchanged', 'al día']]) {
    for (const item of (rules || {})[key] || []) out.push([String(item.path || item), label])
  }
  return out
}

/** Preferencias del panel en localStorage (las mismas claves que el panel de dsh). */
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

// Requisitos del proyecto (openspec/, spec/requirements.md): qué exige el proyecto, aparte del perfil técnico.
// Se leen aquí; se redactan en el editor (o los propone un agente en openspec/changes/) y se aprueban con un botón
// que aplica los deltas, archiva el cambio con quién y cuándo, y deja el commit a la persona.
export const DELTA_LABELS: Record<string, string> = { added: 'añade', modified: 'modifica', removed: 'elimina', renamed: 'renombra' }
// Asistente para crear o modificar specs: cuatro pasos con su explicación (hace de tutorial). El borrador lo redacta el
// modelo configurado en MicroHarness (`/specs-draft`) o se rellena a mano; la persona lo revisa y lo guarda como cambio
// propuesto en openspec/changes/, que después se aprueba como cualquier otro. Nada toca las specs vigentes.
export const WIZARD_STEPS = ['Describe', 'Borrador', 'Revisa', 'Guarda']
export const WIZARD_HELP = [
  'Cuenta con tus palabras qué debe cumplir el proyecto. Una capacidad agrupa requisitos de una misma área (p. ej. «controles», «pagos», «rendimiento»); un requisito dice qué DEBE cumplirse, no cómo programarlo. Ejemplo: «Todo botón DEBE poder activarse con el teclado».',
  'El modelo configurado en MicroHarness redacta un borrador con lo que describiste, las specs que ya existen, los checks del perfil técnico y las carpetas del repositorio. No escribe nada: en el siguiente paso lo revisas todo.',
  'Cada requisito necesita al menos un escenario: CUANDO (la situación) y ENTONCES (el resultado que se puede observar). Marca el CHECK del perfil técnico que lo comprueba; si ninguno lo hace, déjalo sin marcar y el escenario quedará para revisión humana.',
  'Se guarda como cambio propuesto en openspec/changes/<cambio>/: las specs vigentes no cambian hasta que alguien lo apruebe con «Aprobar y archivar» (y lo confirme con un commit). Entonces el modo estricto empezará a exigirlo.',
]

export interface DraftScenario {
  name: string
  when: string[]
  then: string[]
  checks: string[]
}
export interface DraftRequirement {
  op: string
  name: string
  text: string
  scenarios: DraftScenario[]
}

export const emptyScenario = (): DraftScenario => ({ name: '', when: [''], then: [''], checks: [] })
export const emptyRequirement = (op = 'added', name = ''): DraftRequirement => ({ op, name, text: '', scenarios: [emptyScenario()] })

/** A requirement in force as an editable draft entry (for «Modificar» without the model). */
export function draftFromRequirement(r: any): DraftRequirement {
  const lines = String(r.text || '').split('\n')
  const body: string[] = []
  const scenarios: DraftScenario[] = []
  let sc: DraftScenario | null = null
  for (const line of lines.slice(1)) {
    const head = line.match(/^####\s+(?:Scenario|Escenario):\s*(.+)$/)
    if (head) {
      sc = { name: head[1].trim(), when: [], then: [], checks: [] }
      scenarios.push(sc)
      continue
    }
    const step = line.match(/^\s*[-*]\s+\*\*(WHEN|CUANDO|THEN|ENTONCES|AND|Y|CHECK|COMPROBACIÓN|COMPROBACION)\*\*:?\s*(.*)$/)
    if (sc && step) {
      const kind = step[1]
      if (/^(CHECK|COMPROBACI)/.test(kind))
        sc.checks.push(
          ...step[2]
            .split(',')
            .map((c) => c.trim().replace(/^`|`$/g, ''))
            .filter(Boolean),
        )
      else if (/^(WHEN|CUANDO)$/.test(kind) || (/^(AND|Y)$/.test(kind) && !sc.then.length)) sc.when.push(step[2])
      else sc.then.push(step[2])
    } else if (!sc) body.push(line)
  }
  return { op: 'modified', name: r.name, text: body.join('\n').trim(), scenarios: scenarios.length ? scenarios : [emptyScenario()] }
}

/** What the hub receives: lists without blank lines, and capability metadata only for a new capability. */
export function cleanDraft(draft: any, isNew: boolean): any {
  const lines = (xs: unknown) => ((xs as unknown[]) || []).map((x) => String(x).trim()).filter(Boolean)
  const meta = draft.capability_meta || {}
  const cleanMeta = isNew
    ? Object.fromEntries(
        Object.entries({
          description: String(meta.description || '').trim(),
          paths: lines(Array.isArray(meta.paths) ? meta.paths : String(meta.paths || '').split(',')),
          group: String(meta.group || '').trim(),
        }).filter(([, v]) => (Array.isArray(v) ? v.length : v)),
      )
    : null
  return {
    change_id: String(draft.change_id || '').trim(),
    why: String(draft.why || '').trim(),
    capability: String(draft.capability || '').trim(),
    capability_meta: cleanMeta && Object.keys(cleanMeta).length ? cleanMeta : null,
    requirements: (draft.requirements || []).map((r: any) => ({
      op: r.op,
      name: String(r.name || '').trim(),
      text: String(r.text || '').trim(),
      scenarios: (r.scenarios || []).map((s: any) => ({ name: String(s.name || '').trim(), when: lines(s.when), then: lines(s.then), checks: s.checks || [] })),
    })),
  }
}

const errorText = (e: unknown) => (e instanceof Error ? e.message : String(e))

export function SpecWizard({
  pid,
  notify,
  start,
  onClose,
  onSaved,
}: {
  pid: string
  notify: (t: string) => void
  start: any
  onClose: () => void
  onSaved: () => unknown
}) {
  const modify = start && start.mode === 'modify' ? start.requirement : null
  const [step, setStep] = useState(0)
  const [context, setContext] = useState<any>(null)
  const [description, setDescription] = useState('')
  const [capability, setCapability] = useState<string>(modify ? modify.id.split('/')[0] : (start && start.capability) || '')
  const [newCapability, setNewCapability] = useState('')
  const [draft, setDraft] = useState<any>(null)
  const [model, setModel] = useState('')
  const [busy, setBusy] = useState(false)
  const [error, setError] = useState('')
  const [preview, setPreview] = useState<any>(null)
  useEffect(() => {
    hubGet(`/api/projects/${pid}/requirements/context`).then(setContext, (e) => setError(errorText(e)))
  }, [pid])
  const known: string[] = ((context && context.capabilities) || []).map((c: any) => c.id)
  const chosen = capability === '__new__' ? newCapability.trim() : capability
  const isNew = !!chosen && !known.includes(chosen)
  const checks: string[] = (context && context.checks) || []
  const isNewDraft = !!draft && !!String(draft.capability || '').trim() && !known.includes(draft.capability)

  const manual = () => {
    setDraft(
      modify
        ? { change_id: `modifica-${modify.id.split('/')[1]}`.slice(0, 60), why: description, capability: chosen, capability_meta: null, requirements: [draftFromRequirement(modify)] }
        : { change_id: '', why: description, capability: chosen, capability_meta: isNew ? { description: '', paths: [], group: '' } : null, requirements: [emptyRequirement()] },
    )
    setModel('')
    setError('')
    setStep(2)
  }
  const ask = async () => {
    setBusy(true)
    setError('')
    setStep(1)
    try {
      const res = await hubSend('POST', '/specs-draft', {
        project_id: pid,
        description,
        mode: modify ? 'modify' : 'add',
        capability: chosen,
        requirement_id: modify ? modify.id : undefined,
      })
      const d = res.draft
      if (!d.requirements.length) d.requirements = [modify ? draftFromRequirement(modify) : emptyRequirement()]
      d.requirements.forEach((r: any) => {
        if (!r.scenarios.length) r.scenarios = [emptyScenario()]
      })
      setDraft(d)
      setModel(res.model || '')
      setStep(2)
    } catch (e) {
      setError(errorText(e))
    } finally {
      setBusy(false)
    }
  }
  const check = async (then?: (res: any) => void) => {
    setBusy(true)
    try {
      const res = await hubPost(`/api/projects/${pid}/requirements/preview`, { draft: cleanDraft(draft, isNewDraft) })
      setPreview(res)
      if (then) then(res)
    } catch (e) {
      setError(errorText(e))
    } finally {
      setBusy(false)
    }
  }
  const save = async () => {
    setBusy(true)
    try {
      const res = await hubPost(`/api/projects/${pid}/requirements/changes`, { draft: cleanDraft(draft, isNewDraft) })
      notify(`Cambio propuesto ${res.change_id} guardado en openspec/changes/: revísalo y apruébalo en «Cambios propuestos»`)
      onSaved()
    } catch (e) {
      setError(errorText(e))
    } finally {
      setBusy(false)
    }
  }

  const set = (fn: (d: any) => void) =>
    setDraft((d: any) => {
      const next = JSON.parse(JSON.stringify(d))
      fn(next)
      return next
    })
  // `flex: none`: inside a column panel, the inputs' `flex: 1` would squash their height.
  const textarea = (value: string, onChange: (v: string) => void, rows: number, placeholder?: string) => (
    <textarea
      style={{ ...S.input, flex: 'none', height: 'auto', minHeight: rows * 20 + 12, padding: '6px 10px', width: '100%', resize: 'vertical' }}
      rows={rows}
      value={value}
      placeholder={placeholder}
      onChange={(e) => onChange(e.target.value)}
    />
  )
  const input = (value: string, onChange: (v: string) => void, placeholder: string, extra?: React.CSSProperties) => (
    <input style={{ ...S.input, ...(extra || {}) }} value={value} placeholder={placeholder} onChange={(e) => onChange(e.target.value)} />
  )
  const label = (text: string) => (
    <div className="ckp-action-meta" style={{ margin: '8px 0 4px' }}>
      {text}
    </div>
  )

  const stepper = (
    <ol className="ckp-tags" style={{ listStyle: 'none', padding: 0, margin: '0 0 10px', gap: 6 }}>
      {WIZARD_STEPS.map((name, i) => (
        <li key={name}>
          <Tag tone={i === step ? 'info' : i < step ? 'success' : undefined}>{`${i + 1}. ${name}`}</Tag>
        </li>
      ))}
    </ol>
  )
  const help = (
    <div className="ckp-notice" style={{ margin: '0 0 10px', background: 'transparent' }}>
      {WIZARD_HELP[step]}
    </div>
  )
  const footer = (...buttons: React.ReactNode[]) => (
    <div style={{ ...S.row, justifyContent: 'flex-end' }}>
      <Button onClick={onClose}>Cancelar</Button>
      {buttons.map((b, i) => (
        <React.Fragment key={i}>{b}</React.Fragment>
      ))}
    </div>
  )

  let body: React.ReactNode
  if (step === 0) {
    body = (
      <div>
        {modify ? (
          <div className="ckp-verdict">
            Vas a modificar <b>{modify.name}</b>
            <span className="ckp-mono" style={{ color: T.label3, marginLeft: 6 }}>
              {modify.id}
            </span>
          </div>
        ) : null}
        {label(modify ? 'Qué quieres cambiar' : 'Qué debe cumplir el proyecto')}
        {textarea(
          description,
          setDescription,
          4,
          modify ? 'Ej.: la sesión debe caducar a las 2 horas en lugar de 8' : 'Ej.: todos los botones deben poder usarse con el teclado y mostrar el foco',
        )}
        {modify ? null : (
          <div>
            {label('Capacidad')}
            <div style={S.row}>
              <select style={{ ...S.input, flex: '0 1 260px' }} value={capability} onChange={(e) => setCapability(e.target.value)}>
                <option value="">Que la elija la IA</option>
                {known.map((id) => (
                  <option key={id} value={id}>
                    {id}
                  </option>
                ))}
                <option value="__new__">Nueva capacidad…</option>
              </select>
              {capability === '__new__' ? input(newCapability, (v) => setNewCapability(v.toLowerCase()), 'nombre-de-la-capacidad', { flex: '0 1 220px' }) : null}
            </div>
          </div>
        )}
        {footer(
          <Button onClick={manual} title="Sin IA: un formulario vacío (o el requisito actual) para escribirlo tú">
            Rellenar a mano
          </Button>,
          <Button variant="primary" disabled={!description.trim() || (capability === '__new__' && !newCapability.trim())} onClick={ask}>
            Redactar con IA
          </Button>,
        )}
      </div>
    )
  } else if (step === 1) {
    body = (
      <div>
        {busy ? <p style={S.muted}>Redactando el borrador con el modelo configurado en MicroHarness…</p> : null}
        {error ? <div style={S.warn}>{error}</div> : null}
        {footer(
          <Button onClick={() => setStep(0)}>Volver</Button>,
          <Button onClick={manual}>Rellenar a mano</Button>,
          error ? (
            <Button variant="primary" onClick={ask}>
              Reintentar
            </Button>
          ) : null,
        )}
      </div>
    )
  } else if (step === 2) {
    const meta = draft.capability_meta || {}
    body = (
      <div>
        {model ? <div className="ckp-action-meta">{`Borrador de ${model}: revísalo entero antes de guardarlo.`}</div> : null}
        <div style={S.row}>
          <span style={{ flex: '1 1 220px' }}>
            {label('Nombre del cambio')}
            {input(draft.change_id, (v) => set((d) => { d.change_id = v.toLowerCase() }), 'p. ej. botones-accesibles', { width: '100%' })}
          </span>
          <span style={{ flex: '1 1 220px' }}>
            {label('Capacidad')}
            {input(draft.capability, (v) => set((d) => { d.capability = v.toLowerCase() }), 'capacidad', { width: '100%' })}
          </span>
        </div>
        {label('Por qué hace falta')}
        {textarea(draft.why, (v) => set((d) => { d.why = v }), 2)}
        {isNewDraft ? (
          <div className="ckp-panel" style={{ margin: '8px 0' }}>
            <div className="ckp-action-meta">{`«${draft.capability}» es una capacidad nueva: describe a qué código aplica (se guarda en el capabilities.yml del cambio).`}</div>
            <div style={S.row}>
              {input(meta.description || '', (v) => set((d) => { d.capability_meta = { ...(d.capability_meta || {}), description: v } }), 'Descripción')}
              {input(
                ([] as string[]).concat(meta.paths || []).join(', '),
                (v) => set((d) => { d.capability_meta = { ...(d.capability_meta || {}), paths: v.split(',').map((x) => x.trim()) } }),
                'Carpetas (p. ej. frontend/src/controls/)',
              )}
              {input(meta.group || '', (v) => set((d) => { d.capability_meta = { ...(d.capability_meta || {}), group: v.toLowerCase() } }), 'Grupo (opcional)', { flex: '0 1 160px' })}
            </div>
          </div>
        ) : null}
        {draft.requirements.map((r: DraftRequirement, i: number) => (
          <div key={i} className="ckp-panel" style={{ margin: '10px 0' }}>
            <div className="ckp-panel-head">
              <Tag tone={r.op === 'modified' ? 'warning' : 'info'}>{r.op === 'modified' ? 'modifica' : 'añade'}</Tag>
              {!modify && draft.requirements.length > 1 ? (
                <Button variant="ghost" onClick={() => set((d) => { d.requirements.splice(i, 1) })}>
                  Quitar requisito
                </Button>
              ) : null}
            </div>
            {label('Requisito')}
            {input(r.name, (v) => set((d) => { d.requirements[i].name = v }), 'Nombre corto', { flex: 'none', width: '100%' })}
            {label('Qué DEBE cumplirse')}
            {textarea(r.text, (v) => set((d) => { d.requirements[i].text = v }), 3, 'El sistema DEBE …')}
            {r.scenarios.map((sc, j) => (
              <div key={j} style={{ borderLeft: `2px solid ${T.border3}`, padding: '2px 0 2px 10px', margin: '10px 0' }}>
                <div style={S.row}>
                  {input(sc.name, (v) => set((d) => { d.requirements[i].scenarios[j].name = v }), 'Nombre del escenario')}
                  {r.scenarios.length > 1 ? (
                    <Button variant="ghost" onClick={() => set((d) => { d.requirements[i].scenarios.splice(j, 1) })}>
                      Quitar
                    </Button>
                  ) : null}
                </div>
                {label('CUANDO (una condición por línea)')}
                {textarea(sc.when.join('\n'), (v) => set((d) => { d.requirements[i].scenarios[j].when = v.split('\n') }), 2)}
                {label('ENTONCES (un resultado observable por línea)')}
                {textarea(sc.then.join('\n'), (v) => set((d) => { d.requirements[i].scenarios[j].then = v.split('\n') }), 2)}
                {label(checks.length ? 'Lo comprueba (CHECK del perfil técnico)' : 'El perfil técnico no tiene checks: quedará para revisión humana')}
                <div className="ckp-tags">
                  {checks.map((c) => (
                    <label key={c} style={{ display: 'inline-flex', gap: 4, alignItems: 'center', fontSize: 13 }}>
                      <input
                        type="checkbox"
                        checked={sc.checks.includes(c)}
                        onChange={() =>
                          set((d) => {
                            const list: string[] = d.requirements[i].scenarios[j].checks
                            d.requirements[i].scenarios[j].checks = list.includes(c) ? list.filter((x) => x !== c) : [...list, c]
                          })
                        }
                      />
                      {c}
                    </label>
                  ))}
                </div>
              </div>
            ))}
            <Button onClick={() => set((d) => { d.requirements[i].scenarios.push(emptyScenario()) })}>Añadir escenario</Button>
          </div>
        ))}
        {modify ? null : <Button onClick={() => set((d) => { d.requirements.push(emptyRequirement()) })}>Añadir otro requisito</Button>}
        {error ? <div style={{ ...S.warn, marginTop: 8 }}>{error}</div> : null}
        {footer(
          <Button onClick={() => setStep(0)}>Volver</Button>,
          <Button variant="primary" onClick={() => check(() => setStep(3))}>
            Comprobar y continuar
          </Button>,
        )}
      </div>
    )
  } else {
    const p = preview || { files: {}, errors: [], warnings: [] }
    const summary = p.summary || {}
    body = (
      <div>
        {p.errors.length ? (
          <div style={S.warn}>
            <b>Hay que corregir el borrador: </b>
            {p.errors.join('; ')}
          </div>
        ) : (
          <div className="ckp-verdict">
            {`Listo para guardar: ${[...(summary.added || []).map((x: string) => `añade ${x}`), ...(summary.modified || []).map((x: string) => `modifica ${x}`)].join(', ')}.`}
          </div>
        )}
        {(p.warnings || []).map((w: string, i: number) => (
          <div key={i} className="ckp-action-meta">
            {w}
          </div>
        ))}
        {Object.entries(p.files as Record<string, string>).map(([path, text]) => (
          <details key={path} className="ckp-details" open={path.startsWith('specs/')}>
            <summary>{`openspec/changes/${p.change_id}/${path}`}</summary>
            <pre style={S.pre}>{text}</pre>
          </details>
        ))}
        {error ? <div style={{ ...S.warn, marginTop: 8 }}>{error}</div> : null}
        {footer(
          <Button onClick={() => setStep(2)}>Volver a editar</Button>,
          <Button variant="primary" disabled={busy || p.errors.length > 0} onClick={save} title="Escribe en el repositorio (sólo con MicroHarness abierto en este equipo)">
            Guardar como cambio propuesto
          </Button>,
        )}
      </div>
    )
  }
  return (
    <div className="ckp-panel" style={{ margin: '12px 0' }} data-ck-spec-wizard={step}>
      <div className="ckp-panel-head">
        <span>{modify ? 'Modificar un requisito' : 'Añadir spec'}</span>
        {model ? <Tag>{model}</Tag> : null}
      </div>
      {stepper}
      {help}
      {context === null && !error ? <p style={S.muted}>Leyendo las specs y el perfil…</p> : body}
    </div>
  )
}

export function RequirementsSection({
  pid,
  notify,
  reviewer,
  setReviewer,
}: {
  pid: string
  notify: (t: string) => void
  reviewer: string
  setReviewer: (v: string) => void
}) {
  const [req, setReq] = useState<any>(null)
  const [wizard, setWizard] = useState<any>(null)
  const load = useCallback(() => hubGet(`/api/projects/${pid}/requirements`).then(setReq, (e) => setReq({ error: errorText(e) })), [pid])
  useEffect(() => {
    setReq(null)
    load()
  }, [pid])
  const title = <h3 className="ckp-group-title">Requisitos del proyecto</h3>
  if (!req)
    return (
      <section className="ckp-group">
        {title}
        <p style={S.muted}>Leyendo openspec/…</p>
      </section>
    )
  if (req.error)
    return (
      <section className="ckp-group">
        {title}
        <div style={S.warn}>{req.error}</div>
      </section>
    )
  const approve = async (change: string) => {
    try {
      await hubPost(`/api/projects/${pid}/requirements/changes/${encodeURIComponent(change)}/approve`, { approved_by: reviewer.trim() })
      writePref('reviewer', reviewer.trim())
      notify(`Cambio ${change} aprobado y archivado: confírmalo con un commit`)
      await load()
    } catch (e) {
      notify(errorText(e))
    }
  }
  const statusTone = req.status === 'vigente' ? 'success' : req.status === 'no-valido' ? 'danger' : undefined
  return (
    <section className="ckp-group" style={{ marginTop: 24 }}>
      <div className="ckp-group-head">
        {title}
        <span className="ckp-row-actions">
          <Tag tone={statusTone}>{req.status === 'no-valido' ? 'no válidos' : req.status}</Tag>
          {req.count ? <span style={S.muted}>{amount(req.count, 'requisito', 'requisitos')}</span> : null}
          {req.digest ? (
            <span className="ckp-mono" style={{ color: T.label3 }} title="Huella de openspec/specs: la auditoría del harness la guarda con cada plan">
              {req.digest.slice(0, 12)}
            </span>
          ) : null}
          {wizard ? null : (
            <Button variant="primary" onClick={() => setWizard({ mode: 'add' })} title="Asistente: describe lo que debe cumplirse y la IA redacta un borrador que revisas">
              Añadir spec
            </Button>
          )}
        </span>
      </div>
      {wizard ? (
        <SpecWizard
          key={JSON.stringify(wizard.requirement ? wizard.requirement.id : wizard.mode)}
          pid={pid}
          notify={notify}
          start={wizard}
          onClose={() => setWizard(null)}
          onSaved={async () => {
            setWizard(null)
            await load()
          }}
        />
      ) : null}
      <details className="ckp-details">
        <summary>¿Cómo funcionan las specs?</summary>
        <ol style={{ ...S.muted, margin: '6px 0', paddingLeft: 18 }}>
          <li>«Añadir spec» abre un asistente: describes lo que debe cumplirse, la IA de MicroHarness redacta un borrador y tú lo revisas.</li>
          <li>Se guarda como cambio propuesto en openspec/changes/; nada cambia todavía.</li>
          <li>Alguien lo aprueba en «Cambios propuestos» y lo confirma con un commit: pasa a openspec/specs/.</li>
          <li>Desde entonces el modo estricto exige citarlo en cada plan que lo afecte y comprueba sus escenarios con los checks del perfil.</li>
        </ol>
      </details>
      <p style={{ ...S.muted, margin: 0 }}>
        {req.available
          ? 'Lo que exige el proyecto (funcionalidad, requisitos no funcionales, criterios de aceptación). El agente estricto tiene que citar en su plan los requisitos que cubre; al verificar, cada escenario enlazado a una comprobación queda comprobado y los demás quedan pendientes de revisión humana. Sólo una persona cambia los vigentes: los cambios se proponen en openspec/changes/ y se aprueban aquí.'
          : 'Este repositorio no tiene requisitos. Se escriben en openspec/specs/<capacidad>/spec.md con el formato de OpenSpec (Requirement + Scenario WHEN/THEN, y CHECK para enlazar una comprobación del perfil técnico); ver spec/requirements.md.'}
      </p>
      {(req.errors || []).length ? <div style={S.warn}>{`Las specs no son válidas y el harness rechazará los planes: ${req.errors.join('; ')}`}</div> : null}
      {(req.capabilities || []).length ? (
        <div className="ckp-grid">
          {req.capabilities.map((cap: any) => (
            <div key={cap.id} className="ckp-panel">
              <div className="ckp-panel-head">
                <span>{cap.id}</span>
                <span className="ckp-row-actions">
                  {cap.always ? (
                    <Tag tone="warning" title="Transversal: rige en todos los chats y no se puede desmarcar">
                      siempre
                    </Tag>
                  ) : null}
                  {cap.group ? <Tag tone="info">{`grupo ${cap.group}`}</Tag> : null}
                  <Tag>{amount(cap.requirements.length, 'requisito', 'requisitos')}</Tag>
                </span>
              </div>
              {cap.description || (cap.paths || []).length ? (
                <div className="ckp-action-meta">{[cap.description, (cap.paths || []).length ? `código: ${cap.paths.join(', ')}` : ''].filter(Boolean).join(' · ')}</div>
              ) : null}
              {cap.requirements.map((r: any) => (
                <details key={r.id} className="ckp-details">
                  <summary>
                    {r.name}{' '}
                    <span className="ckp-mono" style={{ color: T.label3 }}>
                      {r.id}
                    </span>
                  </summary>
                  <div className="ckp-tags" style={{ margin: '4px 0' }}>
                    {r.scenarios.map((sc: any) => (
                      <Tag
                        key={sc.name}
                        tone={sc.checks.length && !(sc.unknown_checks || []).length ? 'success' : 'warning'}
                        title={(sc.unknown_checks || []).length ? `Comprobación no configurada en ck-standards.yml: ${sc.unknown_checks.join(', ')}` : undefined}
                      >
                        {`${sc.name}: ${sc.checks.length ? sc.checks.join(', ') : 'revisión humana'}`}
                      </Tag>
                    ))}
                  </div>
                  <pre style={S.pre}>{r.text}</pre>
                  {wizard ? null : <Button onClick={() => setWizard({ mode: 'modify', requirement: r })}>Modificar con el asistente</Button>}
                </details>
              ))}
            </div>
          ))}
        </div>
      ) : null}
      {(req.changes || []).length ? (
        <div style={{ marginTop: 16 }}>
          <h3 className="ckp-group-title" style={{ marginBottom: 6 }}>{`Cambios propuestos (${req.changes.length})`}</h3>
          <div className="ckp-notice" style={{ alignItems: 'center', flexWrap: 'wrap', margin: '0 0 8px' }}>
            <span style={{ flex: '1 1 320px' }}>
              Aprobar aplica el cambio a openspec/specs/, lo mueve a openspec/changes/archive/ y deja approval.yml con tu nombre y la fecha. Después haz el commit: es la revisión final.
            </span>
            <input
              style={{ ...S.input, flex: '0 1 200px', minWidth: 140 }}
              placeholder="Aprobado por (tu nombre)"
              value={reviewer}
              onChange={(e) => setReviewer(e.target.value)}
            />
          </div>
          {req.changes.map((c: any) => (
            <div key={c.id} className="ckp-panel" style={{ marginBottom: 8 }}>
              <div className="ckp-panel-head">
                <span className="ckp-mono">{c.id}</span>
                <span className="ckp-row-actions">
                  {c.tasks && c.tasks.total ? <Tag>{`tareas ${c.tasks.done}/${c.tasks.total}`}</Tag> : null}
                  <Button
                    variant="primary"
                    disabled={!c.approvable || !reviewer.trim()}
                    onClick={() => approve(c.id)}
                    title={c.approvable ? 'Escribe en el repositorio (sólo con MicroHarness abierto en este equipo)' : 'Corrige antes los errores del cambio'}
                  >
                    Aprobar y archivar
                  </Button>
                </span>
              </div>
              {c.why ? <div className="ckp-verdict">{c.why}</div> : null}
              <div className="ckp-tags" style={{ marginTop: 4 }}>
                {(c.deltas || []).map((d: any, i: number) => (
                  <Tag key={i} tone={d.kind === 'removed' ? 'danger' : 'info'}>
                    {`${DELTA_LABELS[d.kind] || d.kind} ${d.id}${d.new_name ? ` → ${d.new_name}` : ''}`}
                  </Tag>
                ))}
              </div>
              {(c.errors || []).length ? <div style={{ ...S.warn, marginTop: 6 }}>{c.errors.join('; ')}</div> : null}
              {(c.deltas || []).some((d: any) => d.text) ? (
                <details className="ckp-details">
                  <summary>Ver el texto propuesto</summary>
                  <pre style={S.pre}>
                    {c.deltas
                      .filter((d: any) => d.text)
                      .map((d: any) => `[${DELTA_LABELS[d.kind]}] ${d.text}`)
                      .join('\n\n')}
                  </pre>
                </details>
              ) : null}
            </div>
          ))}
        </div>
      ) : null}
      {(req.archived || []).length ? (
        <details className="ckp-details" style={{ marginTop: 12 }}>
          <summary>{`Cambios aprobados (${req.archived.length})`}</summary>
          <ul className="ckp-notes">
            {req.archived.map((a: any) => (
              <li key={a.id}>
                <span className="ckp-mono">{a.id}</span>
                {a.approved_by ? ` · aprobado por ${a.approved_by}${a.approved_at ? ` el ${a.approved_at}` : ''}` : ''}
              </li>
            ))}
          </ul>
        </details>
      ) : null}
    </section>
  )
}

export function GovernanceTab({ project, notify }: TabProps) {
  const pid = encodeURIComponent(project.project_id)
  const [gov, setGov] = useState<any>(null)
  const [result, setResult] = useState<any>(null)
  const [reviewer, setReviewer] = useState(() => readPref('reviewer', ''))
  const [draftOut, setDraftOut] = useState<string | null>(null)
  const load = useCallback(() => hubGet(`/api/projects/${pid}/governance`).then(setGov, (e) => setGov({ error: errorText(e) })), [pid])
  useEffect(() => {
    setGov(null)
    setResult(null)
    setDraftOut(null)
    load()
  }, [pid])
  if (!gov) return <p style={S.muted}>Comprobando normas y relevo…</p>
  if (gov.error) return <div style={S.warn}>{gov.error}</div>
  const rules = gov.rules || {}
  const bridge = gov.bridge || {}
  const data = bridge.data || {}
  const shown = result || rules
  const profile = rules.profile || {}
  const files = instructionFiles(shown)
  const inSync = !!shown.in_sync
  const sync = async () => {
    try {
      const r = await hubPost(`/api/projects/${pid}/rules/sync`, {})
      setResult(r)
      notify(`Normas sincronizadas: ${(r.updated || []).length} ficheros actualizados`)
      await load()
    } catch (e) {
      notify(errorText(e))
    }
  }
  const check = async () => {
    try {
      setResult(await hubPost(`/api/projects/${pid}/rules/sync`, { check_only: true }))
    } catch (e) {
      notify(errorText(e))
    }
  }
  const draft = async () => {
    try {
      const r = await hubPost(`/api/projects/${pid}/standards/draft`, {})
      setDraftOut(r.output || '')
      setResult(null)
      notify('Borrador del perfil técnico creado: revísalo y apruébalo')
      await load()
    } catch (e) {
      notify(errorText(e))
    }
  }
  const approve = async () => {
    try {
      await hubPost(`/api/projects/${pid}/standards/approve`, { reviewed_by: reviewer.trim() })
      writePref('reviewer', reviewer.trim())
      setResult(null)
      notify('Perfil técnico aprobado: ya es la norma del proyecto')
      await load()
    } catch (e) {
      notify(errorText(e))
    }
  }
  const draftProfile = rules.available && profile.status && profile.status !== 'vigente'
  const level: Level = !rules.available ? 'unknown' : draftProfile || !inSync ? 'warn' : 'ok'

  const hero = (
    <div className="ckp-hero" style={{ '--ckp-level': LEVEL_COLORS[level] } as Style}>
      <span className="ckp-hero-icon">
        <LevelIcon level={level} size={24} />
      </span>
      <div style={{ flex: 1, minWidth: 0 }}>
        <div className="ckp-hero-title">
          {!rules.available
            ? 'Este repositorio no tiene perfil técnico'
            : draftProfile
              ? 'Falta aprobar el perfil técnico'
              : inSync
                ? 'Los agentes reciben las normas al día'
                : 'Las normas de los agentes están desfasadas'}
        </div>
        <div className="ckp-hero-sub">
          {!rules.available
            ? 'Créalo a partir del código: se lee de los manifiestos, los lockfiles y los nombres que ya usa el repositorio, y nace como borrador para que lo revises.'
            : draftProfile
              ? 'Es un borrador: revísalo y apruébalo más abajo; después sincroniza para que lo lean los agentes.'
              : inSync
                ? 'CLAUDE.md, AGENTS.md y el resumen de normas coinciden con el perfil técnico.'
                : `${amount((shown.drifted || []).length, 'fichero de instrucciones no coincide', 'ficheros de instrucciones no coinciden')} con el perfil técnico: sincroniza para que todos los agentes trabajen con las mismas normas.`}
        </div>
      </div>
      {!rules.available ? (
        <Button size="md" variant="primary" onClick={draft} title="ck-ingest standards: escribe ck-standards.yml en el repositorio (sólo con MicroHarness abierto en este equipo)">
          Crear borrador del perfil
        </Button>
      ) : null}
      {rules.available ? (
        <span className="ckp-row-actions">
          <Button size="md" onClick={check}>
            Comprobar
          </Button>
          {inSync ? null : (
            <Button
              size="md"
              variant={draftProfile ? undefined : 'primary'}
              onClick={sync}
              title={draftProfile ? 'Copia el borrador a CLAUDE.md y AGENTS.md marcado como borrador' : undefined}
            >
              Sincronizar normas
            </Button>
          )}
        </span>
      ) : null}
    </div>
  )

  const profileSection = !rules.available ? null : profile.error ? (
    <div style={S.warn}>{profile.error}</div>
  ) : (
    <section className="ckp-group" style={{ marginTop: 24 }}>
      <div className="ckp-group-head">
        <h3 className="ckp-group-title">Perfil técnico</h3>
        <span className="ckp-row-actions">
          {profile.status ? <Tag tone={profile.status === 'vigente' ? 'success' : 'warning'}>{profile.status}</Tag> : null}
          {profile.reviewed_by ? (
            <span style={S.muted}>{`revisado por ${profile.reviewed_by}${profile.reviewed_at ? ` el ${profile.reviewed_at}` : ''}`}</span>
          ) : (
            <span style={S.muted}>sin revisar</span>
          )}
        </span>
      </div>
      {profile.status && profile.status !== 'vigente' ? (
        <div className="ckp-notice" style={{ background: `color-mix(in srgb, ${T.warn} 10%, transparent)`, alignItems: 'center', flexWrap: 'wrap', margin: 0 }}>
          <span style={{ flex: '1 1 320px' }}>
            Es un borrador generado a partir del código: revisa en ck-standards.yml que los componentes, las dependencias y las convenciones sean las que quieres, y apruébalo para que sea la norma del proyecto.
          </span>
          <input
            style={{ ...S.input, flex: '0 1 200px', minWidth: 140 }}
            placeholder="Revisado por (tu nombre)"
            value={reviewer}
            onChange={(e) => setReviewer(e.target.value)}
          />
          <Button variant="primary" disabled={!reviewer.trim()} onClick={approve}>
            Aprobar perfil
          </Button>
        </div>
      ) : null}
      {(profile.components || []).length ? null : (
        <p style={{ ...S.muted, margin: 0 }}>
          El borrador no encontró componentes: el generador lee manifiestos de Python (pyproject), Node (package.json) y similares, y las soluciones y proyectos .NET (.sln, .csproj). Revisa que el repositorio tenga alguno.
        </p>
      )}
      <div className="ckp-grid">
        {(profile.components || []).map((c: any) => (
          <div key={c.id} className="ckp-panel">
            <div className="ckp-panel-head">
              <span>
                {c.id}
                {c.path && c.path !== c.id ? (
                  <span className="ckp-mono" style={{ color: T.label3, marginLeft: 8 }}>
                    {c.path}
                  </span>
                ) : null}
              </span>
              {c.package_manager ? <Tag>{c.package_manager}</Tag> : null}
            </div>
            <div className="ckp-verdict">
              {[
                `${c.language} ${c.version}`.trim(),
                c.runtime ? `sobre ${c.runtime}` : '',
                c.projects ? amount(c.projects, 'proyecto .csproj', 'proyectos .csproj') : '',
                Object.entries(c.dependencies || {})
                  .map(([k, n]) => `${n} dependencias ${k === 'runtime' ? 'de ejecución' : k === 'dev' ? 'de desarrollo' : k}`)
                  .join(', '),
              ]
                .filter(Boolean)
                .join(' · ')}
            </div>
            {Object.keys(c.naming || {}).length ? (
              <div className="ckp-tags" style={{ marginTop: 4 }}>
                {Object.entries(c.naming).map(([kind, style]) => (
                  <Tag key={kind} tone="info">{`${NAMING_KINDS[kind] || kind}: ${style}`}</Tag>
                ))}
              </div>
            ) : null}
            {(c.checks || []).length ? (
              <div className="ckp-action-meta" style={{ marginTop: 6 }}>{`Se verifica con: ${c.checks.join(', ')}`}</div>
            ) : null}
          </div>
        ))}
      </div>
      {(profile.rules || []).length ? (
        <div style={{ marginTop: 16 }}>
          <h3 className="ckp-group-title" style={{ marginBottom: 6 }}>{`Reglas (${profile.rules.length})`}</h3>
          <ul className="ckp-notes">
            {profile.rules.map((r: any) => (
              <li key={r.id}>
                <div className="ckp-row">
                  <span className="ckp-step-icon" style={{ '--ckp-level': LEVEL_COLORS.bad } as Style}>
                    <Svg size={16}>
                      <circle cx={10} cy={10} r={6} />
                      <path d="M5.8 14.2l8.4-8.4" />
                    </Svg>
                  </span>
                  <span className="ckp-card-main">
                    <span className="ckp-card-title">
                      {r.id}
                      {(r.paths || []).map((x: string) => (
                        <Tag key={x}>{x}</Tag>
                      ))}
                    </span>
                    <span className="ckp-card-desc" style={{ whiteSpace: 'normal' }}>
                      {r.description}
                    </span>
                    {r.pattern ? (
                      <span className="ckp-action-meta">
                        Prohibido: <code className="ckp-mono">{r.pattern}</code>
                      </span>
                    ) : null}
                  </span>
                </div>
              </li>
            ))}
          </ul>
        </div>
      ) : null}
    </section>
  )

  const filesSection =
    rules.available && files.length ? (
      <section className="ckp-group">
        <h3 className="ckp-group-title">Dónde lo leen los agentes</h3>
        <p style={{ ...S.muted, margin: 0 }}>El perfil se vuelca en un bloque gestionado de cada fichero de instrucciones; el resto del fichero no se toca.</p>
        <ul className="ckp-notes">
          {files.map(([path, state]) => (
            <li key={path}>
              <div className="ckp-row">
                <span className="ckp-note-icon">
                  <NoteIcon type="doc" />
                </span>
                <span className="ckp-card-main">
                  <span className="ckp-note-title ckp-mono">{path}</span>
                </span>
                <Tag tone={state === 'con deriva' ? 'warning' : 'success'}>{state}</Tag>
              </div>
            </li>
          ))}
        </ul>
      </section>
    ) : null

  const bridgeSection = (
    <section className="ckp-group">
      <h3 className="ckp-group-title">Relevo pendiente</h3>
      {bridge.exists ? (
        <div className="ckp-panel">
          {bridge.error ? (
            <div style={S.warn}>{bridge.error}</div>
          ) : (
            <div className="ckp-panel-head">
              <span>{`${AGENT_LABELS[data.source_agent] || data.source_agent || '?'} → ${AGENT_LABELS[data.target_agent] || data.target_agent || '?'}`}</span>
              <Tag>{`~${data.estimated_tokens || 0} tokens`}</Tag>
            </div>
          )}
          <div className="ckp-verdict">{`Un chat (${data.source_session_id || '?'}) dejó su contexto para que otro agente siga; se lee de ${bridge.path}.`}</div>
          <div style={{ ...S.row, margin: '6px 0 0' }}>
            {data.prompt_briefing ? (
              <Button onClick={async () => notify((await copyText(data.prompt_briefing)) ? 'Resumen copiado' : 'No se pudo copiar')}>Copiar el resumen</Button>
            ) : null}
            <Button
              variant="danger"
              onClick={async () => {
                try {
                  await hubPost(`/api/projects/${pid}/bridge/clear`)
                  notify('Relevo eliminado')
                  await load()
                } catch (e) {
                  notify(errorText(e))
                }
              }}
            >
              Descartar
            </Button>
          </div>
          {data.prompt_briefing ? (
            <details className="ckp-details">
              <summary>Ver el resumen que recibirá</summary>
              <pre style={S.pre}>{data.prompt_briefing}</pre>
            </details>
          ) : null}
        </div>
      ) : (
        <p style={{ ...S.muted, margin: 0 }}>
          Ninguno. Un relevo se crea desde un chat (pestaña Chats → abrir el chat → Relevo a otro agente) para que otro agente continúe con su contexto.
        </p>
      )}
    </section>
  )

  return (
    <div>
      <p style={{ ...S.muted, margin: '0 0 16px' }}>
        Gobernanza son las reglas con las que trabajan los agentes en este repositorio: el perfil técnico (ck-standards.yml) dice qué lenguajes, versiones, dependencias y convenciones de nombres se usan y qué está prohibido; Context Kernel lo vuelca en CLAUDE.md y AGENTS.md para que todos los agentes lo lean, y el harness lo hace cumplir al escribir código. Los requisitos (openspec/) dicen qué exige el proyecto: el harness obliga a citarlos en cada plan y deja constancia de cuáles se comprobaron.
      </p>
      {hero}
      {draftOut ? (
        <details className="ckp-details" style={{ marginTop: 10 }}>
          <summary>Ver lo que encontró el generador</summary>
          <pre className="ckp-terminal">{draftOut}</pre>
        </details>
      ) : null}
      {profileSection}
      <RequirementsSection pid={pid} notify={notify} reviewer={reviewer} setReviewer={setReviewer} />
      {filesSection}
      {bridgeSection}
    </div>
  )
}
