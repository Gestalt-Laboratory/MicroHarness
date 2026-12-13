import React, { useState } from 'react'
import { Check, Copy } from 'lucide-react'

interface MarkdownViewProps {
  text: string
}

function renderInline(line: string, keyPrefix: string): React.ReactNode[] {
  const tokens: React.ReactNode[] = []
  const pattern = /(`[^`\n]+`|\*\*[^*\n]+\*\*|\*[^*\n]+\*|\[[^\]\n]+\]\((https?:\/\/[^\s)]+)\))/g
  let lastIdx = 0
  let match: RegExpExecArray | null
  let partIdx = 0

  while ((match = pattern.exec(line)) !== null) {
    if (match.index > lastIdx) {
      tokens.push(line.slice(lastIdx, match.index))
    }
    const raw = match[0]
    const k = `${keyPrefix}-${partIdx++}`
    if (raw.startsWith('`') && raw.endsWith('`')) {
      tokens.push(
        <code key={k} className="md-inline-code">
          {raw.slice(1, -1)}
        </code>,
      )
    } else if (raw.startsWith('**') && raw.endsWith('**')) {
      tokens.push(<strong key={k}>{raw.slice(2, -2)}</strong>)
    } else if (raw.startsWith('*') && raw.endsWith('*')) {
      tokens.push(<em key={k}>{raw.slice(1, -1)}</em>)
    } else if (raw.startsWith('[')) {
      const mLink = /^\[([^\]]+)\]\((https?:\/\/[^\s)]+)\)$/.exec(raw)
      if (mLink) {
        tokens.push(
          <a
            key={k}
            href={mLink[2]}
            target="_blank"
            rel="noreferrer"
            style={{ color: 'var(--cyan)', textDecoration: 'underline' }}
          >
            {mLink[1]}
          </a>,
        )
      } else {
        tokens.push(raw)
      }
    }
    lastIdx = match.index + raw.length
  }

  if (lastIdx < line.length) {
    tokens.push(line.slice(lastIdx))
  }
  return tokens
}

const CodeBlock: React.FC<{ lang: string; code: string }> = ({ lang, code }) => {
  const [copied, setCopied] = useState(false)

  const handleCopy = async () => {
    try {
      await navigator.clipboard.writeText(code)
      setCopied(true)
      setTimeout(() => setCopied(false), 1800)
    } catch {
      /* ignore clipboard error */
    }
  }

  return (
    <div className="md-code-block">
      <div className="md-code-header">
        <span className="mono">{lang || 'code'}</span>
        <button className="chip" type="button" onClick={handleCopy} style={{ padding: '2px 7px', display: 'inline-flex', alignItems: 'center', gap: 4 }}>
          {copied ? <Check size={11} color="var(--emerald)" /> : <Copy size={11} />}
          <span>{copied ? 'Copiado' : 'Copiar'}</span>
        </button>
      </div>
      <pre>
        <code>{code}</code>
      </pre>
    </div>
  )
}

function renderTextSegment(segment: string, baseKey: string): React.ReactNode[] {
  const lines = segment.split(/\r?\n/)
  const blocks: React.ReactNode[] = []
  let i = 0

  while (i < lines.length) {
    const line = lines[i]
    const trimmed = line.trim()
    if (!trimmed) {
      i++
      continue
    }

    const headingMatch = /^(#{1,4})\s+(.*)$/.exec(trimmed)
    if (headingMatch) {
      const lvl = headingMatch[1].length
      const content = renderInline(headingMatch[2], `${baseKey}-h-${i}`)
      if (lvl === 1) blocks.push(<h1 key={`${baseKey}-h-${i}`}>{content}</h1>)
      else if (lvl === 2) blocks.push(<h2 key={`${baseKey}-h-${i}`}>{content}</h2>)
      else if (lvl === 3) blocks.push(<h3 key={`${baseKey}-h-${i}`}>{content}</h3>)
      else blocks.push(<h4 key={`${baseKey}-h-${i}`}>{content}</h4>)
      i++
      continue
    }

    if (trimmed.startsWith('>')) {
      const quoteLines: string[] = []
      while (i < lines.length && lines[i].trim().startsWith('>')) {
        quoteLines.push(lines[i].trim().replace(/^>\s?/, ''))
        i++
      }
      blocks.push(
        <blockquote key={`${baseKey}-q-${i}`}>
          {quoteLines.map((ql, qIdx) => (
            <div key={qIdx}>{renderInline(ql, `${baseKey}-ql-${i}-${qIdx}`)}</div>
          ))}
        </blockquote>,
      )
      continue
    }

    if (/^[-*]\s+/.test(trimmed)) {
      const items: string[] = []
      while (i < lines.length && /^[-*]\s+/.test(lines[i].trim())) {
        items.push(lines[i].trim().replace(/^[-*]\s+/, ''))
        i++
      }
      blocks.push(
        <ul key={`${baseKey}-ul-${i}`}>
          {items.map((it, idx) => (
            <li key={idx}>{renderInline(it, `${baseKey}-uli-${i}-${idx}`)}</li>
          ))}
        </ul>,
      )
      continue
    }

    if (/^\d+\.\s+/.test(trimmed)) {
      const items: string[] = []
      while (i < lines.length && /^\d+\.\s+/.test(lines[i].trim())) {
        items.push(lines[i].trim().replace(/^\d+\.\s+/, ''))
        i++
      }
      blocks.push(
        <ol key={`${baseKey}-ol-${i}`}>
          {items.map((it, idx) => (
            <li key={idx}>{renderInline(it, `${baseKey}-oli-${i}-${idx}`)}</li>
          ))}
        </ol>,
      )
      continue
    }

    const paraLines: string[] = []
    while (
      i < lines.length &&
      lines[i].trim() &&
      !/^(#{1,4})\s+/.test(lines[i].trim()) &&
      !lines[i].trim().startsWith('>') &&
      !/^[-*]\s+/.test(lines[i].trim()) &&
      !/^\d+\.\s+/.test(lines[i].trim())
    ) {
      paraLines.push(lines[i])
      i++
    }
    blocks.push(
      <p key={`${baseKey}-p-${i}`}>
        {paraLines.map((pl, pIdx) => (
          <React.Fragment key={pIdx}>
            {pIdx > 0 && <br />}
            {renderInline(pl, `${baseKey}-pl-${i}-${pIdx}`)}
          </React.Fragment>
        ))}
      </p>,
    )
  }

  return blocks
}

export const MarkdownView: React.FC<MarkdownViewProps> = ({ text }) => {
  if (!text) return null

  const parts: Array<{ type: 'text' | 'code'; content: string; lang?: string }> = []
  const fence = /```([a-zA-Z0-9_+-]*)\r?\n([\s\S]*?)```/g
  let lastIndex = 0
  let match: RegExpExecArray | null

  while ((match = fence.exec(text)) !== null) {
    if (match.index > lastIndex) {
      parts.push({ type: 'text', content: text.slice(lastIndex, match.index) })
    }
    parts.push({ type: 'code', lang: match[1] || '', content: match[2].replace(/\n$/, '') })
    lastIndex = match.index + match[0].length
  }
  if (lastIndex < text.length) {
    parts.push({ type: 'text', content: text.slice(lastIndex) })
  }

  return (
    <div className="md-body">
      {parts.map((part, idx) =>
        part.type === 'code' ? (
          <CodeBlock key={idx} lang={part.lang || ''} code={part.content} />
        ) : (
          <React.Fragment key={idx}>{renderTextSegment(part.content, `seg-${idx}`)}</React.Fragment>
        ),
      )}
    </div>
  )
}
