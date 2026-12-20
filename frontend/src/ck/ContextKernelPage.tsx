// La página «Context Kernel» de MicroHarness: la interfaz del hub (proyectos, chats, vault, ingesta, gobernanza,
// agentes, skills y ajustes). Port del panel de dsh (`ck-web-panel/lib/client.js`: Panel, ProjectView, ProjectRow).
import React, { useCallback, useEffect, useRef, useState } from 'react'
import { CkInfo, CkProject, hubGet, hubPost } from './api'
import {
  Button,
  Chevron,
  CONFIDENTIAL_TEXT,
  ConfidentialNotice,
  FolderIcon,
  LockIcon,
  PageHead,
  PlusIcon,
  RefreshIcon,
  S,
  SearchBox,
  TabBar,
  Tag,
  foldText,
} from './ui'
import { AgentsTab } from './agents'
import { AllChats, ChatsTab } from './chats'
import { GovernanceTab } from './governance'
import { NewProject } from './newProject'
import { SettingsTab } from './settings'
import { SkillsTab } from './skills'
import { StatusTab } from './status'
import { VaultTab } from './vault'

export const PROJECT_TABS: Array<[string, string]> = [
  ['status', 'Estado'],
  ['chats', 'Chats'],
  ['vault', 'Vault'],
  ['governance', 'Gobernanza'],
  ['agents', 'Agentes'],
  ['skills', 'Skills'],
  ['settings', 'Ajustes'],
]

const HOME_TABS: Array<[string, string]> = [
  ['projects', 'Proyectos'],
  ['chats', 'Todos los chats'],
]

/** Opens a MicroHarness chat on a project's repository (the agent page, a new session there). */
export type OpenAgentChat = (workspace: string, title: string) => void

/** Projects whose name, id, domain, description or paths contain every word of the query (case and accents ignored). */
export function filterProjects(projects: CkProject[], query: string): CkProject[] {
  const words = foldText(query).split(/\s+/).filter(Boolean)
  if (!words.length) return projects
  return projects.filter((p) => {
    const text = foldText([p.name, p.project_id, p.domain, p.description, p.repo_path, p.vault_path, p.confidential ? 'nda confidencial' : ''].join(' '))
    return words.every((w) => text.includes(w))
  })
}

function ProjectRow({ project: p, onOpen }: { project: CkProject; onOpen: () => void }) {
  const notes = p.vault_exists ? `${p.vault_notes} notas` : 'sin ingesta'
  return (
    <li>
      <button type="button" className="ckp-card" onClick={onOpen} aria-label={`Abrir ${p.name}`}>
        <span className="ckp-icon">{p.confidential ? <LockIcon size={22} /> : <FolderIcon size={22} />}</span>
        <span className="ckp-card-main">
          <span className="ckp-card-title">
            {p.name}
            {p.confidential ? (
              <Tag tone="danger" title="Confidencial (NDA)">
                NDA
              </Tag>
            ) : null}
          </span>
          <span className="ckp-card-desc" title={p.repo_path}>
            {`${p.session_count} chats · ${notes} · ${p.repo_path}`}
          </span>
        </span>
        <span className="ckp-chevron">
          <Chevron />
        </span>
      </button>
    </li>
  )
}

function ProjectView({
  project,
  notify,
  reloadProjects,
  onDeleted,
  onBack,
  onOpenAgentChat,
}: {
  project: CkProject
  notify: (t: string) => void
  reloadProjects: () => Promise<void>
  onDeleted: () => Promise<void>
  onBack: () => void
  onOpenAgentChat?: OpenAgentChat
}) {
  const pid = encodeURIComponent(project.project_id)
  const [tab, setTab] = useState('status')
  const [syncing, setSyncing] = useState(false)
  const [version, setVersion] = useState(0)
  const current = useRef(pid)
  current.current = pid

  // Imports the repository's local chats (Claude Code, Codex, OpenCode, Antigravity, MicroHarness) into the hub.
  // Incremental: only new or changed logs are read, so it also runs by itself when the project opens.
  const sync = useCallback(
    async (quiet?: boolean) => {
      setSyncing(true)
      try {
        const r = await hubPost(`/api/projects/${pid}/sessions/sync`)
        const failed = (r.errors || []).length
        if (!quiet || r.session_ids.length || failed) {
          notify(`Chats sincronizados: ${r.session_ids.length} nuevos o actualizados` + (failed ? ` · ${failed} con error` : ''))
        }
        reloadProjects() // also refreshes «chats guardados»
      } catch (e) {
        notify((e as Error).message)
      } finally {
        if (current.current === pid) {
          setSyncing(false)
          setVersion((v) => v + 1)
        }
      }
    },
    [pid],
  )
  useEffect(() => {
    setTab('status')
    sync(true)
  }, [pid])

  const agents = project.agents || {}
  const props = { project, notify, reloadProjects }
  const claude = agents['claude-code']
  const chatgpt = agents.chatgpt
  return (
    <div>
      <PageHead
        onBack={onBack}
        title={project.name}
        tags={project.confidential ? <Tag tone="danger">Confidencial (NDA)</Tag> : null}
        intro={<span className="ckp-mono">{project.repo_path}</span>}
        actions={
          onOpenAgentChat ? (
            <Button size="md" variant="primary" onClick={() => onOpenAgentChat(project.repo_path, project.name)} title="Abre un chat del agente de MicroHarness sobre el repositorio del proyecto">
              <PlusIcon />
              Nuevo chat del agente
            </Button>
          ) : null
        }
      />
      <div className="ckp-tags" style={{ marginTop: -8 }}>
        <Tag>{`${project.session_count} chats`}</Tag>
        {project.vault_exists ? <Tag tone="success">{`${project.vault_notes} notas`}</Tag> : <Tag tone="warning">sin ingesta</Tag>}
        {project.confidential ? null : <Tag tone={claude === 'conectado' ? 'success' : 'neutral'}>{`Claude Code: ${claude || '?'}`}</Tag>}
        {project.confidential ? null : <Tag tone={chatgpt === 'en marcha' ? 'success' : 'neutral'}>{`ChatGPT: ${chatgpt || '?'}`}</Tag>}
        {project.last_sync ? (
          <Tag title="Última vez que el hub guardó los chats del proyecto">{`chats guardados ${new Date(project.last_sync).toLocaleTimeString()}`}</Tag>
        ) : null}
      </div>
      {project.confidential ? <ConfidentialNotice text={CONFIDENTIAL_TEXT.header} /> : null}
      <TabBar tabs={PROJECT_TABS} current={tab} onChange={setTab} />
      {tab === 'chats' ? (
        <ChatsTab {...props} version={version} syncing={syncing} onSync={sync} />
      ) : tab === 'skills' ? (
        <SkillsTab {...props} />
      ) : tab === 'status' ? (
        <StatusTab {...props} />
      ) : tab === 'vault' ? (
        <VaultTab {...props} />
      ) : tab === 'governance' ? (
        <GovernanceTab {...props} />
      ) : tab === 'agents' ? (
        <AgentsTab {...props} onTab={setTab} />
      ) : (
        <SettingsTab {...props} onDeleted={onDeleted} />
      )}
    </div>
  )
}

export function ContextKernelPage({
  onOpenAgentChat,
  newProjectRequest,
}: {
  onOpenAgentChat?: OpenAgentChat
  /** Opens «Nuevo proyecto» on this folder (from the agent chat's «Crear proyecto con esta carpeta»). */
  newProjectRequest?: { path: string; nonce: number } | null
}) {
  const [projects, setProjects] = useState<CkProject[] | null>(null)
  // null: the list; "__new__": the wizard; otherwise the open project's id.
  const [selected, setSelected] = useState<string | null>(null)
  const [home, setHome] = useState('projects')
  const [query, setQuery] = useState('')
  const [message, setMessage] = useState('')
  const [error, setError] = useState('')
  const [service, setService] = useState<CkInfo | null>(null)
  const [newFolder, setNewFolder] = useState('')
  useEffect(() => {
    if (!newProjectRequest) return
    setNewFolder(newProjectRequest.path)
    setSelected('__new__')
  }, [newProjectRequest?.nonce])
  const notify = useCallback((text: string) => {
    setMessage(text)
    setTimeout(() => setMessage(''), 5000)
  }, [])
  const load = useCallback(
    () =>
      hubGet('/api/projects').then(
        (d) => {
          setError('')
          setProjects(d.items || [])
        },
        (e) => setError(e.message),
      ),
    [],
  )
  useEffect(() => {
    hubGet('/info').then(
      (info: CkInfo) => {
        setService(info)
        if (!info.running) {
          setError(info.error || 'El servicio del hub no responde.')
          return
        }
        load()
      },
      (e) => setError(e.message),
    )
  }, [])

  const back = () => setSelected(null)
  const project = projects && projects.find((p) => p.project_id === selected)
  let body: React.ReactNode
  if (selected === '__new__') {
    body = (
      <NewProject
        key={newFolder}
        initialFolder={newFolder}
        notify={notify}
        onCancel={() => {
          setNewFolder('')
          back()
        }}
        onCreated={async (id: string) => {
          setNewFolder('')
          await load()
          setSelected(id)
        }}
      />
    )
  } else if (project) {
    body = (
      <ProjectView
        key={project.project_id}
        project={project}
        notify={notify}
        reloadProjects={load}
        onBack={back}
        onOpenAgentChat={onOpenAgentChat}
        onDeleted={async () => {
          setSelected(null)
          await load()
        }}
      />
    )
  } else {
    const list = projects || []
    const shown = filterProjects(list, query)
    body = (
      <div>
        <PageHead
          title="Context Kernel"
          intro="Proyectos de contexto: cada uno es un repositorio con su vault, su índice del motor y sus chats."
          actions={
            <>
              <Button size="md" onClick={load} title="Volver a leer la lista de proyectos">
                <RefreshIcon />
                Actualizar
              </Button>
              <Button size="md" variant="primary" onClick={() => setSelected('__new__')}>
                <PlusIcon />
                Nuevo proyecto
              </Button>
            </>
          }
        />
        {error ? <ConfidentialNotice text={error} /> : null}
        {service?.confidential ? (
          <p style={S.muted}>Sesión confidencial: puedes abrir y elegir proyectos confidenciales (NDA) con el modelo local verificado.</p>
        ) : null}
        <TabBar
          tabs={HOME_TABS.map(([id, label]) => [id, id === 'projects' && projects ? `${label} (${list.length})` : label] as [string, string])}
          current={home}
          onChange={setHome}
        />
        {home === 'chats' ? (
          <AllChats projects={projects} notify={notify} reloadProjects={load} />
        ) : projects === null ? (
          error ? null : <p style={S.muted}>Arrancando el servicio del hub…</p>
        ) : !list.length ? (
          <div className="ckp-empty">
            <FolderIcon size={32} />
            <div>Todavía no hay proyectos.</div>
            <Button size="md" onClick={() => setSelected('__new__')}>
              Crear el primero
            </Button>
          </div>
        ) : (
          <section className="ckp-group">
            <SearchBox value={query} onChange={setQuery} placeholder="Buscar proyectos por nombre, dominio o ruta" />
            {shown.length ? (
              <ul className="ckp-list">
                {shown.map((p) => (
                  <ProjectRow key={p.project_id} project={p} onOpen={() => setSelected(p.project_id)} />
                ))}
              </ul>
            ) : (
              <div className="ckp-empty" style={{ padding: '32px 20px' }}>
                {`Ningún proyecto coincide con «${query}».`}
                <Button onClick={() => setQuery('')}>Quitar la búsqueda</Button>
              </div>
            )}
          </section>
        )}
        {service && !service.local ? (
          <p style={S.muted}>
            Abierto en remoto: crear, cambiar o quitar proyectos, importar archivos, escribir normas o relevos y el motor para ChatGPT sólo están
            disponibles desde este equipo.
          </p>
        ) : null}
      </div>
    )
  }
  return (
    <div className="ckp-page">
      <div className="ckp-col">{body}</div>
      {message ? (
        <div className="ckp-toast" role="status">
          {message}
        </div>
      ) : null}
    </div>
  )
}
