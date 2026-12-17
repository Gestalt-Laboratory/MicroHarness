import { useEffect, useState } from 'react'
import { api } from './api'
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

export function App() {
  const embedded = new URLSearchParams(window.location.search).get('embedded') === '1'
  const [appVersion, setAppVersion] = useState('')
  const [lanTokenEnabled, setLanTokenEnabled] = useState(false)
  const [serverState, setServerState] = useState<ServerState>(STANDALONE_SERVER_STATE)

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
      const payload = ev.data as { type?: string; status?: ServerState['status'] } | null
      if (payload?.type === 'omnillm:server-status' && payload.status) {
        setServerState((prev) => ({ ...prev, status: payload.status as ServerState['status'] }))
      }
    }
    window.addEventListener('message', onMessage)
    return () => window.removeEventListener('message', onMessage)
  }, [embedded])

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
        <AgentPage
          serverState={serverState}
          standalone={false}
          embedded
          updateBase="/api/updates/microharness"
        />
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
          <AgentPage serverState={STANDALONE_SERVER_STATE} standalone />
        </main>
      </div>
    </div>
  )
}

export default App
