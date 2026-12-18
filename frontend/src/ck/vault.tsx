// Pestaña «Vault»: explorador por carpetas y tipos, con búsqueda y notas enlazadas. Port de
// `ck-web-panel/lib/client.js` (VaultTab, NoteView y sus funciones puras).
/* eslint-disable @typescript-eslint/no-explicit-any */
import React, { useCallback, useEffect, useState } from 'react'
import { CkProject, TabProps, copyText, hubGet } from './api'
import { Button, Chevron, FolderIcon, RefreshIcon, S, SearchBox, T, Tag, foldText } from './ui'
import { NoteIcon, ObsidianInfo, obsidianLink, typeLabel } from './shared'

export const dirOf = (rel?: string | null): string => {
  const s = String(rel || '')
  const i = s.lastIndexOf('/')
  return i < 0 ? '' : s.slice(0, i)
}

/** El nombre que se ve de una nota: de las de código, sólo el fichero («Código: src/a/b.cs» → «b.cs»). */
export function noteName(n: any): { name: string; where: string } {
  const title = String(n.title || n.id)
  const m = title.match(/^C[oó]digo:\s*(.+)$/)
  if (m) {
    const parts = m[1].split('/')
    const name = parts.pop() as string
    return { name, where: parts.join('/') }
  }
  return { name: title, where: '' }
}

export interface VaultTreeNode {
  name: string
  path: string
  count: number
  children: Map<string, VaultTreeNode>
}

/** Árbol de carpetas del vault: `{ name, path, count, children }`, cada carpeta con las notas que hay debajo. */
export function vaultTree(notes: any[]): VaultTreeNode {
  const root: VaultTreeNode = { name: '', path: '', count: 0, children: new Map() }
  for (const n of notes) {
    root.count += 1
    let node = root
    for (const part of dirOf(n.rel_path).split('/').filter(Boolean)) {
      const path = node.path ? `${node.path}/${part}` : part
      if (!node.children.has(part)) node.children.set(part, { name: part, path, count: 0, children: new Map() })
      node = node.children.get(part) as VaultTreeNode
      node.count += 1
    }
  }
  return root
}

/** Las notas que se ven: las de la carpeta y el tipo elegidos que contienen todas las palabras de la búsqueda. */
export function filterNotes(notes: any[], { folder = '', kind = '', query = '' }: { folder?: string; kind?: string; query?: string } = {}): any[] {
  const words = foldText(query).split(/\s+/).filter(Boolean)
  return notes.filter((n) => {
    if (folder && !String(n.rel_path).startsWith(`${folder}/`)) return false
    if (kind === 'review' && !(n.review_reasons || []).length) return false
    if (kind && kind !== 'review' && n.type !== kind) return false
    if (!words.length) return true
    const text = foldText(`${n.title} ${n.id} ${n.summary} ${n.rel_path} ${(n.tags || []).join(' ')}`)
    return words.every((w) => text.includes(w))
  })
}

/** Grupo de una nota dentro de su carpeta: las de código, la carpeta de su fichero fuente; las demás, su clase
 * («Proyecto L1: x» → «Proyecto L1»), o su tipo. */
export function noteGroup(n: any): string {
  const { where } = noteName(n)
  if (where) return where
  const title = String(n.title || '')
  const i = title.indexOf(':')
  if (i > 0 && i < 40) return title.slice(0, i)
  return typeLabel(n.type)
}

/** `[[clave, notas]]` ordenado por clave, con `key(nota)` como clave. */
export function groupBy<N>(notes: N[], key: (n: N) => string): Array<[string, N[]]> {
  const groups = new Map<string, N[]>()
  for (const n of notes) {
    const k = key(n)
    if (!groups.has(k)) groups.set(k, [])
    ;(groups.get(k) as N[]).push(n)
  }
  return [...groups.entries()].sort((a, b) => a[0].localeCompare(b[0]))
}

/** Las carpetas que comparten todas las rutas (`a/b/c` y `a/b/d` → `a/b`); "" si no comparten ninguna. */
export function commonPath(paths: string[]): string {
  const split = paths.map((p) => String(p).split('/'))
  if (split.some((s) => s.length < 2)) return ''
  const out: string[] = []
  for (let i = 0; i < split[0].length - 1; i++) {
    const part = split[0][i]
    if (split.every((s) => s[i] === part && s.length > i + 1)) out.push(part)
    else break
  }
  return out.join('/')
}

/** El primer tramo («virtocommerce-») que comparten al menos 3 nombres y la mitad de ellos; "" si no lo hay. */
export function sharedPrefix(names: string[]): string {
  const counts = new Map<string, number>()
  for (const name of names) {
    const i = name.indexOf('-')
    if (i > 2) counts.set(name.slice(0, i + 1), (counts.get(name.slice(0, i + 1)) || 0) + 1)
  }
  let best = ''
  let n = 0
  for (const [prefix, count] of counts)
    if (count > n) {
      best = prefix
      n = count
    }
  return n >= 3 && n * 2 >= names.length ? best : ''
}

export interface FolderEntry {
  name: string
  label: string
  path: string
  count: number
}

/** La carpeta que se ve: sus subcarpetas (con las notas que hay debajo de cada una) y las notas que tiene ella. */
export function folderContents(notes: any[], folder: string): { subfolders: FolderEntry[]; here: any[] } {
  const prefix = folder ? `${folder}/` : ''
  const subfolders = new Map<string, number>()
  const here: any[] = []
  for (const n of notes) {
    const rel = String(n.rel_path || '')
    if (!rel.startsWith(prefix)) continue
    const rest = rel.slice(prefix.length)
    const slash = rest.indexOf('/')
    if (slash < 0) here.push(n)
    else {
      const name = rest.slice(0, slash)
      subfolders.set(name, (subfolders.get(name) || 0) + 1)
    }
  }
  const list: FolderEntry[] = [...subfolders.entries()]
    .sort((a, b) => a[0].localeCompare(b[0]))
    .map(([name, count]) => ({ name, label: name, path: prefix + name, count }))
  // Hermanas que empiezan igual («virtocommerce-catalogmodule-web», «virtocommerce-cartmodule-data»…): se ve lo que
  // las distingue, y el nombre entero queda en el título.
  const shared = sharedPrefix(list.map((f) => f.name))
  if (shared) for (const f of list) if (f.name.startsWith(shared) && f.name.length > shared.length) f.label = f.name.slice(shared.length)
  return { subfolders: list, here }
}

function FolderNode({
  node,
  depth,
  folder,
  onPick,
  expanded,
  toggle,
}: {
  node: VaultTreeNode
  depth: number
  folder: string
  onPick: (path: string) => void
  expanded: Set<string>
  toggle: (path: string) => void
}) {
  const kids = [...node.children.values()].sort((a, b) => a.name.localeCompare(b.name))
  const open = expanded.has(node.path)
  return (
    <li>
      <button
        type="button"
        className="ckp-nav-item"
        aria-current={folder === node.path}
        title={node.path}
        style={{ paddingLeft: 8 + depth * 14 }}
        onClick={() => {
          onPick(node.path)
          if (kids.length && !open) toggle(node.path)
        }}
      >
        <span
          className="ckp-twisty"
          onClick={(e) => {
            if (kids.length) {
              e.stopPropagation()
              toggle(node.path)
            }
          }}
        >
          {kids.length ? (open ? '▾' : '▸') : ''}
        </span>
        <span className="ckp-name">{node.name}</span>
        <span className="ckp-count">{node.count}</span>
      </button>
      {open && kids.length ? (
        <ul style={{ listStyle: 'none', margin: 0, padding: 0 }}>
          {kids.map((k) => (
            <FolderNode key={k.path} node={k} depth={depth + 1} folder={folder} onPick={onPick} expanded={expanded} toggle={toggle} />
          ))}
        </ul>
      ) : null}
    </li>
  )
}

export interface NoteViewProps {
  project: CkProject
  noteId: string
  onBack: () => void
  backLabel?: string
  notes?: any[]
  onOpen?: (id: string) => void
  vaultPath?: string
  local?: boolean
  notify?: (t: string) => void
  obsidian?: ObsidianInfo | null
}

export function NoteView({ project, noteId, onBack, backLabel, notes, onOpen, vaultPath, local, notify, obsidian }: NoteViewProps) {
  const [note, setNote] = useState<any>(null)
  const [err, setErr] = useState('')
  useEffect(() => {
    setNote(null)
    setErr('')
    hubGet(`/api/projects/${encodeURIComponent(project.project_id)}/vault/note/${encodeURIComponent(noteId)}`).then(setNote, (e) => setErr(e.message))
  }, [noteId])
  const back = (
    <Button variant="ghost" onClick={onBack}>
      <Chevron left />
      {backLabel || 'Volver a la lista'}
    </Button>
  )
  if (err)
    return (
      <div>
        {back}
        <p style={S.warn}>{err}</p>
      </div>
    )
  if (!note)
    return (
      <div>
        {back}
        <p style={S.muted}>Cargando nota…</p>
      </div>
    )
  const all = notes || []
  const byKey = new Map<string, any>()
  for (const n of all) {
    byKey.set(n.id, n)
    byKey.set(String(n.rel_path).split('/').pop()!.replace(/\.md$/, ''), n)
  }
  const links = ((note.wikilinks || []) as string[]).map((target) => ({ target, note: byKey.get(target) }))
  const backlinks = all.filter((n) => n.id !== note.id && (n.wikilinks || []).includes(note.id))
  const sep = String(vaultPath || '').includes('\\') ? '\\' : '/'
  const abs = vaultPath && note.rel_path ? `${String(vaultPath).replace(/[\\/]+$/, '')}${sep}${note.rel_path.split('/').join(sep)}` : ''
  const { name } = noteName(note)
  const linkButton = (n: any, label: string | null, key: string) =>
    n ? (
      <button key={key} type="button" className="ckp-link" title={n.rel_path} onClick={() => onOpen && onOpen(n.id)}>
        {label || noteName(n).name}
      </button>
    ) : (
      <span key={key} className="ckp-link" data-missing title="No hay ninguna nota con ese id en el vault">
        {label}
      </span>
    )
  return (
    <div>
      {back}
      <h2 style={{ ...S.h2, fontSize: 20, lineHeight: '28px', margin: '10px 0 4px' }}>{name}</h2>
      <div className="ckp-note-sub" style={{ whiteSpace: 'normal' }}>
        <span className="ckp-mono">{note.rel_path || note.id}</span>
      </div>
      <div className="ckp-tags">
        <Tag tone="info">{typeLabel(note.type)}</Tag>
        {note.status ? <Tag tone={note.status === 'vigente' ? 'success' : 'warning'}>{note.status}</Tag> : null}
        {note.provenance ? <Tag>{note.provenance}</Tag> : null}
        {note.volatility ? <Tag>{note.volatility}</Tag> : null}
        {note.domain ? <Tag>{note.domain}</Tag> : null}
        {note.pinned ? <Tag tone="info">fijada</Tag> : null}
      </div>
      {(note.review_reasons || []).length ? (
        <div className="ckp-notice" style={{ background: `color-mix(in srgb, ${T.warn} 10%, transparent)` }}>
          <span>{`Por revisar: ${note.review_reasons.join('; ')}`}</span>
        </div>
      ) : null}
      {note.summary ? <p style={{ color: T.label2, fontSize: 14, lineHeight: '22px', margin: '14px 0 0' }}>{note.summary}</p> : null}
      <div style={{ ...S.row, marginTop: 12 }}>
        {local
          ? obsidianLink({ abs, obsidian, vaultPath, notify, label: 'Abrir en Obsidian', className: 'ckp-btn', style: { textDecoration: 'none' } })
          : null}
        {abs ? <Button onClick={async () => notify && notify((await copyText(abs)) ? 'Ruta copiada' : 'No se pudo copiar')}>Copiar ruta</Button> : null}
      </div>
      {links.length ? (
        <section style={{ marginTop: 20 }}>
          <h3 className="ckp-group-title" style={{ marginBottom: 8 }}>{`Enlaza a (${links.length})`}</h3>
          <div className="ckp-links">{links.map((l, i) => linkButton(l.note, l.note ? null : l.target, `${l.target}-${i}`))}</div>
        </section>
      ) : null}
      {backlinks.length ? (
        <section style={{ marginTop: 20 }}>
          <h3 className="ckp-group-title" style={{ marginBottom: 8 }}>{`Enlazada desde (${backlinks.length})`}</h3>
          <div className="ckp-links">
            {backlinks.slice(0, 80).map((n) => linkButton(n, null, n.id))}
            {backlinks.length > 80 ? <span style={S.muted}>{`… y ${backlinks.length - 80} más`}</span> : null}
          </div>
        </section>
      ) : null}
      <section style={{ marginTop: 20 }}>
        <h3 className="ckp-group-title" style={{ marginBottom: 8 }}>
          Contenido
        </h3>
        <pre style={{ ...S.pre, maxHeight: 'none', fontSize: 13, lineHeight: '20px', padding: 14 }}>{note.body || ''}</pre>
      </section>
      <details className="ckp-details">
        <summary>Frontmatter</summary>
        <pre style={S.pre}>{JSON.stringify(note.frontmatter || {}, null, 2)}</pre>
      </details>
    </div>
  )
}

function NoteRow({ n, onOpen, showType }: { n: any; onOpen: (id: string) => void; showType?: boolean }) {
  const { name, where } = noteName(n)
  const flagged = (n.review_reasons || []).length
  return (
    <li>
      <button type="button" className="ckp-note" onClick={() => onOpen(n.id)} title={n.summary || n.title}>
        <span className="ckp-note-icon">
          <NoteIcon type={n.type} />
        </span>
        <span className="ckp-note-main">
          <span className="ckp-note-title">{name}</span>
          <span className="ckp-note-sub">{n.summary || where || dirOf(n.rel_path)}</span>
        </span>
        {flagged ? (
          <Tag tone="warning" title={n.review_reasons.join('; ')}>
            revisar
          </Tag>
        ) : null}
        {n.status && n.status !== 'vigente' ? <Tag tone="warning">{n.status}</Tag> : null}
        {showType ? <Tag>{typeLabel(n.type)}</Tag> : null}
      </button>
    </li>
  )
}

// Un grupo plegable de notas: muestra las `first` primeras y el resto bajo demanda, para que ninguno sea una lista
// de cientos de filas.
function NoteSection({
  title,
  notes,
  open,
  first,
  onOpen,
  showType,
  onFolder,
}: {
  title: string
  notes: any[]
  open: boolean
  first: number
  onOpen: (id: string) => void
  showType?: boolean
  onFolder?: (() => void) | null
}) {
  const [limit, setLimit] = useState(first)
  return (
    <details className="ckp-section" open={open}>
      <summary>
        <span className="ckp-section-name" title={title}>
          {title}
        </span>
        {onFolder ? (
          <span
            role="link"
            tabIndex={0}
            style={{ color: T.info, fontSize: 12 }}
            onClick={(e) => {
              e.preventDefault()
              onFolder()
            }}
          >
            abrir carpeta
          </span>
        ) : null}
        <span className="ckp-section-count">{notes.length}</span>
      </summary>
      <ul className="ckp-notes">
        {notes.slice(0, limit).map((n) => (
          <NoteRow key={n.id} n={n} onOpen={onOpen} showType={showType} />
        ))}
      </ul>
      {notes.length > limit ? (
        <div style={{ padding: '2px 0 8px 22px' }}>
          <Button variant="ghost" onClick={() => setLimit(limit + Math.max(first, 50))}>
            {`Ver ${Math.min(Math.max(first, 50), notes.length - limit)} más de ${notes.length - limit}`}
          </Button>
        </div>
      ) : null}
    </details>
  )
}

export function VaultTab({ project, notify }: TabProps) {
  const [vault, setVault] = useState<any>(null)
  const [query, setQuery] = useState('')
  const [folder, setFolder] = useState('')
  const [kind, setKind] = useState('')
  const [expanded, setExpanded] = useState<Set<string>>(() => new Set())
  const [trail, setTrail] = useState<string[]>([]) // notas abiertas, para volver por donde se vino
  const [local, setLocal] = useState(false)
  const load = useCallback(
    () => hubGet(`/api/projects/${encodeURIComponent(project.project_id)}/vault`).then(setVault, (e) => setVault({ error: e.message })),
    [project.project_id],
  )
  useEffect(() => {
    setTrail([])
    setVault(null)
    setFolder('')
    setKind('')
    setQuery('')
    hubGet('/info').then(
      (i) => setLocal(!!i.local),
      () => {},
    )
    load()
  }, [project.project_id])
  if (!vault) return <p style={S.muted}>Leyendo el vault…</p>
  if (vault.error) return <div style={S.warn}>{vault.error}</div>
  if (!vault.configured)
    return (
      <div className="ckp-empty">
        <FolderIcon size={32} />
        El vault aún no existe: genera las notas desde la pestaña Estado o Ingesta.
      </div>
    )
  const notes: any[] = vault.notes || []
  const open = trail[trail.length - 1]
  const openNote = (id: string) => setTrail([...trail, id])
  const tree = vaultTree(notes)
  const toggle = (path: string) =>
    setExpanded((cur) => {
      const next = new Set(cur)
      if (next.has(path)) next.delete(path)
      else next.add(path)
      return next
    })
  const types = Object.entries(
    notes.reduce<Record<string, number>>((acc, n) => {
      acc[n.type] = (acc[n.type] || 0) + 1
      return acc
    }, {}),
  ).sort((a, b) => b[1] - a[1])
  const review = notes.filter((n) => (n.review_reasons || []).length).length
  const navItem = (key: string, label: string, count: number, active: boolean, onClick: () => void) => (
    <button key={key} type="button" className="ckp-nav-item" aria-current={active} onClick={onClick}>
      <span className="ckp-name">{label}</span>
      <span className="ckp-count">{count}</span>
    </button>
  )
  const nav = (
    <nav className="ckp-nav" aria-label="Carpetas y tipos del vault">
      <div>
        {navItem('all', 'Todas las notas', notes.length, !folder && !kind, () => {
          setFolder('')
          setKind('')
          setTrail([])
        })}
        {navItem('review', 'Por revisar', review, kind === 'review', () => {
          setKind(kind === 'review' ? '' : 'review')
          setFolder('')
          setTrail([])
        })}
      </div>
      <div>
        <div className="ckp-nav-title">Tipos</div>
        {types.map(([type, count]) =>
          navItem(type, typeLabel(type), count, kind === type, () => {
            setKind(kind === type ? '' : type)
            setFolder('')
            setTrail([])
          }),
        )}
      </div>
      <div>
        <div className="ckp-nav-title">Carpetas</div>
        <ul style={{ listStyle: 'none', margin: 0, padding: 0 }}>
          {[...tree.children.values()]
            .sort((a, b) => a.name.localeCompare(b.name))
            .map((node) => (
              <FolderNode
                key={node.path}
                node={node}
                depth={0}
                folder={folder}
                expanded={expanded}
                toggle={toggle}
                onPick={(path) => {
                  setFolder(folder === path ? '' : path)
                  setKind('')
                  setTrail([])
                }}
              />
            ))}
        </ul>
      </div>
    </nav>
  )

  let main: React.ReactNode
  if (open) {
    main = (
      <NoteView
        key={open}
        project={project}
        noteId={open}
        notes={notes}
        vaultPath={vault.path}
        obsidian={vault.obsidian}
        local={local}
        notify={notify}
        onOpen={openNote}
        onBack={() => setTrail(trail.slice(0, -1))}
        backLabel={trail.length > 1 ? 'Volver a la nota anterior' : 'Volver a la lista'}
      />
    )
  } else {
    const crumbs = folder ? folder.split('/') : []
    const searching = !!(query.trim() || kind)
    const shown = searching ? filterNotes(notes, { folder, kind, query }) : []
    const pick = (path: string) => {
      setFolder(path)
      setKind('')
      if (path) setExpanded((cur) => new Set([...cur, ...path.split('/').map((_, i, a) => a.slice(0, i + 1).join('/'))]))
    }
    let body: React.ReactNode
    if (searching) {
      // Resultados agrupados por carpeta: cada grupo enseña sus primeras notas y el resto bajo demanda.
      const groups = groupBy(shown, (n) => dirOf(n.rel_path) || '(raíz del vault)')
      const base = groups.length > 1 ? commonPath(groups.map(([g]) => g)) : folder
      body = shown.length ? (
        <div>
          {base ? (
            <div className="ckp-crumbs" style={{ margin: '0 0 4px' }}>
              En <span className="ckp-mono">{base}</span>
            </div>
          ) : null}
          {groups.map(([dir, items]) => (
            <NoteSection
              key={`${dir}|${kind}|${query}`}
              title={base && dir.startsWith(`${base}/`) ? dir.slice(base.length + 1) : dir}
              notes={items}
              first={5}
              open={groups.length <= 12 || shown.length <= 100}
              onOpen={openNote}
              showType={!kind}
              onFolder={
                dir.startsWith('(')
                  ? null
                  : () => {
                      setQuery('')
                      pick(dir)
                    }
              }
            />
          ))}
        </div>
      ) : (
        <div className="ckp-empty" style={{ padding: '32px 20px' }}>
          {query ? `Ninguna nota coincide con «${query}».` : 'No hay notas de este tipo aquí.'}
        </div>
      )
    } else {
      const { subfolders, here } = folderContents(notes, folder)
      const groups = groupBy(here, noteGroup)
      // Las carpetas de origen de un proyecto comparten casi siempre su principio («PLATFORM/Modules/Core/X/»):
      // se dice una vez y cada grupo enseña lo que lo distingue.
      const base = groups.length > 1 ? commonPath(groups.map(([g]) => g)) : ''
      body = (
        <div>
          {subfolders.length ? (
            <div className="ckp-folders">
              {subfolders.map((f) => (
                <button key={f.path} type="button" className="ckp-folder" onClick={() => pick(f.path)} title={f.path}>
                  <span style={{ color: T.label3, display: 'inline-flex' }}>
                    <FolderIcon size={20} />
                  </span>
                  <span style={{ minWidth: 0 }}>
                    <div className="ckp-folder-name">{f.label}</div>
                    <div className="ckp-folder-count">{`${f.count} ${f.count === 1 ? 'nota' : 'notas'}`}</div>
                  </span>
                </button>
              ))}
            </div>
          ) : null}
          {base ? (
            <div className="ckp-crumbs" style={{ margin: '0 0 4px' }}>
              Ficheros de <span className="ckp-mono">{base}</span>
            </div>
          ) : null}
          {here.length
            ? groups.map(([g, items]) => (
                <NoteSection
                  key={`${folder}|${g}`}
                  title={base && g.startsWith(base) ? g.slice(base.length + 1) || '(raíz)' : g}
                  notes={items}
                  first={25}
                  open={groups.length === 1 || here.length <= 60}
                  onOpen={openNote}
                  showType={false}
                />
              ))
            : null}
          {!subfolders.length && !here.length ? (
            <div className="ckp-empty" style={{ padding: '32px 20px' }}>
              Carpeta vacía.
            </div>
          ) : null}
        </div>
      )
    }
    const count = searching ? shown.length : folderContents(notes, folder).here.length
    main = (
      <div>
        <SearchBox value={query} onChange={setQuery} placeholder={folder ? `Buscar en ${folder}` : `Buscar en ${notes.length} notas por nombre, resumen o ruta`} />
        <div className="ckp-crumbs">
          <button type="button" onClick={() => pick('')}>
            Vault
          </button>
          {crumbs.map((part, i) => (
            <React.Fragment key={part + i}>
              <span>/</span>
              <button type="button" onClick={() => pick(crumbs.slice(0, i + 1).join('/'))}>
                {part}
              </button>
            </React.Fragment>
          ))}
          {kind ? <Tag tone="info">{kind === 'review' ? 'por revisar' : typeLabel(kind)}</Tag> : null}
          <span style={{ marginLeft: 'auto' }}>
            {searching
              ? `${count} ${count === 1 ? 'resultado' : 'resultados'}`
              : count
                ? `${count} ${count === 1 ? 'nota' : 'notas'} en esta carpeta`
                : ''}
          </span>
        </div>
        {body}
      </div>
    )
  }
  return (
    <div>
      <div className="ckp-tags" style={{ marginTop: 0, marginBottom: 16 }}>
        <Tag tone="success">{`${vault.total_notes} notas`}</Tag>
        {Object.entries((vault.statuses || {}) as Record<string, number>)
          .filter(([k]) => k !== 'vigente')
          .map(([k, v]) => (
            <Tag key={k} tone="warning">{`${k}: ${v}`}</Tag>
          ))}
        {vault.sessions_materialized ? <Tag>{`${vault.sessions_materialized} de sesiones`}</Tag> : null}
        <span className="ckp-mono" style={{ color: T.caption, marginLeft: 4 }} title={vault.path}>
          {vault.path}
        </span>
        <span style={{ marginLeft: 'auto' }}>
          <Button onClick={load} title="Volver a leer el vault">
            <RefreshIcon />
            Actualizar
          </Button>
        </span>
      </div>
      <div className="ckp-explorer">
        {nav}
        {main}
      </div>
    </div>
  )
}
