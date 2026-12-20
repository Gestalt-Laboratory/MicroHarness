// Port of the ck-web-panel tests (context-kernel/harness/tests/ck-web-panel.test.ts) that cover Estado, Vault,
// Ajustes, the project form, the ingest figures, the «Nuevo proyecto» wizard and «Abrir en Obsidian».
// Node environment without a DOM: components are rendered once with renderToStaticMarkup (effects don't run, no
// clicks), so interactions are checked through the pure helpers they use.
/* eslint-disable @typescript-eslint/no-explicit-any */
import React from 'react'
import { renderToStaticMarkup } from 'react-dom/server'
import { describe, expect, it } from 'vitest'
import { withConfidential } from '../ui'
import { obsidianLink } from '../shared'
import { StatusView, ingestFacts, nextSteps } from '../status'
import { commonPath, filterNotes, folderContents, noteGroup, noteName, sharedPrefix, vaultTree } from '../vault'
import { ProjectForm, SettingsTab, settingsChanges, settingsConsequences } from '../settings'
import { NewProject, bootstrapTasks, detectionSummary } from '../newProject'

const decode = (s: string) =>
  s
    .replace(/&quot;/g, '"')
    .replace(/&#x27;/g, "'")
    .replace(/&#39;/g, "'")
    .replace(/&lt;/g, '<')
    .replace(/&gt;/g, '>')
    .replace(/&amp;/g, '&')
const textOf = (html: string) => decode(html.replace(/<[^>]*>/g, ''))
const html = (el: React.ReactElement) => renderToStaticMarkup(el)

interface Btn {
  attrs: string
  label: string
  disabled: boolean
}
const buttons = (markup: string): Btn[] =>
  [...markup.matchAll(/<button([^>]*)>([\s\S]*?)<\/button>/g)].map((m) => ({ attrs: m[1], label: textOf(m[2]), disabled: /\sdisabled=""/.test(m[1]) }))
const byLabel = (markup: string, label: string) => buttons(markup).find((b) => b.label === label)
const optionsOf = (markup: string, name: string) => {
  const select = markup.match(new RegExp(`<select[^>]*name="${name}"[^>]*>([\\s\\S]*?)</select>`))
  return select ? [...select[1].matchAll(/<option([^>]*)value="([^"]*)"/g)].map((m) => m[2]) : undefined
}
const selectedOf = (markup: string, name: string) => {
  const select = markup.match(new RegExp(`<select[^>]*name="${name}"[^>]*>([\\s\\S]*?)</select>`))
  return select ? select[1].match(/<option[^>]*selected=""[^>]*value="([^"]*)"|<option[^>]*value="([^"]*)"[^>]*selected=""/)?.slice(1).find(Boolean) : undefined
}
const inputNamed = (markup: string, name: string) => markup.match(new RegExp(`<input[^>]*name="${name}"[^>]*/?>`))?.[0] || ''

describe('Estado', () => {
  const note = (id: string, extra: Record<string, unknown> = {}) => ({ id, title: id, file: `docs/${id}.md`, ...extra })
  const data: any = {
    seconds: 0.4,
    vault: {
      path: 'D:\\repos\\demo\\.context-kernel\\vault',
      exists: true,
      notes: 12,
      newest_change: '2026-12-11T10:00:00Z',
      obsidian: { installed: true, vault: 'D:\\repos\\demo\\.context-kernel\\vault' },
    },
    index: {
      exists: true,
      path: 'index.db',
      notes: 10,
      file_keys: true,
      last_write: '2026-12-11T09:00:00Z',
      embeddings: [{ model: 'local-hash-256', notes: 10 }],
      hierarchy_pending: false,
      unindexed_count: 1,
      unindexed: [{ file: 'docs/nueva.md' }],
      errors_count: 1,
      errors: [{ file: 'docs/rota.md', error: "frontmatter inválido: 'type' is a required property" }],
      changed_count: 1,
      changed: [note('cambiada')],
      touched_count: 2,
      removed_count: 0,
      removed: [],
      system_files: 1,
      foreign: false,
      in_sync: false,
    },
    governance: {
      statuses: { vigente: 8, revisar: 2 },
      flagged_count: 2,
      flagged: {
        drift: { count: 1, items: [note('code-b', { status: 'revisar', reason: 'drift:abc..HEAD (src/b.py)' })] },
        'mark-stale': { count: 1, items: [note('marcada', { status: 'revisar', reason: 'la API cambió' })] },
      },
      aged_count: 1,
      aged_floor_count: 1,
      aged: [note('vieja', { volatility: 'active', days: 90, weight: 0.4 })],
      review_due_count: 0,
      review_due: [],
      ai_generated_count: 0,
      ai_generated: [],
      queue: { pending: 2, file: { exists: true, date: '2026-12-01', count: 1 }, up_to_date: false, missing_in_file: 1, resolved_in_file: 0 },
    },
    sessions: {
      notes: 3,
      threads: 1,
      by_age: [{ label: 'menos de 7 días', count: 3 }],
      flagged: 0,
      newest: null,
      hub_sessions: 4,
      missing_notes_count: 1,
      missing_notes: ['cc-1'],
      last_sync: null,
    },
    code: {
      stale: false,
      head: 'abc1234def',
      report: {
        generated_at: '2026-12-11T10:30:00Z',
        repo: { name: 'demo', head: { commit: 'abc1234def', short: 'abc1234', branch: 'main', date: '2026-12-10T08:00:00Z' } },
        notes: { total: 9, l0: 6 },
        anchors: [{ commit: 'abc1234', notes: 9, known: true, behind: 1, changed_files: 1 }],
        drift: {
          pending_count: 1,
          pending: [{ id: 'code-a', file: 'analisis-codigo/demo/code-a.md', reason: 'drift:abc1234..HEAD (src/a.py)', status: 'vigente' }],
          already_flagged_count: 1,
          unknown_commits: [],
          unknown_commit_notes: 0,
          nested_repos: [],
          nested_repo_notes: 0,
        },
        working_tree: { changed_files: 1, untracked_files: 1, changed_with_note_count: 0, changed_with_note: [] },
        coverage: { planned: 7, with_note: 6, without_note_count: 1, without_note: [{ path: 'src/c.py', untracked: true }], not_planned_count: 0, not_planned: [] },
        last: { scan: { at: '2026-12-10T09:00:00Z' }, drift: null },
      },
    },
    project: { project_id: 'demo', embeddings: 'hash', confidential: false, paid_embeddings: false },
  }
  const props = { data, job: null, notify: () => {}, onOpen: () => {}, onAction: () => {} }
  const view = (extra: Record<string, unknown>) => html(<StatusView {...props} local {...(extra as any)} />)

  it('la pestaña Estado resume con un semáforo código, índice, gobernanza y sesiones, y ofrece las acciones', () => {
    const tree = view({ local: true })
    const text = textOf(tree)
    const levels = Object.fromEntries(
      [...tree.matchAll(/data-ck-block="([^"]*)"[\s\S]*?data-ck-level="([^"]*)"/g)].map((m) => [decode(m[1]), m[2]]),
    )
    expect(levels).toEqual({ 'Código frente a contexto': 'bad', 'Índice del motor': 'bad', 'Edad y gobernanza': 'warn', Sesiones: 'warn' })
    expect(text).toMatch(/El contexto no refleja el proyecto/)
    expect(text).toMatch(/1 nota desfasada por cambios de código · 1 fichero sin nota/)
    expect(text).toMatch(/Notas que drift marcaría \(su código cambió\): 1/)
    expect(text).toMatch(/src\/c\.py · sin seguimiento en git/)
    expect(text).toMatch(/1 commit por detrás de HEAD, 1 fichero cambiado/)
    expect(text).toMatch(/1 nota con errores de frontmatter · 2 cambios sin indexar/)
    expect(text).toMatch(/'type' is a required property/)
    expect(text).toMatch(/Rebajadas por antigüedad \(1 en el suelo ×0,4\): 1/)
    expect(text).toMatch(/Marcadas por un agente \(mark_stale\): 1/)
    expect(text).toMatch(/desactualizada: «queue» la reescribe/)
    expect(text).toMatch(/2 marcadas para revisión · 1 rebajada por antigüedad · 2 en la cola de revisión · _cola_revision.md desactualizada/)
    expect(text).toMatch(/Chats sin nota en el vault/)

    // Each note links to Obsidian (only from this machine) with its absolute path, Windows separators kept.
    const links = [...tree.matchAll(/<a[^>]*href="([^"]*)"/g)].map((m) => decode(m[1]))
    expect(links).toContain(`obsidian://open?path=${encodeURIComponent('D:\\repos\\demo\\.context-kernel\\vault\\analisis-codigo\\demo\\code-a.md')}`)
    for (const label of ['Comprobar código', 'Actualizar notas (scan)', 'Marcar desfasadas (drift)', 'Reindexar', 'Reescribir la cola (queue)', 'Sincronizar chats'])
      expect(byLabel(tree, label), label).toBeTruthy()
  })

  it('en remoto no enlaza a Obsidian ni reindexa, y una ejecución en curso desactiva las acciones', () => {
    const remote = view({ local: false })
    expect(remote).not.toMatch(/<a\s/)
    expect(byLabel(remote, 'Reindexar')!.disabled).toBe(true)
    expect(byLabel(remote, 'Reindexar')!.attrs).toMatch(/Sólo con MicroHarness abierto en este equipo/)
    const busy = view({ local: true, job: { action: 'status', status: 'running', output: '' } })
    expect(byLabel(busy, 'Actualizar notas (scan)')!.disabled).toBe(true)
    expect(textOf(busy)).toMatch(/Comprobación del código: en curso/)
  })

  it('sin comprobar el código, sólo el código queda en gris; sin vault, sólo «scan»', () => {
    const clean = view({
      local: true,
      data: {
        ...data,
        code: { stale: true, report: null },
        index: { ...data.index, unindexed_count: 0, errors_count: 0, changed_count: 0, in_sync: true },
        governance: { ...data.governance, flagged_count: 0, flagged: {}, aged_count: 0, queue: { pending: 0, file: { exists: true, count: 0 }, up_to_date: true } },
        sessions: { ...data.sessions, missing_notes_count: 0 },
      },
    })
    expect(textOf(clean)).toMatch(/Falta comprobar el código/)
    expect(textOf(clean)).toMatch(/al día con el vault \(10 notas\)/)

    const empty = view({ local: true, data: { vault: { exists: false } } })
    expect(buttons(empty).map((b) => b.label)).toEqual(['Generar notas (scan)'])
  })

  it('«Qué hacer ahora»: lo más urgente primero, cada paso con su porqué; reindexar sólo desde este equipo', () => {
    expect(nextSteps(data, true).map((s) => s.kind)).toEqual(['drift', 'scan', 'reindex', 'queue', 'sync'])
    expect(nextSteps(data, true)[0].why).toMatch(/1 nota describe código que ha cambiado/)
    expect(nextSteps(data, false).find((s) => s.kind === 'reindex')!.disabled).toBe(true)
    expect(nextSteps({ ...data, code: { stale: true, report: null } }, true)[0].kind).toBe('check')
    const quiet = {
      ...data,
      code: { ...data.code, report: { ...data.code.report, drift: { pending_count: 0 }, coverage: { planned: 7, with_note: 7 } } },
      index: { exists: true, notes: 10 },
      governance: { queue: { pending: 0 } },
      sessions: { notes: 3, missing_notes_count: 0 },
    }
    expect(nextSteps(quiet, true)).toEqual([])
  })
})

describe('Proyecto: formulario y Ajustes', () => {
  it('el formulario de proyecto tiene «Confidencial (NDA)», que limita los embeddings a hash o local', () => {
    const plain = html(<ProjectForm submitLabel="Crear proyecto" onSubmit={async () => {}} />)
    expect(optionsOf(plain, 'embeddings')).toEqual(['auto', 'gemini', 'openrouter', 'openai', 'local', 'hash'])
    const box = inputNamed(plain, 'confidential')
    expect(box).toMatch(/type="checkbox"/)
    expect(box).not.toMatch(/checked=""/)
    expect(textOf(plain)).toMatch(/Confidencial \(NDA\)/)
    expect(textOf(plain)).toMatch(/Puerto del motor HTTP para ChatGPT/)

    // Editing a confidential project: only hash/local, and an «auto» left over becomes hash; no ChatGPT fields.
    const nda = html(<ProjectForm initial={{ name: 'NDA', confidential: true, embeddings: 'auto' }} submitLabel="Guardar" onSubmit={async () => {}} />)
    expect(optionsOf(nda, 'embeddings')).toEqual(['hash', 'local'])
    expect(selectedOf(nda, 'embeddings')).toBe('hash')
    expect(inputNamed(nda, 'confidential')).toMatch(/checked=""/)
    expect(textOf(nda)).not.toMatch(/ChatGPT|túnel/)
    expect(withConfidential({ embeddings: 'openrouter' }, true)).toEqual({ embeddings: 'hash', confidential: true })
    expect(withConfidential({ embeddings: 'local' }, true)).toEqual({ embeddings: 'local', confidential: true })
    expect(withConfidential({ embeddings: 'hash' }, false)).toEqual({ embeddings: 'hash', confidential: false })
  })

  it('Ajustes lista los cambios sin guardar y avisa de sus consecuencias antes de guardar', () => {
    const saved = {
      name: 'Demo',
      description: '',
      repo_path: '/r',
      vault_path: '/r/v',
      index_db_path: '',
      domain: 'demo',
      embeddings: 'hash',
      http_port: '',
      public_host: '',
      confidential: false,
    }
    expect(settingsChanges(saved, { ...saved })).toEqual([])
    expect(settingsChanges(saved, { ...saved, name: ' Demo ' })).toEqual([]) // only whitespace: nothing to save
    expect(settingsChanges(saved, { ...saved, embeddings: 'openrouter', confidential: true })).toEqual([
      ['embeddings', 'hash', 'openrouter'],
      ['confidential', 'no', 'sí'],
    ])

    const paid = settingsConsequences(saved, { ...saved, embeddings: 'openrouter' })
    expect(paid.length).toBe(1)
    expect(paid[0].tone).toBe('warning')
    expect(paid[0].text).toMatch(/reindexar.*coste/)
    expect(settingsConsequences(saved, { ...saved, embeddings: 'local' })[0].text).toMatch(/^Cambiar los embeddings obliga a reindexar \(Estado → Reindexar\)\./)
    expect(settingsConsequences(saved, { ...saved, confidential: true })[0].text).toMatch(/se desconectan Claude Code, Codex y Kimi Code/)
    const off = settingsConsequences({ ...saved, confidential: true }, { ...saved, confidential: false })
    expect(off[0].tone).toBe('danger')
    expect(off[0].text).toMatch(/MicroHarness/)
    expect(
      settingsConsequences(saved, { ...saved, repo_path: '/otro' })
        .map((c) => c.text)
        .join(' '),
    ).toMatch(/no mueve ningún fichero.*lista de chats cambia/)
    const train = { ...saved, data_use: 'prohibido' }
    expect(settingsChanges(train, { ...train, data_use: 'entrenamiento' })).toEqual([['data_use', 'prohibido', 'entrenamiento']])
    expect(settingsConsequences(train, { ...train, data_use: 'entrenamiento' })[0].text).toMatch(/evaluar y entrenar modelos/)
    expect(settingsConsequences(train, { ...train, data_use: 'evaluacion' })[0].text).toMatch(/para evaluar modelos/)
    expect(settingsConsequences({ ...train, data_use: 'evaluacion' }, train)).toEqual([])

    // Nothing changed yet: no save bar.
    const tab = html(
      <SettingsTab
        project={{ project_id: 'demo', session_count: 0, ...saved, vault_exists: true, vault_notes: 3 }}
        notify={() => {}}
        reloadProjects={() => {}}
        onDeleted={() => {}}
      />,
    )
    expect(tab).not.toMatch(/ckp-savebar/)
    expect(textOf(tab)).toMatch(/3 notas/)
    expect(textOf(tab)).toMatch(/Sin red ni coste/)
    expect(textOf(tab)).not.toMatch(/dsh/)
    expect(textOf(tab)).toMatch(/Uso de los datos.*Prohibido.*no salen en ningún dataset/)
    const nda = html(
      <SettingsTab
        project={{ project_id: 'demo', session_count: 0, ...saved, confidential: true, data_use: 'entrenamiento' }}
        notify={() => {}}
        reloadProjects={() => {}}
        onDeleted={() => {}}
      />,
    )
    expect(textOf(nda)).toMatch(/Uso de los datos \(confidencial: prohibido\)/)
  })
})

describe('Vault', () => {
  it('el explorador del vault agrupa por carpetas, filtra por carpeta, tipo o búsqueda y acorta los nombres de código', () => {
    const notes = [
      { id: 'moc-demo', title: 'Mapa L2: demo', type: 'moc', rel_path: 'arquitectura/moc-demo.md', summary: 'Mapa general', review_reasons: [] },
      {
        id: 'l1-pagos',
        title: 'Proyecto L1: Pagos',
        type: 'doc-tecnica',
        rel_path: 'arquitectura/l1-pagos.md',
        summary: 'Módulo de cobros',
        review_reasons: ['estado `revisar`'],
      },
      { id: 'code-a', title: 'Código: src/Pagos/Cobro.cs', type: 'analisis-codigo', rel_path: 'analisis-codigo/demo/pagos/code-a.md', summary: 'class Cobro', review_reasons: [] },
      { id: 'code-b', title: 'Código: src/Web/Api.cs', type: 'analisis-codigo', rel_path: 'analisis-codigo/demo/web/code-b.md', summary: 'class Api', review_reasons: [] },
    ]
    const tree = vaultTree(notes)
    expect(tree.count).toBe(4)
    expect([...tree.children.keys()].sort()).toEqual(['analisis-codigo', 'arquitectura'])
    const demo = tree.children.get('analisis-codigo')!.children.get('demo')!
    expect([demo.path, demo.count, [...demo.children.keys()].sort()]).toEqual(['analisis-codigo/demo', 2, ['pagos', 'web']])

    const ids = (opts: Record<string, string>) => filterNotes(notes, opts).map((n) => n.id)
    expect(ids({})).toEqual(['moc-demo', 'l1-pagos', 'code-a', 'code-b'])
    expect(ids({ folder: 'analisis-codigo/demo/pagos' })).toEqual(['code-a'])
    expect(ids({ folder: 'analisis' })).toEqual([]) // a prefix of a folder name is not that folder
    expect(ids({ kind: 'analisis-codigo' })).toEqual(['code-a', 'code-b'])
    expect(ids({ kind: 'review' })).toEqual(['l1-pagos'])
    expect(ids({ query: 'COBRO' })).toEqual(['l1-pagos', 'code-a']) // summary «cobros» and title «Cobro.cs», accents and case folded
    expect(ids({ query: 'pagos cobro', kind: 'analisis-codigo' })).toEqual(['code-a'])

    expect(noteName(notes[2])).toEqual({ name: 'Cobro.cs', where: 'src/Pagos' })
    expect(noteName(notes[0])).toEqual({ name: 'Mapa L2: demo', where: '' })
  })

  it('el vault se recorre carpeta a carpeta, con las notas agrupadas y los prefijos comunes recortados', () => {
    const notes = [
      { id: 'moc', title: 'Mapa L2: demo', type: 'moc', rel_path: 'arquitectura/moc.md' },
      { id: 'l1-a', title: 'Proyecto L1: demo/A', type: 'doc-tecnica', rel_path: 'arquitectura/l1-a.md' },
      { id: 'api-a', title: 'API: demo/A', type: 'doc-tecnica', rel_path: 'arquitectura/api-a.md' },
      { id: 'c1', title: 'Código: PLATFORM/Core/Domain/Cart/Model/Cart.cs', type: 'analisis-codigo', rel_path: 'analisis-codigo/demo/virto-domain/c1.md' },
      { id: 'c2', title: 'Código: PLATFORM/Core/Domain/Cart/Model/Line.cs', type: 'analisis-codigo', rel_path: 'analisis-codigo/demo/virto-domain/c2.md' },
      { id: 'c3', title: 'Código: PLATFORM/Core/Domain/Catalog/Item.cs', type: 'analisis-codigo', rel_path: 'analisis-codigo/demo/virto-domain/c3.md' },
      { id: 'c4', title: 'Código: src/Web.cs', type: 'analisis-codigo', rel_path: 'analisis-codigo/demo/virto-web/c4.md' },
      { id: 'c5', title: 'Código: src/Client.cs', type: 'analisis-codigo', rel_path: 'analisis-codigo/demo/virto-client/c5.md' },
      { id: 'c6', title: 'Código: src/Swagger.cs', type: 'analisis-codigo', rel_path: 'analisis-codigo/demo/swagger/c6.md' },
    ]
    const root = folderContents(notes, '')
    expect(root.subfolders.map((f) => [f.path, f.count])).toEqual([
      ['analisis-codigo', 6],
      ['arquitectura', 3],
    ])
    expect(root.here.length).toBe(0)
    // Siblings mostly named «virto-…»: shown without it, the full name kept in `name`.
    const demo = folderContents(notes, 'analisis-codigo/demo')
    expect(demo.subfolders.map((f) => f.label)).toEqual(['swagger', 'client', 'domain', 'web'])
    expect(demo.subfolders.map((f) => f.name)).toEqual(['swagger', 'virto-client', 'virto-domain', 'virto-web'])
    expect(folderContents(notes, 'arquitectura').here.map((n) => n.id)).toEqual(['moc', 'l1-a', 'api-a'])

    // Inside a folder: code notes by their source folder, the rest by their kind.
    expect(notes.slice(0, 4).map(noteGroup)).toEqual(['Mapa L2', 'Proyecto L1', 'API', 'PLATFORM/Core/Domain/Cart/Model'])
    expect(commonPath(['PLATFORM/Core/Domain/Cart/Model', 'PLATFORM/Core/Domain/Catalog'])).toBe('PLATFORM/Core/Domain')
    expect(commonPath(['src', 'PLATFORM/Core'])).toBe('')
    expect(commonPath(['a/b', 'a/b'])).toBe('a') // never the whole path: a group keeps a name
    expect(sharedPrefix(['virto-a', 'virto-b', 'virto-c', 'other'])).toBe('virto-')
    expect(sharedPrefix(['vc-a', 'vc-b', 'vc-c'])).toBe('') // a two-letter prefix says little: kept
    expect(sharedPrefix(['virto-a', 'virto-b', 'xyz-c', 'xyz-d', 'zzz-e'])).toBe('') // shared by fewer than three
  })
})

describe('Ingesta', () => {
  it('la ingesta resume en cifras lo que imprime ck-ingest al terminar', () => {
    const scan = [
      'C#: 49 proyectos | 2012 ficheros analizados',
      'L0: 1969 notas escritas de 1969 | L1/L2: 117 escritas | Curadas sin tocar: 2 | Ya no se ingieren (marcadas revisar): 0 | Cola: _cola_revision.md',
      'Tiempo: análisis 1.4 s | L0 0.6 s | L1/L2 y cola 0.1 s | total 2.0 s',
    ].join('\n')
    expect(ingestFacts('scan', scan)).toEqual([
      ['1969', 'notas de código escritas de 1969'],
      ['117', 'resúmenes y mapas escritos'], // es-ES: no thousands dot under 10 000
      ['2', 'revisadas a mano, sin tocar'],
      ['2,0 s', 'en total'],
    ])
    expect(ingestFacts('drift', 'Marcadas para revisión: 3 -> [a, b, c] | Cola: _cola_revision.md')).toEqual([['3', 'notas marcadas para revisión']])
    expect(ingestFacts('queue', 'Cola generada en /v/_cola_revision.md')).toEqual([['✓', '_cola_revision.md escrita']])
    expect(ingestFacts('scan', 'Traceback (most recent call last):')).toEqual([])
  })
})

describe('Nuevo proyecto', () => {
  it('asistente «Nuevo proyecto»: lo detectado en frases y los pasos de «Generar»', () => {
    const report = {
      vcs: { kind: 'none', revision: null },
      code: { files: 76, by_language: { csharp: 63, python: 13 } },
      dotnet: { projects: 9, solutions: ['a.sln', 'b.sln'] },
      docs: { convertible: 3, folders: [{ path: 'docs', documents: 3 }], unsupported: ['viejo.doc'] },
      existing: { standards: false, openspec: false, vault: false },
      registered: [{ name: 'Otro', confidential: true, same: false }],
    }
    const lines = detectionSummary(report).map((l) => `${l.tone}: ${l.text}`)
    expect(lines[0]).toMatch(/^warning: Sin control de versiones/)
    expect(lines.some((l) => /76 ficheros \(63 C#, 13 Python\)/.test(l))).toBe(true)
    expect(lines.some((l) => /9 proyectos en 2 soluciones/.test(l))).toBe(true)
    expect(lines.some((l) => /^warning: 1 documentos \.doc/.test(l))).toBe(true)
    expect(lines.some((l) => /^warning: Se solapa con el proyecto «Otro» \(NDA\)/.test(l))).toBe(true)
    expect(detectionSummary({ ...report, vcs: { kind: 'tfvc', revision: 'C42' }, registered: [{ name: 'Ya', same: true }] })[0].text).toMatch(
      /TFS \/ Azure DevOps \(TFVC\) \(revisión C42\)/,
    )
    expect(detectionSummary({ ...report, registered: [{ name: 'Ya', same: true }] }).some((l) => l.tone === 'danger')).toBe(true)
    expect(
      detectionSummary({ ...report, network_fs: 'cifs' }).some(
        (l) => l.tone === 'warning' && /unidad de red \(cifs\): el índice se guardará en este equipo/.test(l.text),
      ),
    ).toBe(true)
    expect(detectionSummary(report).some((l) => /unidad de red/.test(l.text))).toBe(false)

    expect(bootstrapTasks({ report, docs: ['/r/docs'], standards: true }).map((t) => t.key)).toEqual(['create', 'scan', 'docs', 'standards', 'index'])
    expect(bootstrapTasks({ report: { ...report, code: { files: 0 } }, docs: [], standards: false }).map((t) => t.key)).toEqual(['create', 'index'])
  })

  it('el asistente empieza en «Carpeta», con los cinco pasos', () => {
    const page = html(<NewProject notify={() => {}} onCreated={() => {}} onCancel={() => {}} />)
    const text = textOf(page)
    expect(text).toMatch(/1\. Carpeta2\. Detectado3\. Proyecto4\. Documentación5\. Generar/)
    expect(text).toMatch(/Elige la carpeta del proyecto/)
  })
})

describe('Obsidian', () => {
  it('«Abrir en Obsidian» sólo enlaza si Obsidian tiene el vault registrado; si no, explica cómo abrirlo', () => {
    const abs = '/v/arquitectura/n.md'
    const ok = obsidianLink({ abs, obsidian: { installed: true, vault: '/v' }, vaultPath: '/v', label: 'Obsidian' }) as React.ReactElement<any>
    expect(ok.type).toBe('a')
    expect(ok.props.href).toBe(`obsidian://open?path=${encodeURIComponent(abs)}`)
    const missing = obsidianLink({ abs, obsidian: { installed: true, vault: null }, vaultPath: '/v', label: 'Obsidian' }) as React.ReactElement<any>
    expect(missing.type).toBe('button')
    expect(missing.props.title).toMatch(/Abrir carpeta como vault/)
    const none = obsidianLink({ abs, obsidian: { installed: false, vault: null }, vaultPath: '/v', label: 'Obsidian' }) as React.ReactElement<any>
    expect(none.props.title).toMatch(/No encuentro Obsidian/)
    expect(obsidianLink({ abs: '', obsidian: { installed: true, vault: '/v' }, label: 'Obsidian' })).toBeNull()
  })
})
