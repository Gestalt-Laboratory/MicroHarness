import {
  AIProvidersResponse,
  AgentConfig,
  AgentPromptEntry,
  AgentSession,
  AgentSessionSummary,
  AgentStatus,
  AppModeInfo,
  AppSettings,
  BrowserState,
  ClientConfigResult,
  ClientsStatus,
  DownloadTask,
  EngineCompatibleModelsResponse,
  EngineId,
  EngineInstallCatalogItem,
  EngineInstallJob,
  EnginePreviewResponse,
  EngineStatus,
  ExternalClientId,
  FSBrowseResponse,
  HFQuantOption,
  HFSearchResult,
  LaunchConfig,
  LocalModel,
  MCPServerConfig,
  ModelFolder,
  ModelPreset,
  PermissionDecision,
  PermissionRequestEvent,
  ServerState,
  SkillEntry,
  StrataPreset,
  SystemInfo,
  TelemetrySnapshot,
  UpdateState,
  UploadedImage,
  WorkspaceTrustInfo,
} from './types'
import { withBase } from './base'

async function request<T>(url: string, init?: RequestInit): Promise<T> {
  const res = await fetch(withBase(url), {
    headers: { 'Content-Type': 'application/json', ...(init?.headers || {}) },
    ...init,
  })
  if (!res.ok) {
    let msg = `HTTP ${res.status}`
    try {
      const data = await res.json()
      msg = data.detail || data.error || msg
    } catch {
      /* ignore */
    }
    throw new Error(msg)
  }
  return res.json() as Promise<T>
}

export const DEFAULT_LAUNCH_CONFIG: LaunchConfig = {
  engine: 'basalt',
  model_path: '',
  model_name: '',
  host: '127.0.0.1',
  allow_external: false,
  port: 8080,
  api_key: '',
  max_context: 262144,
  max_output_tokens: 131072,
  kv_cache_type: 'auto',
  kv_cache_type_v: '',
  gpu: '0',
  gpu_layers: -1,
  gpu_memory_utilization: 0.85,
  vram_reserve_mib: 700,
  vram_budget_gib: null,
  ram_budget_gib: null,
  resident_experts: true,
  ple_io: 'direct',
  flash_attention: 'auto',
  mmap: true,
  mlock: false,
  tensor_parallel_size: 1,
  cpu_threads: 0,
  batch_size: 2048,
  ubatch_size: 512,
  parallel: 4,
  vision: 'off',
  mmproj_path: '',
  spec_tokens: 0,
  drafter: 'auto',
  reasoning_effort: 'auto',
  quantization: '',
  dtype: 'auto',
  trust_remote_code: false,
  enable_prefix_caching: true,
  temperature: 0.7,
  top_p: 0.95,
  top_k: 40,
  min_p: 0.05,
  repeat_penalty: 1.0,
  seed: -1,
  extra_args: '',
}

export const api = {
  getAppMode: () => request<AppModeInfo>('/api/app/mode'),
  getSystemInfo: () => request<SystemInfo>('/api/system/info'),
  getTelemetryHistory: () => request<TelemetrySnapshot[]>('/api/telemetry/history'),
  resetTelemetry: () => request<{ status: string }>('/api/telemetry/reset', { method: 'POST' }),

  getEngines: () => request<EngineStatus[]>('/api/engines'),
  autodetectEngines: () => request<AppSettings>('/api/engines/detect', { method: 'POST' }),
  getEngineInstallCatalog: () => request<EngineInstallCatalogItem[]>('/api/engines/install/catalog'),
  installEngine: (engineId: EngineId) =>
    request<EngineInstallJob>(`/api/engines/install/${engineId}`, { method: 'POST' }),
  getEngineInstallJobs: () => request<EngineInstallJob[]>('/api/engines/install/jobs'),
  getStrataPresets: () => request<StrataPreset[]>('/api/engines/strata/presets'),
  previewEngine: (config: LaunchConfig) =>
    request<EnginePreviewResponse>('/api/engines/preview', {
      method: 'POST',
      body: JSON.stringify(config),
    }),
  startEngine: (config: LaunchConfig) =>
    request<ServerState>('/api/engines/start', {
      method: 'POST',
      body: JSON.stringify(config),
    }),
  stopEngine: () => request<ServerState>('/api/engines/stop', { method: 'POST' }),
  getEngineStatus: () => request<ServerState>('/api/engines/status'),
  clearLogs: () => request<{ status: string }>('/api/logs/clear', { method: 'POST' }),

  getLocalModels: () => request<LocalModel[]>('/api/models/local'),
  getCompatibleModels: (engine: EngineId, refresh = false) => {
    const params = new URLSearchParams({ engine, refresh: String(refresh) })
    return request<EngineCompatibleModelsResponse>(`/api/models/compatible?${params.toString()}`)
  },
  rescanModels: () => request<LocalModel[]>('/api/models/rescan', { method: 'POST' }),
  getFolders: () => request<ModelFolder[]>('/api/folders'),
  addFolder: (path: string, label = '') =>
    request<AppSettings>('/api/folders', {
      method: 'POST',
      body: JSON.stringify({ path, label }),
    }),
  removeFolder: (path: string) =>
    request<AppSettings>('/api/folders', {
      method: 'DELETE',
      body: JSON.stringify({ path }),
    }),
  pickFolder: () => request<{ path: string | null }>('/api/dialogs/pick-folder', { method: 'POST' }),
  pickFile: (title: string, filetypes?: [string, string][]) =>
    request<{ path: string | null }>('/api/dialogs/pick-file', {
      method: 'POST',
      body: JSON.stringify({ title, filetypes }),
    }),
  browseFS: (path = '', mode: 'file' | 'folder' = 'file', extensions = '') => {
    const params = new URLSearchParams({ path, mode, extensions })
    return request<FSBrowseResponse>(`/api/fs/browse?${params.toString()}`)
  },

  getPresets: () => request<ModelPreset[]>('/api/presets'),
  savePreset: (name: string, config: LaunchConfig, id?: string) =>
    request<ModelPreset>('/api/presets', {
      method: 'POST',
      body: JSON.stringify({ id, name, config }),
    }),
  deletePreset: (id: string) => request<{ deleted: boolean }>(`/api/presets/${id}`, { method: 'DELETE' }),

  searchHF: (q: string, engine: string, variant: string, limit = 24) => {
    const params = new URLSearchParams({ q, engine, variant, limit: String(limit) })
    return request<HFSearchResult[]>(`/api/hf/search?${params.toString()}`)
  },
  getHFRepoFiles: (repoId: string) => {
    const params = new URLSearchParams({ repo_id: repoId })
    return request<HFQuantOption[]>(`/api/hf/repo-files?${params.toString()}`)
  },
  startHFDownload: (payload: {
    repo_id: string
    files: string[]
    target_dir: string
    quant_label: string
    include_mmproj: boolean
    mmproj_files: string[]
    total_bytes: number
  }) =>
    request<DownloadTask>('/api/hf/download', {
      method: 'POST',
      body: JSON.stringify(payload),
    }),
  getHFDownloads: () => request<DownloadTask[]>('/api/hf/downloads'),
  cancelHFDownload: (taskId: string) =>
    request<{ cancelled: boolean }>(`/api/hf/downloads/${taskId}/cancel`, { method: 'POST' }),

  getSettings: () => request<AppSettings>('/api/settings'),
  saveSettings: (settings: AppSettings) =>
    request<AppSettings>('/api/settings', {
      method: 'PUT',
      body: JSON.stringify(settings),
    }),

  getClientsStatus: () => request<ClientsStatus>('/api/clients/status'),
  configureClient: (client: ExternalClientId) =>
    request<ClientConfigResult>(`/api/clients/configure/${client}`, { method: 'POST' }),

  // MicroHarness
  agentStatus: () => request<AgentStatus>('/api/agent/status'),
  agentListProviders: () => request<AIProvidersResponse>('/api/agent/providers'),
  agentDetectOmniLLm: () =>
    request<{
      found: boolean
      omnillm_port?: number | null
      status: string
      engine: string
      model: string
      models?: string[]
      base_url: string
    }>('/api/agent/providers/omnillm/detect', { method: 'POST' }),
  agentTestProvider: (
    providerId: string,
    body: { base_url?: string; api_key?: string; api_format?: 'openai' | 'anthropic' },
  ) =>
    request<{ ok: boolean; status_code?: number; models: string[]; error?: string }>(
      `/api/agent/providers/${encodeURIComponent(providerId)}/test`,
      { method: 'POST', body: JSON.stringify(body) },
    ),
  agentGetConfig: () => request<AgentConfig>('/api/agent/config'),
  agentSaveConfig: (cfg: AgentConfig) =>
    request<AgentConfig>('/api/agent/config', { method: 'PUT', body: JSON.stringify(cfg) }),
  agentListPrompts: () => request<AgentPromptEntry[]>('/api/agent/prompts'),
  agentPreviewPrompt: (workspace?: string) =>
    request<{ rendered: string; tool_count: number; warnings: string[] }>(
      `/api/agent/prompts/rendered${workspace ? `?workspace=${encodeURIComponent(workspace)}` : ''}`,
    ),
  agentSavePrompt: (name: string, content: string) =>
    request<AgentPromptEntry>(`/api/agent/prompts/${encodeURIComponent(name)}`, {
      method: 'PUT',
      body: JSON.stringify({ content }),
    }),
  agentResetPrompt: (name: string) =>
    request<AgentPromptEntry>(`/api/agent/prompts/${encodeURIComponent(name)}/reset`, {
      method: 'POST',
    }),
  agentListMcp: () => request<MCPServerConfig[]>('/api/agent/mcp'),
  agentSaveMcp: (servers: MCPServerConfig[]) =>
    request<MCPServerConfig[]>('/api/agent/mcp', {
      method: 'PUT',
      body: JSON.stringify(servers),
    }),
  agentTestMcp: (name: string) =>
    request<{ name: string; ok: boolean; tool_count: number; tools: Array<Record<string, unknown>> }>(
      `/api/agent/mcp/${encodeURIComponent(name)}/test`,
      { method: 'POST' },
    ),
  agentListTools: () =>
    request<{
      core_tools: Array<{ name: string; description: string; source: string }>
      skill_tools?: Array<{ name: string; description: string; source: string }>
      browser_tools?: Array<{ name: string; description: string; source: string }>
      mcp_tools: Array<{ qualified_name: string; server_name: string; tool_name: string; description: string }>
      warnings: string[]
      total: number
    }>('/api/agent/tools'),
  agentListSessions: () => request<AgentSessionSummary[]>('/api/agent/sessions'),
  agentCreateSession: (title = 'Nueva sesión', workspace = '') =>
    request<AgentSession>('/api/agent/sessions', {
      method: 'POST',
      body: JSON.stringify({ title, workspace }),
    }),
  agentGetSession: (id: string) => request<AgentSession>(`/api/agent/sessions/${id}`),
  agentRenameSession: (id: string, title: string) =>
    request<AgentSession>(`/api/agent/sessions/${id}`, {
      method: 'PATCH',
      body: JSON.stringify({ title }),
    }),
  agentDeleteSession: (id: string) =>
    request<{ deleted: boolean }>(`/api/agent/sessions/${id}`, { method: 'DELETE' }),
  agentCompactSession: (id: string) =>
    request<AgentSession>(`/api/agent/sessions/${id}/compact`, { method: 'POST' }),
  agentAbortSession: (id: string) =>
    request<{ aborted: boolean }>(`/api/agent/sessions/${id}/abort`, { method: 'POST' }),
  agentGetWorkspaceTrust: (workspace?: string) =>
    request<WorkspaceTrustInfo>(
      `/api/agent/workspace/trust${workspace ? `?workspace=${encodeURIComponent(workspace)}` : ''}`,
    ),
  agentSetWorkspaceTrust: (workspace: string, trusted: boolean) =>
    request<WorkspaceTrustInfo>('/api/agent/workspace/trust', {
      method: 'POST',
      body: JSON.stringify({ workspace, trusted }),
    }),
  agentRespondApproval: (
    approvalId: string,
    decision: 'deny' | 'allow_once' | 'allow_session' | 'allow_always',
  ) =>
    request<{ ok: boolean }>(`/api/agent/approvals/${encodeURIComponent(approvalId)}`, {
      method: 'POST',
      body: JSON.stringify({ decision }),
    }),

  agentListPendingPermissions: (sessionId?: string) =>
    request<PermissionRequestEvent[]>(
      `/api/agent/permissions/pending${sessionId ? `?session_id=${encodeURIComponent(sessionId)}` : ''}`,
    ),
  agentRespondPermission: (requestId: string, decision: PermissionDecision, reason = '') =>
    request<{ resolved: boolean }>(`/api/agent/permissions/${encodeURIComponent(requestId)}/respond`, {
      method: 'POST',
      body: JSON.stringify({ decision, reason }),
    }),
  agentGetSessionPermissions: (sessionId: string) =>
    request<{ allows: string[] }>(`/api/agent/sessions/${encodeURIComponent(sessionId)}/permissions`),
  agentClearSessionPermissions: (sessionId: string) =>
    request<{ cleared: boolean }>(`/api/agent/sessions/${encodeURIComponent(sessionId)}/permissions`, {
      method: 'DELETE',
    }),

  agentListSkills: (workspace?: string) =>
    request<SkillEntry[]>(`/api/agent/skills${workspace ? `?workspace=${encodeURIComponent(workspace)}` : ''}`),
  agentSaveSkill: (
    name: string,
    body: {
      description: string
      content: string
      enabled: boolean
      tags: string[]
      scope: 'global' | 'workspace'
      workspace?: string
    },
  ) =>
    request<SkillEntry>(`/api/agent/skills/${encodeURIComponent(name)}`, {
      method: 'PUT',
      body: JSON.stringify(body),
    }),
  agentDeleteSkill: (name: string, scope: 'global' | 'workspace' = 'global', workspace = '') => {
    const params = new URLSearchParams({ scope })
    if (workspace) params.set('workspace', workspace)
    return request<{ deleted: boolean }>(`/api/agent/skills/${encodeURIComponent(name)}?${params.toString()}`, {
      method: 'DELETE',
    })
  },

  agentBrowserState: (sessionId = '') =>
    request<BrowserState>(`/api/agent/browser/state${sessionId ? `?session_id=${encodeURIComponent(sessionId)}` : ''}`),
  agentBrowserAction: (body: Record<string, unknown>) =>
    request<{ ok: boolean; output: string; screenshot_url: string; state: BrowserState }>('/api/agent/browser/action', {
      method: 'POST',
      body: JSON.stringify(body),
    }),

  agentUploadImage: (filename: string, data_base64: string, mime: string) =>
    request<UploadedImage>('/api/agent/uploads', {
      method: 'POST',
      body: JSON.stringify({ filename, data_base64, mime }),
    }),

  getUpdateStatus: (base = '/api/updates') => request<UpdateState>(`${base}/status`),
  checkUpdates: (base = '/api/updates') => request<UpdateState>(`${base}/check`, { method: 'POST' }),
  applyUpdate: (base = '/api/updates') => request<UpdateState>(`${base}/apply`, { method: 'POST' }),
  dismissUpdate: (base = '/api/updates') => request<UpdateState>(`${base}/dismiss`, { method: 'POST' }),
  saveUpdatePrefs: (
    prefs: { auto_check_updates?: boolean; auto_install_updates?: boolean },
    base = '/api/updates',
  ) =>
    request<UpdateState>(`${base}/preferences`, {
      method: 'PUT',
      body: JSON.stringify(prefs),
    }),
}

export function formatBytes(bytes: number): string {
  if (!bytes || bytes <= 0) return '0 B'
  const units = ['B', 'KiB', 'MiB', 'GiB', 'TiB']
  let i = 0
  let v = bytes
  while (v >= 1024 && i < units.length - 1) {
    v /= 1024
    i++
  }
  return `${v.toFixed(i >= 2 ? 2 : 0)} ${units[i]}`
}

export function formatCompactNumber(n: number): string {
  if (!n || n <= 0) return '0'
  if (n >= 1_000_000) return `${(n / 1_000_000).toFixed(2)}M`
  if (n >= 1_000) return `${(n / 1_000).toFixed(1)}k`
  return String(n)
}

export function wsUrl(path: string): string {
  const proto = window.location.protocol === 'https:' ? 'wss:' : 'ws:'
  return `${proto}//${window.location.host}${withBase(path)}`
}
