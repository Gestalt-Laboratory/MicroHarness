import React, { useCallback, useEffect, useRef, useState } from 'react'
import {
  BookOpen,
  Bot,
  CheckCircle2,
  Download,
  ExternalLink,
  Eye,
  FileText,
  FolderOpen,
  Globe,
  ImagePlus,
  Minimize2,
  Pencil,
  Play,
  Plus,
  RefreshCw,
  RotateCcw,
  Save,
  Search,
  Send,
  Server,
  ShieldAlert,
  ShieldCheck,
  Sliders,
  Sparkles,
  Square,
  Terminal,
  Trash2,
  Wrench,
  X,
} from 'lucide-react'
import { api } from '../api'
import { BrowserPanel } from '../components/BrowserPanel'
import { FileBrowserModal } from '../components/FileBrowserModal'
import { MarkdownView } from '../components/MarkdownView'
import { InjectedMessage, StrictOptions, StrictPhaseBar, StrictState } from '../ck/StrictOptions'
import { ChatContextBar } from '../ck/selectors'
import { withBase } from '../base'
import {
  AIProviderInfo,
  AgentConfig,
  AgentPromptEntry,
  AgentSession,
  AgentSessionSummary,
  AgentStatus,
  BrowserState,
  MCPServerConfig,
  PermissionDecision,
  PermissionMode,
  PermissionRequestEvent,
  ProviderUserConfig,
  ServerState,
  SkillEntry,
  ToolApprovalRequest,
  UpdateState,
  UploadedImage,
  WorkspaceTrustInfo,
} from '../types'

interface AgentPageProps {
  serverState: ServerState
  standalone?: boolean
  embedded?: boolean
  updateBase?: string
  /** Opens this session in the chat (e.g. one the Context Kernel page created on a project); `nonce` repeats it. */
  openSessionRequest?: { id: string; nonce: number } | null
  /** «Crear proyecto con esta carpeta» from the chat's Context Kernel selector. */
  onCreateProject?: (path: string) => unknown
}

type AgentSubTab = 'chat' | 'providers' | 'prompts' | 'skills' | 'mcp' | 'options'

interface LiveStepItem {
  kind: 'thinking' | 'text' | 'tool_call' | 'tool_result' | 'info' | 'error'
  title?: string
  text: string
  ok?: boolean
  screenshot_url?: string
  images?: UploadedImage[]
}

export const AgentPage: React.FC<AgentPageProps> = ({
  serverState,
  standalone = false,
  embedded = false,
  updateBase = '/api/updates',
  openSessionRequest = null,
  onCreateProject,
}) => {
  const [subTab, setSubTab] = useState<AgentSubTab>('chat')
  const [status, setStatus] = useState<AgentStatus | null>(null)
  const [config, setConfig] = useState<AgentConfig | null>(null)
  const [providers, setProviders] = useState<AIProviderInfo[]>([])
  const [selectedProviderId, setSelectedProviderId] = useState<string>('omnillm')
  const [providerForm, setProviderForm] = useState<ProviderUserConfig>({
    base_url: '',
    api_key: '',
    model: '',
    api_format: null,
    local_engine: false,
  })
  const [providerKeyMask, setProviderKeyMask] = useState('')
  const [discoveredModelsByProvider, setDiscoveredModelsByProvider] = useState<Record<string, string[]>>({})
  const [testingProvider, setTestingProvider] = useState(false)
  const [providerTestMsg, setProviderTestMsg] = useState<{ ok: boolean; text: string } | null>(null)
  const [prompts, setPrompts] = useState<AgentPromptEntry[]>([])
  const [renderedPrompt, setRenderedPrompt] = useState<{ rendered: string; tool_count: number; warnings: string[] } | null>(null)
  const [showPromptModal, setShowPromptModal] = useState(false)

  const [mcpServers, setMcpServers] = useState<MCPServerConfig[]>([])
  const [mcpJsonDraft, setMcpJsonDraft] = useState('[]')
  const [showRawMcpJson, setShowRawMcpJson] = useState(false)
  const [mcpTestResult, setMcpTestResult] = useState<string>('')
  const [toolsInfo, setToolsInfo] = useState<{
    core_tools: Array<{ name: string; description: string }>
    skill_tools?: Array<{ name: string; description: string }>
    browser_tools?: Array<{ name: string; description: string }>
    mcp_tools: Array<{ qualified_name: string; server_name: string; description: string }>
    warnings: string[]
    total: number
  } | null>(null)

  // Skills state
  const [skills, setSkills] = useState<SkillEntry[]>([])
  const [newSkillOpen, setNewSkillOpen] = useState(false)
  const [newSkillName, setNewSkillName] = useState('')
  const [newSkillDesc, setNewSkillDesc] = useState('')
  const [newSkillTags, setNewSkillTags] = useState('')
  const [newSkillScope, setNewSkillScope] = useState<'global' | 'workspace'>('global')
  const [newSkillContent, setNewSkillContent] = useState('')

  // Permissions & Browser & Multimodal state
  const [pendingPermission, setPendingPermission] = useState<PermissionRequestEvent | null>(null)
  const [denyReason, setDenyReason] = useState('')
  const [resolvingPerm, setResolvingPerm] = useState(false)
  const [browserPanelOpen, setBrowserPanelOpen] = useState(false)
  const [browserState, setBrowserState] = useState<BrowserState | null>(null)
  const [pendingImages, setPendingImages] = useState<UploadedImage[]>([])
  const [lightboxUrl, setLightboxUrl] = useState<string>('')
  const [renamingSessionId, setRenamingSessionId] = useState<string | null>(null)
  const [renameDraft, setRenameDraft] = useState('')
  const fileInputRef = useRef<HTMLInputElement>(null)

  // Quick-add MCP form
  const [newMcpName, setNewMcpName] = useState('')
  const [newMcpTransport, setNewMcpTransport] = useState<'stdio' | 'http'>('stdio')
  const [newMcpCommand, setNewMcpCommand] = useState('')
  const [newMcpArgs, setNewMcpArgs] = useState('')
  const [newMcpUrl, setNewMcpUrl] = useState('')
  const [newMcpInheritEnv, setNewMcpInheritEnv] = useState(false)

  // Sessions & chat stream
  const [sessions, setSessions] = useState<AgentSessionSummary[]>([])
  const [activeSession, setActiveSession] = useState<AgentSession | null>(null)
  const [input, setInput] = useState('')
  const [streaming, setStreaming] = useState(false)
  const [currentStepLabel, setCurrentStepLabel] = useState('')
  const [liveItems, setLiveItems] = useState<LiveStepItem[]>([])
  const [strictState, setStrictState] = useState<StrictState | null>(null)
  const [turnStats, setTurnStats] = useState<{ ttft_ms: number; decode_tps: number; prompt_tokens: number; output_tokens: number } | null>(null)
  const [feedback, setFeedback] = useState('')
  const [browseWorkspaceOpen, setBrowseWorkspaceOpen] = useState(false)
  const [updateState, setUpdateState] = useState<UpdateState | null>(null)
  const [checkingUpdate, setCheckingUpdate] = useState(false)
  const [workspaceTrust, setWorkspaceTrust] = useState<WorkspaceTrustInfo | null>(null)
  const [pendingApproval, setPendingApproval] = useState<ToolApprovalRequest | null>(null)

  const bottomRef = useRef<HTMLDivElement>(null)
  const openChat = useRef('')
  openChat.current = activeSession?.id || ''

  const flash = (msg: string) => {
    setFeedback(msg)
    setTimeout(() => setFeedback(''), 3500)
  }

  const refreshAgentState = useCallback(async () => {
    const [st, cfg, provRes, pr, mcp, sessList, tInfo, upd, skList, bState] = await Promise.all([
      api.agentStatus(),
      api.agentGetConfig(),
      api.agentListProviders(),
      api.agentListPrompts(),
      api.agentListMcp(),
      api.agentListSessions(),
      api.agentListTools().catch(() => null),
      api.getUpdateStatus(updateBase).catch(() => null),
      api.agentListSkills().catch(() => []),
      api.agentBrowserState(activeSession?.id).catch(() => null),
    ])
    setStatus(st)
    setConfig(cfg)
    if (upd) setUpdateState(upd)
    if (bState) setBrowserState(bState)
    setSkills(skList)
    setProviders(provRes.providers)
    const activePid = cfg.active_provider || provRes.active_provider || 'omnillm'
    setSelectedProviderId(activePid)
    const pMeta = provRes.providers.find((x) => x.id === activePid)
    const uCfg = cfg.provider_configs?.[activePid]
    setProviderForm({
      base_url: uCfg?.base_url ?? pMeta?.default_base_url ?? '',
      api_key: '',
      model: uCfg?.model ?? pMeta?.default_model ?? '',
      api_format: uCfg?.api_format ?? pMeta?.api_format ?? 'openai',
      local_engine: !!uCfg?.local_engine,
    })
    setProviderKeyMask(uCfg?.api_key || '')
    setPrompts(pr)
    setMcpServers(mcp)
    setMcpJsonDraft(JSON.stringify(mcp, null, 2))
    setSessions(sessList)
    if (tInfo) setToolsInfo(tInfo)

    const wsTarget = activeSession?.workspace || cfg.workspace_dir
    if (wsTarget) {
      api.agentGetWorkspaceTrust(wsTarget).then(setWorkspaceTrust).catch(() => {})
    }

    if (!activeSession && sessList.length > 0) {
      const full = await api.agentGetSession(sessList[0].id).catch(() => null)
      if (full) setActiveSession(full)
    }
  }, [activeSession])

  const selectProviderCard = (p: AIProviderInfo) => {
    setSelectedProviderId(p.id)
    setProviderTestMsg(null)
    const existing = config?.provider_configs?.[p.id]
    setProviderForm({
      base_url: existing?.base_url || p.default_base_url,
      api_key: '',
      model: existing?.model || '',
      api_format: existing?.api_format || p.api_format,
      local_engine: !!existing?.local_engine,
    })
    setProviderKeyMask(existing?.api_key || '')
  }

  const handleSaveAndActivateProvider = async () => {
    if (!config) return
    const nextCfg: AgentConfig = {
      ...config,
      active_provider: selectedProviderId,
      base_url_override: '',
      provider_configs: {
        ...(config.provider_configs || {}),
        [selectedProviderId]: providerForm,
      },
    }
    const saved = await api.agentSaveConfig(nextCfg)
    setConfig(saved)
    setProviderKeyMask(saved.provider_configs?.[selectedProviderId]?.api_key || '')
    setProviderForm((p) => ({ ...p, api_key: '' }))
    setStatus(await api.agentStatus())
    flash(`Servicio '${selectedProviderId}' activado correctamente.`)
  }

  const handleTestProvider = async () => {
    setTestingProvider(true)
    setProviderTestMsg(null)
    try {
      const res = await api.agentTestProvider(selectedProviderId, {
        base_url: providerForm.base_url,
        api_key: providerForm.api_key,
        api_format: providerForm.api_format || undefined,
      })
      if (res.ok) {
        const models = res.models || []
        setDiscoveredModelsByProvider((prev) => ({ ...prev, [selectedProviderId]: models }))
        if (models.length && !models.includes(providerForm.model)) {
          setProviderForm((prev) => ({ ...prev, model: prev.model || models[0] }))
        }
        setProviderTestMsg({
          ok: true,
          text: `Conectado (${models.length} modelos disponibles cargados)`,
        })
      } else {
        setDiscoveredModelsByProvider((prev) => ({ ...prev, [selectedProviderId]: [] }))
        setProviderTestMsg({ ok: false, text: res.error || 'Error de conexión' })
      }
    } catch (e) {
      setProviderTestMsg({ ok: false, text: e instanceof Error ? e.message : 'Error probando conexión' })
    } finally {
      setTestingProvider(false)
    }
  }

  const handleDetectOmniLLm = async () => {
    try {
      const det = await api.agentDetectOmniLLm()
      if (det.found) {
        const models = det.models && det.models.length > 0 ? det.models : det.model ? [det.model] : []
        setDiscoveredModelsByProvider((prev) => ({ ...prev, omnillm: models }))
        setProviderForm((prev) => ({
          ...prev,
          base_url: det.base_url,
          model: det.model || models[0] || prev.model,
        }))
        setProviderTestMsg({
          ok: true,
          text: `OmniLLm detectado (${det.engine} · ${det.model}) en ${det.base_url}`,
        })
      } else {
        setProviderTestMsg({
          ok: false,
          text: 'No se detectó ningún modelo ejecutándose ahora en OmniLLm (puertos 7860/8080).',
        })
      }
    } catch (e) {
      setProviderTestMsg({ ok: false, text: e instanceof Error ? e.message : 'Error detectando OmniLLm' })
    }
  }

  useEffect(() => {
    const wsTarget = activeSession?.workspace || config?.workspace_dir
    if (!wsTarget) return
    api.agentGetWorkspaceTrust(wsTarget).then(setWorkspaceTrust).catch(() => {})
  }, [activeSession?.workspace, config?.workspace_dir])

  useEffect(() => {
    refreshAgentState().catch(() => {})
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [serverState.status])

  useEffect(() => {
    const id = activeSession?.id
    if (!id) return
    api
      .agentBrowserState(id)
      .then((s) => openChat.current === id && setBrowserState(s))
      .catch(() => {})
  }, [activeSession?.id])

  useEffect(() => {
    bottomRef.current?.scrollIntoView({ behavior: 'smooth' })
  }, [activeSession?.messages.length, liveItems])

  const handleNewSession = async (wsOverride?: string) => {
    const ws = wsOverride || config?.workspace_dir || ''
    const created = await api.agentCreateSession('Nueva sesión', ws)
    setActiveSession(created)
    setLiveItems([])
    setTurnStats(null)
    setSessions(await api.agentListSessions())
  }

  const handleSelectSession = async (id: string) => {
    const s = await api.agentGetSession(id)
    setActiveSession(s)
    setLiveItems([])
    setStrictState(null)
  }

  useEffect(() => {
    if (!openSessionRequest) return
    setSubTab('chat')
    handleSelectSession(openSessionRequest.id).catch(() => {})
    api.agentListSessions().then(setSessions).catch(() => {})
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [openSessionRequest?.nonce])

  const handleDeleteSession = async (id: string) => {
    await api.agentDeleteSession(id)
    const remaining = await api.agentListSessions()
    setSessions(remaining)
    if (activeSession?.id === id) {
      if (remaining.length > 0) {
        setActiveSession(await api.agentGetSession(remaining[0].id))
      } else {
        setActiveSession(null)
      }
    }
  }

  const handleCompact = async () => {
    if (!activeSession) return
    try {
      const compacted = await api.agentCompactSession(activeSession.id)
      setActiveSession(compacted)
      setSessions(await api.agentListSessions())
      flash('Sesión compactada correctamente.')
    } catch (e) {
      flash(e instanceof Error ? e.message : 'Error al compactar sesión')
    }
  }

  const handleAbort = async () => {
    if (!activeSession) return
    await api.agentAbortSession(activeSession.id).catch(() => {})
  }

  const openRenderedPromptPreview = async () => {
    const res = await api.agentPreviewPrompt(activeSession?.workspace || config?.workspace_dir)
    setRenderedPrompt(res)
    setShowPromptModal(true)
  }

  const handleRenameSession = async (id: string) => {
    const clean = renameDraft.trim()
    setRenamingSessionId(null)
    if (!clean) return
    const updated = await api.agentRenameSession(id, clean)
    setSessions(await api.agentListSessions())
    if (activeSession?.id === id) setActiveSession(updated)
    flash('Sesión renombrada.')
  }

  const handlePermissionModeChange = async (mode: PermissionMode) => {
    if (!config) return
    const saved = await api.agentSaveConfig({ ...config, permission_mode: mode })
    setConfig(saved)
    setStatus(await api.agentStatus())
    const labels: Record<PermissionMode, string> = {
      strict: 'Estricto (pedir por acción)',
      balanced: 'Laxo (lecturas automáticas)',
      allow_all: 'Todo permitido',
    }
    flash(`Modo de permisos: ${labels[mode]}`)
  }

  const handleStrictModeChange = async (on: boolean) => {
    if (!config) return
    const saved = await api.agentSaveConfig({ ...config, strict_mode: on })
    setConfig(saved)
    setStatus(await api.agentStatus())
    flash(on ? 'Refuerzo: estricto' : 'Refuerzo: ligero')
  }

  const handleRespondPermission = async (decision: PermissionDecision) => {
    if (!pendingPermission || resolvingPerm) return
    setResolvingPerm(true)
    try {
      await api.agentRespondPermission(
        pendingPermission.request_id,
        decision,
        decision === 'deny' ? denyReason : '',
      )
      setPendingPermission(null)
      setDenyReason('')
    } catch (e) {
      flash(e instanceof Error ? e.message : 'Error enviando respuesta de permiso')
    } finally {
      setResolvingPerm(false)
    }
  }

  const uploadImageFile = (file: File) => {
    const reader = new FileReader()
    reader.onload = async () => {
      const result = typeof reader.result === 'string' ? reader.result : ''
      if (!result) return
      try {
        const uploaded = await api.agentUploadImage(file.name || 'image.png', result, file.type || 'image/png')
        setPendingImages((prev) => [...prev, uploaded])
      } catch (e) {
        flash(e instanceof Error ? e.message : 'Error subiendo imagen')
      }
    }
    reader.readAsDataURL(file)
  }

  const handleCreateSkill = async () => {
    if (!newSkillName.trim() || !newSkillContent.trim()) return
    try {
      const ws = activeSession?.workspace || config?.workspace_dir || ''
      const tags = newSkillTags
        .split(',')
        .map((t) => t.trim())
        .filter(Boolean)
      await api.agentSaveSkill(newSkillName.trim(), {
        description: newSkillDesc.trim(),
        content: newSkillContent,
        enabled: true,
        tags,
        scope: newSkillScope,
        workspace: ws,
      })
      setSkills(await api.agentListSkills(ws))
      setNewSkillOpen(false)
      setNewSkillName('')
      setNewSkillDesc('')
      setNewSkillTags('')
      setNewSkillContent('')
      flash('Skill guardada.')
    } catch (e) {
      flash(e instanceof Error ? e.message : 'Error guardando skill')
    }
  }

  const handleSaveSkillEntry = async (sk: SkillEntry) => {
    const ws = activeSession?.workspace || config?.workspace_dir || ''
    const saved = await api.agentSaveSkill(sk.name, {
      description: sk.description,
      content: sk.content,
      enabled: sk.enabled,
      tags: sk.tags,
      scope: sk.scope,
      workspace: ws,
    })
    setSkills((prev) => prev.map((x) => (x.name === sk.name && x.scope === sk.scope ? saved : x)))
    flash(`Skill '${saved.name}' guardada.`)
  }

  const handleDeleteSkillEntry = async (sk: SkillEntry) => {
    const ws = activeSession?.workspace || config?.workspace_dir || ''
    await api.agentDeleteSkill(sk.name, sk.scope, ws)
    setSkills((prev) => prev.filter((x) => !(x.name === sk.name && x.scope === sk.scope)))
    flash(`Skill '${sk.name}' eliminada.`)
  }

  const handleSend = async () => {
    const text = input.trim()
    const attachedImgs = pendingImages
    if ((!text && attachedImgs.length === 0) || streaming) return

    let targetSession = activeSession
    if (!targetSession) {
      targetSession = await api.agentCreateSession((text || 'Imagen').slice(0, 48), config?.workspace_dir || '')
      setActiveSession(targetSession)
      setSessions(await api.agentListSessions())
    }

    setInput('')
    setPendingImages([])
    setPendingPermission(null)
    setDenyReason('')
    setStreaming(true)
    setCurrentStepLabel('Iniciando turno...')
    setTurnStats(null)

    const optimisticUser = {
      role: 'user' as const,
      content: text,
      ...(attachedImgs.length > 0 ? { images: attachedImgs } : {}),
    }
    setActiveSession((prev) =>
      prev ? { ...prev, messages: [...prev.messages, optimisticUser] } : prev,
    )
    setLiveItems([])

    try {
      const res = await fetch(withBase(`/api/agent/sessions/${targetSession.id}/run`), {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({
          message: text,
          workspace: targetSession.workspace || config?.workspace_dir || undefined,
          images: attachedImgs,
        }),
      })
      if (!res.ok || !res.body) {
        throw new Error(`HTTP ${res.status}`)
      }

      const reader = res.body.getReader()
      const decoder = new TextDecoder()
      let buffer = ''

      const appendDelta = (kind: 'thinking' | 'text', delta: string) => {
        setLiveItems((prev) => {
          const last = prev[prev.length - 1]
          if (last && last.kind === kind) {
            return [...prev.slice(0, -1), { ...last, text: last.text + delta }]
          }
          return [...prev, { kind, text: delta }]
        })
      }

      while (true) {
        const { done, value } = await reader.read()
        if (done) break
        buffer += decoder.decode(value, { stream: true })
        const lines = buffer.split('\n')
        buffer = lines.pop() ?? ''

        for (const line of lines) {
          const trimmed = line.trim()
          if (!trimmed.startsWith('data:')) continue
          const payload = trimmed.slice(5).trim()
          if (payload === '[DONE]') continue
          try {
            const ev = JSON.parse(payload)
            const t = ev.type
            if (t === 'step_start') {
              setCurrentStepLabel(`Paso ${ev.step}/${ev.max_steps}`)
            } else if (t === 'workspace_trust_required') {
              setWorkspaceTrust(ev as WorkspaceTrustInfo)
            } else if (t === 'thinking_delta') {
              appendDelta('thinking', ev.delta || '')
            } else if (t === 'text_delta') {
              appendDelta('text', ev.delta || '')
            } else if (t === 'permission_request') {
              setPendingPermission(ev as PermissionRequestEvent)
            } else if (t === 'permission_resolved') {
              setPendingPermission(null)
              setDenyReason('')
            } else if (t === 'browser_update' && ev.state && openChat.current === targetSession.id) {
              setBrowserState(ev.state as BrowserState)
              setBrowserPanelOpen(true)
            } else if (t === 'strict_state') {
              setStrictState(ev as unknown as StrictState)
            } else if (t === 'info') {
              setLiveItems((prev) => [...prev, { kind: 'info', text: ev.message || '' }])
            } else if (t === 'tool_call') {
              setLiveItems((prev) => [
                ...prev,
                {
                  kind: 'tool_call',
                  title: ev.name,
                  text: JSON.stringify(ev.arguments || {}, null, 2),
                },
              ])
            } else if (t === 'tool_result') {
              setPendingApproval(null)
              setLiveItems((prev) => [
                ...prev,
                {
                  kind: 'tool_result',
                  title: ev.name,
                  ok: Boolean(ev.ok),
                  text: ev.output || '',
                  screenshot_url: ev.screenshot_url || '',
                  images: ev.images || undefined,
                },
              ])
            } else if (t === 'usage') {
              setTurnStats({
                ttft_ms: ev.ttft_ms ?? 0,
                decode_tps: ev.decode_tps ?? 0,
                prompt_tokens: ev.prompt_tokens ?? 0,
                output_tokens: ev.output_tokens ?? 0,
              })
            } else if (t === 'error') {
              setLiveItems((prev) => [...prev, { kind: 'error', text: ev.error || 'Error del agente' }])
            } else if (t === 'done' && ev.session) {
              setActiveSession(ev.session as AgentSession)
              if (ev.stats) setTurnStats(ev.stats)
            }
          } catch {
            /* ignore */
          }
        }
      }
      setSessions(await api.agentListSessions())
      setStatus(await api.agentStatus())
      const ws = targetSession.workspace || config?.workspace_dir || ''
      setSkills(await api.agentListSkills(ws).catch(() => skills))
    } catch (e) {
      setLiveItems((prev) => [
        ...prev,
        { kind: 'error', text: e instanceof Error ? e.message : 'Fallo en el stream del agente' },
      ])
    } finally {
      setPendingPermission(null)
      setDenyReason('')
      setStreaming(false)
      setPendingApproval(null)
      setCurrentStepLabel('')
      setLiveItems([])
    }
  }

  const handleSavePrompt = async (name: string, content: string) => {
    const updated = await api.agentSavePrompt(name, content)
    setPrompts((prev) => prev.map((p) => (p.name === name ? updated : p)))
    flash(`Prompt '${name}.md' guardado.`)
  }

  const handleResetPrompt = async (name: string) => {
    const updated = await api.agentResetPrompt(name)
    setPrompts((prev) => prev.map((p) => (p.name === name ? updated : p)))
    flash(`Prompt '${name}.md' restaurado por defecto.`)
  }

  const handleSaveMcpList = async (list: MCPServerConfig[]) => {
    const saved = await api.agentSaveMcp(list)
    setMcpServers(saved)
    setMcpJsonDraft(JSON.stringify(saved, null, 2))
    const tInfo = await api.agentListTools().catch(() => null)
    if (tInfo) setToolsInfo(tInfo)
    setStatus(await api.agentStatus())
    flash('Servidores MCP actualizados.')
  }

  const handleAddMcp = async () => {
    if (!newMcpName.trim()) return
    const entry: MCPServerConfig = {
      name: newMcpName.trim(),
      transport: newMcpTransport,
      enabled: true,
      command: newMcpTransport === 'stdio' ? newMcpCommand.trim() : '',
      args: newMcpTransport === 'stdio' && newMcpArgs.trim() ? newMcpArgs.trim().split(/\s+/) : [],
      env: {},
      inherit_env: newMcpInheritEnv,
      url: newMcpTransport === 'http' ? newMcpUrl.trim() : '',
      headers: {},
      timeout_s: 20,
    }
    await handleSaveMcpList([...mcpServers.filter((m) => m.name !== entry.name), entry])
    setNewMcpName('')
    setNewMcpCommand('')
    setNewMcpArgs('')
    setNewMcpUrl('')
    setNewMcpInheritEnv(false)
  }

  const handleSaveConfig = async (next: AgentConfig) => {
    const saved = await api.agentSaveConfig(next)
    setConfig(saved)
    setStatus(await api.agentStatus())
    flash('Opciones del harness guardadas.')
  }

  const endpointReady = Boolean(status?.ready)
  const selectedProviderMeta = providers.find((p) => p.id === selectedProviderId)
  const localProviders = providers.filter((p) => p.category === 'local')
  const remoteProviders = providers.filter((p) => p.category === 'remote')
  const modelChoices = discoveredModelsByProvider[selectedProviderId] || []

  return (
    <div
      style={{
        display: 'flex',
        flexDirection: 'column',
        gap: 14,
        height: embedded ? 'calc(100vh - 32px)' : standalone ? 'calc(100vh - 96px)' : 'calc(100vh - 108px)',
      }}
    >
      {/* Top Harness Bar */}
      <div className="card" style={{ padding: '12px 16px', flexShrink: 0 }}>
        <div style={{ display: 'flex', alignItems: 'center', justifyContent: 'space-between', flexWrap: 'wrap', gap: 10 }}>
          <div style={{ display: 'flex', alignItems: 'center', gap: 8, flexWrap: 'wrap' }}>
            <Bot size={18} color="var(--cyan)" />
            <strong>MicroHarness</strong>
            <span className={`pill ${endpointReady ? 'ok' : 'warn'}`} style={{ fontSize: 11.5 }}>
              {endpointReady ? `${status?.provider_name || status?.engine || 'IA'} · ${status?.model}` : 'Sin servicio configurado'}
            </span>
            <div className="chip-row" style={{ marginLeft: 6 }}>
              <button className={`chip ${subTab === 'chat' ? 'active' : ''}`} onClick={() => setSubTab('chat')}>
                <Terminal size={12} style={{ marginRight: 4, verticalAlign: '-1px' }} /> Sesión
              </button>
              <button className={`chip ${subTab === 'providers' ? 'active' : ''}`} onClick={() => setSubTab('providers')}>
                <Sparkles size={12} style={{ marginRight: 4, verticalAlign: '-1px' }} /> Servicio IA
              </button>
              <button className={`chip ${subTab === 'prompts' ? 'active' : ''}`} onClick={() => setSubTab('prompts')}>
                <FileText size={12} style={{ marginRight: 4, verticalAlign: '-1px' }} /> Prompts Internos
              </button>
              <button className={`chip ${subTab === 'skills' ? 'active' : ''}`} onClick={() => setSubTab('skills')}>
                <BookOpen size={12} style={{ marginRight: 4, verticalAlign: '-1px' }} /> Skills ({skills.filter((s) => s.enabled).length})
              </button>
              <button className={`chip ${subTab === 'mcp' ? 'active' : ''}`} onClick={() => setSubTab('mcp')}>
                <Wrench size={12} style={{ marginRight: 4, verticalAlign: '-1px' }} /> MCPs y Tools ({toolsInfo?.total ?? 9})
              </button>
              <button className={`chip ${subTab === 'options' ? 'active' : ''}`} onClick={() => setSubTab('options')}>
                <Sliders size={12} style={{ marginRight: 4, verticalAlign: '-1px' }} /> Opciones
              </button>
            </div>
          </div>

          <div style={{ display: 'flex', alignItems: 'center', gap: 8, flexWrap: 'wrap' }}>
            {config && (
              <div className="chip-row" title="Modo de permisos de ejecución">
                {(
                  [
                    ['strict', 'Estricto'],
                    ['balanced', 'Laxo'],
                    ['allow_all', 'Todo permitido'],
                  ] as Array<[PermissionMode, string]>
                ).map(([modeKey, label]) => (
                  <button
                    key={modeKey}
                    type="button"
                    className={`chip ${config.permission_mode === modeKey ? 'active' : ''}`}
                    onClick={() => handlePermissionModeChange(modeKey)}
                  >
                    {modeKey === 'allow_all' ? (
                      <ShieldAlert size={11} style={{ marginRight: 3, verticalAlign: '-1px' }} />
                    ) : (
                      <ShieldCheck size={11} style={{ marginRight: 3, verticalAlign: '-1px' }} />
                    )}
                    {label}
                  </button>
                ))}
              </div>
            )}
            <button
              className={`btn btn-sm ${browserPanelOpen ? 'btn-primary' : ''}`}
              type="button"
              onClick={() => {
                setSubTab('chat')
                setBrowserPanelOpen((v) => !v)
              }}
              title="Mostrar u ocultar panel del navegador nativo"
            >
              <Globe size={13} />
              <span>Navegador</span>
              {browserState?.running && <span className="dot pulse" style={{ color: 'var(--emerald)' }} />}
            </button>
            <button
              className="btn btn-sm"
              type="button"
              onClick={() => setBrowseWorkspaceOpen(true)}
              title={activeSession?.workspace || config?.workspace_dir}
            >
              <FolderOpen size={13} color="var(--amber)" />
              <span className="mono" style={{ maxWidth: 200, overflow: 'hidden', textOverflow: 'ellipsis', whiteSpace: 'nowrap' }}>
                {(activeSession?.workspace || config?.workspace_dir || '.').split(/[\\/]/).filter(Boolean).pop() || 'Workspace'}
              </span>
            </button>
            <button className="btn btn-sm" type="button" onClick={openRenderedPromptPreview}>
              <Eye size={13} color="var(--cyan)" /> Ver prompt exacto
            </button>
            {activeSession && (
              <button className="btn btn-sm" type="button" onClick={handleCompact} disabled={streaming}>
                <Minimize2 size={13} /> Compactar
              </button>
            )}
            <button className="btn btn-sm btn-primary" type="button" onClick={() => handleNewSession()} disabled={streaming}>
              <Plus size={13} /> Nueva sesión
            </button>
          </div>
        </div>

        {feedback && (
          <div className="pill ok" style={{ marginTop: 8 }}>
            <CheckCircle2 size={12} /> {feedback}
          </div>
        )}
      </div>

      {/* 1. SESSION TAB */}
      {subTab === 'chat' && (
        <div
          style={{
            display: 'grid',
            gridTemplateColumns: browserPanelOpen ? '210px 1fr 420px' : '230px 1fr',
            gap: 14,
            flex: 1,
            minHeight: 0,
          }}
        >
          {/* Left Session Rail */}
          <div className="card" style={{ display: 'flex', flexDirection: 'column', gap: 8, overflowY: 'auto', padding: 12 }}>
            <div style={{ display: 'flex', justifyContent: 'space-between', alignItems: 'center' }}>
              <span style={{ fontSize: 12, color: 'var(--text-secondary)', fontWeight: 600 }}>Sesiones (JSONL)</span>
              <button className="btn btn-sm" onClick={() => handleNewSession()} title="Nueva sesión">
                <Plus size={12} />
              </button>
            </div>
            {sessions.length === 0 ? (
              <div style={{ fontSize: 12, color: 'var(--text-muted)', padding: '12px 4px' }}>
                Sin sesiones guardadas aún.
              </div>
            ) : (
              sessions.map((s) => {
                const isActive = activeSession?.id === s.id
                const isRenaming = renamingSessionId === s.id
                return (
                  <div
                    key={s.id}
                    onClick={() => handleSelectSession(s.id)}
                    style={{
                      padding: '8px 10px',
                      borderRadius: 8,
                      cursor: 'pointer',
                      border: `1px solid ${isActive ? 'var(--cyan)' : 'var(--border-subtle)'}`,
                      background: isActive ? 'rgba(34,211,238,0.08)' : 'rgba(255,255,255,0.02)',
                      display: 'flex',
                      flexDirection: 'column',
                      gap: 4,
                    }}
                  >
                    <div style={{ display: 'flex', justifyContent: 'space-between', alignItems: 'center', gap: 4 }}>
                      {isRenaming ? (
                        <input
                          className="input"
                          style={{ padding: '2px 6px', fontSize: 12 }}
                          value={renameDraft}
                          autoFocus
                          onClick={(e) => e.stopPropagation()}
                          onChange={(e) => setRenameDraft(e.target.value)}
                          onBlur={() => handleRenameSession(s.id)}
                          onKeyDown={(e) => {
                            if (e.key === 'Enter') handleRenameSession(s.id)
                            if (e.key === 'Escape') setRenamingSessionId(null)
                          }}
                        />
                      ) : (
                        <span style={{ fontSize: 12.5, fontWeight: 600, overflow: 'hidden', textOverflow: 'ellipsis', whiteSpace: 'nowrap' }}>
                          {s.title}
                        </span>
                      )}
                      <div style={{ display: 'flex', gap: 3, flexShrink: 0 }}>
                        <button
                          className="chip"
                          style={{ padding: '1px 5px' }}
                          onClick={(e) => {
                            e.stopPropagation()
                            setRenamingSessionId(s.id)
                            setRenameDraft(s.title)
                          }}
                          title="Renombrar sesión"
                        >
                          <Pencil size={10} />
                        </button>
                        <button
                          className="chip"
                          style={{ padding: '1px 5px' }}
                          onClick={(e) => {
                            e.stopPropagation()
                            handleDeleteSession(s.id)
                          }}
                          title="Eliminar sesión"
                        >
                          <Trash2 size={11} />
                        </button>
                      </div>
                    </div>
                    <span className="mono" style={{ fontSize: 10.5, color: 'var(--text-muted)' }}>
                      {s.message_count} msgs
                    </span>
                  </div>
                )
              })
            )}
          </div>

          {/* Right Transcript & Composer */}
          <div className="card" style={{ display: 'flex', flexDirection: 'column', gap: 12, minHeight: 0 }}>
            <div style={{ flex: 1, overflowY: 'auto', display: 'flex', flexDirection: 'column', gap: 10, paddingRight: 4 }}>
              {(!activeSession || activeSession.messages.length === 0) && liveItems.length === 0 ? (
                <div style={{ margin: 'auto', textAlign: 'center', color: 'var(--text-muted)', maxWidth: 480 }}>
                  <Bot size={32} color="var(--cyan)" style={{ marginBottom: 8 }} />
                  <div style={{ fontWeight: 600, color: 'var(--text-primary)', marginBottom: 6 }}>
                    MicroHarness — tu harness ligero y completamente transparente
                  </div>
                  <div style={{ fontSize: 12.5, lineHeight: 1.5 }}>
                    Herramientas nativas (<code className="mono">read</code>, <code className="mono">list_dir</code>,{' '}
                    <code className="mono">glob</code>, <code className="mono">grep</code>, <code className="mono">edit</code>,{' '}
                    <code className="mono">write</code>, <code className="mono">bash</code>), navegador integrado (<code className="mono">browser</code>),{' '}
                    <code className="mono">skill</code> autocreables y servidores MCP configurables.
                  </div>
                </div>
              ) : (
                <>
                  {activeSession?.messages.map((m, idx) => {
                    if (m.role === 'user' && m.injected) {
                      return <InjectedMessage key={idx} content={m.content || ''} />
                    }
                    if (m.role === 'user') {
                      return (
                        <div key={idx} className="msg-bubble user">
                          <div style={{ fontSize: 11, color: 'var(--text-muted)', marginBottom: 4 }}>Tú</div>
                          {m.content && <div style={{ whiteSpace: 'pre-wrap' }}>{m.content}</div>}
                          {m.images && m.images.length > 0 && (
                            <div className="img-thumb-row">
                              {m.images.map((im, imIdx) => (
                                <img
                                  key={imIdx}
                                  src={im.url}
                                  alt={im.filename || 'Imagen adjunta'}
                                  className="img-thumb"
                                  onClick={() => setLightboxUrl(im.url)}
                                />
                              ))}
                            </div>
                          )}
                        </div>
                      )
                    }
                    if (m.role === 'tool') {
                      const imgUrl = m.screenshot_url || m.images?.[0]?.url || ''
                      return (
                        <details
                          key={idx}
                          style={{
                            border: `1px solid ${m.ok === false ? 'var(--rose)' : 'var(--border-subtle)'}`,
                            borderRadius: 8,
                            padding: '6px 10px',
                            background: 'rgba(0,0,0,0.22)',
                          }}
                        >
                          <summary className="mono" style={{ cursor: 'pointer', fontSize: 12, color: m.ok === false ? 'var(--rose)' : 'var(--emerald)' }}>
                            tool · {m.name} {m.ok === false ? '(ERROR)' : '(OK)'}
                          </summary>
                          <pre className="mono" style={{ marginTop: 8, fontSize: 11.5, whiteSpace: 'pre-wrap', maxHeight: 260, overflowY: 'auto', color: 'var(--text-secondary)' }}>
                            {m.content}
                          </pre>
                          {imgUrl && (
                            <div className="img-thumb-row">
                              <img
                                src={imgUrl}
                                alt={`Captura ${m.name}`}
                                className="img-thumb"
                                onClick={() => setLightboxUrl(imgUrl)}
                              />
                            </div>
                          )}
                        </details>
                      )
                    }
                    return (
                      <div key={idx} className="msg-bubble assistant">
                        <div style={{ fontSize: 11, color: 'var(--text-muted)', marginBottom: 4 }}>MicroHarness</div>
                        {m.reasoning && (
                          <details style={{ marginBottom: 8 }}>
                            <summary className="mono" style={{ cursor: 'pointer', fontSize: 11.5, color: 'var(--violet)' }}>
                              Pensamiento del modelo ({m.reasoning.length} chars)
                            </summary>
                            <pre className="mono" style={{ marginTop: 6, fontSize: 11.5, whiteSpace: 'pre-wrap', color: 'var(--text-secondary)' }}>
                              {m.reasoning}
                            </pre>
                          </details>
                        )}
                        {m.content && <MarkdownView text={m.content} />}
                        {m.tool_calls && m.tool_calls.length > 0 && (
                          <div className="chip-row" style={{ marginTop: 6 }}>
                            {m.tool_calls.map((tc) => (
                              <span key={tc.id} className="chip mono" style={{ fontSize: 11 }}>
                                {tc.function.name}({tc.function.arguments.slice(0, 60)})
                              </span>
                            ))}
                          </div>
                        )}
                      </div>
                    )
                  })}

                  {/* Live streaming turn items */}
                  {liveItems.map((item, i) => {
                    if (item.kind === 'thinking') {
                      return (
                        <details key={i} open style={{ border: '1px solid rgba(167,139,250,0.3)', borderRadius: 8, padding: '6px 10px' }}>
                          <summary className="mono" style={{ fontSize: 11.5, color: 'var(--violet)' }}>Pensando...</summary>
                          <pre className="mono" style={{ fontSize: 11.5, whiteSpace: 'pre-wrap', color: 'var(--text-secondary)', marginTop: 6 }}>
                            {item.text}
                          </pre>
                        </details>
                      )
                    }
                    if (item.kind === 'tool_call') {
                      return (
                        <div key={i} className="pill info mono" style={{ alignSelf: 'flex-start', maxWidth: '100%' }}>
                          Ejecutando {item.title}: {item.text.replace(/\s+/g, ' ').slice(0, 140)}
                        </div>
                      )
                    }
                    if (item.kind === 'tool_result') {
                      const imgUrl = item.screenshot_url || item.images?.[0]?.url || ''
                      return (
                        <details key={i} open style={{ border: `1px solid ${item.ok ? 'var(--emerald)' : 'var(--rose)'}`, borderRadius: 8, padding: '6px 10px' }}>
                          <summary className="mono" style={{ fontSize: 11.5, color: item.ok ? 'var(--emerald)' : 'var(--rose)' }}>
                            Resultado {item.title} ({item.ok ? 'OK' : 'ERROR'})
                          </summary>
                          <pre className="mono" style={{ fontSize: 11.5, whiteSpace: 'pre-wrap', maxHeight: 220, overflowY: 'auto', marginTop: 6 }}>
                            {item.text}
                          </pre>
                          {imgUrl && (
                            <div className="img-thumb-row">
                              <img
                                src={imgUrl}
                                alt={`Captura ${item.title}`}
                                className="img-thumb"
                                onClick={() => setLightboxUrl(imgUrl)}
                              />
                            </div>
                          )}
                        </details>
                      )
                    }
                    if (item.kind === 'info') {
                      return (
                        <div key={i} className="pill warn" style={{ alignSelf: 'flex-start' }}>
                          {item.text}
                        </div>
                      )
                    }
                    if (item.kind === 'error') {
                      return (
                        <div key={i} className="alert-banner">
                          {item.text}
                        </div>
                      )
                    }
                    return (
                      <div key={i} className="msg-bubble assistant">
                        <MarkdownView text={item.text} />
                      </div>
                    )
                  })}

                  {/* Interactive Permission Confirmation Card */}
                  {pendingPermission && (
                    <div className="perm-card">
                      <div style={{ display: 'flex', justifyContent: 'space-between', alignItems: 'center', gap: 8, flexWrap: 'wrap' }}>
                        <div style={{ display: 'flex', alignItems: 'center', gap: 8 }}>
                          <ShieldAlert size={16} color="var(--amber)" />
                          <strong>Permiso requerido</strong>
                          <span className="pill warn mono" style={{ fontSize: 11 }}>{pendingPermission.risk}</span>
                          <span className="chip mono">{pendingPermission.tool_name}</span>
                        </div>
                        <span className="mono" style={{ fontSize: 11, color: 'var(--text-muted)' }}>
                          ámbito: {pendingPermission.scope_key}
                        </span>
                      </div>
                      <div style={{ fontSize: 13 }}>{pendingPermission.summary}</div>
                      <details>
                        <summary className="mono" style={{ fontSize: 11.5, cursor: 'pointer', color: 'var(--text-secondary)' }}>
                          Ver argumentos JSON
                        </summary>
                        <pre className="mono" style={{ fontSize: 11.5, marginTop: 6, whiteSpace: 'pre-wrap', maxHeight: 180, overflowY: 'auto' }}>
                          {JSON.stringify(pendingPermission.arguments, null, 2)}
                        </pre>
                      </details>
                      <input
                        className="input"
                        style={{ padding: '6px 9px', fontSize: 12 }}
                        placeholder="Motivo opcional si deniegas (ej. 'usa list_dir en su lugar')..."
                        value={denyReason}
                        onChange={(e) => setDenyReason(e.target.value)}
                      />
                      <div style={{ display: 'flex', gap: 8, flexWrap: 'wrap' }}>
                        <button
                          className="btn btn-sm btn-primary"
                          type="button"
                          disabled={resolvingPerm}
                          onClick={() => handleRespondPermission('allow_once')}
                        >
                          Permitir esta vez
                        </button>
                        {!pendingPermission.every_time && (
                          <button
                            className="btn btn-sm"
                            type="button"
                            disabled={resolvingPerm}
                            onClick={() => handleRespondPermission('allow_session')}
                          >
                            Permitir en esta sesión ({pendingPermission.scope_key})
                          </button>
                        )}
                        <button
                          className="btn btn-sm btn-danger"
                          type="button"
                          disabled={resolvingPerm}
                          onClick={() => handleRespondPermission('deny')}
                        >
                          Denegar
                        </button>
                      </div>
                    </div>
                  )}
                </>
              )}
              <div ref={bottomRef} />
            </div>

            {workspaceTrust?.requires_confirmation && (
              <div className="alert-banner" style={{ padding: '8px 12px', fontSize: 12.5, display: 'flex', justifyContent: 'space-between', alignItems: 'center', gap: 10, flexWrap: 'wrap' }}>
                <span>
                  Este workspace incluye <code className="mono">{workspaceTrust.instruction_files.join(', ')}</code> y aún no es de confianza: sus instrucciones y comprobaciones se omiten hasta que lo apruebes.
                </span>
                <div style={{ display: 'flex', gap: 6 }}>
                  <button
                    className="btn btn-sm btn-primary"
                    type="button"
                    onClick={async () => {
                      const updated = await api.agentSetWorkspaceTrust(workspaceTrust.workspace, true)
                      setWorkspaceTrust(updated)
                      setConfig(await api.agentGetConfig())
                      flash('Workspace marcado como de confianza.')
                    }}
                  >
                    Confiar en este workspace
                  </button>
                </div>
              </div>
            )}

            {pendingApproval && (
              <div
                style={{
                  border: '1px solid var(--amber)',
                  borderRadius: 8,
                  padding: '10px 12px',
                  background: 'rgba(245, 158, 11, 0.08)',
                  display: 'flex',
                  flexDirection: 'column',
                  gap: 8,
                }}
              >
                <div style={{ fontSize: 12.5, fontWeight: 600 }}>
                  Confirmación requerida para <code className="mono">{pendingApproval.tool}</code>
                </div>
                <pre className="mono" style={{ margin: 0, fontSize: 11.5, maxHeight: 120, overflowY: 'auto', whiteSpace: 'pre-wrap' }}>
                  {JSON.stringify(pendingApproval.arguments, null, 2)}
                </pre>
                <div style={{ display: 'flex', gap: 6, flexWrap: 'wrap' }}>
                  <button
                    className="btn btn-sm btn-primary"
                    type="button"
                    onClick={async () => {
                      const id = pendingApproval.approval_id
                      setPendingApproval(null)
                      await api.agentRespondApproval(id, 'allow_once')
                    }}
                  >
                    Permitir una vez
                  </button>
                  <button
                    className="btn btn-sm"
                    type="button"
                    onClick={async () => {
                      const id = pendingApproval.approval_id
                      setPendingApproval(null)
                      await api.agentRespondApproval(id, 'allow_session')
                    }}
                  >
                    Permitir en esta sesión
                  </button>
                  <button
                    className="btn btn-sm"
                    type="button"
                    onClick={async () => {
                      const id = pendingApproval.approval_id
                      setPendingApproval(null)
                      await api.agentRespondApproval(id, 'allow_always')
                      setConfig(await api.agentGetConfig())
                    }}
                  >
                    Permitir siempre
                  </button>
                  <button
                    className="btn btn-sm btn-danger"
                    type="button"
                    onClick={async () => {
                      const id = pendingApproval.approval_id
                      setPendingApproval(null)
                      await api.agentRespondApproval(id, 'deny')
                    }}
                  >
                    Denegar
                  </button>
                </div>
              </div>
            )}

            {!endpointReady && (
              <div className="alert-banner" style={{ padding: '8px 12px', fontSize: 12.5 }}>
                <span>{status?.reason || 'Configura un Servicio de IA local o en la nube para comenzar.'}</span>
                <button className="btn btn-sm btn-primary" type="button" onClick={() => setSubTab('providers')}>
                  <Sparkles size={12} /> Elegir Servicio IA
                </button>
              </div>
            )}

            <div style={{ display: 'flex', flexDirection: 'column', gap: 8, flexShrink: 0 }}>
              {activeSession ? (
                <ChatContextBar
                  sessionId={activeSession.id}
                  onCreateProject={onCreateProject}
                  strictMode={!!config?.strict_mode}
                  onStrictMode={config ? handleStrictModeChange : undefined}
                />
              ) : null}
              {config?.strict_mode ? <StrictPhaseBar state={strictState} /> : null}
              <div style={{ display: 'flex', justifyContent: 'space-between', alignItems: 'center', fontSize: 11.5, color: 'var(--text-muted)' }}>
                <span className="mono">{currentStepLabel || `Workspace: ${activeSession?.workspace || config?.workspace_dir || '.'}`}</span>
                {turnStats && (
                  <span className="mono">
                    {turnStats.decode_tps.toFixed(1)} tok/s · TTFT {turnStats.ttft_ms.toFixed(0)} ms · In {turnStats.prompt_tokens} / Out {turnStats.output_tokens}
                  </span>
                )}
              </div>

              {pendingImages.length > 0 && (
                <div className="chip-row">
                  {pendingImages.map((img, i) => (
                    <div key={i} className="chip" style={{ display: 'inline-flex', alignItems: 'center', gap: 6, padding: '3px 7px' }}>
                      <img src={img.url} alt={img.filename || 'adjunto'} style={{ width: 22, height: 22, objectFit: 'cover', borderRadius: 4 }} />
                      <span className="mono">{img.filename || 'imagen'}</span>
                      <X
                        size={11}
                        onClick={() => setPendingImages((prev) => prev.filter((_, idx) => idx !== i))}
                      />
                    </div>
                  ))}
                </div>
              )}

              <div style={{ display: 'flex', gap: 8, alignItems: 'stretch' }}>
                <input
                  ref={fileInputRef}
                  type="file"
                  accept="image/png,image/jpeg,image/webp,image/gif"
                  multiple
                  style={{ display: 'none' }}
                  onChange={(e) => {
                    const files = Array.from(e.target.files || [])
                    files.forEach(uploadImageFile)
                    e.target.value = ''
                  }}
                />
                <button
                  className="btn"
                  type="button"
                  disabled={streaming}
                  title="Adjuntar imagen (también puedes pegar con Ctrl+V)"
                  onClick={() => fileInputRef.current?.click()}
                >
                  <ImagePlus size={15} color="var(--cyan)" />
                </button>
                <textarea
                  className="textarea"
                  rows={2}
                  placeholder="Pide al agente leer archivos, editar código, navegar la web o usar skills/MCPs... (Enter para enviar, Ctrl+V para pegar imágenes)"
                  value={input}
                  onChange={(e) => setInput(e.target.value)}
                  onPaste={(e) => {
                    const items = Array.from(e.clipboardData?.items || [])
                    for (const it of items) {
                      if (it.type.startsWith('image/')) {
                        const f = it.getAsFile()
                        if (f) uploadImageFile(f)
                      }
                    }
                  }}
                  onKeyDown={(e) => {
                    if (e.key === 'Enter' && !e.shiftKey) {
                      e.preventDefault()
                      handleSend()
                    }
                  }}
                />
                {streaming ? (
                  <button className="btn btn-danger" type="button" onClick={handleAbort}>
                    <Square size={14} /> Detener
                  </button>
                ) : (
                  <button
                    className="btn btn-primary"
                    type="button"
                    disabled={!endpointReady || (!input.trim() && pendingImages.length === 0)}
                    onClick={handleSend}
                  >
                    <Send size={14} /> Enviar
                  </button>
                )}
              </div>
            </div>
          </div>

          {/* Integrated Browser Split-Pane */}
          {browserPanelOpen && (
            <BrowserPanel
              sessionId={activeSession?.id || ''}
              browserState={browserState}
              onStateChange={(next) => setBrowserState(next)}
              onOpenOptions={() => setSubTab('options')}
              onClosePanel={() => setBrowserPanelOpen(false)}
            />
          )}
        </div>
      )}

      {/* 2. SERVICIO IA (LOCALES + REMOTOS) */}
      {subTab === 'providers' && (
        <div style={{ display: 'flex', flexDirection: 'column', gap: 14, overflowY: 'auto' }}>
          {/* Locales con mención especial a OmniLLm */}
          <div className="card">
            <div className="card-header">
              <div>
                <h3 className="card-title">
                  <Server size={16} color="var(--cyan)" /> Servicios de IA Locales
                </h3>
                <p className="section-subtitle">
                  Ejecuta modelos en tu propio equipo con privacidad total y coste cero. Mención especial a <strong>OmniLLm</strong>.
                </p>
              </div>
            </div>
            <div style={{ display: 'grid', gridTemplateColumns: 'repeat(auto-fill, minmax(230px, 1fr))', gap: 10 }}>
              {localProviders.map((p) => {
                const isSelected = selectedProviderId === p.id
                const isActive = (config?.active_provider || 'omnillm') === p.id
                return (
                  <div
                    key={p.id}
                    role="button"
                    tabIndex={0}
                    onClick={() => selectProviderCard(p)}
                    onKeyDown={(e) => e.key === 'Enter' && selectProviderCard(p)}
                    className={`engine-card ${isSelected ? 'selected' : ''}`}
                    style={{
                      cursor: 'pointer',
                      borderColor: p.featured ? (isSelected ? 'var(--cyan)' : 'rgba(34,211,238,0.45)') : undefined,
                      background: p.featured ? 'rgba(34,211,238,0.06)' : undefined,
                    }}
                  >
                    <div style={{ display: 'flex', justifyContent: 'space-between', alignItems: 'center', gap: 6 }}>
                      <strong>{p.name}</strong>
                      <div style={{ display: 'flex', gap: 4 }}>
                        {p.featured && <span className="pill info" style={{ fontSize: 10.5 }}>Destacado</span>}
                        {isActive && <span className="pill ok" style={{ fontSize: 10.5 }}>Activo</span>}
                      </div>
                    </div>
                    <div style={{ fontSize: 12, color: 'var(--text-secondary)', lineHeight: 1.4 }}>{p.description}</div>
                    <span className="mono" style={{ fontSize: 11, color: 'var(--text-muted)', marginTop: 'auto' }}>
                      {p.default_base_url}
                    </span>
                  </div>
                )
              })}
            </div>
          </div>

          {/* Remotos / Cloud */}
          <div className="card">
            <div className="card-header">
              <div>
                <h3 className="card-title">
                  <Globe size={16} color="var(--violet)" /> Servicios de IA Remotos (Cloud)
                </h3>
                <p className="section-subtitle">
                  GitHub Copilot / Models, Anthropic Claude, Google Gemini, OpenAI, OpenRouter, OpenCode Go, DeepSeek, Groq, Mistral, xAI y más.
                </p>
              </div>
            </div>
            <div style={{ display: 'grid', gridTemplateColumns: 'repeat(auto-fill, minmax(220px, 1fr))', gap: 10 }}>
              {remoteProviders.map((p) => {
                const isSelected = selectedProviderId === p.id
                const isActive = config?.active_provider === p.id
                return (
                  <div
                    key={p.id}
                    role="button"
                    tabIndex={0}
                    onClick={() => selectProviderCard(p)}
                    onKeyDown={(e) => e.key === 'Enter' && selectProviderCard(p)}
                    className={`engine-card ${isSelected ? 'selected' : ''}`}
                    style={{ cursor: 'pointer' }}
                  >
                    <div style={{ display: 'flex', justifyContent: 'space-between', alignItems: 'center', gap: 6 }}>
                      <strong>{p.name}</strong>
                      {isActive ? (
                        <span className="pill ok" style={{ fontSize: 10.5 }}>Activo</span>
                      ) : p.badge ? (
                        <span className="chip" style={{ fontSize: 10.5 }}>{p.badge}</span>
                      ) : null}
                    </div>
                    <div style={{ fontSize: 12, color: 'var(--text-secondary)', lineHeight: 1.4 }}>{p.description}</div>
                  </div>
                )
              })}
            </div>
          </div>

          {/* Formulario del proveedor seleccionado */}
          {selectedProviderMeta && (
            <div className="card">
              <div className="card-header">
                <div>
                  <h3 className="card-title">
                    Configurar: {selectedProviderMeta.name}
                    <span className="chip mono">{providerForm.api_format || selectedProviderMeta.api_format}</span>
                  </h3>
                  <p className="section-subtitle">{selectedProviderMeta.docs_hint}</p>
                </div>
                <div style={{ display: 'flex', gap: 8, flexWrap: 'wrap' }}>
                  {selectedProviderMeta.id === 'omnillm' && (
                    <button className="btn btn-sm" type="button" onClick={handleDetectOmniLLm}>
                      <Search size={13} color="var(--cyan)" /> Detectar OmniLLm activo
                    </button>
                  )}
                  <button className="btn btn-sm" type="button" onClick={handleTestProvider} disabled={testingProvider}>
                    <Play size={13} /> {testingProvider ? 'Conectando...' : 'Conectar y cargar modelos'}
                  </button>
                  <button className="btn btn-sm btn-primary" type="button" onClick={handleSaveAndActivateProvider}>
                    <Save size={13} /> Guardar y activar
                  </button>
                </div>
              </div>

              {providerTestMsg && (
                <div className={`pill ${providerTestMsg.ok ? 'ok' : 'err'}`} style={{ marginBottom: 12 }}>
                  {providerTestMsg.text}
                </div>
              )}

              <div className="form-grid" style={{ gap: 12 }}>
                <div className="field">
                  <label>URL Base del Endpoint</label>
                  <input
                    className="input mono"
                    value={providerForm.base_url}
                    onChange={(e) => setProviderForm((p) => ({ ...p, base_url: e.target.value }))}
                    placeholder={selectedProviderMeta.default_base_url}
                  />
                </div>
                <div className="field">
                  <label>
                    API Key {selectedProviderMeta.requires_api_key ? '(requerida)' : '(opcional)'}
                  </label>
                  <input
                    type="password"
                    className="input mono"
                    value={providerForm.api_key}
                    onChange={(e) => setProviderForm((p) => ({ ...p, api_key: e.target.value }))}
                    placeholder={
                      providerKeyMask
                        ? `Guardada: ${providerKeyMask} (vacío = mantener)`
                        : selectedProviderMeta.api_key_placeholder
                    }
                  />
                </div>
                <div className="field">
                  <label>
                    Modelo disponible {modelChoices.length > 0 ? `(${modelChoices.length})` : ''}
                  </label>
                  <select
                    className="select mono"
                    disabled={modelChoices.length === 0}
                    value={modelChoices.includes(providerForm.model) ? providerForm.model : ''}
                    onChange={(e) => {
                      if (e.target.value) setProviderForm((p) => ({ ...p, model: e.target.value }))
                    }}
                  >
                    <option value="">
                      {modelChoices.length === 0
                        ? '-- Conéctate primero para cargar modelos --'
                        : `-- Selecciona un modelo (${modelChoices.length}) --`}
                    </option>
                    {modelChoices.map((m) => (
                      <option key={m} value={m}>
                        {m}
                      </option>
                    ))}
                  </select>
                </div>
                <div className="field">
                  <label>ID de modelo manual (opcional)</label>
                  <input
                    className="input mono"
                    value={providerForm.model}
                    onChange={(e) => setProviderForm((p) => ({ ...p, model: e.target.value }))}
                    placeholder={modelChoices.length ? 'O escribe un ID manualmente' : 'Conéctate arriba o escribe ID'}
                  />
                </div>
                <div className="field">
                  <label>Protocolo de API</label>
                  <select
                    className="select mono"
                    value={providerForm.api_format || selectedProviderMeta.api_format}
                    onChange={(e) =>
                      setProviderForm((p) => ({ ...p, api_format: e.target.value as 'openai' | 'anthropic' }))
                    }
                  >
                    <option value="openai">OpenAI Compatible (/v1/chat/completions)</option>
                    <option value="anthropic">Anthropic Claude (/v1/messages)</option>
                  </select>
                </div>
                <label
                  className="toggle-row"
                  title="Márcalo sólo si la URL es el propio motor de inferencia en este equipo (llama.cpp, vLLM, Ollama…), no un proxy como LiteLLM que pueda reenviar a la nube. Sin esto una sesión confidencial (NDA) sólo acepta el router de OmniLLm."
                >
                  <input
                    type="checkbox"
                    checked={!!providerForm.local_engine}
                    onChange={(e) => setProviderForm((p) => ({ ...p, local_engine: e.target.checked }))}
                  />
                  <span>El endpoint es un motor local, no un proxy (válido para sesiones confidenciales)</span>
                </label>
              </div>
            </div>
          )}
        </div>
      )}

      {/* 3. PROMPTS INTERNOS (TRANSPARENCIA TOTAL) */}
      {subTab === 'prompts' && (
        <div style={{ display: 'flex', flexDirection: 'column', gap: 14, overflowY: 'auto' }}>
          {prompts.map((pr) => (
            <div className="card" key={pr.name}>
              <div className="card-header">
                <div>
                  <h3 className="card-title">
                    <FileText size={15} color="var(--cyan)" />
                    {pr.name}.md
                    {pr.is_customized && <span className="pill info" style={{ fontSize: 11 }}>Personalizado</span>}
                  </h3>
                  <p className="section-subtitle">
                    {pr.description} · Archivo: <code className="mono">{pr.file_path}</code>
                  </p>
                </div>
                <div style={{ display: 'flex', gap: 8 }}>
                  <button className="btn btn-sm" type="button" onClick={() => handleResetPrompt(pr.name)}>
                    <RotateCcw size={13} /> Restaurar
                  </button>
                  <button className="btn btn-sm btn-primary" type="button" onClick={() => handleSavePrompt(pr.name, pr.content)}>
                    <Save size={13} /> Guardar
                  </button>
                </div>
              </div>
              <textarea
                className="textarea mono"
                rows={pr.name === 'system' ? 12 : 6}
                value={pr.content}
                onChange={(e) =>
                  setPrompts((prev) =>
                    prev.map((x) => (x.name === pr.name ? { ...x, content: e.target.value } : x)),
                  )
                }
              />
            </div>
          ))}
        </div>
      )}

      {/* 4. SKILLS TRANSPARENTES */}
      {subTab === 'skills' && (
        <div style={{ display: 'flex', flexDirection: 'column', gap: 14, overflowY: 'auto' }}>
          <div className="card">
            <div className="card-header">
              <div>
                <h3 className="card-title">
                  <BookOpen size={16} color="var(--cyan)" /> Skills reutilizables ({skills.length})
                </h3>
                <p className="section-subtitle">
                  Archivos Markdown (<code className="mono">SKILL.md</code>) globales o de proyecto. El agente también puede crear y actualizar skills por sí mismo.
                </p>
              </div>
              <div style={{ display: 'flex', gap: 8 }}>
                <button
                  className="btn btn-sm"
                  type="button"
                  onClick={async () => setSkills(await api.agentListSkills(activeSession?.workspace || config?.workspace_dir))}
                >
                  <RefreshCw size={13} /> Recargar
                </button>
                <button className="btn btn-sm btn-primary" type="button" onClick={() => setNewSkillOpen((v) => !v)}>
                  <Plus size={13} /> Crear nueva skill
                </button>
              </div>
            </div>

            {newSkillOpen && (
              <div style={{ display: 'flex', flexDirection: 'column', gap: 10, paddingTop: 10, borderTop: '1px solid var(--border-subtle)' }}>
                <div className="form-grid" style={{ gap: 10 }}>
                  <div className="field">
                    <label>Nombre (slug)</label>
                    <input className="input mono" placeholder="pytest-fastapi" value={newSkillName} onChange={(e) => setNewSkillName(e.target.value)} />
                  </div>
                  <div className="field">
                    <label>Ámbito</label>
                    <select className="select" value={newSkillScope} onChange={(e) => setNewSkillScope(e.target.value as 'global' | 'workspace')}>
                      <option value="global">Global (todas las sesiones)</option>
                      <option value="workspace">Proyecto (.microharness/skills)</option>
                    </select>
                  </div>
                  <div className="field">
                    <label>Etiquetas (separadas por coma)</label>
                    <input className="input mono" placeholder="testing, python" value={newSkillTags} onChange={(e) => setNewSkillTags(e.target.value)} />
                  </div>
                  <div className="field">
                    <label>Descripción corta (cuándo usarla)</label>
                    <input className="input" placeholder="Cómo ejecutar y depurar tests FastAPI..." value={newSkillDesc} onChange={(e) => setNewSkillDesc(e.target.value)} />
                  </div>
                </div>
                <div className="field">
                  <label>Instrucciones Markdown</label>
                  <textarea
                    className="textarea mono"
                    rows={6}
                    placeholder="## Pasos&#10;1. Ejecuta..."
                    value={newSkillContent}
                    onChange={(e) => setNewSkillContent(e.target.value)}
                  />
                </div>
                <div style={{ display: 'flex', gap: 8 }}>
                  <button className="btn btn-sm btn-primary" type="button" disabled={!newSkillName.trim() || !newSkillContent.trim()} onClick={handleCreateSkill}>
                    <Save size={13} /> Guardar skill
                  </button>
                  <button className="btn btn-sm" type="button" onClick={() => setNewSkillOpen(false)}>
                    Cancelar
                  </button>
                </div>
              </div>
            )}
          </div>

          {skills.length === 0 ? (
            <div className="card" style={{ color: 'var(--text-muted)', fontSize: 13 }}>
              Aún no hay skills creadas. Pulsa <strong>Crear nueva skill</strong> arriba o pide al agente en el chat que cree una skill para un flujo repetitivo.
            </div>
          ) : (
            skills.map((sk) => (
              <div className="card" key={`${sk.scope}:${sk.name}`}>
                <div className="card-header">
                  <div>
                    <h3 className="card-title">
                      <BookOpen size={15} color="var(--cyan)" />
                      <span className="mono">{sk.name}</span>
                      <span className={`pill ${sk.scope === 'workspace' ? 'violet' : 'info'}`} style={{ fontSize: 11 }}>
                        {sk.scope}
                      </span>
                      {sk.tags.map((tag) => (
                        <span key={tag} className="chip mono">{tag}</span>
                      ))}
                    </h3>
                    <p className="section-subtitle">
                      Archivo: <code className="mono">{sk.file_path}</code>
                    </p>
                  </div>
                  <div style={{ display: 'flex', gap: 8, alignItems: 'center' }}>
                    <label style={{ display: 'inline-flex', alignItems: 'center', gap: 5, fontSize: 12 }}>
                      <input
                        type="checkbox"
                        checked={sk.enabled}
                        onChange={(e) => handleSaveSkillEntry({ ...sk, enabled: e.target.checked })}
                      />
                      <span>Activa</span>
                    </label>
                    <button
                      className="btn btn-sm"
                      type="button"
                      onClick={() => {
                        setInput((prev) => (prev ? `${prev}\nUsa la skill ${sk.name}: ` : `Usa la skill ${sk.name}: `))
                        setSubTab('chat')
                      }}
                    >
                      <Terminal size={12} /> Usar en chat
                    </button>
                    <button className="btn btn-sm btn-primary" type="button" onClick={() => handleSaveSkillEntry(sk)}>
                      <Save size={12} /> Guardar
                    </button>
                    <button className="btn btn-sm btn-danger" type="button" onClick={() => handleDeleteSkillEntry(sk)}>
                      <Trash2 size={12} />
                    </button>
                  </div>
                </div>
                <div className="form-grid" style={{ gap: 10, marginBottom: 10 }}>
                  <div className="field">
                    <label>Descripción</label>
                    <input
                      className="input"
                      value={sk.description}
                      onChange={(e) =>
                        setSkills((prev) =>
                          prev.map((x) => (x.name === sk.name && x.scope === sk.scope ? { ...x, description: e.target.value } : x)),
                        )
                      }
                    />
                  </div>
                  <div className="field">
                    <label>Etiquetas (coma)</label>
                    <input
                      className="input mono"
                      value={sk.tags.join(', ')}
                      onChange={(e) =>
                        setSkills((prev) =>
                          prev.map((x) =>
                            x.name === sk.name && x.scope === sk.scope
                              ? { ...x, tags: e.target.value.split(',').map((t) => t.trim()).filter(Boolean) }
                              : x,
                          ),
                        )
                      }
                    />
                  </div>
                </div>
                <textarea
                  className="textarea mono"
                  rows={7}
                  value={sk.content}
                  onChange={(e) =>
                    setSkills((prev) =>
                      prev.map((x) => (x.name === sk.name && x.scope === sk.scope ? { ...x, content: e.target.value } : x)),
                    )
                  }
                />
              </div>
            ))
          )}
        </div>
      )}

      {/* 5. MCPS Y HERRAMIENTAS */}
      {subTab === 'mcp' && (
        <div style={{ display: 'flex', flexDirection: 'column', gap: 14, overflowY: 'auto' }}>
          <div className="card">
            <div className="card-header">
              <div>
                <h3 className="card-title">Herramientas activas ({toolsInfo?.total ?? 9})</h3>
                <p className="section-subtitle">
                  Herramientas nativas esenciales + navegador integrado + gestor de skills + herramientas descubiertas en tus servidores MCP.
                </p>
              </div>
              <button
                className="btn btn-sm"
                onClick={async () => setToolsInfo(await api.agentListTools())}
              >
                <RefreshCw size={13} /> Redescubrir
              </button>
            </div>
            <div className="chip-row">
              {(toolsInfo?.core_tools || []).map((t) => (
                <span key={t.name} className="pill ok mono" title={t.description}>
                  core: {t.name}
                </span>
              ))}
              {(toolsInfo?.skill_tools || []).map((t) => (
                <span key={t.name} className="pill info mono" title={t.description}>
                  skill: {t.name}
                </span>
              ))}
              {(toolsInfo?.browser_tools || []).map((t) => (
                <span key={t.name} className="pill warn mono" title={t.description}>
                  browser: {t.name}
                </span>
              ))}
              {(toolsInfo?.mcp_tools || []).map((t) => (
                <span key={t.qualified_name} className="pill violet mono" title={t.description}>
                  {t.qualified_name}
                </span>
              ))}
            </div>
            {toolsInfo?.warnings && toolsInfo.warnings.length > 0 && (
              <div className="alert-banner" style={{ marginTop: 10, fontSize: 12 }}>
                {toolsInfo.warnings.join(' · ')}
              </div>
            )}
          </div>

          <div className="card">
            <div className="card-header">
              <h3 className="card-title">Añadir servidor MCP (stdio o HTTP JSON-RPC)</h3>
              <button className="btn btn-sm" onClick={() => setShowRawMcpJson((v) => !v)}>
                {showRawMcpJson ? 'Vista tarjetas' : 'Editar JSON directo'}
              </button>
            </div>

            {showRawMcpJson ? (
              <div style={{ display: 'flex', flexDirection: 'column', gap: 10 }}>
                <textarea
                  className="textarea mono"
                  rows={10}
                  value={mcpJsonDraft}
                  onChange={(e) => setMcpJsonDraft(e.target.value)}
                />
                <div>
                  <button
                    className="btn btn-primary"
                    onClick={async () => {
                      try {
                        const parsed = JSON.parse(mcpJsonDraft)
                        await handleSaveMcpList(parsed)
                      } catch (e) {
                        flash(e instanceof Error ? e.message : 'JSON inválido')
                      }
                    }}
                  >
                    <Save size={14} /> Guardar JSON MCP
                  </button>
                </div>
              </div>
            ) : (
              <>
                <div className="form-grid" style={{ gridTemplateColumns: '1fr 130px 1.4fr 1.4fr auto', marginBottom: 14 }}>
                  <div className="field">
                    <label>Nombre</label>
                    <input className="input" placeholder="filesystem" value={newMcpName} onChange={(e) => setNewMcpName(e.target.value)} />
                  </div>
                  <div className="field">
                    <label>Transporte</label>
                    <select className="select" value={newMcpTransport} onChange={(e) => setNewMcpTransport(e.target.value as 'stdio' | 'http')}>
                      <option value="stdio">stdio</option>
                      <option value="http">http</option>
                    </select>
                  </div>
                  {newMcpTransport === 'stdio' ? (
                    <>
                      <div className="field">
                        <label>Comando</label>
                        <input className="input mono" placeholder="python / uvx / binary" value={newMcpCommand} onChange={(e) => setNewMcpCommand(e.target.value)} />
                      </div>
                      <div className="field">
                        <label>Argumentos (separados por espacio)</label>
                        <input className="input mono" placeholder="-m my_mcp_server --root ." value={newMcpArgs} onChange={(e) => setNewMcpArgs(e.target.value)} />
                      </div>
                    </>
                  ) : (
                    <div className="field" style={{ gridColumn: 'span 2' }}>
                      <label>URL Endpoint MCP</label>
                      <input className="input mono" placeholder="http://127.0.0.1:8900/mcp" value={newMcpUrl} onChange={(e) => setNewMcpUrl(e.target.value)} />
                    </div>
                  )}
                  <div className="field" style={{ justifyContent: 'flex-end' }}>
                    <label>&nbsp;</label>
                    <button className="btn btn-primary" onClick={handleAddMcp} disabled={!newMcpName.trim()}>
                      <Plus size={14} /> Añadir
                    </button>
                  </div>
                </div>

                {newMcpTransport === 'stdio' && (
                  <label className="toggle-row" style={{ marginBottom: 12, fontSize: 12.5 }}>
                    <input
                      type="checkbox"
                      checked={newMcpInheritEnv}
                      onChange={(e) => setNewMcpInheritEnv(e.target.checked)}
                    />
                    <span>Heredar variables de entorno del sistema (desactivado por defecto para proteger claves API)</span>
                  </label>
                )}

                {mcpTestResult && (
                  <div className="pill info mono" style={{ marginBottom: 10 }}>
                    {mcpTestResult}
                  </div>
                )}

                {status?.ck_engine?.managed && (
                  <div className="pill info" style={{ marginBottom: 10 }}>
                    {status.ck_engine.in_use
                      ? `«${status.ck_engine.server_name}» usa el motor de Context Kernel de la Plataforma (${status.ck_engine.url}); la configuración de abajo con ese nombre no se usa.`
                      : `La sesión es confidencial: «${status.ck_engine.server_name}» usa el motor configurado abajo, no el de la Plataforma (que no es confidencial).`}
                  </div>
                )}

                <div style={{ display: 'flex', flexDirection: 'column', gap: 8 }}>
                  {mcpServers.map((srv) => (
                    <div
                      key={srv.name}
                      style={{
                        display: 'flex',
                        justifyContent: 'space-between',
                        alignItems: 'center',
                        padding: '10px 12px',
                        borderRadius: 8,
                        border: '1px solid var(--border-subtle)',
                      }}
                    >
                      <div>
                        <strong className="mono">{srv.name}</strong>{' '}
                        <span className="chip mono">{srv.transport}</span>
                        <div className="mono" style={{ fontSize: 11.5, color: 'var(--text-secondary)', marginTop: 4 }}>
                          {srv.transport === 'stdio' ? `${srv.command} ${srv.args.join(' ')}` : srv.url}
                        </div>
                      </div>
                      <div style={{ display: 'flex', gap: 8, alignItems: 'center' }}>
                        <input
                          type="checkbox"
                          checked={srv.enabled}
                          onChange={(e) =>
                            handleSaveMcpList(
                              mcpServers.map((m) => (m.name === srv.name ? { ...m, enabled: e.target.checked } : m)),
                            )
                          }
                        />
                        <button
                          className="btn btn-sm"
                          onClick={async () => {
                            try {
                              const r = await api.agentTestMcp(srv.name)
                              setMcpTestResult(`${r.name}: ${r.tool_count} herramientas detectadas`)
                            } catch (e) {
                              setMcpTestResult(`Error ${srv.name}: ${e instanceof Error ? e.message : String(e)}`)
                            }
                          }}
                        >
                          <Play size={12} /> Probar
                        </button>
                        <button
                          className="btn btn-sm btn-danger"
                          onClick={() => handleSaveMcpList(mcpServers.filter((m) => m.name !== srv.name))}
                        >
                          <Trash2 size={12} />
                        </button>
                      </div>
                    </div>
                  ))}
                </div>
              </>
            )}
          </div>
        </div>
      )}

      {/* 4. OPCIONES MÍNIMAS */}
      {subTab === 'options' && config && (
        <>
        <div className="card" style={{ overflowY: 'auto' }}>
          <div className="card-header">
            <div>
              <h3 className="card-title">Opciones mínimas de MicroHarness</h3>
              <p className="section-subtitle">
                También ejecutable de forma independiente fuera de la UI con <code className="mono">python -m micro_harness</code>.
              </p>
            </div>
            <button className="btn btn-primary" onClick={() => handleSaveConfig(config)}>
              <Save size={14} /> Guardar opciones
            </button>
          </div>
          <div className="form-grid" style={{ gap: 14 }}>
            <div className="field">
              <label>Directorio de trabajo por defecto</label>
              <div style={{ display: 'flex', gap: 8 }}>
                <input
                  className="input mono"
                  value={config.workspace_dir}
                  onChange={(e) => setConfig({ ...config, workspace_dir: e.target.value })}
                />
                <button className="btn" onClick={() => setBrowseWorkspaceOpen(true)}>
                  <FolderOpen size={14} />
                </button>
              </div>
            </div>
            <div className="field">
              <label>Máximo de pasos por turno</label>
              <input
                type="number"
                className="input mono"
                min={1}
                max={100}
                value={config.max_steps}
                onChange={(e) => setConfig({ ...config, max_steps: Number(e.target.value) || 20 })}
              />
            </div>
            <div className="field">
              <label>Temperatura</label>
              <input
                type="number"
                step="0.05"
                min="0"
                max="2"
                className="input mono"
                value={config.temperature}
                onChange={(e) => setConfig({ ...config, temperature: Number(e.target.value) })}
              />
            </div>
            <div className="field">
              <label>Máximo tokens por paso</label>
              <input
                type="number"
                className="input mono"
                min={256}
                max={262144}
                value={config.max_tokens}
                onChange={(e) => setConfig({ ...config, max_tokens: Number(e.target.value) || 8192 })}
              />
            </div>
            <div className="field">
              <label>Endpoint OpenAI personalizado (vacío = servidor activo en OmniLLm)</label>
              <input
                className="input mono"
                placeholder="http://127.0.0.1:8080/v1"
                value={config.base_url_override}
                onChange={(e) => setConfig({ ...config, base_url_override: e.target.value })}
              />
            </div>
            <div className="field">
              <label>Modelo personalizado (opcional)</label>
              <input
                className="input mono"
                placeholder="auto"
                value={config.model_override}
                onChange={(e) => setConfig({ ...config, model_override: e.target.value })}
              />
            </div>
            <div className="field">
              <label>Modo de permisos por defecto</label>
              <select
                className="select"
                value={config.permission_mode}
                onChange={(e) => setConfig({ ...config, permission_mode: e.target.value as PermissionMode })}
              >
                <option value="strict">Estricto (pedir permiso por acción)</option>
                <option value="balanced">Laxo (lecturas automáticas, pedir cambios/ejecución)</option>
                <option value="allow_all">Todo permitido (autónomo)</option>
              </select>
            </div>
            <div className="field">
              <label>Ruta ejecutable Chrome/Edge/Chromium (opcional)</label>
              <input
                className="input mono"
                placeholder="Auto-detectar del sistema"
                value={config.browser_executable || ''}
                onChange={(e) => setConfig({ ...config, browser_executable: e.target.value })}
              />
            </div>
          </div>

          <div style={{ display: 'grid', gridTemplateColumns: 'repeat(auto-fit, minmax(260px, 1fr))', gap: 10, marginTop: 14 }}>
            <label className="toggle-row" style={{ gap: 8 }}>
              <span>Herramientas core (`read`, `list_dir`, `glob`, `grep`, `write`, `edit`, `bash`)</span>
              <input
                type="checkbox"
                checked={config.enable_core_tools}
                onChange={(e) => setConfig({ ...config, enable_core_tools: e.target.checked })}
              />
            </label>
            <label className="toggle-row" style={{ gap: 8 }}>
              <span>Habilitar Skills (`skill` tool + catálogo)</span>
              <input
                type="checkbox"
                checked={config.enable_skills}
                onChange={(e) => setConfig({ ...config, enable_skills: e.target.checked })}
              />
            </label>
            <label className="toggle-row" style={{ gap: 8 }}>
              <span>Habilitar Navegador nativo (`browser` CDP)</span>
              <input
                type="checkbox"
                checked={config.enable_browser}
                onChange={(e) => setConfig({ ...config, enable_browser: e.target.checked })}
              />
            </label>
            <label className="toggle-row" style={{ gap: 8 }}>
              <span>Navegador en segundo plano (headless)</span>
              <input
                type="checkbox"
                checked={config.browser_headless}
                onChange={(e) => setConfig({ ...config, browser_headless: e.target.checked })}
              />
            </label>
            <label className="toggle-row" style={{ gap: 8 }}>
              <span>Enviar capturas del navegador al modelo (multimodal)</span>
              <input
                type="checkbox"
                checked={config.browser_send_images_to_llm}
                onChange={(e) => setConfig({ ...config, browser_send_images_to_llm: e.target.checked })}
              />
            </label>
            <label className="toggle-row" style={{ gap: 8 }}>
              <span>Habilitar servidores MCP</span>
              <input
                type="checkbox"
                checked={config.enable_mcp}
                onChange={(e) => setConfig({ ...config, enable_mcp: e.target.checked })}
              />
            </label>
          </div>

          <div className="form-grid" style={{ gap: 14, marginTop: 14 }}>
            {(['bash', 'write', 'edit'] as const).map((toolKey) => (
              <div className="field" key={toolKey}>
                <label>Permiso para herramienta <code className="mono">{toolKey}</code></label>
                <select
                  className="select"
                  value={config.tool_approvals?.[toolKey] ?? 'ask'}
                  onChange={(e) =>
                    setConfig({
                      ...config,
                      tool_approvals: {
                        ...(config.tool_approvals || { bash: 'ask', write: 'ask', edit: 'ask' }),
                        [toolKey]: e.target.value as 'ask' | 'allow',
                      },
                    })
                  }
                >
                  <option value="ask">Preguntar antes de ejecutar</option>
                  <option value="allow">Permitir siempre</option>
                </select>
              </div>
            ))}
            <div className="field" style={{ gridColumn: '1 / -1' }}>
              <label>Carpetas adicionales permitidas fuera del workspace (una ruta por línea)</label>
              <textarea
                className="textarea mono"
                rows={3}
                placeholder="/ruta/adicional/solo-si-es-necesario"
                value={(config.allowed_paths || []).join('\n')}
                onChange={(e) =>
                  setConfig({
                    ...config,
                    allowed_paths: e.target.value
                      .split(/\r?\n/)
                      .map((s) => s.trim())
                      .filter(Boolean),
                  })
                }
              />
            </div>
          </div>
        </div>

        <StrictOptions config={config} onChange={setConfig} />

        <div className="card" style={{ marginTop: 14 }}>
          <div className="card-header">
            <div style={{ display: 'flex', alignItems: 'center', gap: 10 }}>
              <Download size={16} color="var(--cyan)" />
              <h3 className="card-title">Actualizaciones automáticas (GitHub Releases)</h3>
              {updateState && (
                <span className="pill info mono" style={{ fontSize: 11.5 }}>
                  v{updateState.current_version}
                </span>
              )}
            </div>
            <div style={{ display: 'flex', gap: 8, flexWrap: 'wrap' }}>
              <button
                className="btn btn-sm"
                type="button"
                disabled={checkingUpdate || updateState?.status === 'downloading' || updateState?.status === 'installing'}
                onClick={async () => {
                  setCheckingUpdate(true)
                  try {
                    setUpdateState(await api.checkUpdates(updateBase))
                  } finally {
                    setCheckingUpdate(false)
                  }
                }}
              >
                <RefreshCw size={13} className={checkingUpdate ? 'spin' : ''} /> Buscar ahora
              </button>
              {updateState?.update_available && (
                <button
                  className="btn btn-sm btn-primary"
                  type="button"
                  disabled={updateState.status === 'downloading' || updateState.status === 'installing'}
                  onClick={async () => setUpdateState(await api.applyUpdate(updateBase))}
                >
                  <Download size={13} /> Actualizar a v{updateState.latest_version}
                </button>
              )}
              {updateState?.release_url && (
                <a
                  className="btn btn-sm"
                  href={updateState.release_url}
                  target="_blank"
                  rel="noreferrer"
                  style={{ textDecoration: 'none' }}
                >
                  <ExternalLink size={13} /> GitHub
                </a>
              )}
            </div>
          </div>
          <div style={{ display: 'flex', flexDirection: 'column', gap: 10 }}>
            <label className="toggle-row">
              <span>Comprobar actualizaciones al iniciar la aplicación</span>
              <input
                type="checkbox"
                checked={updateState?.auto_check_updates ?? true}
                onChange={async (e) => {
                  setUpdateState(await api.saveUpdatePrefs({ auto_check_updates: e.target.checked }, updateBase))
                }}
              />
            </label>
            <label className="toggle-row">
              <span>Descargar e instalar automáticamente al iniciar cuando exista nueva versión</span>
              <input
                type="checkbox"
                checked={updateState?.auto_install_updates ?? false}
                onChange={async (e) => {
                  setUpdateState(await api.saveUpdatePrefs({ auto_install_updates: e.target.checked }, updateBase))
                }}
              />
            </label>
            {updateState?.message && (
              <div className="mono" style={{ fontSize: 12, color: updateState.error ? 'var(--rose)' : 'var(--text-secondary)' }}>
                {updateState.message}
              </div>
            )}
          </div>
        </div>
        </>
      )}

      {/* Modal Vista Previa Exacta del System Prompt */}
      {showPromptModal && renderedPrompt && (
        <div className="modal-backdrop" onClick={() => setShowPromptModal(false)}>
          <div className="modal-card" onClick={(e) => e.stopPropagation()} style={{ maxWidth: 820 }}>
            <div className="card-header" style={{ padding: '14px 18px', borderBottom: '1px solid var(--border-subtle)' }}>
              <h3 className="card-title">
                <Eye size={16} color="var(--cyan)" /> Prompt de sistema exacto ({renderedPrompt.tool_count} herramientas activas)
              </h3>
              <button className="btn btn-sm" onClick={() => setShowPromptModal(false)}>Cerrar</button>
            </div>
            <div className="modal-body">
              <pre className="mono" style={{ whiteSpace: 'pre-wrap', fontSize: 12, maxHeight: '65vh', overflowY: 'auto' }}>
                {renderedPrompt.rendered}
              </pre>
            </div>
          </div>
        </div>
      )}

      {/* Modal Lightbox de Captura / Imagen */}
      {lightboxUrl && (
        <div className="modal-backdrop" onClick={() => setLightboxUrl('')}>
          <div className="modal-card" onClick={(e) => e.stopPropagation()} style={{ maxWidth: 1020 }}>
            <div className="card-header" style={{ padding: '12px 16px', borderBottom: '1px solid var(--border-subtle)' }}>
              <h3 className="card-title">Vista ampliada</h3>
              <button className="btn btn-sm" onClick={() => setLightboxUrl('')}>Cerrar</button>
            </div>
            <div className="modal-body" style={{ alignItems: 'center', overflowY: 'auto' }}>
              <img src={lightboxUrl} alt="Vista ampliada" style={{ maxWidth: '100%', maxHeight: '75vh', borderRadius: 8 }} />
            </div>
          </div>
        </div>
      )}

      <FileBrowserModal
        open={browseWorkspaceOpen}
        mode="folder"
        title="Seleccionar directorio de trabajo para MicroHarness"
        initialPath={activeSession?.workspace || config?.workspace_dir || ''}
        onSelect={async (chosen) => {
          if (config) {
            await handleSaveConfig({ ...config, workspace_dir: chosen })
          }
          if (activeSession) {
            await handleNewSession(chosen)
          }
        }}
        onClose={() => setBrowseWorkspaceOpen(false)}
      />
    </div>
  )
}
