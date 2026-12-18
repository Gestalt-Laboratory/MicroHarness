// Port of the dsh panel's tests (`context-kernel/harness/tests/ck-web-panel.test.ts`) that cover chats.tsx and
// selectors.tsx. Node environment, no DOM: pure helpers directly, components through `renderToStaticMarkup`
// (initial render only; effects and fetches don't run).
/* eslint-disable @typescript-eslint/no-explicit-any */
import { renderToStaticMarkup } from 'react-dom/server'
import { describe, expect, test } from 'vitest'
import type { CkProject } from '../api'
import {
  AGENT_MARKS,
  ChatsTab,
  chatDay,
  chatEntries,
  groupChats,
  Handoff,
  messageBlocks,
  toolSummary,
  workspaceChip,
  workspaceProject,
} from '../chats'
import { ChatContextBar, ProjectSelector, SpecSelector, effectiveProjects, specGroups, specsSummary, toggleProject, toggleSpecs } from '../selectors'

const proj = (p: Partial<CkProject> & { project_id: string; repo_path: string }): CkProject => ({ name: p.project_id, session_count: 0, ...p }) as CkProject

describe('selectores de contexto', () => {
  test('el selector de specs resume la elección por grupos y alterna grupos enteros', () => {
    const caps = [{ id: 'controles', group: 'frontend' }, { id: 'tipografia', group: 'frontend' }, { id: 'backend' }]
    expect(specGroups(caps)).toEqual({ frontend: ['controles', 'tipografia'] })
    expect(specsSummary([], caps)).toBe('Specs: automático')
    expect(specsSummary(['controles', 'tipografia', 'backend'], caps)).toBe('Specs: frontend, backend')
    expect(specsSummary(['controles'], caps)).toBe('Specs: controles')
    expect(toggleSpecs(['controles'], ['controles', 'tipografia'])).toEqual(['controles', 'tipografia'])
    expect(toggleSpecs(['controles', 'tipografia', 'backend'], ['controles', 'tipografia'])).toEqual(['backend'])
  })

  test('el selector de contexto marca el proyecto del workspace sin elegirlo y nunca deja el chat sin ninguno', () => {
    const owner = { project_id: 'demo' }
    expect(effectiveProjects([], owner)).toEqual(['demo']) // nothing chosen: the workspace's project
    expect(effectiveProjects([], null)).toEqual([]) // a workspace that is no project
    expect(toggleProject([], owner, 'otro')).toEqual(['demo', 'otro']) // checking another keeps the workspace's
    expect(toggleProject(['demo', 'otro'], owner, 'otro')).toEqual([]) // back to only the workspace's: no explicit choice
    expect(toggleProject([], owner, 'demo')).toEqual([]) // unchecking the implicit one changes nothing
    expect(toggleProject(['demo', 'otro'], owner, 'demo')).toEqual(['otro'])
    expect(toggleProject([], null, 'otro')).toEqual(['otro'])
    expect(toggleProject(['otro'], null, 'otro')).toEqual([])
  })

  test('los selectores se dibujan encima de la entrada del chat, cerrados y sin pedir nada al dibujarse', () => {
    const html = renderToStaticMarkup(<ChatContextBar sessionId="sess-1" />)
    expect(html).toContain('data-ck-context-bar="sess-1"')
    expect(html).toContain('data-ck-projects="sess-1"')
    expect(html).toContain('aria-label="Proyectos de Context Kernel que consulta este chat"')
    expect(html).toContain('aria-expanded="false"')
    expect(html).not.toContain('role="menu"')
    // Before the hub answers: the workspace's project, and no Specs button (it only shows for a project with specs).
    expect(html).toContain('el del workspace')
    expect(html).not.toContain('data-ck-specs')
    expect(renderToStaticMarkup(<ChatContextBar sessionId="" />)).toBe('')
    expect(renderToStaticMarkup(<ProjectSelector sessionId="" />)).toBe('')
    expect(renderToStaticMarkup(<SpecSelector sessionId="sess-1" />)).toBe('')
  })
})

describe('chats', () => {
  test('«Todos los chats» atribuye cada chat al proyecto más específico (confidencial-5)', () => {
    const projects = [
      proj({ project_id: 'trabajo', repo_path: 'C:\\Trabajo' }),
      proj({ project_id: 'acme', repo_path: 'C:/Trabajo/Clientes/Acme', confidential: true }),
      proj({ project_id: 'otro', repo_path: 'C:/Otro' }),
    ]
    expect(workspaceProject(projects, 'c:/trabajo/clientes/acme/src')?.project_id).toBe('acme')
    expect(workspaceProject(projects, 'C:\\Trabajo\\Docs')?.project_id).toBe('trabajo')
    expect(workspaceProject(projects, 'C:/Trabajo')?.project_id).toBe('trabajo')
    expect(workspaceProject(projects, 'C:/Nada')).toBeUndefined()
  })

  test('el chip no da por proyecto del workspace uno confidencial en una sesión que no lo es (C6)', () => {
    const projects = [
      proj({ project_id: 'abierto', name: 'Abierto', repo_path: 'C:/Repos/Abierto' }),
      proj({ project_id: 'nda', name: 'Acme', repo_path: 'C:/Repos/Nda', confidential: true, vault_path: 'D:/Bovedas/Nda', index_db_path: 'D:/Indices/Nda/index.db' }),
    ]
    const at = (path: string, secure = false, selected: string[] = []) =>
      workspaceChip({ projects, selected, workspace: { path, title: path.split('/').pop() }, secure })

    // Inside the NDA repo, vault or index, or in a folder holding it: blocked, never «(este workspace)».
    for (const path of ['C:/Repos/Nda', 'c:\\repos\\nda\\src', 'D:/Bovedas/Nda/sesiones', 'D:/Indices/Nda', 'C:/Repos', 'C:/']) {
      const c = at(path)
      expect(c.blocked?.project_id, path).toBe('nda')
      expect(c.owner, path).toBeNull()
      expect(c.outside, path).toBe(false) // no «Crear proyecto con esta carpeta»: the hub would refuse it
      expect(c.danger, path).toBe(true)
      expect(c.summary, path).toMatch(/Acme \(NDA\): bloqueado en esta sesión/)
      expect(c.summary, path).not.toMatch(/este workspace/)
    }
    // Choosing other projects doesn't open it: the engine refuses every tool called from there.
    expect(at('C:/Repos/Nda/src', false, ['abierto']).summary).toMatch(/bloqueado/)
    // In a confidential session it is its project, as always.
    const secure = at('C:/Repos/Nda/src', true)
    expect(secure.blocked).toBeNull()
    expect(secure.owner?.project_id).toBe('nda')
    expect(secure.summary).toBe('Acme (este workspace)')
    expect(at('C:/Repos/Abierto/src').summary).toBe('Abierto (este workspace)')
    const outside = at('C:/Otra')
    expect(outside.outside).toBe(true)
    expect(outside.summary).toBe('sin proyecto')
    expect(at('C:/Repos/Nda-tools').blocked).toBeNull() // a sibling with the same prefix isn't the NDA folder
  })

  test('Chats junta conversaciones unificadas y chats de agentes por fecha y pliega las herramientas', () => {
    const entries = chatEntries(
      [{ thread_id: 'a1b2c3d4e5f6', title: 'Migrar pagos', updated_at: '2026-12-13T10:00:00Z', turn_count: 2, last_status: 'ok', native: { 'claude-code': 'abc-123' } }],
      [
        { session_id: 'abc-123', agent: 'claude-code', title: 'Sesión del turno', updated_at: '2026-12-13T10:01:00Z', message_count: 4 },
        { session_id: 'codex-xyz', agent: 'codex', title: 'Revisión', updated_at: '2026-12-13T11:00:00Z', message_count: 3, snippet: 'línea\n con   saltos' },
      ],
    )
    // The native session behind a unified turn isn't listed twice; newest first.
    expect(entries.map((e) => e.key)).toEqual(['s:codex-xyz', 't:a1b2c3d4e5f6'])
    expect(entries[0].sub).toBe('línea con saltos')
    expect(entries[1].sub).toBe('2 turnos · hecho')

    const now = new Date(2026, 11, 13, 12, 0)
    expect(chatDay(new Date(2026, 11, 13, 1, 0).toISOString(), now)).toBe('Hoy')
    expect(chatDay(new Date(2026, 11, 12, 23, 0).toISOString(), now)).toBe('Ayer')
    expect(chatDay(new Date(2026, 11, 9).toISOString(), now)).toBe('Últimos 7 días')
    expect(chatDay(new Date(2026, 10, 20).toISOString(), now)).toBe('Últimos 30 días')
    expect(chatDay(new Date(2026, 8, 3).toISOString(), now)).toBe('Septiembre de 2026')
    expect(chatDay('', now)).toBe('Sin fecha')
    expect(groupChats(entries, new Date(2026, 11, 13, 12, 0)).map(([day, list]) => [day, list.length])).toEqual([['Hoy', 2]])

    const blocks = messageBlocks([
      { seq: 1, role: 'user', content: 'Hola' },
      { seq: 2, role: 'assistant', content: '', tool_calls: [{ name: 'Read' }, { name: 'Grep' }] },
      { seq: 3, role: 'tool', content: 'ok' },
      { seq: 4, role: 'assistant', content: '', tool_calls: [{ name: 'Read' }] },
      { seq: 5, role: 'assistant', content: 'Hecho' },
    ])
    expect(blocks.map((b) => b.kind)).toEqual(['msg', 'tools', 'msg'])
    const tools = blocks[1] as { kind: 'tools'; items: any[] }
    expect(tools.items.length).toBe(3)
    expect(toolSummary(tools.items)).toBe('Read ×2, Grep')
    expect(AGENT_MARKS['micro-harness']).toBe('MH')
  })

  test('un proyecto confidencial avisa en Chats, no ofrece la conversación unificada y bloquea los relevos a la nube', () => {
    const base = proj({ project_id: 'demo', name: 'Demo', repo_path: 'D:/repos/demo', vault_exists: true, vault_notes: 3, agents: {} })
    const chatProps = { notify: () => {}, reloadProjects: () => {}, version: 0, syncing: false, onSync: () => {} }
    const plain = renderToStaticMarkup(<ChatsTab {...chatProps} project={base} />)
    expect(plain).not.toContain('data-ck-confidential')
    expect(plain.match(/<textarea/g)?.length).toBe(1) // the unified chats' composer (ThreadPane)

    const nda = renderToStaticMarkup(<ChatsTab {...chatProps} project={{ ...base, confidential: true, embeddings: 'hash' }} />)
    expect(nda).toContain('data-ck-confidential')
    expect(nda).toMatch(/Claude Code y Codex.*no se pueden usar/)
    expect(nda).not.toContain('<textarea') // nothing to send a cloud model from
    // «Nueva conversación» is there, locked.
    const newChat = nda.match(/<button[^>]*>(?:(?!<\/button>).)*Nueva conversación<\/button>/)
    expect(newChat).not.toBeNull()
    expect(newChat![0]).toMatch(/disabled=""/)

    // Cloud targets stay listed so the user sees why they can't pick them, but disabled in an NDA project.
    const enabled = (confidential: boolean) =>
      [...renderToStaticMarkup(<Handoff projectId="demo" sessionId="s" notify={() => {}} confidential={confidential} />).matchAll(/<option([^>]*)>/g)]
        .filter((m) => !/disabled/.test(m[1]))
        .map((m) => /value="([^"]*)"/.exec(m[1])![1])
    expect(enabled(true)).toEqual(['opencode', 'micro-harness', 'dsh'])
    expect(enabled(false)).toEqual(['claude-code', 'codex', 'opencode', 'antigravity', 'micro-harness', 'dsh'])
    expect(renderToStaticMarkup(<Handoff projectId="demo" sessionId="s" notify={() => {}} confidential />)).toContain('Claude Code (bloqueado: NDA)')
  })
})
