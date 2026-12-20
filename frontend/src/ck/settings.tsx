// Pestaña «Ajustes» del proyecto y el formulario de proyecto. Port de `ck-web-panel/lib/client.js`
// (ProjectForm, SettingsTab y sus funciones puras `settingsChanges` / `settingsConsequences`).
/* eslint-disable @typescript-eslint/no-explicit-any */
import React, { useEffect, useState } from 'react'
import { TabProps, hubGet, hubSend } from './api'
import { Button, Field, S, T, Tag, amount, embeddingChoices, withConfidential } from './ui'

const BORDER = `1px solid ${T.border2}`

export interface ProjectFormProps {
  initial?: Record<string, any>
  submitLabel: React.ReactNode
  onSubmit: (body: Record<string, any>) => Promise<unknown> | unknown
  onCancel?: () => void
  extra?: React.ReactNode
}

export function ProjectForm({ initial, submitLabel, onSubmit, onCancel, extra }: ProjectFormProps) {
  const [form, setForm] = useState<Record<string, any>>(() =>
    withConfidential(
      {
        name: '',
        repo_path: '',
        vault_path: '',
        domain: '',
        index_db_path: '',
        embeddings: 'auto',
        description: '',
        http_port: '',
        public_host: '',
        confidential: false,
        ...(initial || {}),
      } as { embeddings: string; confidential?: boolean; [k: string]: any },
      !!(initial && initial.confidential),
    ),
  )
  const [error, setError] = useState('')
  const set = (key: string) => (e: React.ChangeEvent<HTMLInputElement | HTMLSelectElement>) => setForm({ ...form, [key]: e.target.value })
  const input = (key: string, placeholder: string, mono?: boolean) => (
    <input style={{ ...S.input, flex: 'none', ...(mono ? S.mono : {}) }} value={form[key] ?? ''} placeholder={placeholder} onChange={set(key)} />
  )
  const confidential = !!form.confidential
  return (
    <div className="ckp-form">
      <Field label="Nombre">{input('name', 'Mi proyecto')}</Field>
      <Field label="Repositorio (ruta absoluta)">{input('repo_path', 'D:\\ruta\\al\\repo', true)}</Field>
      <Field label="Vault (vacío: <repo>/.context-kernel/vault)">{input('vault_path', '', true)}</Field>
      <Field label="Dominio (vacío: a partir del nombre)">{input('domain', '')}</Field>
      <Field label="Índice del motor (vacío: <repo>/.context-kernel/index.db)">{input('index_db_path', '', true)}</Field>
      <label style={{ display: 'flex', alignItems: 'flex-start', gap: 10, cursor: 'pointer', padding: '10px 12px', borderRadius: 12, border: BORDER }}>
        <input
          type="checkbox"
          name="confidential"
          checked={confidential}
          style={{ marginTop: 4 }}
          onChange={(e) => setForm(withConfidential(form as { embeddings: string }, e.target.checked))}
        />
        <span>
          <span style={{ display: 'block', fontWeight: 500 }}>Confidencial (NDA)</span>
          <span style={S.muted}>Nada de su código sale de este equipo: embeddings hash o local, sin agentes en la nube ni ingesta con LLM.</span>
        </span>
      </label>
      <Field label={confidential ? 'Embeddings (confidencial: hash, o local en este equipo)' : 'Embeddings'}>
        <select style={S.select} name="embeddings" value={form.embeddings} onChange={set('embeddings')}>
          {embeddingChoices(confidential).map((e) => (
            <option key={e} value={e}>
              {e}
            </option>
          ))}
        </select>
      </Field>
      <Field label="Descripción">{input('description', '')}</Field>
      {confidential ? null : <Field label="Puerto del motor HTTP para ChatGPT (vacío: el primero libre desde 8766)">{input('http_port', '')}</Field>}
      {confidential ? null : <Field label="Host público del túnel (opcional)">{input('public_host', '', true)}</Field>}
      {error ? <div style={S.warn}>{error}</div> : null}
      <div style={S.row}>
        <Button
          onClick={async () => {
            setError('')
            const body: Record<string, any> = { ...form, confidential }
            for (const k of ['vault_path', 'domain', 'index_db_path', 'http_port']) if (body[k] === '' || body[k] == null) delete body[k]
            try {
              await onSubmit(body)
            } catch (e) {
              setError((e as Error).message)
            }
          }}
          variant="primary"
          size="md"
        >
          {submitLabel}
        </Button>
        {onCancel ? (
          <Button onClick={onCancel} size="md">
            Cancelar
          </Button>
        ) : null}
        {extra || null}
      </div>
    </div>
  )
}

export const SETTING_FIELDS = ['name', 'description', 'repo_path', 'vault_path', 'index_db_path', 'docs_paths', 'domain', 'embeddings', 'data_use', 'http_port', 'public_host']
export const SETTING_LABELS: Record<string, string> = {
  name: 'Nombre',
  description: 'Descripción',
  repo_path: 'Repositorio',
  vault_path: 'Vault',
  index_db_path: 'Índice del motor',
  domain: 'Dominio',
  embeddings: 'Embeddings',
  http_port: 'Puerto del motor HTTP',
  public_host: 'Host público del túnel',
  confidential: 'Confidencial (NDA)',
  data_use: 'Uso de los datos',
  docs_paths: 'Documentación funcional',
}
// Para qué pueden usarse los chats del proyecto fuera de él (spec/session_hub.md §9 de Context Kernel).
export const DATA_USES: Array<[string, string, string]> = [
  ['prohibido', 'Prohibido', 'Sus chats no salen en ningún dataset.'],
  ['evaluacion', 'Solo evaluación', 'Sus chats pueden entrar en conjuntos para medir modelos o el harness, nunca para entrenar.'],
  ['entrenamiento', 'Evaluación y entrenamiento', 'Sus chats pueden usarse también para entrenar o ajustar modelos.'],
]
export const dataUseLabel = (v: unknown): string => DATA_USES.find(([k]) => k === v)?.[1] || 'Prohibido'

export const EMBEDDING_INFO: Record<string, string> = {
  hash: 'Sin red ni coste: vectores deterministas a partir del texto. Es lo que mejor ha medido en los benchmarks y lo que usa el modo confidencial.',
  local: 'Un servidor de embeddings en este equipo (LM Studio u otro compatible con OpenAI en 127.0.0.1). No sale nada del equipo.',
  auto: 'El primero con clave en el entorno: Gemini, OpenRouter u OpenAI; si no hay ninguna, hash. Puede ser de pago.',
  gemini: 'Gemini (GEMINI_API_KEY). Envía el texto de las notas a Google y tiene coste.',
  openrouter: 'OpenRouter (OPENROUTER_API_KEY). Envía el texto de las notas fuera y tiene coste.',
  openai: 'OpenAI u otro compatible (OPENAI_API_KEY). Envía el texto de las notas fuera y tiene coste.',
}

// Una lista (la documentación funcional) se edita una ruta por línea.
export const settingValue = (v: unknown): string => (v == null ? '' : Array.isArray(v) ? v.join('\n') : String(v))

/** Lo que cambia entre lo guardado y el formulario: [campo, antes, después]. */
export function settingsChanges(saved: Record<string, any>, form: Record<string, any>): Array<[string, string, string]> {
  const out: Array<[string, string, string]> = []
  for (const key of SETTING_FIELDS) {
    const before = settingValue(saved[key]).trim()
    const after = settingValue(form[key]).trim()
    if (before !== after) out.push([key, before, after])
  }
  if (!!saved.confidential !== !!form.confidential) out.push(['confidential', saved.confidential ? 'sí' : 'no', form.confidential ? 'sí' : 'no'])
  return out
}

export interface Consequence {
  tone: 'warning' | 'danger' | 'info'
  text: string
}

/** Qué pasará al guardar esos cambios, para decirlo antes de que ocurra. */
export function settingsConsequences(saved: Record<string, any>, form: Record<string, any>): Consequence[] {
  const changed = new Set(settingsChanges(saved, form).map(([k]) => k))
  const out: Consequence[] = []
  if (changed.has('confidential') && form.confidential) {
    out.push({
      tone: 'warning',
      text: 'Al marcarlo confidencial se desconectan Claude Code, Codex y Kimi Code, se para el motor para ChatGPT, se cancelan los turnos de Claude Code y Codex y se olvida el host del túnel.',
    })
  }
  if (changed.has('confidential') && !form.confidential) {
    out.push({
      tone: 'danger',
      text: 'Al quitar la marca confidencial, cualquier sesión de MicroHarness (no sólo una sesión confidencial de MicroHarness) abrirá el proyecto y se podrán usar agentes en la nube con su código. Hazlo sólo si el código ya no está bajo NDA.',
    })
  }
  if (changed.has('data_use') && form.data_use && form.data_use !== 'prohibido') {
    out.push({
      tone: 'warning',
      text: `Sus chats podrán exportarse para ${form.data_use === 'entrenamiento' ? 'evaluar y entrenar' : 'evaluar'} modelos (ck-hub dataset), con los secretos de forma conocida tapados. Hazlo sólo si su contenido puede usarse así.`,
    })
  }
  if (changed.has('embeddings')) {
    const paid = ['auto', 'gemini', 'openrouter', 'openai'].includes(form.embeddings)
    out.push({
      tone: paid ? 'warning' : 'info',
      text: `Cambiar los embeddings obliga a reindexar (Estado → Reindexar)${paid ? ': con un proveedor de pago, embeber todas las notas tiene coste' : ''}. Los agentes conectados reciben la configuración nueva al volver a conectarlos (Agentes → Actualizar).`,
    })
  }
  if (['repo_path', 'vault_path', 'index_db_path'].some((k) => changed.has(k))) {
    out.push({
      tone: 'info',
      text: 'Cambiar una ruta no mueve ningún fichero: sólo dice dónde están. Si el vault o el índice no existen en la ruta nueva, Estado propondrá generarlos.',
    })
  }
  if (changed.has('docs_paths')) {
    out.push({
      tone: 'info',
      text: 'La documentación funcional se convierte en notas con «Actualizar documentación (docs)» en Estado; quitarla de la lista no borra las notas que ya existen.',
    })
  }
  if (changed.has('repo_path')) {
    out.push({ tone: 'info', text: 'Los chats del proyecto son los abiertos en su repositorio: con otro repositorio, la lista de chats cambia.' })
  }
  if (changed.has('domain')) {
    out.push({ tone: 'info', text: 'El dominio etiqueta las notas que escribe la ingesta: las ya escritas conservan el anterior hasta el próximo scan.' })
  }
  return out
}

function SettingsSection({ title, intro, children }: { title: string; intro?: string; children: React.ReactNode }) {
  return (
    <section className="ckp-group">
      <h3 className="ckp-group-title">{title}</h3>
      {intro ? <p style={{ ...S.muted, margin: '-4px 0 10px', maxWidth: 680 }}>{intro}</p> : null}
      <div className="ckp-panel ckp-form" style={{ gap: 14 }}>
        {children}
      </div>
    </section>
  )
}

export function SettingsTab({ project, notify, reloadProjects, onDeleted }: TabProps & { onDeleted: () => unknown }) {
  const pid = encodeURIComponent(project.project_id)
  const saved: Record<string, any> = {
    ...Object.fromEntries(SETTING_FIELDS.map((k) => [k, settingValue(project[k])])),
    data_use: project.data_use || 'prohibido',
    confidential: !!project.confidential,
  }
  const [form, setForm] = useState<Record<string, any>>(saved)
  const [error, setError] = useState('')
  const [saving, setSaving] = useState(false)
  const [local, setLocal] = useState<boolean | null>(null)
  useEffect(() => {
    setForm(saved)
    setError('')
  }, [pid, project.updated_at, !!project.confidential])
  useEffect(() => {
    hubGet('/info').then(
      (i) => setLocal(!!i.local),
      () => setLocal(false),
    )
  }, [])
  const changes = settingsChanges(saved, form)
  const consequences = settingsConsequences(saved, form)
  const locked = local === false
  const set = (key: string) => (e: React.ChangeEvent<HTMLInputElement | HTMLSelectElement | HTMLTextAreaElement>) => setForm({ ...form, [key]: e.target.value })
  const input = (key: string, placeholder: string, mono?: boolean) => (
    <input style={{ ...S.input, flex: 'none', ...(mono ? S.mono : {}) }} value={form[key]} placeholder={placeholder} disabled={locked} onChange={set(key)} />
  )
  const pathState = (ok: unknown, yes: string, no: string) => <Tag tone={ok ? 'success' : 'warning'}>{ok ? yes : no}</Tag>
  const confidential = !!form.confidential
  const labelRow = (...parts: React.ReactNode[]) => <span style={{ display: 'flex', gap: 8, alignItems: 'center' }}>{parts}</span>

  const save = async () => {
    setError('')
    setSaving(true)
    const body: Record<string, any> = { ...form }
    for (const k of ['vault_path', 'domain', 'index_db_path', 'http_port']) if (body[k] === '') delete body[k]
    body.docs_paths = String(form.docs_paths || '')
      .split('\n')
      .map((s) => s.trim())
      .filter(Boolean)
    try {
      await hubSend('PUT', `/api/projects/${pid}`, body)
      notify('Ajustes guardados')
      reloadProjects()
    } catch (e) {
      setError((e as Error).message)
    }
    setSaving(false)
  }

  return (
    <div style={{ paddingBottom: changes.length ? 96 : 0 }}>
      {locked ? (
        <div style={{ ...S.warn, marginBottom: 16 }}>
          Estás viendo MicroHarness desde otro equipo: los ajustes sólo se pueden cambiar con MicroHarness abierto en este equipo.
        </div>
      ) : null}
      <SettingsSection title="General">
        <Field label="Nombre">{input('name', 'Mi proyecto')}</Field>
        <Field label="Descripción (opcional)">{input('description', 'Para qué es este proyecto')}</Field>
      </SettingsSection>
      <SettingsSection title="Dónde está" intro="Los chats del proyecto son los abiertos en su repositorio. Cambiar una ruta no mueve ficheros.">
        <Field label={labelRow('Repositorio')}>{input('repo_path', '/ruta/al/repo', true)}</Field>
        <Field label={labelRow('Vault (notas del contexto)', <React.Fragment key="s">{pathState(project.vault_exists, `${project.vault_notes || 0} notas`, 'aún no existe')}</React.Fragment>)}>
          {input('vault_path', '<repo>/.context-kernel/vault', true)}
        </Field>
        <Field label={labelRow('Índice del motor', <React.Fragment key="s">{pathState(project.index_exists, 'creado', 'aún no existe')}</React.Fragment>)}>
          {input('index_db_path', '<repo>/.context-kernel/index.db', true)}
        </Field>
        <Field label="Documentación funcional (Word o PDF: un fichero o una carpeta por línea, rutas absolutas)">
          <textarea
            style={{ ...S.input, ...S.mono, minHeight: 64, flex: 'none' }}
            value={form.docs_paths}
            disabled={locked}
            placeholder="/ruta/a/la/especificacion.docx"
            onChange={set('docs_paths')}
          />
        </Field>
      </SettingsSection>
      <SettingsSection title="Contexto" intro="Cómo el motor indexa y etiqueta las notas del proyecto.">
        <Field label="Dominio">{input('domain', 'a partir del nombre')}</Field>
        <Field label="Embeddings">
          <select style={S.select} name="embeddings" value={form.embeddings} disabled={locked} onChange={set('embeddings')}>
            {embeddingChoices(confidential).map((e) => (
              <option key={e} value={e}>
                {e}
              </option>
            ))}
          </select>
        </Field>
        <p style={{ ...S.muted, margin: 0 }}>{EMBEDDING_INFO[form.embeddings] || ''}</p>
      </SettingsSection>
      <SettingsSection title="Confidencialidad">
        <label style={{ display: 'flex', alignItems: 'flex-start', gap: 10, cursor: locked ? 'default' : 'pointer' }}>
          <input
            type="checkbox"
            name="confidential"
            checked={confidential}
            disabled={locked}
            style={{ marginTop: 4 }}
            onChange={(e) =>
              setForm({ ...withConfidential(form as { embeddings: string }, e.target.checked), ...(e.target.checked ? { data_use: 'prohibido' } : {}) })
            }
          />
          <span>
            <span style={{ display: 'block', fontWeight: 500 }}>Confidencial (NDA)</span>
            <span style={S.muted}>
              Nada de su código sale de este equipo: embeddings hash o local, sin agentes en la nube ni ingesta con LLM, y sólo lo abre una sesión
              confidencial de MicroHarness.
            </span>
          </span>
        </label>
        <Field label={confidential ? 'Uso de los datos (confidencial: prohibido)' : 'Uso de los datos'}>
          <select style={S.select} name="data_use" value={form.data_use || 'prohibido'} disabled={locked || confidential} onChange={set('data_use')}>
            {DATA_USES.map(([value, label]) => (
              <option key={value} value={value}>
                {label}
              </option>
            ))}
          </select>
        </Field>
        <p style={{ ...S.muted, margin: 0 }}>{DATA_USES.find(([k]) => k === (form.data_use || 'prohibido'))?.[2]}</p>
      </SettingsSection>
      {confidential ? null : (
        <SettingsSection title="Conector para ChatGPT" intro="El motor HTTP de solo lectura que usa ChatGPT a través de un túnel (pestaña Agentes).">
          <Field label="Puerto (vacío: el primero libre desde 8766)">{input('http_port', '8766')}</Field>
          <Field label="Host público del túnel (opcional)">{input('public_host', 'abc.trycloudflare.com', true)}</Field>
        </SettingsSection>
      )}
      <SettingsSection title="Quitar el proyecto">
        <div style={{ display: 'flex', alignItems: 'center', gap: 16, flexWrap: 'wrap' }}>
          <span style={{ ...S.muted, flex: 1, minWidth: 240 }}>
            Lo quita de la lista del panel. No borra el repositorio, el vault, el índice ni los chats guardados.
          </span>
          <Button
            variant="danger"
            size="md"
            disabled={locked}
            onClick={async () => {
              if (!window.confirm(`¿Quitar «${project.name}» de la lista? El repositorio, el vault y el índice no se borran.`)) return
              try {
                await hubSend('DELETE', `/api/projects/${pid}`)
                notify('Proyecto quitado de la lista')
                onDeleted()
              } catch (e) {
                notify((e as Error).message)
              }
            }}
          >
            Quitar proyecto
          </Button>
        </div>
      </SettingsSection>
      {changes.length ? (
        <div className="ckp-savebar" role="region" aria-label="Cambios sin guardar">
          <div style={{ flex: 1, minWidth: 0, display: 'flex', flexDirection: 'column', gap: 6 }}>
            <div style={{ fontWeight: 500 }}>{`${amount(changes.length, 'cambio', 'cambios')} sin guardar: ${changes.map(([k]) => SETTING_LABELS[k]).join(', ')}`}</div>
            {consequences.map((c, i) => (
              <div key={i} style={{ fontSize: 13, lineHeight: '18px', color: c.tone === 'danger' ? T.danger : c.tone === 'warning' ? T.warn : T.label2 }}>
                {c.text}
              </div>
            ))}
            {error ? <div style={{ fontSize: 13, color: T.danger }}>{error}</div> : null}
          </div>
          <span className="ckp-row-actions">
            <Button
              size="md"
              disabled={saving}
              onClick={() => {
                setForm(saved)
                setError('')
              }}
            >
              Descartar
            </Button>
            <Button variant="primary" size="md" disabled={saving || locked} onClick={save}>
              {saving ? 'Guardando…' : 'Guardar'}
            </Button>
          </span>
        </div>
      ) : null}
    </div>
  )
}
