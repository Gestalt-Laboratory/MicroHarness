// Asistente «Nuevo proyecto»: carpeta → lo detectado → el proyecto → su documentación → generar. Port de
// `ck-web-panel/lib/client.js` (NewProject, FolderBrowser, detectionSummary, bootstrapTasks).
/* eslint-disable @typescript-eslint/no-explicit-any */
import React, { useEffect, useState } from 'react'
import { hubGet, hubPost, waitForJob } from './api'
import { Button, Field, PageHead, S, T, Tag, Tone, amount, embeddingChoices, withConfidential } from './ui'
import { shortError } from './shared'
import { IngestRun, ingestFacts } from './status'
import { EMBEDDING_INFO } from './settings'

const BORDER = `1px solid ${T.border2}`

export const NEW_PROJECT_STEPS = ['Carpeta', 'Detectado', 'Proyecto', 'Documentación', 'Generar']
export const VCS_LABELS: Record<string, string> = { git: 'git', svn: 'SVN', tfvc: 'TFS / Azure DevOps (TFVC)', none: 'sin control de versiones' }
export const LANGUAGE_LABELS: Record<string, string> = { csharp: 'C#', python: 'Python', typescript: 'TypeScript', otro: 'otros' }

export interface DetectionLine {
  tone: Tone
  text: string
}

/** Lo detectado en la carpeta, en frases para la persona: `[{ tone, text }]`. */
export function detectionSummary(report: any): DetectionLine[] {
  if (!report) return []
  const out: DetectionLine[] = []
  const vcs = report.vcs || {}
  out.push(
    vcs.kind === 'none'
      ? { tone: 'warning', text: 'Sin control de versiones: los cambios se detectarán por la huella de cada fichero (sin autor ni mensaje).' }
      : { tone: 'success', text: `Control de versiones: ${VCS_LABELS[vcs.kind] || vcs.kind}${vcs.revision ? ` (revisión ${vcs.revision})` : ''}.` },
  )
  const code = report.code || {}
  const langs = Object.entries((code.by_language || {}) as Record<string, number>).map(([k, n]) => `${n} ${LANGUAGE_LABELS[k] || k}`)
  out.push(
    code.files
      ? { tone: 'success', text: `Código: ${code.files} ficheros (${langs.join(', ')}).` }
      : { tone: 'warning', text: 'No hay código que la ingesta sepa leer (C#, Python o TypeScript): el vault tendrá sólo la documentación.' },
  )
  const dotnet = report.dotnet || {}
  if (dotnet.projects) out.push({ tone: 'info', text: `.NET: ${dotnet.projects} proyectos en ${(dotnet.solutions || []).length} soluciones.` })
  const docs = report.docs || {}
  if (docs.convertible)
    out.push({
      tone: 'info',
      text: `Documentación: ${amount(docs.convertible, 'documento', 'documentos')} Word o PDF en ${amount((docs.folders || []).length, 'carpeta', 'carpetas')}.`,
    })
  if ((docs.unsupported || []).length)
    out.push({ tone: 'warning', text: `${docs.unsupported.length} documentos .doc, .odt o .rtf no se pueden convertir: guárdalos como .docx o .pdf.` })
  if (report.network_fs)
    out.push({
      tone: 'warning',
      text: `La carpeta está en una unidad de red (${report.network_fs}): el índice se guardará en este equipo, porque SQLite no funciona en carpetas de red. Las notas sí quedan junto al código.`,
    })
  const existing = report.existing || {}
  if (existing.standards) out.push({ tone: 'info', text: 'Ya tiene perfil técnico (ck-standards.yml): se respeta.' })
  if (existing.openspec) out.push({ tone: 'info', text: 'Ya tiene requisitos (openspec/): se verán en Gobernanza.' })
  if (existing.vault) out.push({ tone: 'info', text: 'Ya tiene un vault en .context-kernel/: se actualizará, sin borrar nada.' })
  for (const reg of report.registered || []) {
    out.push(
      reg.same
        ? { tone: 'danger', text: `Esta carpeta ya es el proyecto «${reg.name}».` }
        : {
            tone: 'warning',
            text: `Se solapa con el proyecto «${reg.name}»${reg.confidential ? ' (NDA): un proyecto normal no puede contener uno confidencial ni estar dentro de él' : ''}.`,
          },
    )
  }
  return out
}

export interface BootstrapTask {
  key: string
  label: string
}

/** Los pasos que dará «Generar», en orden: `[{ key, label }]`. */
export function bootstrapTasks({ report, docs, standards }: { report: any; docs?: string[]; standards?: boolean }): BootstrapTask[] {
  const tasks: BootstrapTask[] = [{ key: 'create', label: 'Dar de alta el proyecto' }]
  if (report && report.code && report.code.files) tasks.push({ key: 'scan', label: 'Notas del código (scan)' })
  if (docs && docs.length) tasks.push({ key: 'docs', label: 'Notas de la documentación funcional' })
  if (standards) tasks.push({ key: 'standards', label: 'Borrador del perfil técnico' })
  tasks.push({ key: 'index', label: 'Índice del motor' })
  return tasks
}

export function FolderBrowser({ start, docs, onPick, pickLabel }: { start?: string; docs?: boolean; onPick: (path: string) => unknown; pickLabel?: string }) {
  const [listing, setListing] = useState<any>(null)
  const [path, setPath] = useState(start || '')
  const [error, setError] = useState('')
  const [hidden, setHidden] = useState(false)
  const open = (target: string) =>
    hubGet(`/api/wizard/fs?path=${encodeURIComponent(target || '')}${docs ? '&docs=1' : ''}`).then(
      (l) => {
        setListing(l)
        setPath(l.path)
        setError('')
      },
      (e) => setError(e.message),
    )
  useEffect(() => {
    open(start || '')
  }, [])
  const dirs: any[] = listing ? listing.dirs.filter((d: any) => hidden || !d.hidden) : []
  return (
    <div className="ckp-browser">
      <div style={S.row}>
        <input
          style={{ ...S.input, ...S.mono }}
          value={path}
          onChange={(e) => setPath(e.target.value)}
          onKeyDown={(e) => {
            if (e.key === 'Enter') open(path)
          }}
          aria-label="Ruta"
        />
        <Button onClick={() => open(path)}>Ir</Button>
        {listing && listing.parent ? <Button onClick={() => open(listing.parent)}>Subir</Button> : null}
        <Button onClick={() => open(listing ? listing.home : '')}>Inicio</Button>
      </div>
      {error ? <div style={S.warn}>{error}</div> : null}
      {listing ? (
        <ul className="ckp-browser-list">
          {dirs.map((d) => (
            <li key={d.path}>
              <button type="button" className="ckp-link" onClick={() => open(d.path)} title={d.path}>
                {`📁 ${d.name}`}
              </button>
              {d.repo ? <Tag tone="info">repositorio</Tag> : null}
              {docs ? (
                <Button size="sm" onClick={() => onPick(d.path)}>
                  Añadir carpeta
                </Button>
              ) : null}
            </li>
          ))}
          {((listing.files || []) as any[]).map((f) => (
            <li key={f.path}>
              <span>{`📄 ${f.name}`}</span>
              <Button size="sm" onClick={() => onPick(f.path)}>
                Añadir
              </Button>
            </li>
          ))}
          {!dirs.length && !(listing.files || []).length ? <li style={S.muted}>Carpeta vacía</li> : null}
        </ul>
      ) : null}
      <label style={{ ...S.muted, display: 'flex', gap: 6, alignItems: 'center' }}>
        <input type="checkbox" checked={hidden} onChange={(e) => setHidden(e.target.checked)} />
        Mostrar carpetas ocultas
      </label>
      {!docs && listing ? (
        <Button variant="primary" size="md" onClick={() => onPick(listing.path)}>
          {pickLabel || 'Elegir esta carpeta'}
        </Button>
      ) : null}
    </div>
  )
}

interface TaskState extends BootstrapTask {
  status: 'pending' | 'running' | 'ok' | 'error' | 'skipped'
  detail?: string
  job?: any
}

export interface NewProjectProps {
  notify: (t: string) => void
  onCreated: (id: string) => unknown
  onCancel: () => void
  /** Folder to start browsing from (e.g. the agent chat's workspace). */
  initialFolder?: string
}

export function NewProject({ notify, onCreated, onCancel, initialFolder }: NewProjectProps) {
  const [step, setStep] = useState(0)
  const [folder, setFolder] = useState(initialFolder || '')
  const [report, setReport] = useState<any>(null)
  const [busy, setBusy] = useState(false)
  const [error, setError] = useState('')
  const [form, setForm] = useState({ name: '', domain: '', description: '', confidential: false, embeddings: 'hash' })
  const [docs, setDocs] = useState<string[]>([])
  const [useLlm, setUseLlm] = useState(false)
  const [standards, setStandards] = useState(true)
  const [tasks, setTasks] = useState<TaskState[]>([])
  const [created, setCreated] = useState<any>(null)
  const llm = (report && report.llm) || { local: false, cloud: false }
  const llmAllowed = form.confidential ? llm.local : llm.local || llm.cloud
  const blocked = !!(report && (report.registered || []).some((r: any) => r.same))

  const inspect = async (path: string) => {
    setFolder(path)
    setBusy(true)
    setError('')
    try {
      const r = await hubGet(`/api/wizard/inspect?path=${encodeURIComponent(path)}`)
      setReport(r)
      setForm((f) => ({ ...f, name: f.name || r.name, domain: f.domain || r.suggested_domain }))
      setDocs(((r.docs.folders || []) as any[]).map((d) => (d.path === '.' ? r.repo : `${r.repo}/${d.path}`)))
      setStandards(!r.existing.standards && !!r.manifests)
      setStep(1)
    } catch (e) {
      setError((e as Error).message)
    }
    setBusy(false)
  }

  const generate = async () => {
    const plan = bootstrapTasks({ report, docs, standards })
    const state: TaskState[] = plan.map((t) => ({ ...t, status: 'pending' }))
    const mark = (key: string, patch: Partial<TaskState>) => {
      const i = state.findIndex((t) => t.key === key)
      state[i] = { ...state[i], ...patch }
      setTasks([...state])
    }
    setTasks([...state])
    setStep(4)
    setError('')
    let project: any = null
    for (const task of plan) {
      mark(task.key, { status: 'running' })
      try {
        if (task.key === 'create') {
          const body: Record<string, unknown> = {
            name: form.name.trim(),
            repo_path: report.repo,
            confidential: !!form.confidential,
            embeddings: form.embeddings,
            description: form.description,
            docs_paths: docs,
          }
          if (form.domain.trim()) body.domain = form.domain.trim()
          project = await hubPost('/api/projects', body)
          setCreated(project)
          mark(task.key, { status: 'ok', detail: project.name })
          continue
        }
        const base = `/api/projects/${encodeURIComponent(project.project_id)}`
        if (task.key === 'standards') {
          // Opcional: si no sale el borrador (un manifiesto que no sabe leer), se sigue con el índice.
          try {
            await hubPost(`${base}/standards/draft`, {})
            mark(task.key, { status: 'ok', detail: 'ck-standards.yml en borrador: revísalo en Gobernanza' })
          } catch (e) {
            mark(task.key, { status: 'skipped', detail: `no se pudo redactar (${shortError((e as Error).message)}); se puede crear después en Gobernanza` })
          }
          continue
        }
        const started =
          task.key === 'index'
            ? await hubPost(`${base}/index`, { confirm: true })
            : await hubPost(`${base}/ingest`, { action: task.key, llm: useLlm && llmAllowed, confirm: useLlm && llm.cloud })
        mark(task.key, { job: started })
        const done = await waitForJob(started)
        const facts = ingestFacts(task.key, done.output)
          .map(([v, l]) => `${v} ${l}`)
          .join(' · ')
        mark(task.key, { status: done.status === 'ok' ? 'ok' : 'error', job: done, detail: facts })
        if (done.status !== 'ok') throw new Error(`${task.label}: falló (${done.status})`)
      } catch (e) {
        mark(task.key, { status: 'error', detail: (e as Error).message })
        setError((e as Error).message)
        break
      }
    }
    if (project) notify(`Proyecto creado: ${project.name}`)
  }

  const stepper = (
    <ol className="ckp-wizard-steps">
      {NEW_PROJECT_STEPS.map((name, i) => (
        <li key={name}>
          <Tag tone={i === step ? 'info' : i < step ? 'success' : undefined}>{`${i + 1}. ${name}`}</Tag>
        </li>
      ))}
    </ol>
  )
  const nav = (back: number | null, next: (() => unknown) | null, nextLabel: string, disabled: boolean) => (
    <div style={{ ...S.row, marginTop: 16 }}>
      {back !== null ? (
        <Button size="md" onClick={() => setStep(back)}>
          Atrás
        </Button>
      ) : (
        <Button size="md" onClick={onCancel}>
          Cancelar
        </Button>
      )}
      {next !== null ? (
        <Button size="md" variant="primary" disabled={disabled} onClick={next}>
          {nextLabel || 'Siguiente'}
        </Button>
      ) : null}
    </div>
  )

  let body: React.ReactNode
  if (step === 0) {
    body = (
      <div>
        <p style={S.muted}>
          Elige la carpeta del proyecto: la raíz del repositorio o la carpeta con su código y su documentación. No se escribe nada en ella hasta el último paso.
        </p>
        <FolderBrowser start={folder} onPick={inspect} pickLabel={busy ? 'Analizando…' : 'Analizar esta carpeta'} />
      </div>
    )
  } else if (step === 1) {
    body = (
      <div>
        <p style={S.muted} className="ckp-mono">
          {report.repo}
        </p>
        <ul className="ckp-detect">
          {detectionSummary(report).map((d, i) => (
            <li key={i}>
              <Tag tone={d.tone}>•</Tag> {d.text}
            </li>
          ))}
        </ul>
        {nav(0, () => setStep(2), 'Siguiente', blocked)}
      </div>
    )
  } else if (step === 2) {
    const set = (key: 'name' | 'domain' | 'description' | 'embeddings') => (e: React.ChangeEvent<HTMLInputElement | HTMLSelectElement>) =>
      setForm({ ...form, [key]: e.target.value })
    body = (
      <div className="ckp-form">
        <Field label="Nombre">
          <input style={{ ...S.input, flex: 'none' }} value={form.name} onChange={set('name')} />
        </Field>
        <Field label="Dominio (para las notas)">
          <input style={{ ...S.input, flex: 'none' }} value={form.domain} onChange={set('domain')} />
        </Field>
        <Field label="Descripción (opcional)">
          <input style={{ ...S.input, flex: 'none' }} value={form.description} onChange={set('description')} />
        </Field>
        <label style={{ display: 'flex', alignItems: 'flex-start', gap: 10, cursor: 'pointer', padding: '10px 12px', borderRadius: 12, border: BORDER }}>
          <input type="checkbox" checked={!!form.confidential} style={{ marginTop: 4 }} onChange={(e) => setForm(withConfidential({ ...form }, e.target.checked))} />
          <span>
            <span style={{ display: 'block', fontWeight: 500 }}>Confidencial (NDA)</span>
            <span style={S.muted}>Nada de su código sale de este equipo: embeddings hash o local, sin agentes en la nube, y la IA sólo con un modelo local.</span>
          </span>
        </label>
        <Field label="Embeddings">
          <select style={S.select} value={form.embeddings} onChange={set('embeddings')}>
            {embeddingChoices(!!form.confidential).map((e) => (
              <option key={e} value={e}>
                {e}
              </option>
            ))}
          </select>
        </Field>
        <p style={S.muted}>{EMBEDDING_INFO[form.embeddings] || ''}</p>
        {nav(1, () => setStep(3), 'Siguiente', !form.name.trim())}
      </div>
    )
  } else if (step === 3) {
    body = (
      <div>
        <p style={S.muted}>
          Documentación funcional (Word o PDF): se convierte en notas que enlazan con el código que la implementa. Los originales no se tocan.
        </p>
        {docs.length ? (
          <ul className="ckp-detect">
            {docs.map((d) => (
              <li key={d}>
                <span className="ckp-mono">{d}</span>{' '}
                <Button size="sm" onClick={() => setDocs(docs.filter((x) => x !== d))}>
                  Quitar
                </Button>
              </li>
            ))}
          </ul>
        ) : (
          <p style={S.muted}>Sin documentación por ahora (se puede añadir después en Ajustes).</p>
        )}
        <details className="ckp-details">
          <summary>Añadir documentos o carpetas</summary>
          <FolderBrowser start={report.repo} docs onPick={(p) => setDocs(docs.includes(p) ? docs : [...docs, p])} />
        </details>
        <label style={{ display: 'flex', gap: 10, marginTop: 12, opacity: llmAllowed ? 1 : 0.6 }}>
          <input type="checkbox" checked={useLlm && llmAllowed} disabled={!llmAllowed} onChange={(e) => setUseLlm(e.target.checked)} />
          <span>
            <span style={{ display: 'block', fontWeight: 500 }}>Documentar y limpiar con IA</span>
            <span style={S.muted}>
              {llmAllowed
                ? `El modelo ${llm.local ? `local${llm.model ? ` (${llm.model})` : ''}` : 'configurado'} redacta qué hace cada método sin documentar y los resúmenes funcionales, y limpia la documentación. Queda como borrador de IA, para revisar; tarda más.${llm.cloud ? ' Es un modelo en la nube: recibe el código y los documentos, y puede gastar saldo.' : ''}`
                : form.confidential
                  ? 'No hay un modelo local configurado (CK_LLM_BASE_URL de loopback al arrancar MicroHarness): un proyecto NDA sólo admite uno de este equipo.'
                  : 'No hay ningún modelo configurado para la ingesta (CK_LLM_BASE_URL, OPENAI_API_KEY o DEEPSEEK_API_KEY).'}
            </span>
          </span>
        </label>
        {!report.existing.standards && report.manifests ? (
          <label style={{ display: 'flex', gap: 10, marginTop: 8 }}>
            <input type="checkbox" checked={standards} onChange={(e) => setStandards(e.target.checked)} />
            <span>
              <span style={{ display: 'block', fontWeight: 500 }}>Crear el borrador del perfil técnico</span>
              <span style={S.muted}>ck-standards.yml con los lenguajes, dependencias y convenciones que ya usa el código, para revisar y aprobar en Gobernanza.</span>
            </span>
          </label>
        ) : null}
        <p style={{ ...S.muted, marginTop: 12 }}>
          {'Se hará: ' +
            bootstrapTasks({ report, docs, standards })
              .map((t) => t.label.toLowerCase())
              .join(', ') +
            '.'}
        </p>
        {nav(2, generate, 'Crear y generar', false)}
      </div>
    )
  } else {
    const done = tasks.length && tasks.every((t) => t.status === 'ok' || t.status === 'skipped')
    body = (
      <div>
        <ul className="ckp-tasks">
          {tasks.map((t) => (
            <li key={t.key} data-status={t.status}>
              {t.status === 'running' ? (
                <span className="ckp-spinner" aria-hidden />
              ) : (
                <Tag tone={t.status === 'ok' ? 'success' : t.status === 'error' ? 'danger' : t.status === 'skipped' ? 'warning' : undefined}>
                  {t.status === 'ok' ? '✓' : t.status === 'error' ? '✗' : t.status === 'skipped' ? '–' : '…'}
                </Tag>
              )}{' '}
              <b>{t.label}</b>
              {t.detail ? <span style={S.muted}>{` — ${t.detail}`}</span> : null}
              {t.status === 'running' && t.job ? <IngestRun job={t.job} /> : null}
            </li>
          ))}
        </ul>
        {error ? <div style={S.warn}>{error}</div> : null}
        <div style={{ ...S.row, marginTop: 16 }}>
          {created ? (
            <Button size="md" variant={done ? 'primary' : undefined} onClick={() => onCreated(created.project_id)}>
              Abrir el proyecto
            </Button>
          ) : null}
          {!created ? (
            <Button size="md" onClick={() => setStep(3)}>
              Atrás
            </Button>
          ) : null}
        </div>
      </div>
    )
  }
  return (
    <div>
      <PageHead
        onBack={onCancel}
        title="Nuevo proyecto"
        intro="Da de alta un proyecto desde cero, sin agentes en la nube: elige su carpeta, revisa lo detectado, añade su documentación funcional y genera su vault, su índice y su perfil técnico."
      />
      {stepper}
      {error && step < 4 ? <div style={S.warn}>{error}</div> : null}
      {body}
    </div>
  )
}
