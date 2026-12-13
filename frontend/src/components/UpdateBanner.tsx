import React, { useEffect, useState } from 'react'
import { Download, ExternalLink, RefreshCw, Sparkles, X } from 'lucide-react'
import { api, formatBytes } from '../api'
import { UpdateState } from '../types'

interface UpdateBannerProps {
  endpointPrefix?: string
  onVersionStatusChange?: (state: UpdateState) => void
}

export const UpdateBanner: React.FC<UpdateBannerProps> = ({
  endpointPrefix = '/api/updates',
  onVersionStatusChange,
}) => {
  const [state, setState] = useState<UpdateState | null>(null)
  const [showNotes, setShowNotes] = useState(false)
  const [busy, setBusy] = useState(false)

  useEffect(() => {
    let active = true
    let timer: ReturnType<typeof setTimeout> | null = null

    const poll = async () => {
      try {
        const st = await api.getUpdateStatus(endpointPrefix)
        if (!active) return
        setState(st)
        onVersionStatusChange?.(st)
        const fast =
          st.status === 'idle' ||
          st.status === 'checking' ||
          st.status === 'downloading' ||
          st.status === 'installing'
        timer = setTimeout(poll, fast ? 700 : 12000)
      } catch {
        if (active) timer = setTimeout(poll, 15000)
      }
    }

    poll()
    return () => {
      active = false
      if (timer) clearTimeout(timer)
    }
  }, [endpointPrefix, onVersionStatusChange])

  if (!state) return null

  const activeTransfer =
    state.status === 'downloading' || state.status === 'installing' || state.status === 'ready_to_restart'
  const showBanner = activeTransfer || (state.update_available && !state.dismissed)
  if (!showBanner) return null

  const handleApply = async () => {
    setBusy(true)
    try {
      const next = await api.applyUpdate(endpointPrefix)
      setState(next)
      onVersionStatusChange?.(next)
    } catch (e) {
      const msg = e instanceof Error ? e.message : 'Error al aplicar la actualización'
      setState((prev) => (prev ? { ...prev, status: 'error', error: msg } : prev))
    } finally {
      setBusy(false)
    }
  }

  const handleDismiss = async () => {
    try {
      const next = await api.dismissUpdate(endpointPrefix)
      setState(next)
      onVersionStatusChange?.(next)
    } catch {
      /* ignore */
    }
  }

  return (
    <div
      style={{
        margin: '10px 20px 0',
        padding: '10px 14px',
        borderRadius: 10,
        border: '1px solid rgba(56, 189, 248, 0.35)',
        background: 'linear-gradient(90deg, rgba(14, 165, 233, 0.14), rgba(139, 92, 246, 0.12))',
        display: 'flex',
        flexDirection: 'column',
        gap: 8,
      }}
    >
      <div style={{ display: 'flex', alignItems: 'center', justifyContent: 'space-between', gap: 12, flexWrap: 'wrap' }}>
        <div style={{ display: 'flex', alignItems: 'center', gap: 10, flexWrap: 'wrap' }}>
          <Sparkles size={16} color="var(--cyan)" />
          <strong style={{ fontSize: 13 }}>
            {state.status === 'ready_to_restart'
              ? 'Actualización lista'
              : state.status === 'downloading'
                ? `Descargando v${state.latest_version}...`
                : state.status === 'installing'
                  ? `Instalando v${state.latest_version}...`
                  : `Nueva actualización disponible para ${state.app_name}`}
          </strong>
          {state.latest_version && (
            <span className="pill info mono" style={{ fontSize: 11.5 }}>
              v{state.current_version} → v{state.latest_version}
            </span>
          )}
          {state.message && (
            <span style={{ fontSize: 12.5, color: 'var(--text-secondary)' }}>{state.message}</span>
          )}
        </div>

        <div style={{ display: 'flex', alignItems: 'center', gap: 8, flexWrap: 'wrap' }}>
          {state.release_notes && (
            <button className="btn btn-sm" type="button" onClick={() => setShowNotes((v) => !v)}>
              {showNotes ? 'Ocultar notas' : 'Ver notas'}
            </button>
          )}
          {state.release_url && (
            <a
              className="btn btn-sm"
              href={state.release_url}
              target="_blank"
              rel="noreferrer"
              style={{ textDecoration: 'none' }}
            >
              <ExternalLink size={12} /> GitHub
            </a>
          )}
          {state.status !== 'ready_to_restart' && (
            <button
              className="btn btn-sm btn-primary"
              type="button"
              disabled={busy || state.status === 'downloading' || state.status === 'installing'}
              onClick={handleApply}
            >
              {state.status === 'downloading' || state.status === 'installing' ? (
                <>
                  <RefreshCw size={12} className="spin" />{' '}
                  {state.status === 'downloading' ? `${state.download_progress_pct.toFixed(0)}%` : 'Instalando...'}
                </>
              ) : (
                <>
                  <Download size={12} />{' '}
                  {state.is_frozen || endpointPrefix !== '/api/updates' ? 'Actualizar ahora' : 'Actualizar (git pull)'}
                </>
              )}
            </button>
          )}
          {!activeTransfer && (
            <button
              className="btn btn-sm"
              type="button"
              onClick={handleDismiss}
              title="Ocultar para esta versión"
            >
              <X size={12} /> Más tarde
            </button>
          )}
        </div>
      </div>

      {state.status === 'downloading' && (
        <div style={{ display: 'flex', alignItems: 'center', gap: 10 }}>
          <div
            style={{
              flex: 1,
              height: 6,
              borderRadius: 999,
              background: 'rgba(255,255,255,0.08)',
              overflow: 'hidden',
            }}
          >
            <div
              style={{
                width: `${Math.min(100, Math.max(2, state.download_progress_pct))}%`,
                height: '100%',
                background: 'linear-gradient(90deg, var(--cyan), var(--violet))',
                transition: 'width 0.2s ease',
              }}
            />
          </div>
          <span className="mono" style={{ fontSize: 11.5, color: 'var(--text-secondary)' }}>
            {formatBytes(state.downloaded_bytes)}
            {state.asset_size_bytes > 0 ? ` / ${formatBytes(state.asset_size_bytes)}` : ''}
          </span>
        </div>
      )}

      {state.error && (
        <div className="alert-banner" style={{ marginTop: 2 }}>
          {state.error}
        </div>
      )}

      {showNotes && state.release_notes && (
        <pre
          className="mono"
          style={{
            margin: 0,
            padding: '8px 10px',
            borderRadius: 8,
            background: 'rgba(0,0,0,0.3)',
            maxHeight: 140,
            overflowY: 'auto',
            whiteSpace: 'pre-wrap',
            fontSize: 11.5,
            color: 'var(--text-secondary)',
          }}
        >
          {state.release_notes}
        </pre>
      )}
    </div>
  )
}
