import React, { useEffect, useMemo, useState } from 'react'
import { ArrowUp, Check, FileCode, Folder, HardDrive, Search, X } from 'lucide-react'
import { api, formatBytes } from '../api'
import { FSBrowseEntry, FSBrowseResponse } from '../types'

interface FileBrowserModalProps {
  open: boolean
  mode: 'file' | 'folder'
  title: string
  initialPath?: string
  extensions?: string
  onSelect: (path: string) => void
  onClose: () => void
}

export const FileBrowserModal: React.FC<FileBrowserModalProps> = ({
  open,
  mode,
  title,
  initialPath = '',
  extensions = '',
  onSelect,
  onClose,
}) => {
  const [data, setData] = useState<FSBrowseResponse | null>(null)
  const [pathInput, setPathInput] = useState(initialPath)
  const [filter, setFilter] = useState('')
  const [selectedFile, setSelectedFile] = useState('')
  const [loading, setLoading] = useState(false)
  const [error, setError] = useState('')

  const navigate = async (targetPath: string) => {
    setLoading(true)
    setError('')
    setSelectedFile('')
    try {
      const res = await api.browseFS(targetPath, mode, extensions)
      setData(res)
      setPathInput(res.current_path)
    } catch (e) {
      setError(e instanceof Error ? e.message : 'No se pudo abrir la carpeta')
    } finally {
      setLoading(false)
    }
  }

  useEffect(() => {
    if (!open) return
    setFilter('')
    navigate(initialPath || '')
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [open, initialPath, mode, extensions])

  const filteredEntries = useMemo(() => {
    const entries = data?.entries || []
    const q = filter.trim().toLowerCase()
    if (!q) return entries
    return entries.filter((e) => e.name.toLowerCase().includes(q))
  }, [data, filter])

  if (!open) return null

  const handleEntryClick = (entry: FSBrowseEntry) => {
    if (entry.is_dir) {
      navigate(entry.path)
      return
    }
    setSelectedFile(entry.path)
  }

  const handleEntryDoubleClick = (entry: FSBrowseEntry) => {
    if (entry.is_dir) {
      navigate(entry.path)
    } else {
      onSelect(entry.path)
      onClose()
    }
  }

  const canConfirm = mode === 'folder' ? Boolean(data?.current_path) : Boolean(selectedFile)

  return (
    <div className="modal-backdrop" onClick={onClose}>
      <div className="modal-card" onClick={(e) => e.stopPropagation()}>
        <div
          className="card-header"
          style={{ padding: '14px 18px', marginBottom: 0, borderBottom: '1px solid var(--border-subtle)' }}
        >
          <h3 className="card-title">
            <Folder size={16} color="var(--cyan)" />
            {title}
          </h3>
          <button className="btn btn-sm" type="button" onClick={onClose}>
            <X size={14} />
          </button>
        </div>

        <div className="modal-body">
          {/* Drives & Shortcuts */}
          {data && (
            <div className="chip-row">
              <button type="button" className="chip mono" onClick={() => navigate('')}>
                Equipo
              </button>
              {data.drives.map((d) => (
                <button
                  key={d}
                  type="button"
                  className={`chip mono ${data.current_path.toUpperCase().startsWith(d.toUpperCase()) ? 'active' : ''}`}
                  onClick={() => navigate(d)}
                >
                  <HardDrive size={11} style={{ marginRight: 4, verticalAlign: '-1px' }} />
                  {d}
                </button>
              ))}
              {data.shortcuts.map((sc) => (
                <button
                  key={sc.path}
                  type="button"
                  className={`chip ${data.current_path.toLowerCase() === sc.path.toLowerCase() ? 'active' : ''}`}
                  onClick={() => navigate(sc.path)}
                  title={sc.path}
                >
                  {sc.label}
                </button>
              ))}
            </div>
          )}

          {/* Path Bar + Filter */}
          <div style={{ display: 'flex', gap: 8 }}>
            <button
              className="btn btn-sm"
              type="button"
              disabled={!data?.current_path}
              onClick={() => navigate(data?.parent_path || '')}
              title="Subir un nivel"
            >
              <ArrowUp size={14} />
            </button>
            <input
              className="input mono"
              placeholder="Escribe o pega una ruta (ej: /modelos o D:\modelos)..."
              value={pathInput}
              onChange={(e) => setPathInput(e.target.value)}
              onKeyDown={(e) => e.key === 'Enter' && navigate(pathInput)}
            />
            <button className="btn btn-sm" type="button" onClick={() => navigate(pathInput)}>
              Ir
            </button>
            <div style={{ position: 'relative', width: 185 }}>
              <Search size={13} style={{ position: 'absolute', left: 9, top: 10, color: 'var(--text-muted)' }} />
              <input
                className="input"
                style={{ paddingLeft: 28 }}
                placeholder="Filtrar nombre..."
                value={filter}
                onChange={(e) => setFilter(e.target.value)}
              />
            </div>
          </div>

          {error && <div className="alert-banner">{error}</div>}

          <div className="fs-list">
            {loading ? (
              <div style={{ padding: 20, color: 'var(--cyan)' }}>Cargando carpeta...</div>
            ) : filteredEntries.length === 0 ? (
              <div style={{ padding: 24, color: 'var(--text-muted)', textAlign: 'center' }}>
                No hay elementos compatibles en esta ubicación.
              </div>
            ) : (
              filteredEntries.map((entry) => {
                const isSel = !entry.is_dir && selectedFile === entry.path
                return (
                  <button
                    key={entry.path}
                    type="button"
                    className={`fs-row ${isSel ? 'selected' : ''}`}
                    onClick={() => handleEntryClick(entry)}
                    onDoubleClick={() => handleEntryDoubleClick(entry)}
                  >
                    <span style={{ display: 'flex', alignItems: 'center', gap: 8, minWidth: 0 }}>
                      {entry.is_dir ? (
                        <Folder size={15} color="var(--amber)" />
                      ) : (
                        <FileCode size={15} color="var(--cyan)" />
                      )}
                      <span className="mono" style={{ overflow: 'hidden', textOverflow: 'ellipsis', whiteSpace: 'nowrap' }}>
                        {entry.name}
                      </span>
                    </span>
                    <span className="mono" style={{ fontSize: 11.5, color: 'var(--text-muted)' }}>
                      {entry.is_dir ? 'Carpeta' : formatBytes(entry.size_bytes)}
                    </span>
                  </button>
                )
              })
            )}
          </div>

          <div style={{ display: 'flex', justifyContent: 'space-between', alignItems: 'center', gap: 10 }}>
            <span className="mono" style={{ fontSize: 12, color: 'var(--text-secondary)', overflow: 'hidden', textOverflow: 'ellipsis', whiteSpace: 'nowrap' }}>
              {mode === 'folder'
                ? data?.current_path || 'Elige una unidad o acceso rápido'
                : selectedFile || 'Haz clic o doble clic en un archivo'}
            </span>
            <div style={{ display: 'flex', gap: 8 }}>
              <button className="btn" type="button" onClick={onClose}>
                Cancelar
              </button>
              <button
                className="btn btn-primary"
                type="button"
                disabled={!canConfirm}
                onClick={() => {
                  const chosen = mode === 'folder' ? data?.current_path || '' : selectedFile
                  if (chosen) {
                    onSelect(chosen)
                    onClose()
                  }
                }}
              >
                <Check size={14} />
                {mode === 'folder' ? 'Seleccionar esta carpeta' : 'Seleccionar archivo'}
              </button>
            </div>
          </div>
        </div>
      </div>
    </div>
  )
}
