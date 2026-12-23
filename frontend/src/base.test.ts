import { describe, expect, it } from 'vitest'
import { apiBase, withBase } from './base'

const at = (href: string) => ({ href, search: new URL(href).search })

describe('apiBase', () => {
  it('is the folder the page was loaded from', () => {
    expect(apiBase(at('http://127.0.0.1:8787/'))).toBe('')
    expect(apiBase(at('http://127.0.0.1:7860/agent/?embedded=1&host=plataforma&view=ck'))).toBe('/agent')
    expect(apiBase(at('http://127.0.0.1:7860/agent/index.html'))).toBe('/agent')
  })

  it('takes ?api_base= only as a path on this origin', () => {
    expect(apiBase(at('http://127.0.0.1:7860/micro-harness/?embedded=1&api_base=/'))).toBe('')
    expect(apiBase(at('http://127.0.0.1:7860/micro-harness/?api_base=/omnillm/'))).toBe('/omnillm')
    const bad = ['//evil.example', 'https://evil.example', 'api', '/\\evil.example', '/\t/evil.example', '/\n/evil.example']
    for (const ref of [...bad, '/\r\n/evil.example', '\t//evil.example', '/.//evil.example', '/x/..//evil.example', '//[']) {
      expect(apiBase(at(`http://127.0.0.1:7860/agent/?api_base=${encodeURIComponent(ref)}`))).toBe('/agent')
    }
  })

  it('never sends the requests to a host named in the path', () => {
    expect(apiBase(at('http://127.0.0.1:8787//evil.example/'))).toBe('')
  })
})

describe('withBase', () => {
  it('prefixes only paths on this origin', () => {
    expect(withBase('/api/agent/status', '/agent')).toBe('/agent/api/agent/status')
    expect(withBase('/api/agent/status', '')).toBe('/api/agent/status')
    expect(withBase('//evil.example/x', '/agent')).toBe('//evil.example/x')
    expect(withBase('https://x/y', '/agent')).toBe('https://x/y')
  })
})
