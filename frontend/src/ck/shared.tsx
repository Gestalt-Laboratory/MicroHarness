// Piezas que usan varias pestañas (Estado, Vault, Gobernanza, Agentes, Skills): semáforos, iconos de nota,
// enlaces a Obsidian y líneas de nota. Port de `ck-web-panel/lib/client.js`.
/* eslint-disable @typescript-eslint/no-explicit-any */
import React from 'react'
import { copyText } from './api'
import { S, Svg, T, Tag, Tone, amount } from './ui'

export type Level = 'ok' | 'warn' | 'bad' | 'unknown'

export const LEVEL_COLORS: Record<Level, string> = { ok: T.success, warn: T.warn, bad: T.danger, unknown: T.label3 }
export const LEVEL_RANK: Record<Level, number> = { ok: 0, unknown: 1, warn: 2, bad: 3 }
export const worst = (levels: Level[]): Level => levels.reduce<Level>((a, b) => (LEVEL_RANK[b] > LEVEL_RANK[a] ? b : a), 'ok')
export const LEVEL_TAGS: Record<Level, [Tone, string]> = {
  ok: ['success', 'Al día'],
  warn: ['warning', 'Revisar'],
  bad: ['danger', 'Necesita acción'],
  unknown: ['neutral', 'Sin comprobar'],
}

export function Light({ level, children }: { level: Level; children?: React.ReactNode }) {
  return (
    <span data-ck-level={level} style={{ display: 'inline-flex', alignItems: 'center', gap: 6, color: LEVEL_COLORS[level] }}>
      <span aria-hidden style={{ width: 10, height: 10, borderRadius: 999, background: LEVEL_COLORS[level], display: 'inline-block', flex: 'none' }} />
      {children}
    </span>
  )
}

export const LevelIcon = ({ level, size }: { level: Level; size?: number }) => (
  <Svg size={size || 20}>
    {level === 'ok' ? (
      <path d="M5 10.5l3.2 3.2L15 6.5" />
    ) : level === 'unknown' ? (
      <>
        <circle cx={10} cy={10} r={6.5} />
        <path d="M10 6.5v4l2.5 1.5" />
      </>
    ) : (
      <>
        <path d="M10 5.5v5.5" />
        <path d="M10 14.25v.25" />
      </>
    )}
  </Svg>
)

export const NOTE_TYPES: Record<string, string> = {
  moc: 'Mapas',
  'doc-tecnica': 'Arquitectura y APIs',
  'analisis-codigo': 'Código',
  sesion: 'Sesiones',
  session: 'Sesiones',
  norma: 'Normas',
  nota: 'Notas',
  procedimiento: 'Procedimientos',
  documentacion: 'Documentación',
  decision: 'Decisiones',
  glosario: 'Glosario',
}
export const typeLabel = (type?: string) =>
  NOTE_TYPES[type || ''] || (type ? type.charAt(0).toUpperCase() + type.slice(1).replace(/-/g, ' ') : 'Sin tipo')

export const NoteIcon = ({ type }: { type?: string }) => (
  <Svg size={16}>
    {type === 'moc' ? (
      <>
        <circle cx={10} cy={10} r={2} />
        <circle cx={4.5} cy={5} r={1.5} />
        <circle cx={15.5} cy={5} r={1.5} />
        <circle cx={10} cy={16} r={1.5} />
        <path d="M8.4 8.8L5.6 6M11.6 8.8L14.4 6M10 12v2.5" />
      </>
    ) : type === 'analisis-codigo' ? (
      <path d="M7.5 6L3.5 10l4 4M12.5 6l4 4-4 4" />
    ) : type === 'doc-tecnica' ? (
      <>
        <rect x={3.5} y={3.5} width={5} height={5} rx={1} />
        <rect x={11.5} y={3.5} width={5} height={5} rx={1} />
        <rect x={7.5} y={11.5} width={5} height={5} rx={1} />
      </>
    ) : (
      <>
        <path d="M5.5 3h6l3 3v11h-9z" />
        <path d="M8 10h4M8 13h4" />
      </>
    )}
  </Svg>
)

/** Small link-like button used in note lines. */
export const LINK: React.CSSProperties = { ...S.btn, padding: '0 6px', fontSize: 11, textDecoration: 'none' }

export interface ObsidianInfo {
  installed?: boolean
  vault?: string | null
}

/** «Abrir en Obsidian»: a real link only when Obsidian has the vault registered; otherwise it explains how. */
export function obsidianLink({
  abs,
  obsidian,
  vaultPath,
  notify,
  label,
  className,
  style,
}: {
  abs: string
  obsidian?: ObsidianInfo | null
  vaultPath?: string
  notify?: (t: string) => void
  label: React.ReactNode
  className?: string
  style?: React.CSSProperties
}): React.ReactNode {
  if (!abs) return null
  if (obsidian && obsidian.vault) {
    return (
      <a className={className} href={`obsidian://open?path=${encodeURIComponent(abs)}`} style={style} title="Abrir en Obsidian">
        {label}
      </a>
    )
  }
  const help =
    obsidian && obsidian.installed === false
      ? 'No encuentro Obsidian en este equipo.'
      : 'Obsidian aún no tiene este vault: ábrelo una vez en Obsidian con «Abrir carpeta como vault»'
  return (
    <button
      type="button"
      className={className}
      style={{ ...(style || {}), opacity: 0.7 }}
      title={help}
      onClick={async () => {
        if (!notify) return
        if (obsidian && obsidian.installed === false) return notify(help)
        const copied = vaultPath ? await copyText(String(vaultPath)) : false
        notify(
          `${help} y elige ${vaultPath}${copied ? ' (ruta copiada)' : ''}. Si es una carpeta oculta, Ctrl+H la muestra. Después este botón abrirá las notas.`,
        )
      }}
    >
      {label}
    </button>
  )
}

export function NoteLine({
  item,
  vaultPath,
  local,
  onOpen,
  notify,
  extra,
  obsidian,
}: {
  item: { id?: string; file?: string; [k: string]: any }
  vaultPath?: string
  local?: boolean
  onOpen?: (id: string) => void
  notify: (t: string) => void
  extra?: React.ReactNode
  obsidian?: ObsidianInfo | null
}) {
  const file = item.file || ''
  const sep = String(vaultPath || '').includes('\\') ? '\\' : '/'
  const abs = vaultPath && file ? `${String(vaultPath).replace(/[\\/]+$/, '')}${sep}${file.split('/').join(sep)}` : ''
  return (
    <div style={{ ...S.row, margin: '2px 0', gap: 6 }}>
      {item.id ? <span style={S.mono}>{item.id}</span> : null}
      {file && !(item.id && file.endsWith(`${item.id}.md`)) ? <span style={{ ...S.muted, ...S.mono }}>{file}</span> : null}
      {extra ? <span style={S.muted}>{extra}</span> : null}
      {item.id && onOpen ? (
        <button type="button" style={LINK} onClick={() => onOpen(item.id as string)}>
          Ver
        </button>
      ) : null}
      {local ? obsidianLink({ abs, obsidian, vaultPath, notify, label: 'Obsidian', style: LINK }) : null}
      {abs ? (
        <button type="button" style={LINK} onClick={async () => notify((await copyText(abs)) ? 'Ruta copiada' : 'No se pudo copiar')}>
          Copiar ruta
        </button>
      ) : null}
    </div>
  )
}

export function Items<I>({ title, count, items, line }: { title: string; count?: number; items?: I[]; line: (item: I) => React.ReactNode }) {
  if (!count) return null
  const shown = items || []
  return (
    <details style={{ margin: '4px 0' }}>
      <summary style={{ cursor: 'pointer' }}>{`${title}: ${count}`}</summary>
      <div style={{ margin: '2px 0 6px 14px' }}>
        {shown.map((item, i) => (
          <div key={i}>{line(item)}</div>
        ))}
        {count > shown.length ? <div style={S.muted}>{`… y ${count - shown.length} más`}</div> : null}
      </div>
    </details>
  )
}

/** «hace 5 min», «hace 3 h», «hace 2 días» or the date; «nunca» without a date. */
export function ago(iso?: string | null): string {
  if (!iso) return 'nunca'
  const ms = Date.now() - new Date(iso).getTime()
  if (!Number.isFinite(ms)) return '?'
  const min = Math.round(ms / 60000)
  if (min < 1) return 'ahora mismo'
  if (min < 60) return `hace ${min} min`
  const hours = Math.round(min / 60)
  if (hours < 24) return `hace ${hours} h`
  const days = Math.round(hours / 24)
  return days < 30 ? `hace ${amount(days, 'día', 'días')}` : new Date(iso).toLocaleDateString()
}

/** The last meaningful error line of a command's output (ANSI codes stripped). */
export function shortError(message: string): string {
  const lines = String(message || '')
    .replace(/\u001b\[[0-9;]*m/g, '')
    .split('\n')
    .map((l) => l.trim())
    .filter(Boolean)
  const last = lines.reverse().find((l) => /Error:|error:/.test(l)) || lines[0] || ''
  return last.replace(/^.*?(\w*Error): /, '').slice(0, 240)
}

export { Tag }
