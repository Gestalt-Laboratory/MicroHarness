// Port de los casos de `context-kernel/harness/tests/ck-web-panel.test.ts` que cubren Gobernanza, Agentes y Skills.
// Sin DOM: se prueban las funciones puras y el primer render (los efectos que piden datos al hub no corren aquí).
import { renderToStaticMarkup } from 'react-dom/server'
import { describe, expect, test } from 'vitest'
import { AGENT_TOOLS, AgentsTab, associatedTools, chatLine, listLabels, toolLink } from '../agents'
import {
  GovernanceTab,
  RequirementsSection,
  SpecWizard,
  WIZARD_HELP,
  WIZARD_STEPS,
  cleanDraft,
  draftFromRequirement,
  emptyRequirement,
  instructionFiles,
} from '../governance'
import { SKILL_ROOTS, SkillBody, SkillsTab, skillGaps, skillGroups, skillTargets } from '../skills'

const noop = () => {}
const attrs = (html: string, name: string) => [...html.matchAll(new RegExp(`${name}="([^"]*)"`, 'g'))].map((m) => m[1])
const text = (html: string) => html.replace(/<[^>]+>/g, ' ').replace(/&#x27;/g, "'").replace(/&quot;/g, '"').replace(/&amp;/g, '&').replace(/\s+/g, ' ')
const base = { project_id: 'demo', name: 'Demo', repo_path: 'D:/repos/demo', session_count: 0, vault_exists: true, vault_notes: 3, agents: {} }

describe('Agentes', () => {
  test('los agentes asociados son los elegidos o, sin elegir, todos los que admite el proyecto (sin nube si es NDA)', () => {
    expect(associatedTools({})).toEqual(['claude-code', 'codex', 'micro-harness', 'opencode', 'kimi-code', 'antigravity'])
    expect(associatedTools({ confidential: true })).toEqual(['micro-harness', 'opencode'])
    expect(associatedTools({ agent_tools: ['micro-harness', 'kimi-code'] })).toEqual(['micro-harness', 'kimi-code'])
    // An older record that still lists a cloud agent in a confidential project never shows it.
    expect(associatedTools({ confidential: true, agent_tools: ['micro-harness', 'codex'] })).toEqual(['micro-harness'])
    expect(associatedTools({ agent_tools: [] })).toEqual([])
    // dsh (the panel's former host) only when the project chose it or has chats of it; unknown ids are dropped.
    expect(associatedTools({ agent_tools: ['dsh', 'agente-futuro'] })).toEqual(['dsh'])
    expect(associatedTools({ sessions_by_agent: { dsh: 2 } })).toEqual(['claude-code', 'codex', 'micro-harness', 'dsh', 'opencode', 'kimi-code', 'antigravity'])
    expect(associatedTools({ confidential: true, sessions_by_agent: { dsh: 2 } })).toEqual(['micro-harness', 'dsh', 'opencode'])
  })

  test('la pestaña Agentes dice qué agentes usan el contexto y ofrece conectar los que no', () => {
    const agents = {
      'claude-code': { state: 'conectado' },
      codex: { state: 'desconectado' },
      opencode: { state: 'desactualizado' },
      last_chat: { 'claude-code': new Date(Date.now() - 3 * 86400000).toISOString() },
    }
    expect(toolLink({ id: 'claude-code', link: 'repo' }, agents)).toEqual({ state: 'conectado', uses: true, error: null, action: null })
    expect(toolLink({ id: 'codex', link: 'repo' }, agents).action).toBe('Conectar')
    expect(toolLink({ id: 'opencode', link: 'repo' }, agents).action).toBe('Actualizar')
    expect(toolLink({ id: 'micro-harness', link: 'builtin' }, agents).state).toBe('integrado')
    expect(toolLink({ id: 'antigravity', link: 'manual' }, agents).action).toBe(null)
    // Before the hub answers there is no state, and no button that could write a file blind.
    expect(toolLink({ id: 'codex', link: 'repo' }, null)).toEqual({ state: null, uses: null, action: null })

    const project = { sessions_by_agent: { 'claude-code': 12 } }
    expect(chatLine({ id: 'claude-code', chats: true }, project, agents)).toBe('12 chats · el último hace 3 días')
    expect(chatLine({ id: 'codex', chats: true }, project, agents)).toBe('Sin chats en este proyecto')
    expect(chatLine({ id: 'kimi-code', chats: false }, project, agents)).toBe('Sus chats no se importan al hub')

    // The tab itself, with agents still loading (useEffect doesn't run here): the cards and the association button.
    const tab = renderToStaticMarkup(
      <AgentsTab project={{ ...base, agent_tools: ['claude-code', 'micro-harness'] }} notify={noop} reloadProjects={noop} />,
    )
    expect(attrs(tab, 'data-agent')).toEqual(['claude-code', 'micro-harness'])
    expect(text(tab)).toMatch(/Consultando los agentes/)
    expect(text(tab)).toMatch(/Asociar agente/)
    expect(text(tab)).toMatch(/MicroHarness Integrado/)
  })

  test('MicroHarness es el agente integrado: local, con chats importados, y explica el MCP y el modo estricto', () => {
    const mh = AGENT_TOOLS.find((a) => a.id === 'micro-harness')!
    expect(mh).toMatchObject({ label: 'MicroHarness', cloud: false, chats: true, link: 'builtin' })
    expect(mh.how).toMatch(/servidor MCP «context-kernel» configurado en MicroHarness/)
    expect(mh.how).toMatch(/«Modo estricto»/)
    expect(listLabels(['micro-harness', 'dsh', 'opencode'])).toBe('MicroHarness, dsh y OpenCode')
    expect(listLabels(['un-id-nuevo'])).toBe('un-id-nuevo')
  })

  test('un proyecto confidencial avisa en Agentes y lista bloqueados los agentes en la nube', () => {
    const plain = renderToStaticMarkup(<AgentsTab project={base} notify={noop} reloadProjects={noop} />)
    expect(attrs(plain, 'data-ck-confidential')).toEqual([])
    const nda = renderToStaticMarkup(<AgentsTab project={{ ...base, confidential: true }} notify={noop} reloadProjects={noop} />)
    expect(text(nda)).toMatch(/no se pueden usar agentes en la nube/)
    expect(nda).toMatch(/data-ck-confidential/)
    // Agentes lists every cloud agent as blocked (not hidden), ChatGPT included.
    const blocked = [...nda.matchAll(/<li data-agent="([^"]+)" data-blocked="true"/g)].map((m) => m[1])
    expect(blocked).toEqual(['claude-code', 'codex', 'kimi-code', 'antigravity', 'chatgpt'])
    expect(text(nda)).toMatch(/Bloqueado \(NDA\)/)
    expect(text(nda)).toMatch(/sólo responde a MicroHarness, dsh y OpenCode/)
    // Only local agents among the project's own cards; no ChatGPT connector section.
    expect([...nda.matchAll(/<li data-agent="([^"]+)">/g)].map((m) => m[1])).toEqual(['micro-harness', 'opencode'])
    expect(text(nda)).not.toMatch(/Conector para ChatGPT/)
  })
})

describe('Skills', () => {
  test('la pestaña Skills agrupa las copias de una skill y dice qué agentes del proyecto no la leen', () => {
    const item = (root: string, agents: string[], extra: Record<string, unknown> = {}) => ({
      name: 'revisor', folder: 'revisor', description: 'Revisa', root, agents, path: `/r/${root}/revisor/SKILL.md`, valid: true, ...extra,
    })
    const groups = skillGroups([
      item('agents', ['dsh', 'codex']),
      item('claude', ['claude-code', 'kimi-code']),
      { ...item('agents', ['dsh', 'codex']), name: 'auditor', folder: 'auditor', valid: false },
    ])
    expect(groups.map((g) => [g.folder, g.copies.length, g.valid])).toEqual([['auditor', 1, false], ['revisor', 2, true]])
    expect(groups[1].agents).toEqual(['dsh', 'codex', 'claude-code', 'kimi-code'])

    expect(skillTargets(['dsh', 'opencode'])).toEqual(['agents'])
    expect(skillTargets(['claude-code', 'dsh'])).toEqual(['agents', 'claude'])
    expect(skillTargets(['opencode'])).toEqual(['agents', 'claude']) // nobody reads a folder: both, as before

    // Only in .agents/skills: Claude Code doesn't see it, and the fix is copying it to .claude/skills.
    expect(skillGaps(groups[0], ['claude-code', 'dsh', 'opencode'])).toEqual({ missing: ['claude-code'], roots: ['claude'] })
    // OpenCode reads no skill folder, so it is never reported missing; nothing to copy.
    expect(skillGaps(groups[1], ['claude-code', 'dsh', 'opencode'])).toEqual({ missing: [], roots: [] })
    // MicroHarness reads .microharness/skills: a skill only elsewhere is missing for it and is copied there.
    expect(skillGaps(groups[0], ['micro-harness'])).toEqual({ missing: ['micro-harness'], roots: ['microharness'] })
    expect(skillTargets(['micro-harness', 'codex'])).toEqual(['agents', 'microharness'])
    expect(SKILL_ROOTS.map((r) => r.path)).toEqual(['.agents/skills', '.claude/skills', '.dsh/skills', '.microharness/skills'])
  })

  test('primer render: buscando las skills, y el cuerpo de una skill', () => {
    expect(text(renderToStaticMarkup(<SkillsTab project={base} notify={noop} reloadProjects={noop} />))).toMatch(/Buscando las skills del repositorio/)
    const body = text(renderToStaticMarkup(<SkillBody content={{ meta: { description: 'Revisa SQL', whenToUse: 'Migraciones' }, instructions: '  ' }} />))
    expect(body).toMatch(/Descripción Revisa SQL/)
    expect(body).toMatch(/Cuándo usarla Migraciones/)
    expect(body).toMatch(/\(vacías\)/)
  })
})

describe('Gobernanza', () => {
  test('gobernanza dice el estado de cada fichero de instrucciones', () => {
    expect(instructionFiles({ drifted: [{ path: 'CLAUDE.md' }], updated: ['AGENTS.md'], unchanged: [{ path: '.agent/context/standards_summary.md' }] })).toEqual([
      ['CLAUDE.md', 'con deriva'],
      ['AGENTS.md', 'actualizado'],
      ['.agent/context/standards_summary.md', 'al día'],
    ])
    expect(instructionFiles({})).toEqual([])
  })

  test('asistente de specs: modificar parte del requisito vigente y lo que se envía al hub va limpio', () => {
    const draft = draftFromRequirement({
      id: 'autenticacion/caducidad',
      name: 'Caducidad',
      text: '### Requisito: Caducidad\nLa sesión DEBE caducar.\nA las 8 horas.\n\n#### Escenario: Antigua\n- **CUANDO** pasan 8 horas\n- **Y** vuelve\n- **ENTONCES** pide acceso\n- **AND** borra la cookie\n- **CHECK** `unit-tests`, e2e',
    })
    expect(draft).toEqual({
      op: 'modified',
      name: 'Caducidad',
      text: 'La sesión DEBE caducar.\nA las 8 horas.',
      scenarios: [{ name: 'Antigua', when: ['pasan 8 horas', 'vuelve'], then: ['pide acceso', 'borra la cookie'], checks: ['unit-tests', 'e2e'] }],
    })
    const sent = cleanDraft(
      {
        change_id: ' botones ',
        why: ' porque ',
        capability: 'controles',
        capability_meta: { description: 'Controles', paths: 'frontend/src/, , shared/', group: '' },
        requirements: [{ op: 'added', name: ' A ', text: ' DEBE ', scenarios: [{ name: 's', when: ['x', ' '], then: ['y'], checks: [] }] }],
      },
      true,
    )
    expect(sent.capability_meta).toEqual({ description: 'Controles', paths: ['frontend/src/', 'shared/'] })
    expect(sent.requirements[0].scenarios[0].when).toEqual(['x'])
    expect(cleanDraft({ capability_meta: { description: 'x' }, requirements: [] }, false).capability_meta).toBe(null)
    expect(emptyRequirement()).toEqual({ op: 'added', name: '', text: '', scenarios: [{ name: '', when: [''], then: [''], checks: [] }] })
  })

  test('asistente de specs (UI): cuatro pasos con su ayuda, el borrador del modelo de MicroHarness y nada escrito al abrirlo', () => {
    expect(WIZARD_STEPS).toEqual(['Describe', 'Borrador', 'Revisa', 'Guarda'])
    expect(WIZARD_HELP[1]).toMatch(/El modelo configurado en MicroHarness redacta un borrador/)
    expect(WIZARD_HELP.join(' ')).not.toMatch(/dsh/)
    // Adding: first step, its help, and the specs still being read (the context request is an effect).
    const add = renderToStaticMarkup(<SpecWizard pid="demo" notify={noop} start={{ mode: 'add' }} onClose={noop} onSaved={noop} />)
    expect(add).toMatch(/data-ck-spec-wizard="0"/)
    expect(text(add)).toMatch(/Añadir spec/)
    expect(text(add)).toMatch(/1\. Describe 2\. Borrador 3\. Revisa 4\. Guarda/)
    expect(text(add)).toContain(WIZARD_HELP[0])
    expect(text(add)).toMatch(/Leyendo las specs y el perfil/)
    // Modifying names it in its header.
    const modify = renderToStaticMarkup(
      <SpecWizard pid="demo" notify={noop} start={{ mode: 'modify', requirement: { id: 'auth/caducidad', name: 'Caducidad', text: '' } }} onClose={noop} onSaved={noop} />,
    )
    expect(text(modify)).toMatch(/Modificar un requisito/)
  })

  test('primer render de la pestaña y de los requisitos', () => {
    expect(text(renderToStaticMarkup(<GovernanceTab project={base} notify={noop} reloadProjects={noop} />))).toMatch(/Comprobando normas y relevo/)
    const req = text(renderToStaticMarkup(<RequirementsSection pid="demo" notify={noop} reviewer="" setReviewer={noop} />))
    expect(req).toMatch(/Requisitos del proyecto/)
    expect(req).toMatch(/Leyendo openspec/)
  })
})
