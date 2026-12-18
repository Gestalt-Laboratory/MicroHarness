// Piezas comunes de la página «Context Kernel» (port de las del panel de dsh, `ck-web-panel/lib/client.js`):
// botones, pestañas, etiquetas, iconos, cabecera, buscador y los estilos en línea `S`.
import React, { useState } from 'react'
import './ck.css'

export const AGENT_LABELS: Record<string, string> = {
  'claude-code': 'Claude Code',
  codex: 'Codex',
  opencode: 'OpenCode',
  antigravity: 'Antigravity',
  'micro-harness': 'MicroHarness',
  dsh: 'dsh',
}
export const AGENTS = Object.keys(AGENT_LABELS)
export const EMBEDDINGS = ['auto', 'gemini', 'openrouter', 'openai', 'local', 'hash']
// Proyecto confidencial (NDA): nada de su código sale del equipo. Embeddings sólo hash o local; el hub rechaza
// los agentes en la nube (Claude Code, Codex, Antigravity y el motor para ChatGPT) y la ingesta con LLM.
export const CONFIDENTIAL_EMBEDDINGS = ['hash', 'local']
export const CLOUD_AGENTS = ['claude-code', 'codex', 'antigravity']
export const LOCAL_AGENTS = AGENTS.filter((a) => !CLOUD_AGENTS.includes(a))

/** The embeddings the form offers: a confidential project only hash or local. */
export function embeddingChoices(confidential: boolean): string[] {
  return confidential ? CONFIDENTIAL_EMBEDDINGS : EMBEDDINGS
}

/** Form state after toggling «Confidencial (NDA)»: embeddings that could reach the cloud become hash. */
export function withConfidential<F extends { embeddings: string; confidential?: boolean }>(form: F, confidential: boolean): F {
  const embeddings = confidential && !CONFIDENTIAL_EMBEDDINGS.includes(form.embeddings) ? 'hash' : form.embeddings
  return { ...form, confidential, embeddings }
}

export const CONFIDENTIAL_TEXT = {
  header:
    'Confidencial (NDA): nada de su código sale de este equipo. Sin agentes en la nube (Claude Code, Codex, Kimi Code, Antigravity, ChatGPT), sin ingesta con LLM y embeddings sólo hash o local. Úsalo desde una sesión confidencial de MicroHarness (Context Kernel confidencial activado en Opciones y un modelo local).',
  agent:
    'Proyecto confidencial (NDA): el agente unificado usa Claude Code y Codex, que envían el código a modelos en la nube, así que aquí no se pueden usar. Trabaja con el agente de MicroHarness en una sesión confidencial con un modelo local.',
  agents:
    'Proyecto confidencial (NDA): no se pueden usar agentes en la nube. Claude Code, Codex, Kimi Code, Antigravity y el motor para ChatGPT están desactivados; OpenCode y MicroHarness sólo con un modelo local.',
}

// Colores del tema de MicroHarness con los nombres que usaba el panel de dsh.
export const T = {
  label1: 'var(--text-primary)',
  label2: '#cbd5e1',
  label3: 'var(--text-secondary)',
  caption: 'var(--text-muted)',
  border2: 'var(--border-subtle)',
  border3: 'var(--border-strong)',
  hover: 'var(--bg-hover)',
  active: 'rgba(255,255,255,.14)',
  layer1: 'var(--bg-elevated)',
  code: 'rgba(0,0,0,.35)',
  danger: 'var(--rose)',
  success: 'var(--emerald)',
  warn: 'var(--amber)',
  info: 'var(--cyan)',
  mono: "'JetBrains Mono', ui-monospace, SFMono-Regular, monospace",
}
const BORDER = `1px solid ${T.border2}`

type Style = React.CSSProperties
export const S = {
  card: (active: boolean): Style => ({ padding: '8px 12px', borderRadius: 12, cursor: 'pointer', marginBottom: 6, border: BORDER, background: active ? T.hover : 'transparent' }),
  box: { padding: '12px 14px', borderRadius: 12, border: BORDER, margin: '12px 0' } as Style,
  muted: { color: T.label3, fontSize: 13, lineHeight: '20px' } as Style,
  warn: { color: T.danger, fontSize: 13 } as Style,
  mono: { fontFamily: T.mono, fontSize: 12, wordBreak: 'break-all' } as Style,
  row: { display: 'flex', gap: 8, flexWrap: 'wrap', alignItems: 'center', margin: '10px 0' } as Style,
  btn: { boxSizing: 'border-box', display: 'inline-flex', alignItems: 'center', height: 28, padding: '0 10px', borderRadius: 8, cursor: 'pointer', border: 'none', boxShadow: `inset 0 0 0 1px ${T.border3}`, background: 'transparent', color: 'inherit', fontSize: 12 } as Style,
  input: { boxSizing: 'border-box', flex: 1, minWidth: 160, height: 32, padding: '0 10px', borderRadius: 8, border: 'none', boxShadow: `inset 0 0 0 1px ${T.border3}`, background: 'transparent', color: 'inherit', font: 'inherit', fontSize: 13 } as Style,
  select: { boxSizing: 'border-box', height: 32, padding: '0 8px', borderRadius: 8, border: 'none', boxShadow: `inset 0 0 0 1px ${T.border3}`, background: T.layer1, color: 'inherit', font: 'inherit', fontSize: 13 } as Style,
  badge: (ok: boolean): Style => ({
    display: 'inline-flex', alignItems: 'center', padding: '1px 8px', borderRadius: 999, fontSize: 11, lineHeight: '17px', fontWeight: 500,
    background: ok ? `color-mix(in srgb, ${T.success} 10%, transparent)` : 'var(--bg-hover)', color: ok ? T.success : T.label2,
  }),
  h2: { fontSize: 16, lineHeight: '24px', fontWeight: 500, margin: '0 0 4px' } as Style,
  h3: { fontSize: 14, lineHeight: '22px', fontWeight: 500, margin: '20px 0 8px' } as Style,
  pre: { whiteSpace: 'pre-wrap', fontFamily: T.mono, fontSize: 12, maxHeight: 320, overflow: 'auto', padding: 10, borderRadius: 8, background: T.code } as Style,
  msg: (role: string): Style => ({ padding: '6px 10px', margin: '6px 0', borderRadius: 8, borderLeft: `3px solid ${role === 'user' ? T.info : T.border3}` }),
  field: { display: 'flex', flexDirection: 'column', gap: 6, fontSize: 13 } as Style,
  fieldLabel: { color: T.label2, fontSize: 13, lineHeight: '20px', fontWeight: 500 } as Style,
}

// --- Controles ----------------------------------------------------------------------------------------------

export interface ButtonProps {
  onClick: () => unknown
  children?: React.ReactNode
  variant?: 'outline' | 'primary' | 'ghost' | 'danger'
  size?: 'sm' | 'md'
  disabled?: boolean
  title?: string
}

/** A button that shows «…» and stays disabled while its (async) action runs. */
export function Button(props: ButtonProps) {
  const [busy, setBusy] = useState(false)
  const off = busy || !!props.disabled
  return (
    <button
      type="button"
      className="ckp-btn"
      data-variant={props.variant || 'outline'}
      data-size={props.size || 'sm'}
      disabled={off}
      title={props.title}
      onClick={async () => {
        setBusy(true)
        try {
          await props.onClick()
        } finally {
          setBusy(false)
        }
      }}
    >
      {busy ? '…' : props.children}
    </button>
  )
}

export function TabBar({ tabs, current, onChange }: { tabs: Array<[string, React.ReactNode]>; current: string; onChange: (id: string) => void }) {
  return (
    <div className="ckp-tabs" role="tablist">
      {tabs.map(([id, label]) => (
        <button key={id} type="button" role="tab" aria-selected={id === current} className="ckp-tab" onClick={() => onChange(id)}>
          {label}
        </button>
      ))}
    </div>
  )
}

export function Field({ label, children }: { label: React.ReactNode; children: React.ReactNode }) {
  return (
    <label style={S.field}>
      <span style={S.fieldLabel}>{label}</span>
      {children}
    </label>
  )
}

export type Tone = 'neutral' | 'success' | 'info' | 'warning' | 'danger'

export function Tag({ tone, title, children }: { tone?: Tone; title?: string; children: React.ReactNode }) {
  return (
    <span className="ckp-tag" data-tone={tone || 'neutral'} title={title}>
      {children}
    </span>
  )
}

// --- Iconos (los del panel: trazo 1.5 sobre 20×20) -----------------------------------------------------------

export function Svg({ size, children }: { size?: number; children: React.ReactNode }) {
  const px = size || 20
  return (
    <svg width={px} height={px} viewBox="0 0 20 20" fill="none" stroke="currentColor" strokeWidth={1.5} strokeLinecap="round" strokeLinejoin="round" aria-hidden>
      {children}
    </svg>
  )
}
type IconProps = { size?: number }
export const FolderIcon = ({ size }: IconProps) => (
  <Svg size={size}>
    <path d="M2.75 6.25a1.5 1.5 0 0 1 1.5-1.5h3.3l1.6 1.75h6.6a1.5 1.5 0 0 1 1.5 1.5v6.75a1.5 1.5 0 0 1-1.5 1.5H4.25a1.5 1.5 0 0 1-1.5-1.5z" />
  </Svg>
)
export const LockIcon = ({ size }: IconProps) => (
  <Svg size={size}>
    <rect x={4} y={8.75} width={12} height={8.5} rx={1.75} />
    <path d="M6.75 8.75V6.5a3.25 3.25 0 0 1 6.5 0v2.25" />
  </Svg>
)
export const Chevron = ({ left }: { left?: boolean }) => (
  <Svg size={16}>
    <path d={left ? 'M12 5l-5 5 5 5' : 'M8 5l5 5-5 5'} />
  </Svg>
)
export const PlusIcon = () => (
  <Svg size={16}>
    <path d="M10 4.5v11M4.5 10h11" />
  </Svg>
)
export const SearchIcon = () => (
  <Svg size={16}>
    <circle cx={9} cy={9} r={5.25} />
    <path d="M13 13l3.5 3.5" />
  </Svg>
)
export const RefreshIcon = () => (
  <Svg size={16}>
    <path d="M15.5 9.5a5.5 5.5 0 1 1-1.6-3.9M15.5 4.5v3h-3" />
  </Svg>
)
export const DbIcon = ({ size }: IconProps) => (
  <Svg size={size || 16}>
    <ellipse cx={10} cy={5.5} rx={5.75} ry={2.25} />
    <path d="M4.25 5.5v9c0 1.24 2.57 2.25 5.75 2.25s5.75-1.01 5.75-2.25v-9M4.25 10c0 1.24 2.57 2.25 5.75 2.25s5.75-1.01 5.75-2.25" />
  </Svg>
)
export const CheckBox = ({ on, locked }: { on?: boolean; locked?: boolean }) => (
  <span className="ckp-check" data-on={!!on} aria-hidden>
    {locked ? (
      <LockIcon size={12} />
    ) : on ? (
      <Svg size={12}>
        <path d="M4.5 10.5l3.5 3.5 7.5-8" strokeWidth={2.2} />
      </Svg>
    ) : null}
  </span>
)

// --- Composición -----------------------------------------------------------------------------------------------

export function ConfidentialNotice({ text }: { text: React.ReactNode }) {
  return (
    <div className="ckp-notice" role="note" data-ck-confidential>
      <LockIcon size={16} />
      <span>{text}</span>
    </div>
  )
}

/** Page header: title, one line of introduction and the actions on the right. */
export function PageHead({
  title,
  tags,
  intro,
  actions,
  onBack,
  backLabel,
}: {
  title: React.ReactNode
  tags?: React.ReactNode
  intro?: React.ReactNode
  actions?: React.ReactNode
  onBack?: () => void
  backLabel?: string
}) {
  return (
    <div className="ckp-top">
      {onBack ? (
        <button type="button" className="ckp-btn ckp-back" data-variant="ghost" onClick={onBack}>
          <Chevron left />
          {backLabel || 'Proyectos'}
        </button>
      ) : null}
      <header className="ckp-head">
        <div className="ckp-heading">
          <h1 className="ckp-title">
            {title}
            {tags || null}
          </h1>
          {intro ? <div className="ckp-intro">{intro}</div> : null}
        </div>
        {actions ? <div className="ckp-toolbar">{actions}</div> : null}
      </header>
    </div>
  )
}

export function SearchBox({ value, onChange, placeholder }: { value: string; onChange: (v: string) => void; placeholder: string }) {
  return (
    <label className="ckp-search">
      <SearchIcon />
      <input
        type="search"
        value={value}
        placeholder={placeholder}
        aria-label={placeholder}
        onChange={(e) => onChange(e.target.value)}
        onKeyDown={(e) => {
          if (e.key === 'Escape') onChange('')
        }}
      />
    </label>
  )
}

// --- Utilidades de texto -----------------------------------------------------------------------------------------

export const amount = (n: number, one: string, many: string) => `${n} ${n === 1 ? one : many}`
export const plural = (n: number, word: string) => `${n} ${word}${n === 1 ? '' : 's'}`
export const when = (iso?: string | null) => (iso ? new Date(iso).toLocaleString() : 'nunca')
export const foldText = (s: unknown) =>
  String(s || '')
    .normalize('NFD')
    .replace(/[\u0300-\u036f]/g, '')
    .toLowerCase()
