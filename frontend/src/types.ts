export type EngineId = 'basalt' | 'strata' | 'llamacpp' | 'vllm' | 'ollama'
export type ModelFormat = 'basalt' | 'gguf' | 'strata' | 'safetensors' | 'ollama'

export interface EngineCapability {
  id: EngineId
  name: string
  tagline: string
  accent: string
  default_port: number
  supported_formats: ModelFormat[]
  kv_options: string[]
  kv_v_separate: boolean
  supports_gpu_layers: boolean
  supports_vram_util: boolean
  supports_vram_reserve: boolean
  supports_budgets: boolean
  supports_resident_experts: boolean
  supports_ple_io: boolean
  supports_flash_attention: boolean
  supports_mmap_mlock: boolean
  supports_tensor_parallel: boolean
  supports_batch_sizes: boolean
  supports_cpu_threads: boolean
  supports_parallel: boolean
  supports_vision: boolean
  supports_mmproj: boolean
  supports_speculative: boolean
  supports_reasoning_effort: boolean
  supports_quantization_flag: boolean
  supports_dtype: boolean
  supports_prefix_caching: boolean
  supports_trust_remote_code: boolean
  supports_wsl: boolean
  max_context_limit: number
}

export interface EngineStatus {
  id: EngineId
  name: string
  installed: boolean
  binary_path: string
  version: string
  wsl_enabled: boolean
  supported_formats: ModelFormat[]
  default_port: number
  notes: string
  capability: EngineCapability
}

export interface ModelFolder {
  path: string
  label: string
  enabled: boolean
}

export interface LocalModel {
  id: string
  name: string
  path: string
  folder: string
  size_bytes: number
  format: ModelFormat
  quantization: string
  shard_count: number
  mmproj_path: string
  compatible_engines: EngineId[]
}

export interface ModelCompatibilityResult {
  model_id: string
  model_path: string
  model_name: string
  format: ModelFormat
  engine: EngineId
  compatible: boolean
  status: 'compatible' | 'incompatible' | 'engine_not_installed' | 'cloud_offloaded' | 'error'
  reason: string
  checked_at: number
  cached: boolean
}

export interface EngineCompatibleModelsResponse {
  engine: EngineId
  engine_installed: boolean
  engine_notes: string
  compatible_models: LocalModel[]
  rejected_models: ModelCompatibilityResult[]
  probed_count: number
}

export interface LaunchConfig {
  engine: EngineId
  model_path: string
  model_name: string
  /** Strata only: start a preset saved in Strata instead of model_path. */
  strata_preset?: string
  host: string
  allow_external?: boolean
  port: number
  api_key: string
  max_context: number
  max_output_tokens: number
  kv_cache_type: string
  kv_cache_type_v: string
  gpu: string
  gpu_layers: number
  gpu_memory_utilization: number
  vram_reserve_mib: number
  vram_budget_gib: number | null
  ram_budget_gib: number | null
  resident_experts: boolean
  ple_io: string
  flash_attention: string
  mmap: boolean
  mlock: boolean
  tensor_parallel_size: number
  cpu_threads: number
  batch_size: number
  ubatch_size: number
  parallel: number
  vision: string
  mmproj_path: string
  spec_tokens: number
  drafter: string
  reasoning_effort: string
  quantization: string
  dtype: string
  trust_remote_code: boolean
  enable_prefix_caching: boolean
  temperature: number
  top_p: number
  top_k: number
  min_p: number
  repeat_penalty: number
  seed: number
  extra_args: string
}

export interface ModelPreset {
  id: string
  name: string
  engine: EngineId
  model_path: string
  config: LaunchConfig
  updated_at: string
}

export interface AppSettings {
  model_folders: ModelFolder[]
  default_download_dir: string
  hf_token: string
  engine_paths: Record<string, string>
  vllm_use_wsl: boolean
  vllm_wsl_distro: string
  vllm_wsl_python: string
}

export interface HFSearchResult {
  repo_id: string
  author: string
  name: string
  downloads: number
  likes: number
  tags: string[]
  pipeline_tag: string
  last_modified: string
  variant: string
  compatible_engines: EngineId[]
  curated: boolean
  description: string
}

export interface HFQuantOption {
  id: string
  label: string
  quantization: string
  format: ModelFormat
  files: string[]
  total_bytes: number
  shard_count: number
  mmproj_files: string[]
  fit_status: 'vram_fit' | 'hybrid_fit' | 'tight' | 'too_large' | 'unknown'
  fit_note: string
}

export interface DownloadTask {
  id: string
  repo_id: string
  quant_label: string
  target_dir: string
  files: string[]
  status: 'queued' | 'downloading' | 'completed' | 'failed' | 'cancelled'
  downloaded_bytes: number
  total_bytes: number
  percent: number
  speed_mbps: number
  eta_seconds: number | null
  error: string
  saved_path: string
  created_at: string
}

export interface GpuTelemetry {
  index: number
  name: string
  util_gpu: number
  util_mem: number
  vram_used_mib: number
  vram_total_mib: number
  temp_c: number
  power_w: number
  power_limit_w: number
  sm_clock_mhz: number
  mem_clock_mhz: number
}

export interface TelemetrySnapshot {
  timestamp: number
  cpu_percent: number
  cpu_per_core: number[]
  ram_used_bytes: number
  ram_total_bytes: number
  ram_percent: number
  gpus: GpuTelemetry[]
  decode_tps: number
  prefill_tps: number
  total_prompt_tokens: number
  total_output_tokens: number
  total_tokens: number
  total_requests: number
  last_ttft_ms: number
  peak_tps: number
  active_slots: number
  kv_used_pct: number
}

export interface ServerState {
  status: 'stopped' | 'starting' | 'loading' | 'running' | 'error'
  engine: EngineId | null
  model_name: string
  model_path: string
  pid: number | null
  api_url: string
  health_url: string
  bind_host?: string
  external_access?: boolean
  external_urls?: string[]
  preview_cmd: string
  started_at: number | null
  error: string
  config: LaunchConfig | null
}

export interface SystemInfo {
  os: string
  platform_system?: 'windows' | 'darwin' | 'linux'
  python: string
  cpu_count_logical: number
  cpu_count_physical: number
  ram_total_bytes: number
  ram_available_bytes: number
  gpus: GpuTelemetry[]
  lan_ips?: string[]
}

export interface EnginePreviewResponse {
  command: string
  argv: string[]
  api_url: string
  health_url: string
  bind_host?: string
  external_access?: boolean
  external_urls?: string[]
  generated_files: Record<string, unknown>
  warnings: string[]
}

export interface FSBrowseEntry {
  name: string
  path: string
  is_dir: boolean
  size_bytes: number
}

export interface FSShortcut {
  label: string
  path: string
}

export interface FSBrowseResponse {
  current_path: string
  parent_path: string
  drives: string[]
  shortcuts: FSShortcut[]
  entries: FSBrowseEntry[]
}

export type ExternalClientId = 'opencode' | 'deepseek-harness'

export interface ExternalClientInfo {
  id: ExternalClientId
  title: string
  config_path: string
  exists: boolean
  installed: boolean
}

export type ClientsStatus = Record<ExternalClientId, ExternalClientInfo>

export interface ClientConfigResult {
  client: ExternalClientId
  title: string
  path: string
  backup_path: string
  model_id: string
  base_url: string
  provider: string
  preview: string
}

export interface StrataPreset {
  name: string
  family: string
  model: string
  model_path: string
  context: number | null
  port: number
  access: string
  vision: string
  has_api_key: boolean
  last_used: string
}

export interface EngineInstallCatalogItem {
  engine: EngineId
  name: string
  supported: boolean
  method: string
  command_preview: string
  notes: string
  version?: string
  sha256?: string
}

export interface EngineInstallJob {
  id: string
  engine: EngineId
  status: 'running' | 'completed' | 'failed'
  command_preview: string
  logs: string[]
  binary_path: string
  error: string
  started_at: number
  finished_at: number | null
}

export interface ProviderUserConfig {
  base_url: string
  api_key: string
  model: string
  api_format?: 'openai' | 'anthropic' | null
  /** El endpoint es un motor local, no un proxy: sólo así una URL loopback vale para una sesión confidencial (NDA). */
  local_engine?: boolean
}

export interface AIProviderInfo {
  id: string
  name: string
  category: 'local' | 'remote'
  featured: boolean
  badge: string
  description: string
  api_format: 'openai' | 'anthropic'
  default_base_url: string
  default_model: string
  suggested_models: string[]
  requires_api_key: boolean
  api_key_placeholder: string
  docs_hint: string
  extra_headers: Record<string, string>
}

export interface AIProvidersResponse {
  active_provider: string
  standalone: boolean
  providers: AIProviderInfo[]
  provider_configs: Record<string, ProviderUserConfig>
}

export interface AppModeInfo {
  mode: 'omnillm' | 'microharness'
  name: string
  version: string
  lan_token_enabled?: boolean
}

export type PermissionMode = 'strict' | 'balanced' | 'allow_all'
export type PermissionDecision = 'allow_once' | 'allow_session' | 'deny'

export interface PermissionRequestEvent {
  request_id: string
  session_id: string
  tool_name: string
  arguments: Record<string, unknown>
  risk: string
  scope_key: string
  summary: string
  created_at: number
  every_time?: boolean // an approval «for this session» wouldn't count: it is asked every time
}

export interface SkillEntry {
  name: string
  description: string
  content: string
  raw_markdown: string
  enabled: boolean
  tags: string[]
  scope: 'global' | 'workspace'
  file_path: string
}

export interface BrowserTabInfo {
  index: number
  id: string
  title: string
  url: string
  active: boolean
}

export interface BrowserState {
  running: boolean
  headless: boolean
  url: string
  title: string
  viewport_width: number
  viewport_height: number
  last_screenshot_url: string
  elements_count: number
  elements: Array<Record<string, unknown>>
  tabs: BrowserTabInfo[]
  binary_found: boolean
}

export interface UploadedImage {
  filename?: string
  path: string
  url: string
  mime: string
}

export interface AgentConfig {
  workspace_dir: string
  max_steps: number
  temperature: number
  max_tokens: number
  enable_core_tools: boolean
  enable_mcp: boolean
  enable_skills: boolean
  enable_browser: boolean
  permission_mode: PermissionMode
  browser_headless: boolean
  browser_send_images_to_llm: boolean
  browser_executable: string
  active_provider: string
  provider_configs: Record<string, ProviderUserConfig>
  base_url_override: string
  model_override: string
  api_key_override: string
  base_url_override_local_engine?: boolean
  extra_system_note: string
  allowed_paths?: string[]
  tool_approvals?: Record<string, 'ask' | 'allow'>
  trusted_workspaces?: string[]
  // Context Kernel and strict mode (micro_harness/engine.py AgentConfig).
  strict_mode?: boolean
  strict_turn_mode?: 'auto' | 'consulta' | 'cambio'
  strict_checks?: Array<Record<string, unknown>>
  strict_allowed_scope?: string[]
  ck_server_name?: string
  ck_confidential?: boolean
  ck_hub_url?: string
  ck_hub_autostart?: boolean
  ck_repo_dir?: string
}

export interface WorkspaceTrustInfo {
  workspace: string
  has_instructions: boolean
  instruction_files: string[]
  trusted: boolean
  requires_confirmation: boolean
}

export interface ToolApprovalRequest {
  approval_id: string
  session_id: string
  tool: string
  arguments: Record<string, unknown>
}

export interface AgentStatus {
  ready: boolean
  base_url: string
  model: string
  engine: string
  reason: string
  workspace_dir: string
  mcp_count: number
  permission_mode?: PermissionMode
  skills_count?: number
  browser_running?: boolean
  browser_url?: string
  active_provider?: string
  provider_name?: string
  api_format?: 'openai' | 'anthropic'
  standalone?: boolean
  // Context Kernel engine supervised by the Plataforma (MICROHARNESS_CK_ENGINE_URL)
  ck_engine?: { managed: boolean; url: string; server_name: string; in_use: boolean }
}

export interface AgentPromptEntry {
  name: string
  description: string
  content: string
  default_content: string
  file_path: string
  is_customized: boolean
}

export interface MCPServerConfig {
  name: string
  transport: 'stdio' | 'http'
  enabled: boolean
  command: string
  args: string[]
  env: Record<string, string>
  inherit_env?: boolean
  url: string
  headers: Record<string, string>
  timeout_s: number
}

export interface AgentSessionSummary {
  id: string
  title: string
  workspace: string
  created_at: number
  updated_at: number
  message_count: number
}

export interface AgentSession {
  id: string
  title: string
  workspace: string
  created_at: number
  updated_at: number
  /** Sticky: material confidencial (NDA) de Context Kernel entró en el historial. */
  confidential?: boolean
  model?: string
  governance?: Record<string, unknown> | null
  messages: Array<{
    role: 'user' | 'assistant' | 'tool'
    content?: string
    /** Set on context the strict mode injected (not typed by the person). */
    injected?: string
    reasoning?: string
    images?: UploadedImage[]
    screenshot_url?: string
    tool_calls?: Array<{
      id: string
      type: string
      function: { name: string; arguments: string }
    }>
    tool_call_id?: string
    name?: string
    ok?: boolean
  }>
}

export type UpdateStatus =
  | 'idle'
  | 'checking'
  | 'available'
  | 'up_to_date'
  | 'downloading'
  | 'installing'
  | 'ready_to_restart'
  | 'error'

export interface UpdateState {
  app_name: string
  github_repo: string
  current_version: string
  latest_version: string
  release_url: string
  release_name: string
  release_notes: string
  published_at: string
  asset_name: string
  asset_url: string
  asset_size_bytes: number
  downloaded_bytes: number
  download_progress_pct: number
  status: UpdateStatus
  error: string
  message: string
  checked_at: string
  update_available: boolean
  dismissed: boolean
  auto_check_updates: boolean
  auto_install_updates: boolean
  can_self_update: boolean
  is_frozen: boolean
}
