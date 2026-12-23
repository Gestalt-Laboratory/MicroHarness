// Pestaña «Estado»: si el contexto refleja el código, qué notas piden revisión y si el índice del motor cuadra con el
// vault. El hub lo calcula (`context_status.py` y `ck-ingest status`); esta vista sólo lo pinta y lanza acciones
// (también la ingesta: scan, drift, queue, docs). Port de `ck-web-panel/lib/client.js`.
/* eslint-disable @typescript-eslint/no-explicit-any */
import React, { useCallback, useEffect, useRef, useState } from 'react'
import { TabProps, hubGet, hubPost } from './api'
import { Button, RefreshIcon, S, T, Tag, amount, when } from './ui'
import { LEVEL_COLORS, LEVEL_TAGS, Level, LevelIcon, Items, NoteLine, ago, worst } from './shared'
import { NoteView } from './vault'

export const INGEST_INFO: Record<string, { title: string; button: string; when: string; about: string }> = {
  scan: {
    title: 'Actualizar notas desde el código',
    button: 'Ejecutar scan',
    when: 'Tras cambiar el código, o la primera vez.',
    about:
      'Lee el repositorio y escribe o actualiza una nota por fichero, una por proyecto o carpeta y los mapas. Sólo reescribe lo que cambió y nunca toca las notas revisadas a mano.',
  },
  drift: {
    title: 'Marcar notas desfasadas',
    button: 'Ejecutar drift',
    when: 'Cuando no quieres reescribir todavía.',
    about:
      'Compara con git las notas que describen código cambiado o borrado y las marca «revisar», sin reescribirlas: los agentes saben que pueden estar desfasadas.',
  },
  queue: {
    title: 'Reescribir la cola de revisión',
    button: 'Ejecutar queue',
    when: 'Para repasar en Obsidian lo pendiente.',
    about: 'Escribe _cola_revision.md con las notas que piden revisión humana: marcadas, en borrador, escritas por IA o con review_by vencido.',
  },
}

export const INGEST_ACTIONS = ['scan', 'drift', 'queue']
export const JOB_LABELS: Record<string, string> = {
  status: 'Comprobación del código',
  reindex: 'Reindexado',
  scan: 'scan',
  drift: 'drift',
  queue: 'queue',
  docs: 'Documentación funcional',
}
export const FLAG_LABELS: Record<string, string> = {
  drift: 'El código cambió (drift)',
  'commit-desconocido': 'Commit desconocido para git',
  'ya-no-se-ingiere': 'Ya no se ingieren',
  'mark-stale': 'Marcadas por un agente (mark_stale)',
  otro: 'Otras',
}

const num = (s: string) => Number(String(s).replace(/[.\s]/g, '').replace(',', '.'))
const fmtNum = (n: number) => (Number.isFinite(n) ? n.toLocaleString('es-ES') : '?')

/** Lo que dice la salida de ck-ingest al terminar, en cifras: `[[valor, etiqueta]]` (vacío si no lo reconoce). */
export function ingestFacts(action: string, output?: string | null): Array<[string, string]> {
  const text = String(output || '')
  const facts: Array<[string, string]> = []
  if (action === 'scan') {
    const l0 = text.match(/L0:\s*([\d.]+) notas escritas de ([\d.]+)/)
    if (l0) facts.push([fmtNum(num(l0[1])), `notas de código escritas de ${fmtNum(num(l0[2]))}`])
    const l1 = text.match(/L1\/L2:\s*([\d.]+) escritas/)
    if (l1) facts.push([fmtNum(num(l1[1])), 'resúmenes y mapas escritos'])
    const curated = text.match(/Curadas sin tocar:\s*([\d.]+)/)
    if (curated && num(curated[1])) facts.push([fmtNum(num(curated[1])), 'revisadas a mano, sin tocar'])
    const gone = text.match(/Ya no se ingieren \(marcadas revisar\):\s*([\d.]+)/)
    if (gone && num(gone[1])) facts.push([fmtNum(num(gone[1])), 'ya no se ingieren (marcadas revisar)'])
    const total = text.match(/total\s+([\d.,]+)\s*s/)
    if (total) facts.push([`${total[1].replace('.', ',')} s`, 'en total'])
  } else if (action === 'drift') {
    const flagged = text.match(/Marcadas para revisión:\s*([\d.]+)/)
    if (flagged) facts.push([fmtNum(num(flagged[1])), 'notas marcadas para revisión'])
  } else if (action === 'queue') {
    if (/Cola generada/.test(text)) facts.push(['✓', '_cola_revision.md escrita'])
  } else if (action === 'docs') {
    const docs = text.match(/Documentos:\s*([\d.]+)\s*·\s*escritas:\s*([\d.]+)/)
    if (docs) facts.push([fmtNum(num(docs[2])), `notas escritas de ${fmtNum(num(docs[1]))} ${num(docs[1]) === 1 ? 'documento' : 'documentos'}`])
  }
  return facts
}

export const jobTitle = (action: string): string => (INGEST_INFO[action] || ({} as any)).title || JOB_LABELS[action] || action

export function duration(job: any): string {
  if (!job || !job.started_at) return ''
  const end = job.finished_at ? new Date(job.finished_at) : new Date()
  const s = Math.max(0, Math.round((end.getTime() - new Date(job.started_at).getTime()) / 1000))
  return s < 60 ? `${s} s` : `${Math.floor(s / 60)} min ${s % 60} s`
}

const cssLevel = (color: string, extra: React.CSSProperties = {}) => ({ '--ckp-level': color, ...extra }) as React.CSSProperties

export function IngestRun({ job }: { job: any }) {
  const running = job.status === 'running'
  const ok = job.status === 'ok'
  const term = useRef<HTMLPreElement>(null)
  useEffect(() => {
    if (running && term.current) term.current.scrollTop = term.current.scrollHeight
  })
  const facts = ok ? ingestFacts(job.action, job.output) : []
  const output = (
    <pre className="ckp-terminal" ref={term}>
      {job.output || '…'}
    </pre>
  )
  return (
    <div className="ckp-run" data-ck-job={job.status}>
      <div className="ckp-run-head">
        {running ? (
          <span className="ckp-spinner" aria-hidden />
        ) : (
          <span className="ckp-step-icon" style={cssLevel(ok ? LEVEL_COLORS.ok : LEVEL_COLORS.bad, { width: 24, height: 24 })}>
            <LevelIcon level={ok ? 'ok' : 'bad'} size={14} />
          </span>
        )}
        {`${jobTitle(job.action)}: ${running ? 'en curso' : ok ? 'terminado' : `falló (${job.status})`}`}
        <span style={{ marginLeft: 'auto', color: T.label3, fontSize: 12, fontWeight: 400 }}>
          {`${duration(job)}${job.finished_at ? ` · ${ago(job.finished_at)}` : ''}`}
        </span>
      </div>
      {facts.length ? (
        <div className="ckp-facts">
          {facts.map(([value, label], i) => (
            <div key={i} className="ckp-fact">
              <b>{value}</b>
              <span>{label}</span>
            </div>
          ))}
        </div>
      ) : null}
      {running || !ok ? (
        output
      ) : (
        <details className="ckp-details" style={{ marginTop: 10 }}>
          <summary>Ver la salida completa</summary>
          {output}
        </details>
      )}
    </div>
  )
}

export type LevelVerdict = [Level, string]

// Each block's light and one-line verdict, worst first.
export function codeLevel(code: any): LevelVerdict {
  const r = code && code.report
  if (!r) return ['unknown', 'sin comprobar']
  const d = r.drift || {}
  const cov = r.coverage || {}
  const wt = r.working_tree || {}
  const bad: string[] = []
  const warn: string[] = []
  if (d.pending_count) bad.push(`${amount(d.pending_count, 'nota desfasada', 'notas desfasadas')} por cambios de código`)
  if (cov.without_note_count) bad.push(amount(cov.without_note_count, 'fichero sin nota', 'ficheros sin nota'))
  if (cov.not_planned_count) warn.push(amount(cov.not_planned_count, 'nota de código que ya no se ingiere', 'notas de código que ya no se ingieren'))
  if (wt.changed_with_note_count) warn.push(amount(wt.changed_with_note_count, 'fichero con nota cambiado sin commit', 'ficheros con nota cambiados sin commit'))
  if (d.unknown_commit_notes) warn.push(amount(d.unknown_commit_notes, 'nota con commit desconocido', 'notas con commit desconocido'))
  if (code.stale) warn.push('comprobación desactualizada')
  if (bad.length) return ['bad', [...bad, ...warn].join(' · ')]
  if (warn.length) return ['warn', warn.join(' · ')]
  return ['ok', `el contexto refleja el código (HEAD ${((r.repo || {}).head || {}).short || '?'})`]
}

export function indexLevel(data: any): LevelVerdict {
  const index = data.index || {}
  if (!index.exists) return ['bad', 'sin índice: lo crea el motor al arrancar o «Reindexar»']
  if (index.error) return ['bad', index.error]
  if (index.foreign) return ['bad', 'el índice es de otro vault']
  const parts: string[] = []
  if (index.errors_count) parts.push(amount(index.errors_count, 'nota con errores de frontmatter', 'notas con errores de frontmatter'))
  const pending = (index.unindexed_count || 0) + (index.changed_count || 0) + (index.removed_count || 0)
  if (pending) parts.push(amount(pending, 'cambio sin indexar', 'cambios sin indexar'))
  if (parts.length) return [index.errors_count ? 'bad' : 'warn', parts.join(' · ')]
  return ['ok', `al día con el vault (${amount(index.notes || 0, 'nota', 'notas')})`]
}

export function governanceLevel(gov: any): LevelVerdict {
  if (!gov) return ['unknown', 'sin índice']
  const parts: string[] = []
  const queue = gov.queue || {}
  // The queue counts what a human should review (revisar, borrador, ai-generated, review_by vencido).
  if (gov.flagged_count) parts.push(amount(gov.flagged_count, 'marcada para revisión', 'marcadas para revisión'))
  if (gov.aged_count) parts.push(amount(gov.aged_count, 'rebajada por antigüedad', 'rebajadas por antigüedad'))
  if (queue.pending) parts.push(`${queue.pending} en la cola de revisión`)
  if (queue.pending && !queue.up_to_date) parts.push('_cola_revision.md desactualizada')
  return parts.length ? ['warn', parts.join(' · ')] : ['ok', 'nada pendiente de revisión']
}

export function sessionsLevel(sessions: any): LevelVerdict {
  if (!sessions) return ['unknown', '']
  if (sessions.notes === undefined) return ['unknown', 'sin índice: las notas de sesión se leen de él']
  if (sessions.missing_notes_count) return ['warn', amount(sessions.missing_notes_count, 'chat sin nota en el vault', 'chats sin nota en el vault')]
  return ['ok', `${amount(sessions.notes || 0, 'nota de sesión', 'notas de sesión')}`]
}

// Una de las cuatro áreas del estado: título y semáforo, la cifra que lo resume, el veredicto y su detalle plegado.
export function Block({
  title,
  level,
  metric,
  unit,
  children,
  actions,
}: {
  title: string
  level: LevelVerdict
  metric?: React.ReactNode
  unit?: string
  children?: React.ReactNode
  actions?: React.ReactNode[]
}) {
  const [tone, label] = LEVEL_TAGS[level[0]]
  return (
    <section className="ckp-panel" data-ck-block={title}>
      <div className="ckp-panel-head">
        {title}
        <span data-ck-level={level[0]}>
          <Tag tone={tone}>{label}</Tag>
        </span>
      </div>
      {metric != null ? (
        <div className="ckp-metric">
          {metric}
          {unit ? <small>{unit}</small> : null}
        </div>
      ) : null}
      <div className="ckp-verdict">{level[1]}</div>
      {actions && actions.length ? <div style={{ ...S.row, margin: '6px 0 0' }}>{actions}</div> : null}
      <details className="ckp-details">
        <summary>Ver detalles</summary>
        {children}
      </details>
    </section>
  )
}

export interface NextStep {
  kind: string
  label: string
  why: string
  level: Level
  disabled?: boolean
}

/** Lo que conviene hacer ahora, de lo más urgente a lo menos: `{ kind, label, why, level }`. */
export function nextSteps(data: any, local: boolean): NextStep[] {
  const steps: NextStep[] = []
  const code = data.code || {}
  const r = code.report
  const index = data.index || {}
  const gov = data.governance
  const sessions = data.sessions || {}
  if (!r) steps.push({ kind: 'check', label: 'Comprobar código', level: 'unknown', why: 'Compara el repositorio con las notas, sin escribir nada.' })
  else {
    const d = r.drift || {}
    const cov = r.coverage || {}
    if (d.pending_count)
      steps.push({
        kind: 'drift',
        label: 'Marcar desfasadas (drift)',
        level: 'bad',
        why: `${amount(d.pending_count, 'nota describe', 'notas describen')} código que ha cambiado: márcalas para revisión.`,
      })
    if (cov.without_note_count || cov.not_planned_count)
      steps.push({
        kind: 'scan',
        label: 'Actualizar notas (scan)',
        level: cov.without_note_count ? 'bad' : 'warn',
        why:
          [
            cov.without_note_count ? `${amount(cov.without_note_count, 'fichero sin nota', 'ficheros sin nota')}` : '',
            cov.not_planned_count ? `${amount(cov.not_planned_count, 'nota que ya no se ingiere', 'notas que ya no se ingieren')}` : '',
          ]
            .filter(Boolean)
            .join(' y ') + ': el scan las pone al día.',
      })
    if (code.stale) steps.push({ kind: 'check', label: 'Comprobar código', level: 'warn', why: 'El repositorio o el vault cambiaron desde la última comprobación.' })
  }
  const pending = (index.unindexed_count || 0) + (index.changed_count || 0) + (index.removed_count || 0)
  if (!index.exists || pending)
    steps.push({
      kind: 'reindex',
      label: 'Reindexar',
      level: index.exists ? 'warn' : 'bad',
      disabled: !local,
      why: index.exists
        ? `${amount(pending, 'cambio del vault', 'cambios del vault')} sin indexar: el motor aún sirve la versión anterior.`
        : 'El motor todavía no tiene índice de este vault.',
    })
  const queue = (gov && gov.queue) || {}
  if (queue.pending && !queue.up_to_date)
    steps.push({ kind: 'queue', label: 'Reescribir la cola (queue)', level: 'warn', why: `_cola_revision.md no recoge las ${queue.pending} notas pendientes de revisar.` })
  if (sessions.missing_notes_count)
    steps.push({ kind: 'sync', label: 'Sincronizar chats', level: 'warn', why: `${amount(sessions.missing_notes_count, 'chat no tiene', 'chats no tienen')} nota en el vault.` })
  return steps
}

export const OVERALL: Record<Level, [string, string]> = {
  ok: ['El contexto está al día', 'El vault refleja el código, el índice está al día y no hay nada pendiente.'],
  warn: ['Hay cosas que revisar', 'El contexto sirve, pero conviene ponerlo al día.'],
  bad: ['El contexto no refleja el proyecto', 'Los agentes pueden recibir información desfasada o incompleta.'],
  unknown: ['Falta comprobar el código', 'El índice y el vault se ven bien; falta compararlos con el repositorio.'],
}

const LOCAL_ONLY = 'Sólo con MicroHarness abierto en este equipo'

export interface StatusViewProps {
  data: any
  local: boolean
  job: any
  onAction: (kind: string) => unknown
  onOpen?: (id: string) => void
  notify: (t: string) => void
  history?: any[]
  llm?: boolean
  onLlm?: (on: boolean) => void
  confidential?: boolean
  onShowJob?: (job: any) => void
  llmLocal?: boolean
}

export function StatusView({ data, local, job, onAction, onOpen, notify, history, llm, onLlm, confidential, onShowJob, llmLocal }: StatusViewProps) {
  const busy = !!(job && job.status === 'running')
  const vaultPath = (data.vault || {}).path
  const obsidian = (data.vault || {}).obsidian
  const note = (item: any, extra?: React.ReactNode, open = true) => (
    <NoteLine item={item} vaultPath={vaultPath} obsidian={obsidian} local={local} onOpen={open ? onOpen : undefined} notify={notify} extra={extra} />
  )
  const act = (kind: string, label: string, opts: { variant?: 'primary'; disabled?: boolean; title?: string } = {}) => (
    <Button key={kind} variant={opts.variant} onClick={() => onAction(kind)} disabled={busy || opts.disabled} title={opts.title}>
      {label}
    </Button>
  )
  // The run in progress or just finished, with its live output and, once done, its result in figures. A finished code
  // check (which Estado runs by itself when it opens stale) says nothing worth a panel.
  // Estado checks the code by itself after a scan or drift, so the panel keeps the last real run (not that check) for
  // ten minutes; the one chosen in «Ejecuciones recientes» or a failed check show too.
  const latest = (history || [])[0]
  const fresh = latest && latest.status !== 'running' && latest.finished_at && Date.now() - new Date(latest.finished_at).getTime() < 10 * 60 * 1000
  const runShown = job && (job.status === 'running' || job.action !== 'status' || job.status !== 'ok') ? job : fresh ? latest : null
  const jobLine = runShown ? (
    <section className="ckp-group" style={{ marginTop: 16, marginBottom: 0 }} role="status">
      <IngestRun key={runShown.job_id || runShown.action} job={runShown} />
    </section>
  ) : null
  // Un proyecto confidencial sólo admite un modelo de este equipo (CK_LLM_BASE_URL de loopback al arrancar MicroHarness).
  const llmBlocked = !!confidential && !llmLocal
  const llmOption = (
    <label
      style={{ ...S.muted, display: 'flex', gap: 6, alignItems: 'center', fontSize: 12 }}
      title={
        llmBlocked
          ? 'Proyecto confidencial: sólo con un modelo local (CK_LLM_BASE_URL de loopback al arrancar MicroHarness)'
          : 'Documenta los métodos sin documentar y añade resúmenes funcionales con el modelo; queda como borrador de IA'
      }
    >
      <input type="checkbox" checked={!!llm && !llmBlocked} disabled={llmBlocked} onChange={(e) => onLlm && onLlm(e.target.checked)} />
      {llmBlocked ? 'Documentar con IA (no hay modelo local para un proyecto confidencial)' : `Documentar con IA${confidential ? ' local' : ''} (--llm)`}
    </label>
  )
  const recent = (history || []).length ? (
    <section className="ckp-group">
      <h3 className="ckp-group-title">Ejecuciones recientes</h3>
      <ul className="ckp-notes">
        {(history || []).map((j) => (
          <li key={j.job_id}>
            <button type="button" className="ckp-note" onClick={() => onShowJob && onShowJob(j)}>
              <span className="ckp-note-icon">
                <LevelIcon level={j.status === 'ok' ? 'ok' : j.status === 'running' ? 'unknown' : 'bad'} size={16} />
              </span>
              <span className="ckp-note-main">
                <span className="ckp-note-title">{jobTitle(j.action)}</span>
                <span className="ckp-note-sub">
                  {[ago(j.started_at), duration(j), ingestFacts(j.action, j.output).slice(0, 1).map(([v, l]) => `${v} ${l}`)[0]].filter(Boolean).join(' · ')}
                </span>
              </span>
              <Tag tone={j.status === 'ok' ? 'success' : j.status === 'running' ? 'info' : 'danger'}>
                {j.status === 'ok' ? 'terminado' : j.status === 'running' ? 'en curso' : 'falló'}
              </Tag>
            </button>
          </li>
        ))}
      </ul>
    </section>
  ) : null

  if (!(data.vault || {}).exists) {
    return (
      <div>
        <div className="ckp-hero" style={cssLevel(LEVEL_COLORS.bad)}>
          <span className="ckp-hero-icon">
            <LevelIcon level="bad" size={24} />
          </span>
          <div style={{ flex: 1 }}>
            <div className="ckp-hero-title">Este proyecto aún no tiene contexto</div>
            <div className="ckp-hero-sub">El vault no existe: genera las notas a partir del código.</div>
          </div>
          {act('scan', 'Generar notas (scan)', { variant: 'primary' })}
        </div>
        <div style={{ marginTop: 10 }}>{llmOption}</div>
        {jobLine}
        {recent}
      </div>
    )
  }
  const project = data.project || {}
  const code = data.code || {}
  const report = code.report
  const index = data.index || {}
  const gov = data.governance
  const sessions = data.sessions || {}
  const levels: Record<string, LevelVerdict> = {
    code: codeLevel(code),
    index: indexLevel(data),
    gov: governanceLevel(gov),
    sessions: sessionsLevel(data.sessions),
  }
  const overall = worst(Object.values(levels).map((l) => l[0]))
  const steps = nextSteps(data, local)
  const areas = [
    ['code', 'Código'],
    ['index', 'Índice'],
    ['gov', 'Gobernanza'],
    ['sessions', 'Sesiones'],
  ]
  const okCount = areas.filter(([k]) => levels[k][0] === 'ok').length

  const codeBody = !report ? (
    <p style={S.muted}>
      {busy && job.action === 'status'
        ? 'Comprobando el código…'
        : 'Todavía no se ha comprobado: «Comprobar código» compara el repositorio con las notas sin escribir nada.'}
    </p>
  ) : (
    (() => {
      const head = (report.repo || {}).head || {}
      const d = report.drift || {}
      const cov = report.coverage || {}
      const wt = report.working_tree
      const last = report.last || {}
      return (
        <div>
          <div style={S.muted}>
            {`HEAD ${head.short || '?'}${head.branch && head.branch !== 'HEAD' ? ` (${head.branch})` : ''}${head.date ? ` del ${when(head.date)}` : ''} · comprobado el ${when(report.generated_at)}${code.stale ? ' · desactualizado: el repositorio o el vault cambiaron después' : ''}`}
          </div>
          <div style={S.muted}>
            {`${amount((report.notes || {}).total || 0, 'nota', 'notas')} del repositorio (${(report.notes || {}).l0 || 0} de código) · último scan ${when((last.scan || {}).at)} · último drift ${when((last.drift || {}).at)}`}
          </div>
          {(report.anchors || []).map((a: any) => (
            <div key={a.commit} style={S.muted}>
              {`Notas del commit ${a.commit}: ${a.notes}`}
              {a.known
                ? a.behind
                  ? ` · ${amount(a.behind, 'commit', 'commits')} por detrás de HEAD, ${amount(a.changed_files || 0, 'fichero cambiado', 'ficheros cambiados')}`
                  : ' · es HEAD'
                : ' · git no conoce el commit'}
            </div>
          ))}
          <Items title="Notas que drift marcaría (su código cambió)" count={d.pending_count} items={d.pending} line={(i: any) => note(i, i.reason)} />
          {d.already_flagged_count ? (
            <div style={S.muted}>{`${amount(d.already_flagged_count, 'nota ya marcada', 'notas ya marcadas')} para revisión por el código.`}</div>
          ) : null}
          <Items
            title="Ficheros sin nota (los añadiría scan)"
            count={cov.without_note_count}
            items={cov.without_note}
            line={(i: any) => (
              <span style={S.mono}>
                {i.path}
                {i.untracked ? <span style={S.muted}> · sin seguimiento en git</span> : null}
              </span>
            )}
          />
          <Items title="Notas de código que scan ya no ingiere" count={cov.not_planned_count} items={cov.not_planned} line={(i: any) => note(i, i.path)} />
          {wt ? (
            <Items
              title="Ficheros con nota cambiados sin commit"
              count={wt.changed_with_note_count}
              items={wt.changed_with_note}
              line={(i: any) => note(i, `${i.path}${i.gone ? ' (borrado)' : ''}`)}
            />
          ) : null}
          {wt && (wt.changed_files || wt.untracked_files) ? (
            <div style={S.muted}>{`Cambios sin commit en el repositorio: ${wt.changed_files} modificados, ${wt.untracked_files} sin seguimiento.`}</div>
          ) : null}
          {d.unknown_commit_notes ? (
            <div style={S.warn}>
              {`${amount(d.unknown_commit_notes, 'nota anclada', 'notas ancladas')} a commits que git no conoce (${(d.unknown_commits || []).join(', ')}): drift las marca para revisar.`}
            </div>
          ) : null}
          {d.nested_repo_notes ? (
            <div style={S.muted}>{`${amount(d.nested_repo_notes, 'nota', 'notas')} de repositorios anidados sin registrar (${(d.nested_repos || []).join(', ')}).`}</div>
          ) : null}
        </div>
      )
    })()
  )

  const embeddings: any[] = index.embeddings || []
  const toEmbed = index.exists ? (index.unindexed_count || 0) + (index.changed_count || 0) : (data.vault || {}).notes || 0
  const indexBody = (
    <div>
      <div style={S.muted}>
        {index.exists
          ? `${amount(index.notes || 0, 'nota indexada', 'notas indexadas')} de ${(data.vault || {}).notes || 0} ficheros del vault · última escritura ${when(index.last_write)} · embeddings ${embeddings.map((e) => `${e.model} (${e.notes})`).join(', ') || 'ninguno'}${index.hierarchy_pending ? ' · resúmenes globales por rehacer' : ''}`
          : `El motor crea el índice al arrancar (${index.path || '?'}).`}
      </div>
      {index.exists && index.file_keys === false ? (
        <div style={S.muted}>Índice de un motor anterior: se compara por contenido; el próximo arranque del motor lo pone al día.</div>
      ) : null}
      <Items
        title="Notas con errores de frontmatter (el motor no las indexa)"
        count={index.errors_count}
        items={index.errors}
        line={(i: any) => (
          <div>
            {note({ ...i, id: i.id || '' }, i.indexed ? 'sirve la versión anterior' : '', !!i.id)}
            <div style={S.warn}>{i.error}</div>
          </div>
        )}
      />
      <Items title="Notas sin indexar" count={index.unindexed_count} items={index.unindexed} line={(i: any) => note(i, '', false)} />
      <Items title="Notas cambiadas desde el último indexado" count={index.changed_count} items={index.changed} line={(i: any) => note(i)} />
      <Items title="Notas borradas del vault que el índice aún sirve" count={index.removed_count} items={index.removed} line={(i: any) => note(i, '', false)} />
      {index.touched_count ? (
        <div style={S.muted}>{`${amount(index.touched_count, 'nota', 'notas')} con otra fecha y el mismo contenido (no hace falta reindexar).`}</div>
      ) : null}
      {project.paid_embeddings ? (
        <div style={S.muted}>
          {`Embeddings «${project.embeddings}»: reindexar puede gastar saldo del proveedor (${amount(toEmbed, 'nota', 'notas')} por embeber); se pide confirmación.`}
        </div>
      ) : null}
    </div>
  )

  const flagged = (gov && gov.flagged) || {}
  const queue = (gov && gov.queue) || {}
  const govBody = !gov ? (
    <p style={S.muted}>Sin índice todavía: el estado de las notas se lee del índice del motor.</p>
  ) : (
    <div>
      <div style={S.row}>
        {Object.entries((gov.statuses || {}) as Record<string, number>).map(([k, v]) => (
          <Tag key={k} tone={k === 'vigente' ? 'success' : 'neutral'}>{`${k}: ${v}`}</Tag>
        ))}
      </div>
      {Object.keys(FLAG_LABELS).map((kind) =>
        flagged[kind] ? (
          <Items
            key={kind}
            title={FLAG_LABELS[kind]}
            count={flagged[kind].count}
            items={flagged[kind].items}
            line={(i: any) => note(i, `${i.status}${i.reason ? ` · ${i.reason}` : ''}`)}
          />
        ) : null,
      )}
      <Items
        title={`Rebajadas por antigüedad (${gov.aged_floor_count || 0} en el suelo ×0,4)`}
        count={gov.aged_count}
        items={gov.aged}
        line={(i: any) => note(i, `${i.volatility} · ${amount(i.days, 'día', 'días')} · ×${i.weight}`)}
      />
      <Items title="Con review_by vencido" count={gov.review_due_count} items={gov.review_due} line={(i: any) => note(i, `review_by ${i.review_by}`)} />
      <Items title="Escritas por IA sin revisar (ai-generated)" count={gov.ai_generated_count} items={gov.ai_generated} line={(i: any) => note(i, i.status)} />
      <div style={S.muted}>
        {queue.file && queue.file.exists
          ? `Cola de revisión: ${queue.pending} pendientes; _cola_revision.md del ${queue.file.date || '?'} con ${queue.file.count == null ? '?' : queue.file.count}${queue.up_to_date ? ' (al día)' : ' (desactualizada: «queue» la reescribe)'}`
          : `Cola de revisión: ${queue.pending || 0} pendientes; sin _cola_revision.md («queue» la escribe).`}
      </div>
    </div>
  )

  const sessionsBody = (
    <div>
      <div style={S.muted}>
        {`${sessions.notes === undefined ? 'Sin índice' : `${amount(sessions.notes, 'nota de sesión', 'notas de sesión')} (${sessions.threads || 0} de chats unificados)`} · ${amount(sessions.hub_sessions || 0, 'chat', 'chats')} en el hub · última sincronización ${when(sessions.last_sync)}`}
      </div>
      <div style={S.row}>
        {(sessions.by_age || []).map((b: any) => (
          <Tag key={b.label}>{`${b.label}: ${b.count}`}</Tag>
        ))}
      </div>
      {sessions.flagged ? <div style={S.muted}>{`${amount(sessions.flagged, 'nota de sesión marcada', 'notas de sesión marcadas')} para revisión.`}</div> : null}
      <Items
        title="Chats sin nota en el vault (la escribe la sincronización)"
        count={sessions.missing_notes_count}
        items={sessions.missing_notes}
        line={(sid: any) => <span style={S.mono}>{sid}</span>}
      />
    </div>
  )

  const cov = (report && report.coverage) || {}
  const statuses = (gov && gov.statuses) || {}
  const reviewCount = (gov && (gov.flagged_count || 0)) + (queue.pending || 0)
  const checked = report ? `comprobado ${ago(report.generated_at)}` : 'código sin comprobar'
  return (
    <div>
      <div className="ckp-hero" style={cssLevel(LEVEL_COLORS[overall])}>
        <span className="ckp-hero-icon">
          <LevelIcon level={overall} size={24} />
        </span>
        <div style={{ flex: 1, minWidth: 0 }}>
          <div className="ckp-hero-title">{OVERALL[overall][0]}</div>
          <div className="ckp-hero-sub">{`${OVERALL[overall][1]} ${okCount} de 4 áreas al día · ${checked} · calculado en ${data.seconds}s`}</div>
        </div>
        <Button size="md" onClick={() => onAction('reload')} title="Volver a calcular el estado">
          <RefreshIcon />
          Actualizar
        </Button>
      </div>
      {jobLine}
      <section className="ckp-group" style={{ marginTop: 24 }}>
        <h3 className="ckp-group-title">Qué hacer ahora</h3>
        {steps.length ? (
          <ul className="ckp-steps">
            {steps.map((s, i) => (
              <li key={`${s.kind}-${i}`}>
                <div className="ckp-row">
                  <span className="ckp-step-icon" style={cssLevel(LEVEL_COLORS[s.level])}>
                    <LevelIcon level={s.level} size={16} />
                  </span>
                  <span className="ckp-card-main">
                    <span className="ckp-card-title">{s.label}</span>
                    <span className="ckp-card-desc" style={{ whiteSpace: 'normal' }}>
                      {s.why}
                    </span>
                  </span>
                  <span className="ckp-row-actions">
                    {act(s.kind, i === 0 ? 'Hacerlo' : 'Hacer', {
                      variant: i === 0 ? 'primary' : undefined,
                      disabled: s.disabled,
                      title: s.disabled ? LOCAL_ONLY : undefined,
                    })}
                  </span>
                </div>
              </li>
            ))}
          </ul>
        ) : (
          <p style={{ ...S.muted, margin: 0 }}>Nada pendiente: el contexto del proyecto está al día.</p>
        )}
      </section>
      <section className="ckp-group">
        <h3 className="ckp-group-title">Áreas</h3>
        <div className="ckp-grid">
          <Block
            title="Código frente a contexto"
            level={levels.code}
            metric={report ? `${cov.with_note || 0}/${cov.planned || 0}` : '—'}
            unit={report ? 'ficheros con nota' : 'sin comprobar'}
            actions={[
              act('check', 'Comprobar código'),
              act('scan', 'Actualizar notas (scan)'),
              act('drift', 'Marcar desfasadas (drift)', { disabled: !report }),
              ...((project.docs_paths || []).length ? [act('docs', 'Actualizar documentación (docs)')] : []),
              <div key="llm" style={{ flexBasis: '100%' }}>
                {llmOption}
              </div>,
            ]}
          >
            {codeBody}
          </Block>
          <Block
            title="Índice del motor"
            level={levels.index}
            metric={index.exists ? index.notes || 0 : '—'}
            unit={index.exists ? `notas indexadas de ${(data.vault || {}).notes || 0}` : 'sin índice'}
            actions={[
              act('reindex', 'Reindexar', {
                disabled: !local,
                title: local ? `Arranca el motor del proyecto (embeddings ${project.embeddings}), que indexa el vault y sale` : LOCAL_ONLY,
              }),
            ]}
          >
            {indexBody}
          </Block>
          <Block
            title="Edad y gobernanza"
            level={levels.gov}
            metric={gov ? statuses.vigente || 0 : '—'}
            unit={gov ? `vigentes · ${amount(reviewCount, 'por revisar', 'por revisar')}` : 'sin índice'}
            actions={[act('queue', 'Reescribir la cola (queue)')]}
          >
            {govBody}
          </Block>
          <Block
            title="Sesiones"
            level={levels.sessions}
            metric={sessions.notes === undefined ? '—' : sessions.notes || 0}
            unit={`notas de sesión · ${amount(sessions.hub_sessions || 0, 'chat', 'chats')} en el hub`}
            actions={[act('sync', 'Sincronizar chats')]}
          >
            {sessionsBody}
          </Block>
        </div>
      </section>
      {recent}
    </div>
  )
}

export function StatusTab({ project, notify, reloadProjects }: TabProps) {
  const pid = encodeURIComponent(project.project_id)
  const [data, setData] = useState<any>(null)
  const [error, setError] = useState('')
  const [job, setJob] = useState<any>(null)
  const [local, setLocal] = useState(false)
  const [open, setOpen] = useState<string | null>(null)
  const [history, setHistory] = useState<any[]>([])
  const [llm, setLlm] = useState(false)
  const [llmLocal, setLlmLocal] = useState(false)
  const [llmCloud, setLlmCloud] = useState(false)
  useEffect(() => {
    hubGet('/api/wizard/llm').then(
      (s) => {
        setLlmLocal(!!s.local)
        setLlmCloud(!!s.cloud)
      },
      () => {},
    )
  }, [])
  const current = useRef(pid)
  current.current = pid
  const llmRef = useRef(false)
  llmRef.current = llm
  // Runs of this project (the hub keeps the last ones while it runs): what changed the context and how it went.
  const loadHistory = useCallback(
    () =>
      hubGet(`/api/projects/${pid}`).then(
        (d) => {
          if (current.current === pid) setHistory((d.jobs || []).filter((j: any) => j.action !== 'status'))
        },
        () => {},
      ),
    [pid],
  )
  const load = useCallback(
    () =>
      hubGet(`/api/projects/${pid}/status`).then(
        (d) => {
          if (current.current === pid) {
            setError('')
            setData(d)
          }
          return d
        },
        (e) => {
          setError(e.message)
          return null
        },
      ),
    [pid],
  )
  const run = useCallback(
    async (kind: string, latest?: any) => {
      if (kind === 'reload') {
        await load()
        return
      }
      if (kind === 'sync') {
        try {
          const r = await hubPost(`/api/projects/${pid}/sessions/sync`)
          notify(`Chats sincronizados: ${r.session_ids.length} nuevos o actualizados`)
          reloadProjects()
        } catch (e) {
          notify((e as Error).message)
        }
        await load()
        return
      }
      let path = `/api/projects/${pid}/ingest`
      let body: Record<string, unknown> = { action: kind, llm: (kind === 'scan' || kind === 'docs') && llmRef.current && (!project.confidential || llmLocal) }
      if (body.llm && llmCloud) {
        if (!window.confirm('Documentar con IA envía el código y los documentos del proyecto a un modelo en la nube y puede gastar saldo. ¿Seguir?')) return
        body.confirm = true
      }
      if (kind === 'check') {
        path = `/api/projects/${pid}/status/code`
        body = {}
      }
      if (kind === 'reindex') {
        path = `/api/projects/${pid}/index`
        body = {}
        const info = latest || {}
        if ((info.project || {}).paid_embeddings) {
          const index = info.index || {}
          const n = index.exists ? (index.unindexed_count || 0) + (index.changed_count || 0) : (info.vault || {}).notes || 0
          if (!window.confirm(`Reindexar con embeddings «${info.project.embeddings}» envía al proveedor las notas nuevas o cambiadas (${n}) y puede gastar saldo. ¿Seguir?`))
            return
          body = { confirm: true }
        }
      }
      try {
        setJob(await hubPost(path, body))
        loadHistory()
      } catch (e) {
        notify((e as Error).message)
      }
    },
    [pid, llmLocal, llmCloud],
  )
  // When a job ends: refresh, and after a scan or a drift check the code again (what they changed).
  const finished = useCallback(
    (j: any) => {
      if (current.current !== pid) return
      if (j.status !== 'ok') notify(`${JOB_LABELS[j.action] || j.action} terminó con error`)
      load()
      loadHistory()
      if (INGEST_ACTIONS.includes(j.action)) reloadProjects()
      if (j.status === 'ok' && (j.action === 'scan' || j.action === 'drift')) run('check')
    },
    [pid],
  )
  useEffect(() => {
    setData(null)
    setJob(null)
    setOpen(null)
    setError('')
    setHistory([])
    loadHistory()
    hubGet('/info').then(
      (i) => setLocal(!!i.local),
      () => {},
    )
    load().then((d) => {
      if (!d || current.current !== pid) return
      if (d.running_job) setJob(d.running_job)
      else if ((d.vault || {}).exists && (d.code || {}).stale) run('check') // only reads: cheap enough to do on open
    })
  }, [pid])
  useEffect(() => {
    if (!job || job.status !== 'running') return undefined
    const t = setTimeout(
      () =>
        hubGet(`/api/jobs/${job.job_id}`).then(
          (j) => {
            setJob(j)
            if (j.status !== 'running') finished(j)
          },
          () => {},
        ),
      1000,
    )
    return () => clearTimeout(t)
  }, [job])
  if (open)
    return (
      <NoteView
        project={project}
        noteId={open}
        notify={notify}
        onBack={() => setOpen(null)}
        backLabel="Volver a Estado"
        vaultPath={((data || {}).vault || {}).path || project.vault_path}
        obsidian={((data || {}).vault || {}).obsidian}
        local={local}
      />
    )
  if (error && !data) return <p style={S.warn}>{error}</p>
  if (!data) return <p style={S.muted}>Comparando el vault con el índice del motor…</p>
  return (
    <StatusView
      data={data}
      local={local}
      job={job}
      notify={notify}
      onOpen={setOpen}
      onAction={(kind) => run(kind, data)}
      history={history}
      llm={llm}
      onLlm={setLlm}
      confidential={!!project.confidential}
      onShowJob={setJob}
      llmLocal={llmLocal}
    />
  )
}
