import { useEffect, useState } from 'react'
import { api } from './api'
import { ContextKernelPage } from './ck/ContextKernelPage'
import { UpdateBanner } from './components/UpdateBanner'
import { AgentPage } from './pages/AgentPage'
import { ServerState } from './types'

const STANDALONE_SERVER_STATE: ServerState = {
  status: 'stopped',
  engine: null,
  model_name: '',
  model_path: '',
  pid: null,
  api_url: '',
  health_url: '',
  preview_cmd: '',
  started_at: null,
  error: '',
  config: null,
}

type View = 'agent' | 'ck'

function ViewSwitch({ view, onChange }: { view: View; onChange: (v: View) => void }) {
  return (
    <div className="chip-row" role="tablist" aria-label="Vista">
      {(
        [
          ['agent', 'Agente'],
          ['ck', 'Context Kernel'],
        ] as Array<[View, string]>
      ).map(([id, label]) => (
        <button key={id} type="button" role="tab" aria-selected={view === id} className={`btn btn-sm${view === id ? ' btn-primary' : ''}`} onClick={() => onChange(id)}>
          {label}
        </button>
      ))}
    </div>
  )
}

const PARAMS = new URLSearchParams(window.location.search)
/** Inside the Plataforma shell (`?embedded=1&host=plataforma`): the shell's navigation chooses the view. */
const HOSTED = PARAMS.get('host') === 'plataforma'

function initialView(): View {
  return PARAMS.get('view') === 'ck' ? 'ck' : 'agent'
}

export function App() {
  const embedded = PARAMS.get('embedded') === '1'
  const [appVersion, setAppVersion] = useState('')
  const [lanTokenEnabled, setLanTokenEnabled] = useState(false)
  const [serverState, setServerState] = useState<ServerState>(STANDALONE_SERVER_STATE)
  const [view, setView] = useState<View>(initialView)
  const [openSession, setOpenSession] = useState<{ id: string; nonce: number } | null>(null)
  const [newProject, setNewProject] = useState<{ path: string; nonce: number } | null>(null)
  const createProject = (path: string) => {
    setNewProject({ path, nonce: Date.now() })
    setView('ck')
  }

  // «Nuevo chat del agente» on a Context Kernel project: a MicroHarness session on its repository.
  const openAgentChat = async (workspace: string, title: string) => {
    const created = await api.agentCreateSession(title, workspace)
    setOpenSession({ id: created.id, nonce: Date.now() })
    setView('agent')
  }

  useEffect(() => {
    if (embedded) return
    api
      .getAppMode()
      .then((res) => {
        setAppVersion(res.version || '')
        setLanTokenEnabled(Boolean(res.lan_token_enabled))
      })
      .catch(() => {})
  }, [embedded])

  const isLoopbackHostname = ['127.0.0.1', 'localhost', '::1', '[::1]'].includes(
    window.location.hostname.toLowerCase(),
  )
  const showLanCleartextWarning =
    !embedded &&
    window.location.protocol === 'http:' &&
    (lanTokenEnabled || !isLoopbackHostname)

  useEffect(() => {
    if (!embedded) return
    const onMessage = (ev: MessageEvent) => {
      if (ev.origin !== window.location.origin) return
      const payload = ev.data as { type?: string; status?: ServerState['status']; view?: string } | null
      if (payload?.type === 'omnillm:server-status' && payload.status) {
        setServerState((prev) => ({ ...prev, status: payload.status as ServerState['status'] }))
      }
      if (payload?.type === 'plataforma:set-view' && (payload.view === 'agent' || payload.view === 'ck')) {
        setView(payload.view)
      }
    }
    window.addEventListener('message', onMessage)
    return () => window.removeEventListener('message', onMessage)
  }, [embedded])

  // The shell highlights the right section when the view changes from inside (e.g. «Nuevo chat del agente»).
  useEffect(() => {
    if (embedded && window.parent !== window) {
      window.parent.postMessage({ type: 'plataforma:view', view }, window.location.origin)
    }
  }, [embedded, view])

  if (embedded) {
    return (
      <div
        style={{
          height: '100vh',
          overflow: 'hidden',
          padding: '16px 20px',
          boxSizing: 'border-box',
          background: 'var(--bg-0)',
        }}
      >
        {HOSTED ? null : (
          <div style={{ marginBottom: 10 }}>
            <ViewSwitch view={view} onChange={setView} />
          </div>
        )}
        <div style={{ display: view === 'agent' ? 'block' : 'none', height: HOSTED ? '100%' : 'calc(100% - 42px)' }}>
          <AgentPage
            serverState={serverState}
            standalone={false}
            embedded
            updateBase={HOSTED ? '/api/updates' : '/api/updates/microharness'}
            openSessionRequest={openSession}
            onCreateProject={createProject}
          />
        </div>
        {view === 'ck' ? (
          <div style={{ height: HOSTED ? '100%' : 'calc(100% - 42px)', overflowY: 'auto' }}>
            <ContextKernelPage onOpenAgentChat={openAgentChat} newProjectRequest={newProject} />
          </div>
        ) : null}
      </div>
    )
  }

  return (
    <div className="app-shell" style={{ gridTemplateColumns: '1fr' }}>
      <div className="main-area">
        <header className="topbar">
          <div className="topbar-left" style={{ gap: 10 }}>
            <img src="./logo-icon.png" alt="MicroHarness" style={{ width: 28, height: 28, borderRadius: 6 }} />
            <strong>MicroHarness</strong>
            <span className="pill info" style={{ fontSize: 11.5 }}>
              Tu harness ligero y completamente transparente
            </span>
          </div>
          <div className="topbar-right">
            <ViewSwitch view={view} onChange={setView} />
            <span className="chip mono">Standalone{appVersion ? ` · v${appVersion}` : ''}</span>
          </div>
        </header>
        <UpdateBanner />
        {showLanCleartextWarning && (
          <div
            role="alert"
            style={{
              background: 'rgba(245, 158, 11, 0.14)',
              borderBottom: '1px solid rgba(245, 158, 11, 0.4)',
              color: '#fbbf24',
              padding: '8px 16px',
              fontSize: 12.5,
            }}
          >
            <strong>Aviso de seguridad (HTTP sin cifrar):</strong> El acceso LAN está activo sin TLS. El token de sesión y el tráfico viajan en texto claro por la red.
          </div>
        )}
        <main className="content-scroll">
          <div style={{ display: view === 'agent' ? 'block' : 'none' }}>
            <AgentPage serverState={STANDALONE_SERVER_STATE} standalone openSessionRequest={openSession}
            onCreateProject={createProject} />
          </div>
          {view === 'ck' ? <ContextKernelPage onOpenAgentChat={openAgentChat} newProjectRequest={newProject} /> : null}
        </main>
      </div>
    </div>
  )
}

export default App
