import React, { useEffect, useState } from 'react'
import {
  ArrowLeft,
  ArrowRight,
  Camera,
  Eye,
  EyeOff,
  Globe,
  Plus,
  RefreshCw,
  RotateCw,
  Send,
  X,
} from 'lucide-react'
import { api } from '../api'
import { BrowserState } from '../types'

interface BrowserPanelProps {
  sessionId: string // the open chat: each one has its own pages and cookies
  browserState: BrowserState | null
  onStateChange: (next: BrowserState) => void
  onOpenOptions: () => void
  onClosePanel: () => void
}

export const BrowserPanel: React.FC<BrowserPanelProps> = ({
  sessionId,
  browserState,
  onStateChange,
  onOpenOptions,
  onClosePanel,
}) => {
  const [urlInput, setUrlInput] = useState('')
  const [typeInput, setTypeInput] = useState('')
  const [busy, setBusy] = useState(false)
  const [errMsg, setErrMsg] = useState('')
  const [ripple, setRipple] = useState<{ xPct: number; yPct: number } | null>(null)
  const [imgCacheBust, setImgCacheBust] = useState(0)

  useEffect(() => {
    if (browserState?.url) {
      setUrlInput(browserState.url)
    }
    setImgCacheBust(Date.now())
  }, [browserState?.url, browserState?.last_screenshot_url])

  const runAction = async (payload: Record<string, unknown>) => {
    setBusy(true)
    setErrMsg('')
    try {
      const res = await api.agentBrowserAction(sessionId ? { ...payload, session_id: sessionId } : payload)
      if (res.state) {
        onStateChange(res.state)
      }
      if (!res.ok) {
        setErrMsg(res.output || 'Error en acción del navegador')
      }
      setImgCacheBust(Date.now())
    } catch (e) {
      setErrMsg(e instanceof Error ? e.message : 'Error comunicando con el navegador')
    } finally {
      setBusy(false)
    }
  }

  const handleViewportClick = async (e: React.MouseEvent<HTMLImageElement>) => {
    if (busy || !browserState) return
    const rect = e.currentTarget.getBoundingClientRect()
    if (!rect.width || !rect.height) return
    const relX = (e.clientX - rect.left) / rect.width
    const relY = (e.clientY - rect.top) / rect.height
    const x = Math.round(relX * (browserState.viewport_width || 1280))
    const y = Math.round(relY * (browserState.viewport_height || 800))
    setRipple({ xPct: relX * 100, yPct: relY * 100 })
    setTimeout(() => setRipple(null), 600)
    await runAction({ action: 'click', x, y })
  }

  const handleNavigate = async () => {
    const target = urlInput.trim()
    if (!target) return
    await runAction({ action: 'open', url: target })
  }

  const handleSendText = async () => {
    if (!typeInput.trim()) return
    const txt = typeInput
    setTypeInput('')
    await runAction({ action: 'type', text: txt, clear: false, submit: true })
  }

  const shotSrc = browserState?.last_screenshot_url
    ? `${browserState.last_screenshot_url}${browserState.last_screenshot_url.includes('?') ? '&' : '?'}t=${imgCacheBust}`
    : ''

  return (
    <div className="card" style={{ display: 'flex', flexDirection: 'column', gap: 10, minHeight: 0, padding: 12 }}>
      {/* Header */}
      <div style={{ display: 'flex', justifyContent: 'space-between', alignItems: 'center', gap: 6 }}>
        <div style={{ display: 'flex', alignItems: 'center', gap: 6, minWidth: 0 }}>
          <Globe size={15} color="var(--cyan)" />
          <strong style={{ fontSize: 13 }}>Navegador nativo</strong>
          <span className={`pill ${browserState?.running ? 'ok' : 'warn'}`} style={{ fontSize: 10.5, padding: '2px 7px' }}>
            {browserState?.running ? (browserState.headless ? 'Headless' : 'Visible') : 'Inactivo'}
          </span>
        </div>
        <div style={{ display: 'flex', gap: 4 }}>
          <button
            className="btn btn-sm"
            type="button"
            disabled={busy}
            title={browserState?.headless !== false ? 'Abrir ventana visible (para login/CAPTCHA)' : 'Cambiar a modo segundo plano'}
            onClick={() => runAction({ action: 'toggle_headless', headless: browserState?.headless === false })}
          >
            {browserState?.headless !== false ? <Eye size={12} /> : <EyeOff size={12} />}
          </button>
          <button
            className="btn btn-sm"
            type="button"
            disabled={busy || !browserState?.running}
            title="Captura anotada con [ref]"
            onClick={() => runAction({ action: 'screenshot', annotate: true })}
          >
            <Camera size={12} />
          </button>
          {browserState?.running && (
            <button
              className="btn btn-sm btn-danger"
              type="button"
              disabled={busy}
              title="Cerrar navegador"
              onClick={() => runAction({ action: 'close' })}
            >
              Cerrar
            </button>
          )}
          <button className="chip" type="button" onClick={onClosePanel} title="Ocultar panel">
            <X size={12} />
          </button>
        </div>
      </div>

      {browserState && !browserState.binary_found && (
        <div className="alert-banner warn" style={{ fontSize: 11.5, padding: '8px 10px' }}>
          <span>No se detectó Chrome, Edge ni Chromium en el sistema.</span>
          <button className="btn btn-sm" type="button" onClick={onOpenOptions}>
            Configurar ruta
          </button>
        </div>
      )}

      {/* Navigation bar */}
      <div style={{ display: 'flex', gap: 5, alignItems: 'center' }}>
        <button className="btn btn-sm" type="button" disabled={busy || !browserState?.running} onClick={() => runAction({ action: 'back' })} title="Atrás">
          <ArrowLeft size={12} />
        </button>
        <button className="btn btn-sm" type="button" disabled={busy || !browserState?.running} onClick={() => runAction({ action: 'forward' })} title="Adelante">
          <ArrowRight size={12} />
        </button>
        <button className="btn btn-sm" type="button" disabled={busy || !browserState?.running} onClick={() => runAction({ action: 'reload' })} title="Recargar">
          <RotateCw size={12} className={busy ? 'spin' : ''} />
        </button>
        <input
          className="input mono"
          style={{ padding: '5px 8px', fontSize: 12 }}
          placeholder="https://example.com"
          value={urlInput}
          onChange={(e) => setUrlInput(e.target.value)}
          onKeyDown={(e) => {
            if (e.key === 'Enter') handleNavigate()
          }}
        />
        <button className="btn btn-sm btn-primary" type="button" disabled={busy || !urlInput.trim()} onClick={handleNavigate}>
          Ir
        </button>
        <button className="btn btn-sm" type="button" disabled={busy || !browserState?.running} onClick={() => runAction({ action: 'snapshot' })} title="Refrescar vista">
          <RefreshCw size={12} />
        </button>
      </div>

      {/* Tabs strip */}
      {browserState?.tabs && browserState.tabs.length > 0 && (
        <div className="chip-row" style={{ gap: 4 }}>
          {browserState.tabs.map((t) => (
            <div
              key={t.id || t.index}
              className={`chip ${t.active ? 'active' : ''}`}
              style={{ display: 'inline-flex', alignItems: 'center', gap: 5, maxWidth: 150 }}
              onClick={() => runAction({ action: 'tabs', subaction: 'switch', tab_index: t.index })}
            >
              <span style={{ overflow: 'hidden', textOverflow: 'ellipsis', whiteSpace: 'nowrap', fontSize: 11 }}>
                {t.title || t.url || `Tab ${t.index + 1}`}
              </span>
              {browserState.tabs.length > 1 && (
                <X
                  size={10}
                  onClick={(e) => {
                    e.stopPropagation()
                    runAction({ action: 'tabs', subaction: 'close', tab_index: t.index })
                  }}
                />
              )}
            </div>
          ))}
          <button
            className="chip"
            type="button"
            disabled={busy}
            onClick={() => runAction({ action: 'tabs', subaction: 'new', url: 'about:blank' })}
            title="Nueva pestaña"
          >
            <Plus size={11} />
          </button>
        </div>
      )}

      {errMsg && (
        <div className="alert-banner" style={{ padding: '6px 10px', fontSize: 11.5 }}>
          <span>{errMsg}</span>
        </div>
      )}

      {/* Viewport */}
      <div className="browser-viewport" style={{ flex: 1, minHeight: 220 }}>
        {shotSrc ? (
          <>
            <img src={shotSrc} alt={browserState?.title || 'Vista navegador'} onClick={handleViewportClick} />
            {ripple && (
              <div
                style={{
                  position: 'absolute',
                  left: `${ripple.xPct}%`,
                  top: `${ripple.yPct}%`,
                  width: 18,
                  height: 18,
                  marginLeft: -9,
                  marginTop: -9,
                  borderRadius: '50%',
                  border: '2px solid var(--cyan)',
                  background: 'rgba(34, 211, 238, 0.25)',
                  pointerEvents: 'none',
                }}
              />
            )}
          </>
        ) : (
          <div style={{ textAlign: 'center', padding: 24, color: 'var(--text-muted)', fontSize: 12.5 }}>
            <Globe size={26} color="var(--cyan)" style={{ marginBottom: 8 }} />
            <div>Introduce una URL arriba o pide al agente abrir una web.</div>
            <div style={{ fontSize: 11.5, marginTop: 4 }}>
              Podrás hacer click directamente sobre la vista o alternar a ventana visible.
            </div>
          </div>
        )}
      </div>

      {/* Quick manual input + info */}
      <div style={{ display: 'flex', gap: 6, alignItems: 'center' }}>
        <input
          className="input"
          style={{ padding: '6px 9px', fontSize: 12 }}
          placeholder="Escribir texto en el elemento enfocado + Enter..."
          value={typeInput}
          disabled={busy || !browserState?.running}
          onChange={(e) => setTypeInput(e.target.value)}
          onKeyDown={(e) => {
            if (e.key === 'Enter') handleSendText()
          }}
        />
        <button className="btn btn-sm" type="button" disabled={busy || !browserState?.running || !typeInput.trim()} onClick={handleSendText}>
          <Send size={12} />
        </button>
      </div>

      {browserState?.running && (
        <div className="mono" style={{ fontSize: 10.5, color: 'var(--text-muted)', display: 'flex', justifyContent: 'space-between' }}>
          <span style={{ overflow: 'hidden', textOverflow: 'ellipsis', whiteSpace: 'nowrap', maxWidth: '70%' }}>
            {browserState.title || browserState.url || 'about:blank'}
          </span>
          <span>{browserState.elements_count} refs</span>
        </div>
      )}
    </div>
  )
}
