"""Core streaming OpenAI tool-calling agent loop for micro_harness."""
from __future__ import annotations

import asyncio
import base64
import copy
import hashlib
import inspect
import json
import logging
import mimetypes
import threading
import time
import dataclasses
from dataclasses import dataclass, field
from pathlib import Path, PureWindowsPath
from typing import Any, AsyncIterator, Awaitable, Callable, Literal, Optional

import httpx
from pydantic import BaseModel, Field

from micro_harness.browser import BROWSER_TOOL_SCHEMA, NativeBrowserManager
from micro_harness.context_kernel import (
    set_remote_routers,
    set_router_ports,
    verify_remote_router,
    confidential_lock_denial,
    confidential_session_refusal,
    has_confidential_mark,
    ROUTER_OF_ANOTHER_USER,
    router_of_another_user,
    is_loopback_endpoint,
    is_omnillm_router_endpoint,
    is_remote_router_endpoint,
    is_verified_confidential_session,
    with_confidential_header,
    with_project_header,
    router_injects_context,
    server_context_notes,
    uses_env_proxy,
)
from micro_harness.extensions import HarnessExtension
from micro_harness.mcp_client import MCPManager, mcp_confidential_refusal
from micro_harness.permissions import (
    GUARDED_SCOPE,
    NEVER_SESSION_ALLOW_SCOPES,
    PermissionDecision,
    PermissionManager,
    PermissionMode,
    classify_tool_action,
)
from micro_harness.prompts import PromptStore, find_project_instruction_files
from micro_harness.providers import ProviderUserConfig, get_provider_info
from micro_harness.secrets import (
    CLEAR_SECRET_SENTINEL,
    SecretStore,
    ensure_private_dir,
    is_masked_or_empty,
    mask_secret,
    write_private_text,
)
from micro_harness.sessions import AgentSession, SessionStore, stamp_message
from micro_harness.skills import SKILL_TOOL_SCHEMA, SkillStore, execute_skill_tool
from micro_harness.strict.handoff import DEFAULT_BRIDGE_STATE_FILE
from micro_harness.strict.kag import NO_PROJECT_MARK
from micro_harness.strict.service import StrictConfig, StrictHarness, mcp_tool_prefix
from micro_harness.strict.standards import DEFAULT_STANDARDS_FILE
from micro_harness.strict.verification import CheckCommandHook, VerificationCheck
from micro_harness.tools import (
    CORE_TOOL_NAMES,
    CORE_TOOL_SCHEMAS,
    PRIVATE_DIRS,
    describe_tools,
    execute_core_tool,
    guarded_access,
    stop_leftovers,
)


log = logging.getLogger(__name__)

ROUTER_WITHOUT_NDA_KEY = (
    "[confidencial] Este chat alcanza material NDA y el router de OmniLLm del otro equipo no ha confirmado que tu clave "
    "sea NDA (o su dirección no es privada): no se le envía nada. Pide una clave NDA o usa el router de este equipo."
)

# What `turn_nda` calls a chat an account marked NDA wrote in: it isn't a project.
NDA_ACCOUNT = "(cuenta marcada NDA)"
# …and one whose earlier turns reached an NDA project that it no longer reaches (`AgentSession.nda_history`).
NDA_HISTORY = "(su historial tiene material NDA)"
# What `session_nda` answers when nobody could say.
NDA_UNKNOWN = "(no se pudo comprobar)"


def is_nda_precaution(name: str) -> bool:
    """Whether what an `nda_resolver` answered isn't a project but a doubt: a whole text in brackets (`NDA_UNKNOWN`,
    `ck_hub.REGISTRY_UNREADABLE`) or one whose reason, the brackets at its end, says «por precaución» (the Asesor's; not
    the title before them, which a person wrote). The turn is as private as with a project, but the doubt doesn't mark
    the chat: once it is cleared, a normal chat goes on with any model."""
    return name.endswith(")") and (name.startswith("(") or "por precaución" in name.rpartition("(")[2])


# What an NDA turn gets instead of the normal Context Kernel engine. Not marked `[confidencial]`: that would lock a chat
# that works with its private model; to the strict mode it is a turn without a project's context.
ENGINE_WITHHELD = (
    f"{NO_PROJECT_MARK} Este chat alcanza material NDA y su texto no se manda al motor normal de Context Kernel, cuyos "
    "embeddings pueden ser de la nube: sigue sin él, con lo que puedas leer en el workspace. Para consultar el motor hace "
    "falta «Sesión confidencial» con un motor confidencial."
)

# A second turn of a conversation while one is running is refused (one turn at a time per session).
TURN_IN_PROGRESS = "Ya hay un turno en marcha en esta conversación"
# A turn of a conversation that is being compacted waits for the compaction to end, at most this long (seconds), and
# then starts with the compacted conversation; past it, it is refused with its own reason (its history untouched).
COMPACT_WAIT_S = 300.0
COMPACTION_IN_PROGRESS = (
    "Se está resumiendo esta conversación (compactándola): espera a que termine y vuelve a enviar tu mensaje."
)
# What the turn says while it waits for the compaction (event `compaction_wait`).
COMPACTING_BEFORE_TURN = "Guardo un resumen de la conversación, que ya es muy larga, y sigo con tu mensaje."
COMPACTION_WAIT = "Se está guardando un resumen de la conversación: tu mensaje empieza en cuanto termine."
# What precedes, after the conversation the summary's model reads, the facts the extensions give when it is compacted
# (`HarnessExtension.compaction_facts`).
COMPACTION_FACTS_HEADER = (
    "[HECHOS ACTUALES]\n"
    "Lo que la aplicación sabe ahora, después de esta conversación. Consérvalo tal como está; si la conversación dice "
    "otra cosa, vale esto:"
)
# What a compaction stopped by the person raises (`CompactionStopped`): the conversation stays as it was.
COMPACTION_STOPPED = "Compactación detenida por el usuario: la conversación sigue como estaba."
# A compaction while a turn (or another compaction) holds the conversation (`SessionBusy`).
SESSION_BUSY = (
    "No se puede compactar la conversación ahora: hay un turno en marcha o ya se está compactando. Espera a que "
    "termine y vuelve a intentarlo."
)
# What a tool stopped by the person returns to the model (and what the turn says when it stops).
STOPPED_BY_USER = "Ejecución detenida por el usuario."
# How long an extension's tool stopped mid-run gets to clean up (stop the processes it started, remove its temporary
# files) before the turn goes on without it.
EXTENSION_STOP_GRACE_S = 30.0


def _cached_prompt_tokens(usage: dict[str, Any]) -> int:
    """Prompt tokens served from the provider's cache, as OpenAI-compatible APIs report them (0 if unknown)."""
    details = usage.get("prompt_tokens_details")
    cached = details.get("cached_tokens") if isinstance(details, dict) else None
    # DeepSeek's own field.
    return int(cached or usage.get("prompt_cache_hit_tokens") or 0)


def _normalize_url(url: str) -> str:
    return (url or "").strip().rstrip("/")


def _effective_provider_url(pid: str, base_url: str) -> str:
    explicit = _normalize_url(base_url)
    if explicit:
        return explicit
    pinfo = get_provider_info(pid)
    return _normalize_url(pinfo.default_base_url if pinfo else "")


def _provider_secret_key(pid: str, url: str, scope: str = "") -> str:
    """Name of a provider's key in the credential store: by provider and URL and, with *scope*, by agent folder
    (`_secret_scope`). The OS credential store is shared by every agent folder of the user (the Plataforma's agent and
    its Asesor are two), so without the scope they overwrote each other's key. The name without scope is the one used
    before: it is read, to bring a key over (`AgentHarness._read_provider_secret`), and never deleted; it is only
    written once, for a key from before keys were bound to a URL (`AgentHarness._take_unbound_secret`)."""
    norm_url = _normalize_url(url)
    name = f"provider:{pid}:{hashlib.sha256(norm_url.encode('utf-8')).hexdigest()[:16]}"
    return f"{name}:{scope}" if scope else name


def _secret_scope(agent_dir: Path) -> str:
    """The scope of an agent folder's provider keys: the first 12 hex digits of the SHA-256 of its resolved path."""
    # `surrogatepass`: a path with bytes that aren't UTF-8 still has a scope (the same one as UTF-8 for any other).
    return hashlib.sha256(str(Path(agent_dir).resolve()).encode("utf-8", "surrogatepass")).hexdigest()[:12]


def _is_secret_scope(value: object) -> bool:
    return isinstance(value, str) and len(value) == 12 and all(c in "0123456789abcdef" for c in value)


# Where this agent folder keeps each provider key: `{name without scope: scope}` (`_provider_secret_key`), or `null`
# once the folder deleted that key. Names only, never a key. It goes with the folder, so a copied or moved folder
# (another path, so another scope) still finds the keys saved at its old path, and a key deleted here does not come back
# from the unscoped entry, which other agent folders share and is never deleted.
PROVIDER_KEY_SCOPES = ".provider-key-scopes.json"


class SessionBusy(RuntimeError):
    """The session is held by a turn or by another compaction (`AgentHarness.compact_session`): nothing changed."""


class CompactionStopped(RuntimeError):
    """The person stopped a compaction (`AgentHarness.abort`) before the summary replaced anything: nothing changed."""


@dataclass(eq=False)
class _CompactionWaiter:
    """A turn waiting for its conversation's compaction to end (`AgentHarness.run_turn`); one per conversation.

    Its flags change under `AgentHarness._running_lock`. When the compaction ends, its hold on the conversation passes
    to the waiting turn (`handed`) instead of being released, so nothing else takes it in between; `stopped` is the
    person's «stop» (`AgentHarness.abort`) during the wait; `settled` once the turn knows whether it runs."""

    loop: asyncio.AbstractEventLoop
    wake: asyncio.Event = field(default_factory=asyncio.Event)
    handed: bool = False
    stopped: bool = False
    settled: bool = False
    claimed: bool = False

    def notify(self) -> bool:
        """Wake the waiting turn (from any thread); False if its event loop is gone."""
        try:
            self.loop.call_soon_threadsafe(self.wake.set)
        except RuntimeError:
            return False
        return True


class LLMHTTPError(RuntimeError):
    """HTTP error returned by the LLM endpoint."""

    def __init__(self, status_code: int, message: str) -> None:
        super().__init__(message)
        self.status_code = status_code


@dataclass
class EndpointInfo:
    """Resolved OpenAI- or Anthropic-compatible inference endpoint for MicroHarness."""

    base_url: str
    model: str = "default"
    api_key: str = ""
    engine: str = ""
    ready: bool = True
    reason: str = ""
    api_format: Literal["openai", "anthropic"] = "openai"
    provider_id: str = "omnillm"
    provider_name: str = "OmniLLm"
    extra_headers: dict[str, str] = field(default_factory=dict)
    # The user declared this endpoint a direct local engine (not a proxy): with a loopback URL it is a verified model
    # for a confidential session (context_kernel.is_verified_confidential_endpoint).
    local_engine: bool = False


class AgentConfig(BaseModel):
    """Minimal configurable harness options persisted in `<agent_dir>/config.json`."""

    workspace_dir: str = ""
    max_steps: int = 20
    temperature: float = 0.3
    max_tokens: int = 8192
    reasoning_effort: Literal["auto", "off", "low", "medium", "high", "xhigh"] = "auto"
    enable_core_tools: bool = True
    enable_mcp: bool = True
    enable_skills: bool = True
    enable_browser: bool = True
    permission_mode: PermissionMode = "balanced"
    browser_headless: bool = True
    browser_send_images_to_llm: bool = False
    browser_allow_private_network: bool = False
    browser_executable: str = ""
    active_provider: str = "omnillm"
    provider_configs: dict[str, ProviderUserConfig] = Field(default_factory=dict)
    base_url_override: str = ""
    model_override: str = ""
    api_key_override: str = ""
    # The override URL is a local engine, not a proxy (see ProviderUserConfig.local_engine).
    base_url_override_local_engine: bool = False
    extra_system_note: str = ""
    allowed_paths: list[str] = Field(default_factory=list)
    tool_approvals: dict[str, Literal["ask", "allow"]] = Field(
        default_factory=lambda: {"bash": "ask", "write": "ask", "edit": "ask"}
    )
    trusted_workspaces: list[str] = Field(default_factory=list)
    # Strict governed mode (Context Kernel): phases, context gate, technical profile, requirements, budget and audit.
    strict_mode: bool = False
    # «auto» classifies each turn as a read-only query or a change (`/consulta`, `/cambio` prefixes).
    strict_turn_mode: Literal["auto", "consulta", "cambio"] = "auto"
    # Extra verification checks: [{"name", "command", "args", "cwd", "timeout_ms"}]; ck-standards.yml adds its own.
    strict_checks: list[dict[str, Any]] = Field(default_factory=list)
    # The checks' environment: «inherit» the service's, or «minimal», only an allowlist (PATH, HOME, locale, temp
    # folders, uv's caches…: `strict.verification.minimal_check_env`) so no key or token of the service reaches them.
    strict_check_env: Literal["inherit", "minimal"] = "inherit"
    # Trusted maximum scope a plan may edit (empty: the plan decides).
    strict_allowed_scope: list[str] = Field(default_factory=list)
    # False runs the strict cycle without the Context Kernel engine: no initial context and plans without cited notes,
    # while verification, scope, profile, budget and audit still apply. True (default) needs the engine's MCP server.
    strict_require_context: bool = True
    # Strict audit log (relative to the workspace or absolute; empty: `.context-kernel/audit.jsonl`).
    strict_audit_log: str = ""
    # Strict budget overrides (0: the defaults): context cap in tokens and tool-output truncation in characters.
    strict_max_session_tokens: int = 0
    strict_max_tool_output_chars: int = 0
    # After this many failed verifications in a row that fail the same way in a turn, the strict cycle stops: no more
    # writes, verifications or closing, and the agent explains what fails (0: never).
    strict_repeat_failure_limit: int = 0
    # Offer the strict mode's `ask_user` in a change turn that hasn't written yet: the agent asks the person something
    # it can't do the change without and ends the turn, instead of being kept open by the stop gate (False: never).
    strict_allow_ask_user: bool = False
    # Name of the Context Kernel MCP server in mcp_servers.json.
    ck_server_name: str = "context-kernel"
    # NDA session: only honoured with a verified local model endpoint — loopback AND a provider declared as a local
    # engine, or OmniLLm's router with `X-OmniLLm-Confidencial: 1` (context_kernel.is_verified_confidential_endpoint).
    ck_confidential: bool = False
    # Context Kernel hub (the «Context Kernel» page): its API URL, whether to start `ck-hub serve` when nothing
    # answers there, and the Context Kernel checkout to start it from (also CK_REPO_DIR).
    ck_hub_url: str = "http://127.0.0.1:8765"
    ck_hub_autostart: bool = True
    ck_repo_dir: str = ""
    # Ports OmniLLm's router listens on besides 7870 (a confidential session sends it `X-OmniLLm-Confidencial: 1`).
    omnillm_router_ports: list[int] = Field(default_factory=list)
    # OmniLLm's router on other company machines (http://192.168.1.10:7870): a confidential session may use one once
    # it confirms that the key is one of its NDA clients (context_kernel.verify_remote_router).
    omnillm_remote_routers: list[str] = Field(default_factory=list)


def audit_log_path_error(raw: str) -> str:
    """Why `strict_audit_log` can't be saved, or "": it must stay inside the workspace (relative, without `..`)."""
    text = (raw or "").strip()
    if not text:
        return ""
    if Path(text).is_absolute() or PureWindowsPath(text).is_absolute() or PureWindowsPath(text).drive or text.startswith(("/", "\\")):
        return "El registro de auditoría del modo estricto debe ser una ruta relativa al workspace."
    if any(part == ".." for part in PureWindowsPath(text).parts) or any(part == ".." for part in Path(text).parts):
        return "El registro de auditoría del modo estricto no puede salir del workspace («..»)."
    return ""


class AgentHarness:
    """Self-contained lightweight agentic harness (MicroHarness)."""

    def __init__(
        self,
        agent_dir: Path,
        default_workspace: Optional[Path] = None,
        on_progress: Optional[Callable[[float, Optional[float]], None]] = None,
        on_complete: Optional[Callable[[int, int, float, Optional[float]], None]] = None,
        approval_timeout_s: float = 300.0,
        extensions: tuple[HarnessExtension, ...] | list[HarnessExtension] = (),
        prompt_defaults: Optional[dict[str, str]] = None,
    ) -> None:
        self.agent_dir = ensure_private_dir(agent_dir)
        PRIVATE_DIRS.add(Path(self.agent_dir).resolve())
        # A product built on this engine (`extensions.py`): its tools, prompt and strict mode per session.
        self.extensions: list[HarnessExtension] = list(extensions)
        self.config_file = self.agent_dir / "config.json"
        self.default_workspace = str(default_workspace or Path.cwd())
        self._lock = threading.Lock()
        self._secrets = SecretStore(service_name="micro_harness", fallback_file=self.agent_dir / ".secrets.json")
        # This agent folder's provider keys have their own entries in the credential store (`_provider_secret_key`).
        self._secret_scope = _secret_scope(self.agent_dir)
        self.prompts = PromptStore(self.agent_dir, defaults=prompt_defaults)
        self.skills = SkillStore(self.agent_dir)
        self.mcp = MCPManager(self.agent_dir, secrets=self._secrets)
        self.sessions = SessionStore(self.agent_dir)
        self.permissions = PermissionManager()
        self.browser = NativeBrowserManager(self.agent_dir)
        self.uploads_dir = ensure_private_dir(self.agent_dir / "uploads")
        self._on_progress = on_progress
        self._on_complete = on_complete
        self.approval_timeout_s = max(0.05, float(approval_timeout_s or 300.0))
        self._config = self._load_config()
        set_router_ports(self._config.omnillm_router_ports)
        set_remote_routers(self._config.omnillm_remote_routers)
        self._abort_events: dict[str, asyncio.Event] = {}
        # Sessions with a turn running (one at a time per session): claimed when a turn starts, always released.
        # A compaction claims its session the same way, and is also in `_compacting` meanwhile; a turn that arrives
        # then waits for it (`_waiters`, one per session) and gets the session when the compaction ends.
        self._running: set[str] = set()
        self._compacting: set[str] = set()
        self._waiters: dict[str, _CompactionWaiter] = {}
        self._running_lock = threading.Lock()
        self._pending_approvals: dict[str, asyncio.Future[str]] = {}
        self._pending_approval_meta: dict[str, dict[str, Any]] = {}
        self._session_allowed_tools: dict[str, set[str]] = {}
        self._strict: Optional[StrictHarness] = None
        self._strict_key: Optional[str] = None
        # Which Context Kernel project a session works on (`ck_hub.SessionProjects`), for OmniLLm's usage ledger.
        self.project_resolver: Optional[Callable[[str, str], Awaitable[str]]] = None
        # The project whose repository holds a folder ("" none): what an account limited to some projects can open.
        self.folder_project: Optional[Callable[[str], Awaitable[str]]] = None
        # Process groups with what the agent's commands left in the background: they end with the service (`close`).
        self._leftovers: set[int] = set()
        # The confidential (NDA) projects a chat consults (`ck_hub.SessionProjects.nda`): only private models for it, and
        # for good once a turn runs with one (`AgentSession.nda_history`), unless it is a doubt (`is_nda_precaution`).
        self.nda_resolver: Optional[Callable[[str, str], Awaitable[list[str]]]] = None

    def extension_for(self, tool: str) -> Optional[HarnessExtension]:
        """The extension that owns *tool*, if any."""
        for ext in self.extensions:
            if ext.owns_tool(tool):
                return ext
        return None

    def strict_mode_for(self, session: AgentSession, workspace: Path, cfg: AgentConfig) -> bool:
        """Whether the strict mode governs this session's turn: an extension's choice, else the agent's setting."""
        for ext in self.extensions:
            choice = ext.strict_mode(session, workspace)
            if choice is not None:
                return bool(choice)
        return bool(cfg.strict_mode)

    def strict_protected_paths(self, session: AgentSession, workspace: Path) -> list[str]:
        """The paths the extensions protect in this session's strict turn (`HarnessExtension.strict_protected_paths`)."""
        paths: list[str] = []
        for ext in self.extensions:
            for raw in ext.strict_protected_paths(session, workspace) or []:
                if isinstance(raw, str) and raw.strip() and raw not in paths:
                    paths.append(raw)
        return paths

    def strict_turn_mode_for(self, session: AgentSession, workspace: Path, user_text: str) -> Optional[str]:
        """The strict turn's mode an extension chose (`HarnessExtension.turn_mode`), or None for the agent's setting."""
        for ext in self.extensions:
            choice = ext.turn_mode(session, workspace, user_text)
            if choice in ("consulta", "cambio", "auto"):
                return choice
        return None

    def strict_handoff_for(self, session: AgentSession, workspace: Path) -> bool:
        """Whether the strict turn resumes a handoff left in the workspace: no if any extension says no."""
        return all(ext.strict_handoff(session, workspace) is not False for ext in self.extensions)

    def strict_check_hooks(
        self, session: AgentSession, workspace: Path
    ) -> tuple[Optional[CheckCommandHook], Optional[Callable[[], Awaitable[None]]]]:
        """The extensions' wrapping of this session's verification checks (`HarnessExtension.check_command` and
        `before_verification`), bound to the session; None for each one no extension overrides."""
        wrappers = [e for e in self.extensions if type(e).check_command is not HarnessExtension.check_command]
        preparers = [
            e for e in self.extensions if type(e).before_verification is not HarnessExtension.before_verification
        ]

        def wrap(command: list[str], cwd: str, env: dict[str, str]) -> Optional[tuple[list[str], dict[str, str]]]:
            changed = False
            for ext in wrappers:
                result = ext.check_command(session, workspace, list(command), cwd, dict(env))
                if result is not None:
                    wrapped, wrapped_env = result
                    command, env, changed = list(wrapped), dict(wrapped_env), True
            return (command, env) if changed else None

        async def prepare() -> None:
            for ext in preparers:
                await ext.before_verification(session, workspace)

        return (wrap if wrappers else None), (prepare if preparers else None)

    async def _run_extension_tool(
        self,
        ext: HarnessExtension,
        session: AgentSession,
        name: str,
        args: dict[str, Any],
        workspace: Path,
        abort_ev: asyncio.Event,
    ) -> tuple[bool, str]:
        """An extension's tool, stopped with the turn.

        Its tools may run for minutes (a product testing what the agent built), so «stop» cancels the tool instead of
        waiting for it: the cancellation runs its own cleanup (the processes it started, its temporary files), for at
        most ``EXTENSION_STOP_GRACE_S``. An error is the model's to read; the turn goes on."""
        task = asyncio.ensure_future(ext.execute_tool(session, name, args, workspace))
        stop = asyncio.ensure_future(abort_ev.wait())
        try:
            await asyncio.wait({task, stop}, return_when=asyncio.FIRST_COMPLETED)
        finally:
            stop.cancel()
            if not task.done():
                task.cancel()
                await asyncio.wait({task}, timeout=EXTENSION_STOP_GRACE_S)
                if not task.done():
                    # It ignored the cancellation: the turn doesn't wait for it, nor leaves its outcome unread.
                    task.add_done_callback(lambda t: t.cancelled() or t.exception())
        if not task.done() or task.cancelled():
            return False, STOPPED_BY_USER
        exc = task.exception()
        if exc is None:
            return task.result()
        if not isinstance(exc, Exception):
            raise exc
        return False, f"Error en {name}: {type(exc).__name__}: {exc}"

    def is_running(self, session_id: str) -> bool:
        """Whether a turn of *session_id* (or a compaction of it) is running in this process."""
        with self._running_lock:
            return session_id in self._running

    def _claim_turn(self, session_id: str, *, compaction: bool = False) -> bool:
        with self._running_lock:
            if session_id in self._running:
                return False
            self._running.add(session_id)
            if compaction:
                self._compacting.add(session_id)
            return True

    def _release_turn(self, session_id: str) -> None:
        """Release *session_id*'s hold; a compaction's passes to the turn waiting for it, if any (`_CompactionWaiter`)."""
        with self._running_lock:
            compaction = session_id in self._compacting
            self._compacting.discard(session_id)
            waiter = self._waiters.get(session_id) if compaction else None
            if waiter is not None and not (waiter.handed or waiter.stopped or waiter.settled):
                waiter.handed = True
                if waiter.notify():
                    return  # still held: it is the waiting turn's now
                waiter.handed = False
            self._running.discard(session_id)

    def _claim_or_wait(self, session_id: str) -> tuple[bool, Optional[_CompactionWaiter], str]:
        """Claim *session_id* for a turn: (claimed, waiter, refusal).

        Free: claimed. Held by a compaction with no turn waiting yet: a waiter, which `_wait_for_compaction` awaits.
        Otherwise (another turn runs or already waits): the refusal (`TURN_IN_PROGRESS`)."""
        with self._running_lock:
            if session_id not in self._running:
                self._running.add(session_id)
                return True, None, ""
            queued = self._waiters.get(session_id)
            if session_id in self._compacting and (queued is None or queued.stopped or queued.settled):
                waiter = _CompactionWaiter(asyncio.get_running_loop())
                self._waiters[session_id] = waiter
                return False, waiter, ""
            return False, None, TURN_IN_PROGRESS

    async def _wait_for_compaction(self, waiter: _CompactionWaiter) -> None:
        """Until the compaction ends (or the person stops the wait), at most `COMPACT_WAIT_S`."""
        try:
            await asyncio.wait_for(waiter.wake.wait(), COMPACT_WAIT_S)
        except asyncio.TimeoutError:
            pass

    def _settle_waiter(self, session_id: str, waiter: _CompactionWaiter, *, waited: bool) -> bool:
        """Whether the turn that waited for the compaction now holds *session_id* (it waited to the end, the session
        was handed to it and the person didn't stop it). The waiter leaves `_waiters`, and a session handed to a turn
        that won't run is released. Only the first call decides; later ones repeat its answer."""
        with self._running_lock:
            if waiter.settled:
                return waiter.claimed
            waiter.settled = True
            if self._waiters.get(session_id) is waiter:
                del self._waiters[session_id]
            waiter.claimed = waited and waiter.handed and not waiter.stopped
            if waiter.handed and not waiter.claimed:
                self._running.discard(session_id)
            return waiter.claimed

    def _reject_turn(
        self, session: AgentSession, user_message: str, images: Optional[list[dict[str, str]]], error: str
    ) -> dict[str, Any]:
        """A turn refused before reaching the model: the person's message stays in the history, followed by the
        reason as an assistant error record (shown in the chat, never sent to a model), so a reload doesn't lose it."""
        user_rec: dict[str, Any] = stamp_message({"role": "user", "content": user_message})
        if images:
            user_rec["images"] = images
        session.messages.append(user_rec)
        session.messages.append(stamp_message({"role": "assistant", "content": error, "error": True}))
        if session.title == "Nueva sesión" and user_message.strip():
            session.title = user_message.strip().splitlines()[0][:56]
        self.sessions.save_session(session)
        return {"type": "error", "error": error}

    def strict_state(self, session_id: str) -> Optional[Any]:
        """The strict mode's phase state of *session_id* this process holds (its last turn), if any."""
        return self._strict.state_for(session_id) if self._strict is not None else None

    @staticmethod
    def _awaiting_user(strict: Optional[StrictHarness], session_id: str) -> Optional[str]:
        """The question *session_id*'s strict turn waits for the person to answer (`ask_user`), if any."""
        state = strict.state_for(session_id) if strict is not None else None
        return state.awaiting_user if state is not None else None

    def extension_tools(self, session: AgentSession, workspace: Path, tools: list[dict[str, Any]]) -> list[dict[str, Any]]:
        """*tools* as the extensions leave them for this turn: filtered, plus their own."""
        for ext in self.extensions:
            tools = ext.filter_tools(session, workspace, tools)
            tools = [*tools, *ext.tool_schemas(session, workspace)]
        return tools

    def extension_prompt(self, session: AgentSession, workspace: Path) -> str:
        parts = [ext.system_prompt(session, workspace).strip() for ext in self.extensions]
        return "\n\n".join(p for p in parts if p)

    def extension_compaction_facts(self, session: AgentSession, workspace: Path) -> str:
        """What the extensions say the summary of *session* must keep (`HarnessExtension.compaction_facts`)."""
        parts = [ext.compaction_facts(session, workspace).strip() for ext in self.extensions]
        return "\n\n".join(p for p in parts if p)

    @staticmethod
    def with_session_model(ep: EndpointInfo, session: Optional[AgentSession]) -> EndpointInfo:
        """The endpoint with the model chosen in the chat's bar, if any (the provider stays the agent's)."""
        if session is not None and session.chosen_model:
            return dataclasses.replace(ep, model=session.chosen_model)
        return ep

    def turn_folder(self, session: AgentSession, cfg: AgentConfig, override: Optional[str] = None) -> str:
        """The folder a turn works in: *override*, the chat's or the agent's (a blank one is none: every check must look
        at the folder the turn will use)."""
        folders = (override, session.workspace, cfg.workspace_dir, self.default_workspace)
        return next((f.strip() for f in folders if f and f.strip()), "")

    async def session_nda(self, session_id: str, workspace: str) -> list[str]:
        """The NDA projects this chat consults ([] without a resolver, or if it doesn't answer in time)."""
        if self.nda_resolver is None:
            return []
        try:
            return list(await asyncio.wait_for(self.nda_resolver(session_id, workspace), timeout=5.0))
        except Exception:  # noqa: BLE001 - fail closed: `read` and `bash` don't go through the router or the engine
            return [NDA_UNKNOWN]

    @staticmethod
    async def private_endpoint(ep: EndpointInfo) -> Optional[EndpointInfo]:
        """The endpoint of a turn with NDA material: OmniLLm's router gets `X-OmniLLm-Confidencial: 1` and decides again
        on every request, not only when the turn starts. None: a router on another machine that didn't confirm an NDA key."""
        ep = with_confidential_header(ep)
        if is_remote_router_endpoint(ep.base_url) and not await verify_remote_router(ep):
            return None
        return ep

    async def turn_nda(self, session_id: str, workspace: str, cfg: AgentConfig) -> list[str]:
        """The NDA projects a turn reaches: those of its folder, of the chat's own (the history comes from there) and of
        what the chat consults, and those of the extra folders its tools read without asking (`allowed_paths`); also
        `NDA_ACCOUNT` if an account marked NDA wrote in the chat, and `NDA_HISTORY` if an earlier turn reached one."""
        return (await self._nda_reach(self.sessions.get_session(session_id), session_id, workspace, cfg))[0]

    async def _nda_reach(
        self, session: Optional[AgentSession], session_id: str, workspace: str, cfg: AgentConfig
    ) -> tuple[list[str], bool, list[str]]:
        """What `turn_nda` answers; whether an NDA project is among it, so the turn marks the chat; and the folders nobody
        could say anything of, for the next turn to ask again."""
        found: list[str] = [NDA_ACCOUNT] if session is not None and session.nda_account else []
        own = [session.workspace, *session.nda_unchecked] if session is not None else []
        reached, doubtful = False, []
        for folder in dict.fromkeys(f.strip() for f in (workspace, *own, *cfg.allowed_paths) if f.strip()) or [""]:
            names = await self.session_nda(session_id, folder)
            if any(is_nda_precaution(n) for n in names):  # with a doubt in it, the rest of the answer isn't known either
                doubtful.append(folder)
            elif names:
                reached = True
            found += [n for n in names if n not in found]
        if not found and session is not None and session.nda_history:
            found.append(NDA_HISTORY)
        return found, reached, doubtful

    async def _list_models(self, ep: EndpointInfo) -> tuple[list[dict[str, Any]], str]:
        """What `ep` lists (`GET …/models`): [{id, backend, privacy}], or an error."""
        if not ep.ready or not ep.base_url:
            return [], ep.reason or "No hay un modelo configurado."
        if ep.api_format == "anthropic":
            return [], "Este proveedor no lista sus modelos: escribe el id."
        base = ep.base_url.rstrip("/")
        url = base + ("/models" if base.endswith("/v1") else "/v1/models")
        headers = dict(ep.extra_headers or {})
        if ep.api_key:
            headers["Authorization"] = f"Bearer {ep.api_key}"
        try:
            async with httpx.AsyncClient(timeout=10.0, follow_redirects=False, trust_env=uses_env_proxy(ep)) as client:
                resp = await client.get(url, headers=headers)
            data = resp.json() if resp.status_code == 200 else {}
        except (httpx.HTTPError, ValueError) as exc:
            return [], f"No se pudieron leer los modelos ({type(exc).__name__})."
        items = data.get("data") if isinstance(data, dict) else None
        if not isinstance(items, list):
            return [], f"El proveedor no devolvió su lista de modelos (HTTP {resp.status_code})."
        models: list[dict[str, Any]] = []
        for it in items:
            if isinstance(it, dict) and isinstance(it.get("id"), str) and it["id"].strip():
                extra = it.get("omnillm") if isinstance(it.get("omnillm"), dict) else {}
                models.append({
                    "id": it["id"],
                    "backend": str(extra.get("backend") or ""),
                    "privacy": str(extra.get("privacy") or ""),
                })
        return models[:1000], ""

    async def nda_models(self, ep: EndpointInfo) -> tuple[list[dict[str, Any]], str]:
        """The models an NDA chat may use: those OmniLLm's router serves from private backends (asked as a
        confidential request, and each one marked `privado`), or the agent's own verified local engine. Any other
        endpoint (a cloud API, an unknown proxy) offers none."""
        if is_omnillm_router_endpoint(ep.base_url) or is_remote_router_endpoint(ep.base_url):
            models, error = await self._list_models(with_confidential_header(ep))
            return [m for m in models if m.get("privacy") == "privado"], error
        if ep.local_engine and is_loopback_endpoint(ep.base_url) and ep.model:
            return [{"id": ep.model, "backend": "local", "privacy": "privado"}], ""
        return [], "Este proveedor no es un router de OmniLLm ni un motor local verificado: no cumple el NDA."

    async def session_models(self, session_id: str, base_endpoint: EndpointInfo) -> dict[str, Any]:
        """The models a chat can choose: what its endpoint lists (OmniLLm's router lists its backends' models as
        `backend/model`); in a chat with an NDA project (or a confidential session) only the private ones. Also its
        choice, the agent's model and the NDA projects (`nda`)."""
        session = self.sessions.get_session(session_id)
        if session is None:
            raise ValueError(f"Sesión no encontrada: {session_id}")
        cfg = self.get_config()
        ep = self.session_endpoint(self.resolve_endpoint(base_endpoint), cfg, session)
        nda = await self.turn_nda(session_id, self.turn_folder(session, cfg), cfg)
        out: dict[str, Any] = {
            "chosen": session.chosen_model, "default": ep.model, "provider": ep.provider_name, "models": [],
            "error": "", "nda": nda,
        }
        if nda or cfg.ck_confidential or session.confidential:
            out["models"], out["error"] = await self.nda_models(ep)
            out["nda"] = nda or ["(sesión confidencial)"]
        else:
            out["models"], out["error"] = await self._list_models(ep)
        return out

    async def check_session_model(
        self, session_id: str, base_endpoint: EndpointInfo, model: str, workspace: str = ""
    ) -> str:
        """"" if this chat may use `model` ("" = the agent's); else why not (an NDA chat: only private models).
        `workspace`: the turn's, when it isn't the chat's own; a chat without one works in the agent's."""
        session = self.sessions.get_session(session_id)
        if session is None:
            return "Sesión no encontrada"
        cfg = self.get_config()
        folder = self.turn_folder(session, cfg, workspace)
        return await self._nda_model_refusal(await self.turn_nda(session_id, folder, cfg), folder, base_endpoint, model)

    async def _nda_model_refusal(self, nda: list[str], folder: str, base_endpoint: EndpointInfo, model: str) -> str:
        """`check_session_model` with what the turn reaches (`nda`) already known: whoever runs or compacts with that
        answer must decide everything with the same one."""
        if not nda:
            return ""
        ep = self.resolve_endpoint(base_endpoint)
        effective = (model or "").strip() or ep.model
        allowed, _ = await self.nda_models(ep)
        if effective in {m["id"] for m in allowed}:
            return ""
        return (
            f"[confidencial] Este chat alcanza material NDA ({', '.join(nda)}): por el proyecto elegido, por su carpeta "
            f"«{folder}», que está dentro de la de ese proyecto o la contiene, por las carpetas adicionales de "
            f"Ajustes, porque ha escrito en él una cuenta marcada NDA o porque un turno anterior ya lo alcanzó. Sólo "
            f"puede usar modelos privados (los del router de OmniLLm que no salen de los equipos de la compañía), no "
            f"«{effective}»: elige uno en el selector de modelo, o empieza un chat nuevo en otra carpeta."
        )

    async def session_project(self, session_id: str, workspace: str) -> str:
        """The project this session works on, or "" (no resolver, the hub down or slow: never delays a turn long)."""
        if self.project_resolver is None:
            return ""
        try:
            return await asyncio.wait_for(self.project_resolver(session_id, workspace), timeout=3.0)
        except Exception:  # noqa: BLE001 - only a label for the usage ledger
            return ""

    @staticmethod
    def session_endpoint(ep: EndpointInfo, cfg: AgentConfig, session: Optional[AgentSession] = None) -> EndpointInfo:
        """The endpoint a session's requests go to: in a confidential session (configured, or sticky because NDA
        material entered its history) OmniLLm's router gets `X-OmniLLm-Confidencial: 1` on every request."""
        if cfg.ck_confidential or (session is not None and session.confidential):
            return with_confidential_header(ep)
        return ep

    def strict_for(self, cfg: AgentConfig, endpoint: EndpointInfo) -> StrictHarness:
        """The strict-mode service for the current settings (rebuilt, with fresh state, when they change)."""
        confidential = is_verified_confidential_session(cfg.ck_confidential, endpoint)
        key = json.dumps(
            [
                cfg.strict_turn_mode,
                cfg.strict_checks,
                cfg.strict_allowed_scope,
                cfg.ck_server_name,
                confidential,
                cfg.strict_require_context,
                cfg.strict_audit_log,
                cfg.strict_max_session_tokens,
                cfg.strict_max_tool_output_chars,
                cfg.strict_check_env,
                cfg.strict_repeat_failure_limit,
                cfg.strict_allow_ask_user,
            ],
            sort_keys=True,
            default=str,
        )
        if self._strict is None or self._strict_key != key:
            checks = [
                VerificationCheck(
                    name=str(c.get("name") or c.get("command") or "check"),
                    command=str(c.get("command") or ""),
                    args=[str(a) for a in c.get("args") or []],
                    cwd=c.get("cwd") or None,
                    timeout_ms=int(c["timeout_ms"]) if c.get("timeout_ms") else None,
                )
                for c in cfg.strict_checks
                if isinstance(c, dict) and c.get("command")
            ]
            strict_cfg = StrictConfig(
                turn_mode=cfg.strict_turn_mode,
                checks=checks,
                allowed_scope_files=list(cfg.strict_allowed_scope),
                context_server=cfg.ck_server_name or "context-kernel",
                require_context=cfg.strict_require_context,
                check_env=cfg.strict_check_env,
                repeat_failure_limit=max(0, int(cfg.strict_repeat_failure_limit or 0)),
                allow_ask_user=bool(cfg.strict_allow_ask_user),
            )
            if not cfg.strict_require_context:
                # No engine: nothing to inject at the turn's start nor to fill in engine calls.
                strict_cfg.inject_initial_context = False
                strict_cfg.workspace_argument = False
            if cfg.strict_audit_log.strip():
                strict_cfg.audit_log = cfg.strict_audit_log.strip()
            if cfg.strict_max_session_tokens > 0:
                strict_cfg.max_session_tokens = int(cfg.strict_max_session_tokens)
            if cfg.strict_max_tool_output_chars > 0:
                strict_cfg.max_tool_output_chars = int(cfg.strict_max_tool_output_chars)
            self._strict = StrictHarness(strict_cfg, confidential=confidential)
            self._strict_key = key
        return self._strict

    def _write_scrubbed_config(self, cfg: AgentConfig) -> None:
        scrubbed = cfg.model_copy(deep=True)
        scrubbed.api_key_override = ""
        for ucfg in scrubbed.provider_configs.values():
            ucfg.api_key = ""
        write_private_text(
            self.config_file,
            json.dumps(scrubbed.model_dump(mode="json"), indent=2, ensure_ascii=False) + "\n",
        )

    async def close(self, *, keep_leftovers: bool = False) -> None:
        """The end of the service. What the agent's commands left in the background ends with it, unless
        *keep_leftovers* (a run from the terminal: a server it was asked to start stays)."""
        if not keep_leftovers:
            await stop_leftovers(self._leftovers)
        await self.browser.close()
        self.mcp.close()

    def _provider_secret_name(self, pid: str, url: str) -> str:
        """This agent folder's entry for the key of provider *pid* at *url*."""
        return _provider_secret_key(pid, url, self._secret_scope)

    def _read_provider_secret(self, pid: str, url: str) -> str:
        """The key of provider *pid* at *url*, where this folder recorded it (`PROVIDER_KEY_SCOPES`): its own entry or,
        if the folder was copied or moved since it saved the key, the entry at its old path. A folder that never had
        that key reads the unscoped entry used before. A key found elsewhere is copied to this folder's entry and kept
        where it was (the folder it was copied from, or another agent folder, may still use it). Nothing once this
        folder deleted it."""
        own = self._provider_secret_name(pid, url)
        unscoped = _provider_secret_key(pid, url)
        recorded = self._provider_key_scopes().get(unscoped, "")  # "": nothing recorded; None: deleted here
        names = [own]
        if recorded and recorded != self._secret_scope:
            names.insert(0, _provider_secret_key(pid, url, recorded))
        elif recorded == "":
            names.append(unscoped)
        for name in names:
            value = self._secrets.get_secret(name)
            if not value:
                continue
            if name != own:
                self._write_provider_secret(pid, url, value)
            elif recorded != self._secret_scope:
                self._record_provider_key_scope(pid, url, self._secret_scope)
            return value
        return ""

    def _write_provider_secret(self, pid: str, url: str, value: str) -> None:
        """Save *value* as this folder's key of provider *pid* at *url*."""
        self._secrets.set_secret(self._provider_secret_name(pid, url), value)
        self._record_provider_key_scope(pid, url, self._secret_scope)

    def _delete_provider_secret(self, pid: str, url: str) -> None:
        """Delete this folder's key of provider *pid* at *url*. The unscoped entry, and the one of the folder this one
        was copied from, stay for those folders, but no longer count for this one."""
        self._secrets.delete_secret(self._provider_secret_name(pid, url))
        self._record_provider_key_scope(pid, url, None)

    def _take_unbound_secret(self, pid: str, url: str) -> str:
        """The key of provider *pid* from before keys were bound to a URL (`provider:<id>`), if there is one. It goes to
        this folder's entry for *url* and, if that is empty, to the unscoped one, where the other agent folders find it
        (as before scopes); then it is deleted, so it can never be bound to another URL."""
        unbound = f"provider:{pid}"
        value = self._secrets.get_secret(unbound)
        if value:
            self._write_provider_secret(pid, url, value)
            unscoped = _provider_secret_key(pid, url)
            if not self._secrets.get_secret(unscoped):
                self._secrets.set_secret(unscoped, value)
            self._secrets.delete_secret(unbound)
        return value

    def _provider_key_scopes(self) -> dict[str, str | None]:
        try:
            data = json.loads((self.agent_dir / PROVIDER_KEY_SCOPES).read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return {}
        if not isinstance(data, dict):
            return {}
        return {str(name): scope for name, scope in data.items() if scope is None or _is_secret_scope(scope)}

    def _record_provider_key_scope(self, pid: str, url: str, scope: str | None) -> None:
        unscoped = _provider_secret_key(pid, url)
        scopes = self._provider_key_scopes()
        if unscoped in scopes and scopes[unscoped] == scope:
            return
        scopes[unscoped] = scope
        try:
            write_private_text(
                self.agent_dir / PROVIDER_KEY_SCOPES, json.dumps(scopes, indent=2, sort_keys=True) + "\n"
            )
        except OSError:
            log.warning("Could not record where a provider key is kept in %s", PROVIDER_KEY_SCOPES, exc_info=True)

    def _load_config(self) -> AgentConfig:
        if self.config_file.exists():
            try:
                raw = json.loads(self.config_file.read_text(encoding="utf-8"))
                cfg = AgentConfig.model_validate(raw)
                migrated = False
                if not cfg.workspace_dir:
                    cfg.workspace_dir = self.default_workspace
                override_url = _normalize_url(cfg.base_url_override)
                if cfg.api_key_override and not is_masked_or_empty(cfg.api_key_override):
                    self._write_provider_secret("__override__", override_url, cfg.api_key_override.strip())
                    self._secrets.delete_secret("provider:__override__")
                    migrated = True
                cfg.api_key_override = self._read_provider_secret(
                    "__override__", override_url
                ) or self._take_unbound_secret("__override__", override_url)

                for pid, ucfg in cfg.provider_configs.items():
                    eff_url = _effective_provider_url(pid, ucfg.base_url)
                    if ucfg.api_key and not is_masked_or_empty(ucfg.api_key):
                        self._write_provider_secret(pid, eff_url, ucfg.api_key.strip())
                        self._secrets.delete_secret(f"provider:{pid}")
                        migrated = True
                    ucfg.api_key = self._read_provider_secret(pid, eff_url) or self._take_unbound_secret(pid, eff_url)
                if migrated:
                    self._write_scrubbed_config(cfg)
                return cfg
            except Exception:
                pass
        cfg = AgentConfig(workspace_dir=self.default_workspace)
        self._write_scrubbed_config(cfg)
        return cfg

    def get_config(self) -> AgentConfig:
        with self._lock:
            return self._config.model_copy(deep=True)

    def use_config(self, cfg: AgentConfig) -> None:
        """Use these settings in this process only: nothing is written to config.json or the credential store.

        For one-off runs (the headless mode) that must not change the user's saved settings or keep a key.
        """
        with self._lock:
            self._config = cfg.model_copy(deep=True)
            set_router_ports(self._config.omnillm_router_ports)
            set_remote_routers(self._config.omnillm_remote_routers)

    def get_config_masked(self) -> AgentConfig:
        with self._lock:
            masked = self._config.model_copy(deep=True)
        masked.api_key_override = mask_secret(masked.api_key_override)
        for ucfg in masked.provider_configs.values():
            ucfg.api_key = mask_secret(ucfg.api_key)
        return masked

    def save_config(self, cfg: AgentConfig) -> AgentConfig:
        next_cfg = cfg.model_copy(deep=True)
        if not next_cfg.workspace_dir.strip():
            next_cfg.workspace_dir = self.default_workspace
        next_cfg.max_steps = max(1, min(100, int(next_cfg.max_steps)))
        next_cfg.max_tokens = max(256, min(262144, int(next_cfg.max_tokens)))
        next_cfg.strict_repeat_failure_limit = max(0, int(next_cfg.strict_repeat_failure_limit))
        with self._lock:
            # The keys are this agent folder's own entries (`_provider_secret_key` with scope, `PROVIDER_KEY_SCOPES`):
            # only those are written or deleted. `provider:<id>`, from before the keys were bound to a URL, is still
            # deleted as it always was.
            prev_override_url = _normalize_url(self._config.base_url_override)
            next_override_url = _normalize_url(next_cfg.base_url_override)
            if next_cfg.api_key_override == CLEAR_SECRET_SENTINEL:
                self._delete_provider_secret("__override__", prev_override_url)
                self._delete_provider_secret("__override__", next_override_url)
                self._secrets.delete_secret("provider:__override__")
                next_cfg.api_key_override = ""
            elif is_masked_or_empty(next_cfg.api_key_override):
                if next_override_url != prev_override_url:
                    self._delete_provider_secret("__override__", prev_override_url)
                    self._delete_provider_secret("__override__", next_override_url)
                    self._secrets.delete_secret("provider:__override__")
                    next_cfg.api_key_override = ""
                else:
                    next_cfg.api_key_override = (
                        self._config.api_key_override or self._read_provider_secret("__override__", next_override_url)
                    )
            else:
                if next_override_url != prev_override_url:
                    self._delete_provider_secret("__override__", prev_override_url)
                self._secrets.delete_secret("provider:__override__")
                next_cfg.api_key_override = next_cfg.api_key_override.strip()
                self._write_provider_secret("__override__", next_override_url, next_cfg.api_key_override)

            # Delete secrets of providers removed from provider_configs
            for removed_pid, removed_ucfg in self._config.provider_configs.items():
                if removed_pid not in next_cfg.provider_configs:
                    removed_url = _effective_provider_url(removed_pid, removed_ucfg.base_url)
                    self._delete_provider_secret(removed_pid, removed_url)
                    self._secrets.delete_secret(f"provider:{removed_pid}")

            for pid, ucfg in next_cfg.provider_configs.items():
                prev_ucfg = self._config.provider_configs.get(pid)
                prev_url = _effective_provider_url(pid, prev_ucfg.base_url) if prev_ucfg is not None else ""
                next_url = _effective_provider_url(pid, ucfg.base_url)
                legacy_key = f"provider:{pid}"
                url_changed = bool(prev_ucfg is not None and next_url != prev_url)
                if ucfg.api_key == CLEAR_SECRET_SENTINEL:
                    if prev_ucfg is not None:
                        self._delete_provider_secret(pid, prev_url)
                    self._delete_provider_secret(pid, next_url)
                    self._secrets.delete_secret(legacy_key)
                    ucfg.api_key = ""
                elif is_masked_or_empty(ucfg.api_key):
                    if prev_ucfg is None or url_changed:
                        if prev_ucfg is not None:
                            self._delete_provider_secret(pid, prev_url)
                        self._delete_provider_secret(pid, next_url)
                        self._secrets.delete_secret(legacy_key)
                        ucfg.api_key = ""
                    else:
                        ucfg.api_key = prev_ucfg.api_key or self._read_provider_secret(pid, next_url)
                else:
                    if url_changed:
                        self._delete_provider_secret(pid, prev_url)
                    self._secrets.delete_secret(legacy_key)
                    ucfg.api_key = ucfg.api_key.strip()
                    self._write_provider_secret(pid, next_url, ucfg.api_key)

            self._config = next_cfg
            set_router_ports(next_cfg.omnillm_router_ports)
            set_remote_routers(next_cfg.omnillm_remote_routers)
            self._write_scrubbed_config(self._config)
            return self._config.model_copy(deep=True)

    @staticmethod
    def _matching_fallback_key(
        resolved_url: str,
        cfg: AgentConfig,
        base_endpoint: EndpointInfo,
    ) -> str:
        """Return a fallback API key only from an entry whose URL matches *resolved_url*."""
        if not resolved_url:
            return ""
        if _normalize_url(cfg.base_url_override) == resolved_url and cfg.api_key_override.strip():
            return cfg.api_key_override.strip()
        for other_pid, other_ucfg in cfg.provider_configs.items():
            if _effective_provider_url(other_pid, other_ucfg.base_url) == resolved_url and other_ucfg.api_key.strip():
                return other_ucfg.api_key.strip()
        if _normalize_url(base_endpoint.base_url) == resolved_url and base_endpoint.api_key.strip():
            return base_endpoint.api_key.strip()
        return ""

    def resolve_endpoint(self, base_endpoint: EndpointInfo) -> EndpointInfo:
        """The agent's endpoint; not ready while another user's program holds the port of this machine's router."""
        ep = self._configured_endpoint(base_endpoint)
        if ep.ready and router_of_another_user(ep.base_url):
            return dataclasses.replace(ep, api_key="", ready=False, reason=ROUTER_OF_ANOTHER_USER)
        return ep

    def _configured_endpoint(self, base_endpoint: EndpointInfo) -> EndpointInfo:
        cfg = self.get_config()
        # Legacy manual override still honored if user fills base_url_override directly
        if cfg.base_url_override.strip():
            override_url = _normalize_url(cfg.base_url_override)
            return EndpointInfo(
                base_url=override_url,
                model=cfg.model_override.strip() or base_endpoint.model or "default",
                api_key=cfg.api_key_override.strip()
                or self._matching_fallback_key(override_url, cfg, base_endpoint),
                engine="custom",
                ready=True,
                api_format=base_endpoint.api_format,
                provider_id="custom",
                provider_name="Endpoint personalizado",
                local_engine=cfg.base_url_override_local_engine,
            )

        pid = (cfg.active_provider or "omnillm").strip()
        pinfo = get_provider_info(pid)
        ucfg = cfg.provider_configs.get(pid) or ProviderUserConfig()

        # When running inside OmniLLm and OmniLLm provider is selected with no custom URL override:
        if pid == "omnillm" and not ucfg.base_url.strip() and base_endpoint.engine != "standalone":
            if base_endpoint.ready and base_endpoint.base_url:
                ep_url = _normalize_url(base_endpoint.base_url)
                return EndpointInfo(
                    base_url=ep_url,
                    model=ucfg.model.strip() or cfg.model_override.strip() or base_endpoint.model or "default",
                    api_key=ucfg.api_key.strip()
                    or self._matching_fallback_key(ep_url, cfg, base_endpoint),
                    engine=base_endpoint.engine or "omnillm",
                    ready=True,
                    api_format="openai",
                    provider_id="omnillm",
                    provider_name="OmniLLm",
                    local_engine=ucfg.local_engine or base_endpoint.local_engine,
                )
            return EndpointInfo(
                base_url="",
                model="default",
                ready=False,
                reason=base_endpoint.reason or "Inicia un modelo en OmniLLm o selecciona otro Servicio de IA en MicroHarness.",
                provider_id="omnillm",
                provider_name="OmniLLm",
            )

        # Standalone or explicit provider selection
        resolved_url = _normalize_url(ucfg.base_url or (pinfo.default_base_url if pinfo else base_endpoint.base_url))
        resolved_key = (
            ucfg.api_key.strip() or self._matching_fallback_key(resolved_url, cfg, base_endpoint)
        )
        resolved_model = (ucfg.model or cfg.model_override or (pinfo.default_model if pinfo else "") or base_endpoint.model or "default").strip()
        resolved_format = ucfg.api_format or (pinfo.api_format if pinfo else base_endpoint.api_format)
        extra_headers = dict(pinfo.extra_headers) if pinfo else {}
        provider_name = pinfo.name if pinfo else pid

        if not resolved_url:
            return EndpointInfo(
                base_url="",
                model=resolved_model,
                ready=False,
                reason=f"Configura la URL base del proveedor `{provider_name}` en Servicio IA.",
                api_format=resolved_format,
                provider_id=pid,
                provider_name=provider_name,
            )
        if pinfo and pinfo.requires_api_key and not resolved_key:
            return EndpointInfo(
                base_url=resolved_url,
                model=resolved_model,
                ready=False,
                reason=f"Introduce la API key de `{provider_name}` en Servicio IA.",
                api_format=resolved_format,
                provider_id=pid,
                provider_name=provider_name,
            )
        if pinfo and pinfo.category == "remote" and not (ucfg.model.strip() or cfg.model_override.strip()):
            return EndpointInfo(
                base_url=resolved_url,
                model="",
                api_key=resolved_key,
                ready=False,
                reason=f"Conéctate a `{provider_name}` y selecciona un modelo disponible en Servicio IA.",
                api_format=resolved_format,
                provider_id=pid,
                provider_name=provider_name,
            )

        return EndpointInfo(
            base_url=resolved_url,
            model=resolved_model,
            api_key=resolved_key,
            engine=pid,
            ready=True,
            api_format=resolved_format,
            provider_id=pid,
            provider_name=provider_name,
            extra_headers=extra_headers,
            local_engine=ucfg.local_engine,
        )

    async def collect_tools(self) -> tuple[list[dict[str, Any]], list[str]]:
        cfg = self.get_config()
        schemas: list[dict[str, Any]] = []
        warnings: list[str] = []
        if cfg.enable_core_tools:
            schemas.extend(CORE_TOOL_SCHEMAS)
        if cfg.enable_skills:
            schemas.append(SKILL_TOOL_SCHEMA)
        if cfg.enable_browser:
            schemas.append(BROWSER_TOOL_SCHEMA)
        if cfg.enable_mcp:
            # The Plataforma's Context Kernel engine is not confidential: a confidential session keeps its own.
            self.mcp.select_context_engine(cfg.ck_server_name, use_managed=not cfg.ck_confidential)
            mcp_schemas, _, mcp_errors = await self.mcp.discover_all_tools()
            schemas.extend(mcp_schemas)
            warnings.extend(mcp_errors)
        else:
            self.mcp.clear_tool_map()
        return schemas, warnings

    def get_workspace_trust(self, workspace: Optional[str] = None) -> dict[str, Any]:
        cfg = self.get_config()
        raw_ws = (workspace or cfg.workspace_dir or self.default_workspace).strip()
        try:
            ws_resolved_path = Path(raw_ws).expanduser().resolve()
            ws_resolved = str(ws_resolved_path)
        except OSError:
            ws_resolved_path = Path(raw_ws).expanduser()
            ws_resolved = raw_ws
        instr_files: list[str] = []
        if ws_resolved_path.exists():
            for p in find_project_instruction_files(ws_resolved_path):
                try:
                    instr_files.append(p.resolve().relative_to(ws_resolved_path).as_posix())
                except Exception:
                    instr_files.append(p.name)
        if cfg.strict_mode:  # another agent's plan, which the strict mode resumes, and the commands it verifies with
            instr_files += [f for f in (DEFAULT_BRIDGE_STATE_FILE, DEFAULT_STANDARDS_FILE) if (ws_resolved_path / f).is_file()]
        trusted_norm = {
            str(Path(t).expanduser().resolve())
            for t in cfg.trusted_workspaces
            if str(t).strip()
        }
        trusted = ws_resolved in trusted_norm
        has_instructions = len(instr_files) > 0
        return {
            "workspace": ws_resolved,
            "has_instructions": has_instructions,
            "instruction_files": instr_files,
            "trusted": trusted,
            "requires_confirmation": has_instructions and not trusted,
        }

    def trust_workspace(self, workspace: str, trusted: bool = True) -> dict[str, Any]:
        try:
            ws_resolved = str(Path(workspace).expanduser().resolve())
        except OSError:
            ws_resolved = workspace.strip()
        cfg = self.get_config()
        existing = [
            str(Path(t).expanduser().resolve())
            for t in cfg.trusted_workspaces
            if str(t).strip()
        ]
        if trusted:
            if ws_resolved and ws_resolved not in existing:
                existing.append(ws_resolved)
        else:
            existing = [t for t in existing if t != ws_resolved]
        cfg.trusted_workspaces = existing
        self.save_config(cfg)
        return self.get_workspace_trust(ws_resolved)

    def is_tool_approved(self, session_id: str, tool_name: str) -> bool:
        if tool_name in ("read", "list_dir", "glob", "grep"):
            return True
        cfg = self.get_config()
        if tool_name.startswith("mcp__") or self.mcp.resolve_tool_target(tool_name) is not None:
            if cfg.tool_approvals.get(tool_name) == "allow":
                return True
            target = self.mcp.resolve_tool_target(tool_name)
            if target is not None:
                srv_name, orig_tool = target
                if (
                    cfg.tool_approvals.get(f"mcp:{srv_name}/{orig_tool}") == "allow"
                    or cfg.tool_approvals.get(f"mcp:{srv_name}") == "allow"
                ):
                    return True
            return False
        if tool_name not in ("bash", "write", "edit"):
            return True
        if cfg.tool_approvals.get(tool_name, "ask") == "allow":
            return True
        with self._lock:
            return tool_name in self._session_allowed_tools.get(session_id, set())

    def list_pending_approvals(self) -> list[dict[str, Any]]:
        return [
            {**p, "approval_id": p["request_id"], "tool": p["tool_name"]}
            for p in self.permissions.list_pending()
        ]

    def resolve_approval(
        self,
        approval_id: str,
        decision: Literal["deny", "allow_once", "allow_session", "allow_always"],
    ) -> bool:
        pending = self.permissions.get_pending(approval_id)
        if pending is None:
            return False

        tool_name = pending.tool_name
        if decision == "allow_always":
            if tool_name in ("bash", "write", "edit"):
                cfg = self.get_config()
                cfg.tool_approvals[tool_name] = "allow"
                self.save_config(cfg)
            elif pending.risk == "mcp":
                cfg = self.get_config()
                cfg.tool_approvals[pending.scope_key] = "allow"
                self.save_config(cfg)
            return self.permissions.resolve(approval_id, "allow_session", "")
        return self.permissions.resolve(approval_id, decision, "")

    async def preview_system_prompt(self, workspace: Optional[str] = None) -> tuple[str, list[dict[str, Any]], list[str]]:
        cfg = self.get_config()
        ws = (workspace or cfg.workspace_dir or self.default_workspace).strip()
        ws_path = Path(ws).expanduser()
        tools, warnings = await self.collect_tools()
        trust = self.get_workspace_trust(ws)
        skills_catalog = (
            self.skills.render_catalog(ws_path, include_workspace=bool(trust["trusted"]))
            if cfg.enable_skills
            else ""
        )
        if trust["requires_confirmation"]:
            warnings.append(
                f"Workspace no verificado con {', '.join(trust['instruction_files'])}: instrucciones del proyecto omitidas hasta confirmar."
            )
        rendered = self.prompts.render_system_prompt(
            workspace=ws,
            tools_summary=describe_tools(tools),
            extra_note=cfg.extra_system_note,
            skills_catalog=skills_catalog,
            include_project_instructions=bool(trust["trusted"]),
        )
        return rendered, tools, warnings

    def abort(self, session_id: str) -> bool:
        """Stop what runs in *session_id*: its turn or its compaction. A turn waiting for the compaction to end
        (`run_turn`) is what the person stops then: it ends without starting, and the compaction goes on."""
        cancelled = self.permissions.cancel_session(session_id)
        with self._running_lock:
            waiter = self._waiters.get(session_id)
            if waiter is not None and not (waiter.stopped or waiter.settled):
                waiter.stopped = True
                waiter.notify()
                return True
        ev = self._abort_events.get(session_id)
        if ev is not None:
            ev.set()
            return True
        return cancelled > 0

    def uploaded_image(self, img: dict[str, Any]) -> dict[str, str]:
        """The record of an image uploaded with `POST /uploads`, from what the page sends back: only its file name counts
        (a `path` or `url` of its own would read any file of this machine, or load a page of someone else's)."""
        name = Path(str(img.get("path") or img.get("filename") or "")).name
        path = self.uploads_dir / name
        if not name or path.is_symlink() or not path.is_file():
            raise ValueError("Imagen no encontrada: vuelve a adjuntarla.")
        mime = mimetypes.guess_type(name)[0] or "image/png"
        return {"filename": name, "path": str(path), "url": f"/api/agent/uploads/{name}", "mime": mime}

    @staticmethod
    def _load_image_b64(img: dict[str, Any]) -> Optional[tuple[str, str]]:
        raw_path = str(img.get("path") or "").strip()
        if not raw_path:
            return None
        p = Path(raw_path)
        if not p.exists() or not p.is_file():
            return None
        try:
            raw = p.read_bytes()
        except OSError:
            return None
        mime = str(img.get("mime") or "").strip() or (mimetypes.guess_type(str(p))[0] or "image/png")
        return mime, base64.b64encode(raw).decode("ascii")

    @staticmethod
    def _recent_tool_image_indices(messages: list[dict[str, Any]], max_images: int = 2) -> set[int]:
        idxs = [
            i
            for i, m in enumerate(messages)
            if m.get("role") == "tool" and isinstance(m.get("images"), list) and len(m["images"]) > 0
        ]
        return set(idxs[-max_images:])

    @classmethod
    def _sanitize_history_for_api(
        cls,
        messages: list[dict[str, Any]],
        include_user_images: bool = True,
        include_tool_images: bool = True,
        include_reasoning: bool = False,
    ) -> tuple[list[dict[str, Any]], bool]:
        out: list[dict[str, Any]] = []
        used_images = False
        recent_tool_imgs = cls._recent_tool_image_indices(messages) if include_tool_images else set()
        pending_tool_img_parts: list[dict[str, Any]] = []
        last_user_idx = max((i for i, msg in enumerate(messages) if msg.get("role") == "user"), default=-1)

        def flush_tool_images() -> None:
            nonlocal pending_tool_img_parts
            if pending_tool_img_parts:
                out.append(
                    {
                        "role": "user",
                        "content": [
                            {"type": "text", "text": "[Captura visual del navegador]"},
                            *pending_tool_img_parts,
                        ],
                    }
                )
                pending_tool_img_parts = []

        for idx, m in enumerate(messages):
            role = m.get("role")
            if role == "tool":
                out.append(
                    {
                        "role": "tool",
                        "tool_call_id": m.get("tool_call_id", ""),
                        "name": m.get("name", ""),
                        "content": m.get("content", ""),
                    }
                )
                if idx in recent_tool_imgs:
                    for img in m.get("images") or []:
                        loaded = cls._load_image_b64(img)
                        if loaded:
                            mime, b64 = loaded
                            pending_tool_img_parts.append(
                                {"type": "image_url", "image_url": {"url": f"data:{mime};base64,{b64}"}}
                            )
                            used_images = True
                continue

            flush_tool_images()
            if role == "user":
                text = str(m.get("content") or "")
                imgs = m.get("images") if include_user_images else None
                if isinstance(imgs, list) and imgs:
                    parts: list[dict[str, Any]] = []
                    if text:
                        parts.append({"type": "text", "text": text})
                    for img in imgs:
                        loaded = cls._load_image_b64(img)
                        if loaded:
                            mime, b64 = loaded
                            parts.append({"type": "image_url", "image_url": {"url": f"data:{mime};base64,{b64}"}})
                            used_images = True
                    out.append({"role": "user", "content": parts if len(parts) > 1 or (parts and parts[0].get("type") == "image_url") else text})
                else:
                    out.append({"role": "user", "content": text})
            elif role == "assistant":
                if m.get("error"):
                    continue  # a refused turn's reason: the harness's words, not the model's
                item: dict[str, Any] = {"role": "assistant", "content": m.get("content", "")}
                if include_reasoning and idx > last_user_idx and m.get("reasoning"):
                    r_text = str(m["reasoning"])
                    if len(r_text) <= 8000:
                        item["reasoning_content"] = r_text
                if m.get("tool_calls"):
                    item["tool_calls"] = m["tool_calls"]
                    if not item["content"]:
                        item["content"] = None
                out.append(item)

        flush_tool_images()
        return out, used_images

    @classmethod
    def _sanitize_history_for_anthropic(
        cls,
        messages: list[dict[str, Any]],
        include_user_images: bool = True,
        include_tool_images: bool = True,
    ) -> tuple[list[dict[str, Any]], bool]:
        out: list[dict[str, Any]] = []
        pending_tool_results: list[dict[str, Any]] = []
        used_images = False
        recent_tool_imgs = cls._recent_tool_image_indices(messages) if include_tool_images else set()

        def flush_tools() -> None:
            nonlocal pending_tool_results
            if pending_tool_results:
                out.append({"role": "user", "content": pending_tool_results})
                pending_tool_results = []

        for idx, m in enumerate(messages):
            role = m.get("role")
            if role == "tool":
                text_out = str(m.get("content") or "")
                tr_content: Any = text_out
                if idx in recent_tool_imgs and isinstance(m.get("images"), list):
                    blocks_tr: list[dict[str, Any]] = [{"type": "text", "text": text_out}]
                    for img in m["images"]:
                        loaded = cls._load_image_b64(img)
                        if loaded:
                            mime, b64 = loaded
                            blocks_tr.append(
                                {
                                    "type": "image",
                                    "source": {"type": "base64", "media_type": mime, "data": b64},
                                }
                            )
                            used_images = True
                    if len(blocks_tr) > 1:
                        tr_content = blocks_tr
                pending_tool_results.append(
                    {
                        "type": "tool_result",
                        "tool_use_id": str(m.get("tool_call_id") or ""),
                        "content": tr_content,
                        "is_error": (m.get("ok") is False),
                    }
                )
                continue

            flush_tools()
            if role == "user":
                text = str(m.get("content") or "")
                imgs = m.get("images") if include_user_images else None
                if isinstance(imgs, list) and imgs:
                    blocks_u: list[dict[str, Any]] = []
                    if text:
                        blocks_u.append({"type": "text", "text": text})
                    for img in imgs:
                        loaded = cls._load_image_b64(img)
                        if loaded:
                            mime, b64 = loaded
                            blocks_u.append(
                                {
                                    "type": "image",
                                    "source": {"type": "base64", "media_type": mime, "data": b64},
                                }
                            )
                            used_images = True
                    out.append({"role": "user", "content": blocks_u or text})
                else:
                    out.append({"role": "user", "content": text})
            elif role == "assistant":
                if m.get("error"):
                    continue  # a refused turn's reason: the harness's words, not the model's
                blocks: list[dict[str, Any]] = []
                text = str(m.get("content") or "")
                if text:
                    blocks.append({"type": "text", "text": text})
                for tc in m.get("tool_calls") or []:
                    fn = tc.get("function") or {}
                    raw_args = fn.get("arguments") or "{}"
                    try:
                        inp = json.loads(raw_args) if isinstance(raw_args, str) else (raw_args or {})
                        if not isinstance(inp, dict):
                            inp = {}
                    except json.JSONDecodeError:
                        inp = {}
                    blocks.append(
                        {
                            "type": "tool_use",
                            "id": str(tc.get("id") or ""),
                            "name": str(fn.get("name") or ""),
                            "input": inp,
                        }
                    )
                out.append({"role": "assistant", "content": blocks or [{"type": "text", "text": ""}]})

        flush_tools()
        return out, used_images

    async def _stream_anthropic_completion(
        self,
        client: httpx.AsyncClient,
        endpoint: EndpointInfo,
        system_prompt: str,
        api_messages: list[dict[str, Any]],
        tools: list[dict[str, Any]],
        cfg: AgentConfig,
        abort_ev: asyncio.Event,
    ) -> AsyncIterator[dict[str, Any]]:
        headers = {
            "Content-Type": "application/json",
            "x-api-key": endpoint.api_key,
            "anthropic-version": "2023-06-01",
            **(endpoint.extra_headers or {}),
        }
        base = endpoint.base_url.rstrip("/")
        url = f"{base}/messages" if base.endswith("/v1") else f"{base}/v1/messages"

        payload: dict[str, Any] = {
            "model": endpoint.model,
            "system": system_prompt,
            "messages": api_messages,
            "max_tokens": cfg.max_tokens,
            "temperature": cfg.temperature,
            "stream": True,
        }
        if tools:
            payload["tools"] = [
                {
                    "name": t["function"]["name"],
                    "description": t["function"].get("description", ""),
                    "input_schema": t["function"].get("parameters", {"type": "object", "properties": {}}),
                }
                for t in tools
                if t.get("function")
            ]

        t0 = time.perf_counter()
        first_tok_at: Optional[float] = None
        content_parts: list[str] = []
        reasoning_parts: list[str] = []
        tool_acc: dict[int, dict[str, Any]] = {}
        usage_prompt = 0
        usage_output = 0
        usage_cached = 0
        chunk_count = 0

        async with client.stream("POST", url, json=payload, headers=headers) as resp:
            if resp.status_code >= 400:
                err_bytes = await resp.aread()
                raise LLMHTTPError(
                    resp.status_code,
                    f"HTTP {resp.status_code} de Anthropic: {err_bytes.decode('utf-8', 'replace')}",
                )
            notes = server_context_notes(resp.headers)
            if notes:
                yield {"type": "_server_context_notes", "notes": notes}

            async for raw_line in resp.aiter_lines():
                if abort_ev.is_set():
                    break
                if not raw_line or not raw_line.startswith("data:"):
                    continue
                data_part = raw_line[5:].strip()
                if not data_part or data_part == "[DONE]":
                    continue
                try:
                    ev = json.loads(data_part)
                except json.JSONDecodeError:
                    continue

                ev_type = ev.get("type")
                if ev_type == "message_start":
                    u = (ev.get("message") or {}).get("usage") or {}
                    usage_prompt = int(u.get("input_tokens") or usage_prompt or 0)
                    usage_cached = int(u.get("cache_read_input_tokens") or usage_cached or 0)
                elif ev_type == "message_delta":
                    u = ev.get("usage") or {}
                    usage_output = int(u.get("output_tokens") or usage_output or 0)
                elif ev_type == "content_block_start":
                    idx = int(ev.get("index") or 0)
                    cb = ev.get("content_block") or {}
                    if cb.get("type") == "tool_use":
                        init_inp = cb.get("input")
                        arg_str = json.dumps(init_inp, ensure_ascii=False) if isinstance(init_inp, dict) and init_inp else ""
                        tool_acc[idx] = {
                            "id": str(cb.get("id") or f"toolu_{idx}"),
                            "type": "function",
                            "function": {
                                "name": str(cb.get("name") or ""),
                                "arguments": arg_str,
                            },
                        }
                elif ev_type == "content_block_delta":
                    idx = int(ev.get("index") or 0)
                    delta = ev.get("delta") or {}
                    dtype = delta.get("type")
                    if dtype == "thinking_delta":
                        r_piece = delta.get("thinking") or ""
                        if r_piece:
                            now = time.perf_counter()
                            if first_tok_at is None:
                                first_tok_at = now
                            chunk_count += 1
                            reasoning_parts.append(r_piece)
                            yield {"type": "thinking_delta", "delta": r_piece}
                    elif dtype == "text_delta":
                        c_piece = delta.get("text") or ""
                        if c_piece:
                            now = time.perf_counter()
                            if first_tok_at is None:
                                first_tok_at = now
                            chunk_count += 1
                            content_parts.append(c_piece)
                            yield {"type": "text_delta", "delta": c_piece}
                    elif dtype == "input_json_delta":
                        part = str(delta.get("partial_json") or "")
                        if idx in tool_acc:
                            tool_acc[idx]["function"]["arguments"] += part

                    if dtype in ("thinking_delta", "text_delta") and self._on_progress:
                        now = time.perf_counter()
                        elapsed = max(0.05, now - (first_tok_at or t0))
                        live_tps = (usage_output or chunk_count) / elapsed
                        ttft_ms = ((first_tok_at - t0) * 1000.0) if first_tok_at else None
                        self._on_progress(live_tps, ttft_ms)

        elapsed = max(0.05, time.perf_counter() - (first_tok_at or t0))
        final_out = usage_output or chunk_count
        final_tps = final_out / elapsed if final_out > 0 else 0.0
        ttft_ms = ((first_tok_at - t0) * 1000.0) if first_tok_at else 0.0
        if self._on_complete:
            self._on_complete(usage_prompt, final_out, final_tps, ttft_ms)

        assembled_tools = []
        for k in sorted(tool_acc.keys()):
            tc = tool_acc[k]
            if not tc["function"]["arguments"]:
                tc["function"]["arguments"] = "{}"
            if tc["function"]["name"]:
                assembled_tools.append(tc)

        yield {
            "type": "_step_complete",
            "content": "".join(content_parts),
            "reasoning": "".join(reasoning_parts),
            "tool_calls": assembled_tools,
            "prompt_tokens": usage_prompt,
            "output_tokens": final_out,
            "cache_read_tokens": usage_cached,
            "ttft_ms": ttft_ms,
            "decode_tps": final_tps,
        }

    async def _stream_completion(
        self,
        client: httpx.AsyncClient,
        endpoint: EndpointInfo,
        payload: dict[str, Any],
        abort_ev: asyncio.Event,
    ) -> AsyncIterator[dict[str, Any]]:
        headers = {"Content-Type": "application/json", **(endpoint.extra_headers or {})}
        if endpoint.api_key:
            headers["Authorization"] = f"Bearer {endpoint.api_key}"

        base = endpoint.base_url.rstrip("/")
        url = (
            base
            if base.endswith("/chat/completions")
            else (f"{base}/chat/completions" if (base.endswith("/v1") or base.endswith("/openai") or base.endswith("/inference")) else f"{base}/v1/chat/completions")
        )

        t0 = time.perf_counter()
        first_tok_at: Optional[float] = None
        content_parts: list[str] = []
        reasoning_parts: list[str] = []
        tool_acc: dict[int, dict[str, Any]] = {}
        usage_prompt = 0
        usage_output = 0
        usage_cached = 0
        chunk_count = 0

        async with client.stream("POST", url, json=payload, headers=headers) as resp:
            if resp.status_code >= 400:
                err_bytes = await resp.aread()
                raise LLMHTTPError(
                    resp.status_code,
                    f"HTTP {resp.status_code} del modelo: {err_bytes.decode('utf-8', 'replace')}",
                )
            notes = server_context_notes(resp.headers)
            if notes:
                yield {"type": "_server_context_notes", "notes": notes}

            ctype = resp.headers.get("content-type", "").lower()
            if "text/event-stream" not in ctype:
                raw_json = json.loads((await resp.aread()).decode("utf-8", "replace"))
                msg = ((raw_json.get("choices") or [{}])[0]).get("message") or {}
                txt = msg.get("content") or ""
                rtxt = msg.get("reasoning_content") or ""
                u = raw_json.get("usage") or {}
                if rtxt:
                    yield {"type": "thinking_delta", "delta": rtxt}
                if txt:
                    yield {"type": "text_delta", "delta": txt}
                yield {
                    "type": "_step_complete",
                    "content": txt,
                    "reasoning": rtxt,
                    "tool_calls": msg.get("tool_calls") or [],
                    "prompt_tokens": int(u.get("prompt_tokens") or 0),
                    "output_tokens": int(u.get("completion_tokens") or 0),
                    "cache_read_tokens": _cached_prompt_tokens(u),
                    "ttft_ms": (time.perf_counter() - t0) * 1000.0,
                    "decode_tps": 0.0,
                }
                return

            async for raw_line in resp.aiter_lines():
                if abort_ev.is_set():
                    break
                if not raw_line or not raw_line.startswith("data:"):
                    continue
                data_part = raw_line[5:].strip()
                if data_part == "[DONE]":
                    break
                try:
                    parsed = json.loads(data_part)
                except json.JSONDecodeError:
                    continue

                if isinstance(parsed.get("usage"), dict):
                    u = parsed["usage"]
                    usage_prompt = int(u.get("prompt_tokens") or usage_prompt or 0)
                    usage_output = int(u.get("completion_tokens") or usage_output or 0)
                    usage_cached = _cached_prompt_tokens(u) or usage_cached

                choices = parsed.get("choices") or []
                if not choices:
                    continue
                delta = choices[0].get("delta") or {}

                r_piece = delta.get("reasoning_content") or ""
                if r_piece:
                    now = time.perf_counter()
                    if first_tok_at is None:
                        first_tok_at = now
                    chunk_count += 1
                    reasoning_parts.append(r_piece)
                    yield {"type": "thinking_delta", "delta": r_piece}

                c_piece = delta.get("content") or ""
                if c_piece:
                    now = time.perf_counter()
                    if first_tok_at is None:
                        first_tok_at = now
                    chunk_count += 1
                    content_parts.append(c_piece)
                    yield {"type": "text_delta", "delta": c_piece}

                if r_piece or c_piece:
                    now = time.perf_counter()
                    elapsed = max(0.05, now - (first_tok_at or t0))
                    live_tps = (usage_output or chunk_count) / elapsed
                    ttft_ms = ((first_tok_at - t0) * 1000.0) if first_tok_at else None
                    if self._on_progress:
                        self._on_progress(live_tps, ttft_ms)

                tc_deltas = delta.get("tool_calls") or []
                if isinstance(tc_deltas, list):
                    for tc in tc_deltas:
                        if not isinstance(tc, dict):
                            continue
                        idx = int(tc.get("index") if tc.get("index") is not None else len(tool_acc))
                        entry = tool_acc.setdefault(
                            idx,
                            {
                                "id": tc.get("id") or f"call_{idx}_{int(time.time()*1000)}",
                                "type": "function",
                                "function": {"name": "", "arguments": ""},
                            },
                        )
                        if tc.get("id"):
                            entry["id"] = tc["id"]
                        fn = tc.get("function") or {}
                        if fn.get("name"):
                            entry["function"]["name"] += str(fn["name"])
                        if fn.get("arguments"):
                            entry["function"]["arguments"] += str(fn["arguments"])

        elapsed = max(0.05, time.perf_counter() - (first_tok_at or t0))
        final_out = usage_output or chunk_count
        final_tps = final_out / elapsed if final_out > 0 else 0.0
        ttft_ms = ((first_tok_at - t0) * 1000.0) if first_tok_at else 0.0
        if self._on_complete:
            self._on_complete(usage_prompt, final_out, final_tps, ttft_ms)

        assembled_tools = [tool_acc[k] for k in sorted(tool_acc.keys()) if tool_acc[k]["function"]["name"]]
        yield {
            "type": "_step_complete",
            "content": "".join(content_parts),
            "reasoning": "".join(reasoning_parts),
            "tool_calls": assembled_tools,
            "prompt_tokens": usage_prompt,
            "output_tokens": final_out,
            "cache_read_tokens": usage_cached,
            "ttft_ms": ttft_ms,
            "decode_tps": final_tps,
        }

    async def run_turn(
        self,
        session_id: str,
        user_message: str,
        endpoint_info: EndpointInfo,
        workspace_override: Optional[str] = None,
        images: Optional[list[dict[str, str]]] = None,
        permission_callback: Optional[Callable[[dict[str, Any]], Awaitable[tuple[PermissionDecision, str]]]] = None,
    ) -> AsyncIterator[dict[str, Any]]:
        """One turn of *session_id*: its events, ending in `done` (or an `error` if refused before the model).

        One turn at a time per session: while one runs (`is_running`) another only yields an `error` and leaves the
        history untouched (`TURN_IN_PROGRESS`). The claim is released however the turn ends (finished, failed,
        aborted, closed early).

        A turn that arrives while the conversation is being compacted (`compact_session`) waits for it: it yields
        `compaction_wait` (with `COMPACTION_WAIT`) and starts once the compaction ends, done or not, with the
        conversation as the compaction left it. Only one turn waits: another one meanwhile is refused as above. The
        wait lasts at most `COMPACT_WAIT_S`; past it the turn is refused with `COMPACTION_IN_PROGRESS`, and «stop»
        (`abort`) during it refuses it with `STOPPED_BY_USER` (the compaction goes on), both with the history
        untouched."""
        claimed, waiter, refusal = self._claim_or_wait(session_id)
        if waiter is not None:
            try:
                yield {"type": "compaction_wait", "message": COMPACTION_WAIT}
                await self._wait_for_compaction(waiter)
                claimed = self._settle_waiter(session_id, waiter, waited=True)
            finally:
                # Closed or cancelled while it waited: it won't run, and doesn't keep the conversation.
                self._settle_waiter(session_id, waiter, waited=False)
            if not claimed:
                refusal = STOPPED_BY_USER if waiter.stopped else COMPACTION_IN_PROGRESS
        if not claimed:
            yield {"type": "error", "error": refusal}
            return
        # From here «stop» (or deleting the chat) stops the turn, also while it is being prepared.
        abort_ev = self._abort_events[session_id] = asyncio.Event()
        try:
            async for ev in self._compact_before_turn(session_id, endpoint_info, abort_ev):
                yield ev
            turn = self._run_turn(
                session_id, user_message, endpoint_info, workspace_override, images, permission_callback, abort_ev
            )
            try:
                async for ev in turn:
                    yield ev
            finally:
                await turn.aclose()  # closed early by the caller: the turn's own cleanup runs now
        finally:
            if self._abort_events.get(session_id) is abort_ev:
                self._abort_events.pop(session_id, None)
            self._release_turn(session_id)

    async def _run_turn(
        self,
        session_id: str,
        user_message: str,
        endpoint_info: EndpointInfo,
        workspace_override: Optional[str],
        images: Optional[list[dict[str, str]]],
        permission_callback: Optional[Callable[[dict[str, Any]], Awaitable[tuple[PermissionDecision, str]]]],
        abort_ev: asyncio.Event,
    ) -> AsyncIterator[dict[str, Any]]:
        session = self.sessions.get_session(session_id)
        if session is None and abort_ev.is_set():  # deleted while it was being prepared
            yield {"type": "error", "error": STOPPED_BY_USER}
            return
        if session is None:
            raise ValueError(f"Sesión no encontrada: {session_id}")

        ep = self.resolve_endpoint(endpoint_info)
        if not ep.ready or not ep.base_url:
            yield self._reject_turn(
                session,
                user_message,
                images,
                ep.reason or "No hay servidor LLM activo ni endpoint personalizado configurado.",
            )
            return

        cfg = self.get_config()
        ep = self.session_endpoint(ep, cfg, session)
        ep = self.with_session_model(ep, session)
        ws = self.turn_folder(session, cfg, workspace_override)
        nda, reaches_nda, doubtful = await self._nda_reach(session, session_id, ws, cfg)
        refusal = await self._nda_model_refusal(nda, ws, endpoint_info, session.chosen_model)
        if refusal:
            yield self._reject_turn(session, user_message, images, refusal)
            return
        if nda:
            private = await self.private_endpoint(ep)
            if private is None:
                yield self._reject_turn(session, user_message, images, ROUTER_WITHOUT_NDA_KEY)
                return
            ep = private
        if cfg.ck_confidential or session.confidential:
            await verify_remote_router(ep)  # an OmniLLm router on another machine: is this an NDA key?
        # Verified confidential: NDA material may go to this model (and to a `CK_CONFIDENTIAL` engine).
        verified = is_verified_confidential_session(cfg.ck_confidential, ep)
        if verified:
            session.confidential = True  # from the first turn: whatever its tools read counts, not only the engine's notes
        elif session.confidential or cfg.ck_confidential:
            # Sticky: NDA material is in this history; switching providers must not send it to the cloud.
            refusal = confidential_session_refusal(ep.provider_name, holds=session.confidential)
            yield self._reject_turn(session, user_message, images, refusal)
            return
        # Sticky, and saved with the request, before anything is read: the next turn may reach other folders or projects,
        # or none, but this history goes with it.
        session.nda_history = session.nda_history or reaches_nda
        session.nda_unchecked = doubtful
        # Whatever the reason, a turn with NDA material asks before anything may leave.
        asks = verified or bool(nda)
        ck_prefix = mcp_tool_prefix(cfg.ck_server_name or "context-kernel")
        project = await self.session_project(session_id, ws)
        strict_on = self.strict_mode_for(session, Path(ws).expanduser(), cfg)
        # The mode the router injects with: «Estricto» adds the requirements and the technical profile.
        ep = with_project_header(ep, project, "estricto" if strict_on else "ligero")
        # The router adds this project's context itself (the team's single context): the strict mode doesn't too.
        server_context = project if project and await router_injects_context(ep, project) else ""
        ws_path = Path(ws).expanduser()
        if not session.workspace:
            session.workspace = str(ws_path)
        if session.title == "Nueva sesión" and user_message.strip():
            session.title = user_message.strip().splitlines()[0][:56]
        session.model = ep.model or session.model

        user_rec: dict[str, Any] = stamp_message({"role": "user", "content": user_message})
        if images:
            user_rec["images"] = images
        session.messages.append(user_rec)
        self.sessions.save_session(session)

        strict: Optional[StrictHarness] = None

        def save() -> None:
            if strict is not None:
                st = strict.state_for(session_id)
                if st is not None:
                    session.governance = {
                        "phase": st.phase,
                        "plan_summary": st.plan_summary or "",
                        "scope_files": list(st.scope_files),
                        "citations": list(st.citations),
                        "verified_passed": bool(st.verified_passed),
                        "registered_notes": list(st.registered_notes),
                    }
            self.sessions.save_session(session)

        def absorb(text: str, *, from_ck: bool, server_confidential: bool = False) -> None:
            """Mark the session confidential (sticky) when NDA material or a `[confidencial]` refusal enters it."""
            if session.confidential:
                return
            if has_confidential_mark(text) or (from_ck and (cfg.ck_confidential or server_confidential)):
                session.confidential = True

        def injected(texts: list[str], *, from_ck: bool, at: Optional[float] = None) -> list[dict[str, Any]]:
            for t in texts:
                absorb(t, from_ck=from_ck)
            return [stamp_message(m, at) for m in strict.render_injected(texts)]  # type: ignore[union-attr]

        # Light mode's `[confidencial]` lock: set by a Context Kernel result carrying the mark, for this turn only.
        light_lock: Optional[str] = None

        def engine_withheld(name: str) -> bool:
            """An NDA chat's text isn't searched in the normal engine, as OmniLLm's router doesn't (`sin-motor-local`)."""
            if not nda or verified or not name.startswith(ck_prefix):
                return False
            target = self.mcp.resolve_tool_target(name)
            return target is None or not self.mcp.server_is_confidential(target[0])

        async def call_mcp(name: str, args: dict[str, Any]) -> tuple[bool, str]:
            if engine_withheld(name):  # also the strict mode's own calls
                return False, ENGINE_WITHHELD
            # A server started as a confidential engine (`CK_CONFIDENTIAL` in its env) serves NDA projects: only a
            # verified confidential session may call it, whatever the engine's own client allowlist says.
            target = self.mcp.resolve_tool_target(name)
            if target is not None and not verified and self.mcp.server_is_confidential(target[0]):
                return False, mcp_confidential_refusal(target[0])
            return await self.mcp.call_tool(name, args)

        tools, mcp_warnings = await self.collect_tools()
        tools = self.extension_tools(session, ws_path, tools)
        # Without the strict mode's tools: each step adds the ones its turn offers then (`turn_tool_schemas`).
        base_tools = tools
        turn_mode: Optional[str] = None
        if strict_on:
            strict = self.strict_for(cfg, ep)
            tool_names = {str((t.get("function") or {}).get("name") or "") for t in tools if isinstance(t, dict)}
            if strict.cfg.require_context and strict.cfg.context_tool not in tool_names:
                error = (
                    "El modo estricto necesita el motor de Context Kernel: añade el servidor MCP "
                    f"«{strict.cfg.context_server}» en la configuración MCP, desactiva el modo estricto o usa el "
                    "ciclo estricto sin motor (strict_require_context)."
                )
                # The request is already in the history: the reason follows it, as for the refusals above.
                session.messages.append(stamp_message({"role": "assistant", "content": error, "error": True}))
                self.sessions.save_session(session)
                yield {"type": "error", "error": error}
                return
            turn_mode = self.strict_turn_mode_for(session, ws_path, user_message)
            # The system prompt lists the phase tools every turn has; `start_change` comes and goes with the turn.
            tools = [*tools, *strict.tool_schemas()]
        trust_info = self.get_workspace_trust(str(ws_path))
        skills_catalog = (
            self.skills.render_catalog(ws_path, include_workspace=bool(trust_info["trusted"]))
            if cfg.enable_skills
            else ""
        )
        if trust_info["requires_confirmation"]:
            yield {"type": "workspace_trust_required", **trust_info}

        system_prompt = self.prompts.render_system_prompt(
            workspace=str(ws_path),
            tools_summary=describe_tools(tools),
            extra_note=cfg.extra_system_note,
            skills_catalog=skills_catalog,
            include_project_instructions=bool(trust_info["trusted"]),
        )
        ext_text = self.extension_prompt(session, ws_path)
        if ext_text:
            system_prompt = f"{system_prompt}\n\n{ext_text}"
        strict_text = ""
        if strict is not None:
            strict_text = strict.system_prompt(session_id, str(ws_path), turn_mode=turn_mode)
            if strict_text:
                system_prompt = f"{system_prompt}\n\n{strict_text}"
            check_command, before_verification = self.strict_check_hooks(session, ws_path)
            start = await strict.begin_turn(
                session_id,
                str(ws_path),
                user_message,
                call_mcp,
                server_context=server_context,
                protected_paths=self.strict_protected_paths(session, ws_path),
                turn_mode=turn_mode,
                check_command=check_command,
                before_verification=before_verification,
                # A handoff sets the phase, the scope and a user message: like AGENTS.md, only from a trusted folder.
                handoff=bool(trust_info["trusted"]) and self.strict_handoff_for(session, ws_path),
                # The profile's checks are commands of the repository: from a trusted folder, or wrapped by a product.
                run_profile_checks=bool(trust_info["trusted"]) or check_command is not None,
            )
            # The context precedes the user's request, as reference material: the request stays last.
            at = len(session.messages) - 1
            # Stamped with the request's time: they sit before it in the history.
            session.messages[at:at] = injected(start.injected, from_ck=True, at=user_rec["timestamp"])
            save()
            for ev in start.events:
                yield ev
        yield {
            "type": "system_prompt",
            "content": system_prompt,
            "tool_count": len(tools),
            "warnings": mcp_warnings,
            "workspace": str(ws_path),
        }

        total_prompt = 0
        total_output = 0
        total_cached = 0
        last_prompt_tokens = 0
        last_ttft = 0.0
        last_tps = 0.0
        multimodal_supported = True

        stream_timeout = httpx.Timeout(connect=10.0, read=300.0, write=30.0, pool=10.0)
        offered_tools = {
            str((t.get("function") or {}).get("name") or "")
            for t in tools
            if isinstance(t, dict)
        }
        try:
            async with httpx.AsyncClient(timeout=stream_timeout, trust_env=uses_env_proxy(ep)) as client:
                for step in range(1, cfg.max_steps + 1):
                    if abort_ev.is_set():
                        yield {"type": "error", "error": "Ejecución detenida por el usuario."}
                        break

                    if strict is not None:
                        action, notice = strict.before_step(session_id, step, last_prompt_tokens)
                        if action == "stop":
                            yield {"type": "error", "error": "Presupuesto del modo estricto agotado en este turno."}
                            break
                        if notice:
                            session.messages.extend(injected([notice], from_ck=False))
                            save()
                            yield {"type": "info", "message": notice}

                    yield {"type": "step_start", "step": step, "max_steps": cfg.max_steps}

                    step_tools = tools
                    if strict is not None:
                        # The phase tools the turn offers now (`start_change` only while a query may become a change).
                        step_tools = [*base_tools, *strict.turn_tool_schemas(session_id)]
                        offered_tools = {
                            str((t.get("function") or {}).get("name") or "") for t in step_tools if isinstance(t, dict)
                        }

                    step_res: dict[str, Any] = {}
                    for attempt in range(2):
                        include_user_imgs = multimodal_supported
                        include_tool_imgs = multimodal_supported and cfg.browser_send_images_to_llm
                        if ep.api_format == "anthropic":
                            api_msgs, used_images = self._sanitize_history_for_anthropic(
                                session.messages,
                                include_user_images=include_user_imgs,
                                include_tool_images=include_tool_imgs,
                            )
                            stream_iter = self._stream_anthropic_completion(
                                client, ep, system_prompt, api_msgs, step_tools, cfg, abort_ev
                            )
                        else:
                            model_low = (ep.model or "").lower()
                            include_reasoning = (
                                ep.engine in ("strata", "basalt")
                                or "qwen4" in model_low
                                or "deepseek" in model_low
                                or "kimi" in model_low
                            )
                            sanitized, used_images = self._sanitize_history_for_api(
                                session.messages,
                                include_user_images=include_user_imgs,
                                include_tool_images=include_tool_imgs,
                                include_reasoning=include_reasoning,
                            )
                            api_messages = [
                                {"role": "system", "content": system_prompt},
                                *sanitized,
                            ]
                            payload: dict[str, Any] = {
                                "model": ep.model,
                                "messages": api_messages,
                                "stream": True,
                                "stream_options": {"include_usage": True},
                                "temperature": cfg.temperature,
                                "max_tokens": cfg.max_tokens,
                            }
                            if cfg.reasoning_effort and cfg.reasoning_effort != "auto":
                                effort = (
                                    "none"
                                    if cfg.reasoning_effort == "off" and ep.engine not in ("strata", "basalt")
                                    else cfg.reasoning_effort
                                )
                                payload["reasoning_effort"] = effort
                            if step_tools:
                                payload["tools"] = step_tools
                                payload["tool_choice"] = "auto"
                            stream_iter = self._stream_completion(client, ep, payload, abort_ev)

                        try:
                            async for ev in stream_iter:
                                if ev.get("type") == "_step_complete":
                                    step_res = ev
                                    if strict is not None and server_context and engine_withheld(strict.cfg.context_tool):
                                        # The router had no engine for NDA text either: nothing to cite in the plan.
                                        strict.server_context_missing(session_id, ENGINE_WITHHELD)
                                elif ev.get("type") == "_server_context_notes":
                                    # The notes OmniLLm's router injected: citable in the strict plan.
                                    if strict is not None and server_context:
                                        strict.add_server_notes(session_id, ev.get("notes") or [])
                                else:
                                    yield ev
                            break
                        except LLMHTTPError as exc:
                            if attempt == 0 and used_images and exc.status_code in (400, 415, 422):
                                multimodal_supported = False
                                yield {
                                    "type": "info",
                                    "message": "El modelo actual no aceptó imágenes; continuando en modo solo texto.",
                                }
                                continue
                            raise

                    last_prompt_tokens = int(step_res.get("prompt_tokens") or last_prompt_tokens)
                    total_prompt += int(step_res.get("prompt_tokens") or 0)
                    total_output += int(step_res.get("output_tokens") or 0)
                    total_cached += int(step_res.get("cache_read_tokens") or 0)
                    last_ttft = float(step_res.get("ttft_ms") or last_ttft)
                    last_tps = float(step_res.get("decode_tps") or last_tps)

                    yield {
                        "type": "usage",
                        "prompt_tokens": total_prompt,
                        "output_tokens": total_output,
                        "cache_read_tokens": total_cached,
                        "ttft_ms": round(last_ttft, 1),
                        "decode_tps": round(last_tps, 2),
                    }

                    assistant_msg: dict[str, Any] = stamp_message({
                        "role": "assistant",
                        "content": step_res.get("content") or "",
                    })
                    if step_res.get("reasoning"):
                        assistant_msg["reasoning"] = step_res["reasoning"]
                    tool_calls = step_res.get("tool_calls") or []
                    if tool_calls:
                        assistant_msg["tool_calls"] = tool_calls

                    session.messages.append(assistant_msg)
                    save()

                    if abort_ev.is_set():
                        yield {"type": "error", "error": "Ejecución detenida por el usuario."}
                        break

                    if not tool_calls:
                        # The stop gate keeps an unfinished change open a bounded number of times (and, after
                        # `ask_user`, asks once for an answer that puts the question to the person).
                        answer = str(assistant_msg.get("content") or "")
                        waiting_before = self._awaiting_user(strict, session_id)
                        steer = strict.on_stop(session_id, answer=answer) if strict is not None else None
                        if strict is not None and waiting_before is None and self._awaiting_user(strict, session_id):
                            # The answer asked the person something (`ask_user` without the tool): the UI learns that
                            # the turn now waits for her answer.
                            yield strict.state_event(session_id)
                        if steer:
                            session.messages.extend(injected([steer], from_ck=False))
                            save()
                            yield {"type": "info", "message": steer}
                            continue
                        unasked = strict.unasked_question(session_id, answer) if strict is not None else None
                        if unasked:
                            # The turn waits for the person's answer: the question it waits for must reach her.
                            added = f"\n\n{unasked}" if answer.strip() else unasked
                            assistant_msg["content"] = answer + added
                            save()
                            yield {"type": "text_delta", "delta": added}
                        break

                    for tc in tool_calls:
                        tc_id = str(tc.get("id") or "")
                        fn = tc.get("function") or {}
                        fn_name = str(fn.get("name") or "")
                        raw_args = fn.get("arguments") or "{}"
                        args_parse_error: Optional[str] = None
                        try:
                            parsed_args = json.loads(raw_args) if isinstance(raw_args, str) else (raw_args or {})
                            if not isinstance(parsed_args, dict):
                                args_parse_error = (
                                    f"Los argumentos JSON para `{fn_name}` deben ser un objeto JSON válido "
                                    f"(recibido: {type(parsed_args).__name__}). No se ejecutó la herramienta."
                                )
                                parsed_args = {}
                        except json.JSONDecodeError as exc:
                            raw_len = len(raw_args) if isinstance(raw_args, str) else 0
                            args_parse_error = (
                                f"Error al parsear argumentos JSON de `{fn_name}` ({raw_len} chars, {exc.msg}). "
                                "Probablemente la salida se truncó o contenía JSON inválido. "
                                "No se ejecutó la herramienta: divide el contenido en archivos más pequeños "
                                "y modulares o verifica el escapado JSON antes de reintentar."
                            )
                            parsed_args = {}

                        strict_denial: Optional[str] = None
                        # An extension's own tool: the product's trusted code, outside the gate and the approvals.
                        ext_owner = self.extension_for(fn_name) if fn_name in offered_tools else None
                        if args_parse_error is None:
                            if strict is not None and fn_name in offered_tools and ext_owner is None:
                                # In a thread: the profile's patterns run in a process it waits for.
                                parsed_args, strict_denial = await asyncio.to_thread(
                                    strict.prepare_call, session_id, fn_name, parsed_args, tc_id
                                )
                            elif strict is not None and ext_owner is not None:
                                # Outside the gate, but not once the agent asked the person (`ask_user`).
                                strict_denial = strict.extension_call_denial(session_id, fn_name, tc_id)
                            elif strict is None and light_lock is not None:
                                # Light mode after `[confidencial]`: only read-only engine tools until the next turn.
                                strict_denial = confidential_lock_denial(fn_name, ck_prefix, light_lock)

                        yield {
                            "type": "tool_call",
                            "id": tc_id,
                            "name": fn_name,
                            "arguments": parsed_args,
                        }

                        live_cfg = self.get_config()
                        if args_parse_error is not None:
                            tool_images = []
                            screenshot_url = ""
                            ok = False
                            output = args_parse_error
                        elif fn_name not in offered_tools:
                            tool_images = []
                            screenshot_url = ""
                            ok = False
                            output = f"Herramienta no disponible en este turno: {fn_name}"
                        elif strict_denial is not None:
                            tool_images = []
                            screenshot_url = ""
                            ok = False
                            output = strict_denial
                        elif engine_withheld(fn_name):  # before asking the person for something that won't run
                            tool_images = []
                            screenshot_url = ""
                            ok = False
                            output = ENGINE_WITHHELD
                        elif strict is not None and strict.is_phase_tool(fn_name):
                            tool_images = []
                            screenshot_url = ""
                            ok, output = await strict.execute_phase_tool(
                                session_id, fn_name, parsed_args, tc_id, abort_ev
                            )
                        elif ext_owner is not None:
                            tool_images = []
                            screenshot_url = ""
                            ok, output = await self._run_extension_tool(
                                ext_owner, session, fn_name, parsed_args, ws_path, abort_ev
                            )
                            if strict is not None:
                                strict.extension_ran(session_id, ext_owner.tool_writes(fn_name))
                            save()
                        else:
                            mcp_target = self.mcp.resolve_tool_target(fn_name)
                            browser_cur_origin = self.browser.get_session_origin(session_id) if fn_name == "browser" else ""
                            skill_scope_hint = ""
                            if fn_name == "skill":
                                sk_act = str(parsed_args.get("action") or "").strip().lower()
                                sk_name = str(parsed_args.get("name") or "").strip()
                                if sk_act in ("update", "delete") and not parsed_args.get("scope") and sk_name:
                                    try:
                                        existing_sk = self.skills.get_skill(
                                            sk_name,
                                            workspace=ws_path,
                                            include_workspace=bool(trust_info["trusted"]),
                                        )
                                        if existing_sk is not None:
                                            skill_scope_hint = existing_sk.scope
                                    except Exception:
                                        pass
                            risk, scope_key, summary = classify_tool_action(
                                fn_name,
                                parsed_args,
                                mcp_target=mcp_target,
                                browser_current_origin=browser_cur_origin,
                                skill_scope_hint=skill_scope_hint,
                            )
                            unread_external_origin = ""
                            if (
                                fn_name == "browser"
                                and risk == "browser_read"
                                and browser_cur_origin
                                and not self.browser.has_session_opened_origin(session_id, browser_cur_origin)
                            ):
                                unread_external_origin = browser_cur_origin
                                risk = "browser_interact"
                                scope_key = f"browser:read_unopened:{browser_cur_origin}"
                                summary = f"Navegador: primera lectura de página externa no abierta en esta sesión ({browser_cur_origin})"
                            # An extra folder added while the turn runs counts from the next one, which checks if it is NDA.
                            allowed_paths = [p for p in live_cfg.allowed_paths if p in cfg.allowed_paths]
                            guarded = (
                                guarded_access(Path(ws), fn_name, parsed_args, allowed_paths)
                                if fn_name in CORE_TOOL_NAMES and fn_name != "bash"
                                else ""
                            )
                            if guarded:  # asked every time, also a read in «Laxo», whatever was allowed before
                                risk = "execute" if risk == "read" else risk
                                scope_key, summary = GUARDED_SCOPE, f"{summary} ({guarded})"
                            if asks and fn_name == "bash":
                                scope_key = f"tool:bash:{str(parsed_args.get('command') or '').strip()}"
                            allowed = True
                            deny_reason = ""
                            # A chat with NDA material: whatever may leave this machine (a site, an MCP server that isn't a
                            # confidential engine) is asked every time. The approval of a site says nothing of the NDA
                            # text that the next address or query carries.
                            leaves = asks and live_cfg.permission_mode != "allow_all" and (
                                (fn_name == "browser" and risk in ("browser_interact", "execute"))
                                or (risk == "mcp" and not (mcp_target and self.mcp.server_is_confidential(mcp_target[0])))
                            )
                            needs_perm = leaves or self.permissions.needs_confirmation(
                                live_cfg.permission_mode, session_id, risk, scope_key
                            )
                            if needs_perm and not leaves and live_cfg.permission_mode != "strict":
                                if (
                                    fn_name in ("bash", "write", "edit")
                                    and not guarded
                                    and not (asks and fn_name == "bash")
                                    and live_cfg.tool_approvals.get(fn_name) == "allow"
                                ):
                                    needs_perm = False
                                elif risk == "mcp":
                                    server_scope = f"mcp:{mcp_target[0]}" if mcp_target is not None else ""
                                    session_allows = self.permissions.get_session_allows(session_id)
                                    if (
                                        live_cfg.tool_approvals.get(fn_name) == "allow"
                                        or live_cfg.tool_approvals.get(scope_key) == "allow"
                                        or (server_scope and live_cfg.tool_approvals.get(server_scope) == "allow")
                                        or (server_scope and server_scope in session_allows)
                                    ):
                                        needs_perm = False

                            if needs_perm:
                                if permission_callback is not None:
                                    req_payload = {
                                        "request_id": f"cli_{tc_id or step}",
                                        "session_id": session_id,
                                        "tool_name": fn_name,
                                        "arguments": parsed_args,
                                        "risk": risk,
                                        "scope_key": scope_key,
                                        "summary": summary,
                                    }
                                    decision, deny_reason = await permission_callback(req_payload)
                                    if decision == "allow_session":
                                        self.permissions.grant_session_allow(session_id, scope_key)
                                    allowed = decision in ("allow_once", "allow_session")
                                else:
                                    req_info, fut = self.permissions.create_request(
                                        session_id=session_id,
                                        tool_name=fn_name,
                                        arguments=parsed_args,
                                        risk=risk,
                                        scope_key=scope_key,
                                        summary=summary,
                                    )
                                    every_time = leaves or scope_key in NEVER_SESSION_ALLOW_SCOPES
                                    yield {"type": "permission_request", **req_info, "every_time": every_time}
                                    yield {
                                        "type": "approval_required",
                                        "approval_id": req_info["request_id"],
                                        "session_id": session_id,
                                        "tool": fn_name,
                                        "arguments": parsed_args,
                                        "risk": risk,
                                        "summary": summary,
                                    }
                                    abort_task = asyncio.create_task(abort_ev.wait())
                                    done_tasks, pending_tasks = await asyncio.wait(
                                        {fut, abort_task},
                                        timeout=self.approval_timeout_s,
                                        return_when=asyncio.FIRST_COMPLETED,
                                    )
                                    timed_out = not done_tasks
                                    for pt in pending_tasks:
                                        pt.cancel()
                                    if timed_out:
                                        self.permissions.resolve(
                                            req_info["request_id"],
                                            "deny",
                                            "Tiempo de espera de aprobación agotado.",
                                        )
                                        decision, deny_reason = "deny", "Tiempo de espera de aprobación agotado."
                                    elif abort_ev.is_set() and fut not in done_tasks:
                                        self.permissions.cancel_session(session_id)
                                        decision, deny_reason = "deny", "Ejecución detenida por el usuario."
                                    else:
                                        decision, deny_reason = fut.result()
                                    yield {
                                        "type": "permission_resolved",
                                        "request_id": req_info["request_id"],
                                        "decision": decision,
                                        "reason": deny_reason,
                                        "scope_key": scope_key,
                                    }
                                    allowed = decision in ("allow_once", "allow_session")

                            tool_images = []
                            screenshot_url = ""

                            if not allowed:
                                ok = False
                                output = f"Acción denegada por el usuario{f': {deny_reason}' if deny_reason else '.'}"
                            elif fn_name in CORE_TOOL_NAMES:
                                ok, output = await execute_core_tool(
                                    ws_path,
                                    fn_name,
                                    parsed_args,
                                    allowed_paths=allowed_paths,
                                    stopped=abort_ev.is_set,
                                    leftovers=self._leftovers,
                                )
                            elif fn_name == "skill":
                                ok, output = await execute_skill_tool(
                                    self.skills,
                                    ws_path,
                                    parsed_args,
                                    include_workspace=bool(trust_info["trusted"]),
                                    agent_created=True,
                                )
                                if ok and str(parsed_args.get("action") or "").lower() in ("create", "update", "delete"):
                                    system_prompt = self.prompts.render_system_prompt(
                                        workspace=str(ws_path),
                                        tools_summary=describe_tools(tools),
                                        extra_note=live_cfg.extra_system_note,
                                        skills_catalog=(
                                            self.skills.render_catalog(
                                                ws_path,
                                                include_workspace=bool(trust_info["trusted"]),
                                            )
                                            if live_cfg.enable_skills
                                            else ""
                                        ),
                                        include_project_instructions=bool(trust_info["trusted"]),
                                    )
                                    if ext_text:
                                        system_prompt = f"{system_prompt}\n\n{ext_text}"
                                    if strict is not None and strict_text:
                                        system_prompt = f"{system_prompt}\n\n{strict_text}"
                            elif fn_name == "browser":
                                if unread_external_origin:
                                    self.browser.record_session_opened_origin(session_id, unread_external_origin)
                                bres = await self.browser.execute_action(
                                    parsed_args,
                                    headless_default=live_cfg.browser_headless,
                                    custom_binary=live_cfg.browser_executable,
                                    session_id=session_id,
                                    allow_private_network=live_cfg.browser_allow_private_network,
                                    approved_origin=browser_cur_origin,
                                )
                                ok, output = bres.ok, bres.output
                                screenshot_url = bres.screenshot_url
                                if bres.state:
                                    yield {"type": "browser_update", "state": bres.state}
                                if bres.attach_image and bres.screenshot_path:
                                    tool_images = [
                                        {"path": bres.screenshot_path, "url": bres.screenshot_url, "mime": "image/png"}
                                    ]
                            else:
                                ok, output = await call_mcp(fn_name, parsed_args)

                        if strict is not None and fn_name in offered_tools and ext_owner is None:
                            output = strict.after_call(session_id, fn_name, parsed_args, tc_id, ok, output)

                        ck_target = self.mcp.resolve_tool_target(fn_name)
                        server_confidential = ck_target is not None and self.mcp.server_is_confidential(ck_target[0])
                        from_ck = fn_name.startswith(ck_prefix) or server_confidential
                        if from_ck and strict_denial is None:
                            absorb(output, from_ck=True, server_confidential=server_confidential)
                            if strict is None and light_lock is None and not verified and has_confidential_mark(output):
                                light_lock = output.strip()

                        tr_event: dict[str, Any] = {
                            "type": "tool_result",
                            "tool_call_id": tc_id,
                            "name": fn_name,
                            "ok": ok,
                            "output": output,
                        }
                        if strict_denial is not None:
                            # The strict gate or the technical profile refused the call (it never ran).
                            tr_event["blocked"] = True
                        if screenshot_url:
                            tr_event["screenshot_url"] = screenshot_url
                        if tool_images:
                            tr_event["images"] = tool_images
                        yield tr_event

                        tool_rec: dict[str, Any] = stamp_message({
                            "role": "tool",
                            "tool_call_id": tc_id,
                            "name": fn_name,
                            "ok": ok,
                            "content": output,
                        })
                        if screenshot_url:
                            tool_rec["screenshot_url"] = screenshot_url
                        if tool_images:
                            tool_rec["images"] = tool_images
                        session.messages.append(tool_rec)
                        save()
                        if strict is not None:
                            yield strict.state_event(session_id)

                        if abort_ev.is_set():
                            break
                else:
                    yield {
                        "type": "error",
                        "error": f"Se alcanzó el límite máximo de {cfg.max_steps} pasos en este turno.",
                    }
        except Exception as exc:
            yield {"type": "error", "error": str(exc)}
        finally:
            self.permissions.cancel_session(session_id)
            self._abort_events.pop(session_id, None)
            save()

        yield {
            "type": "done",
            "session": session.model_dump(mode="json"),
            "stats": {
                "prompt_tokens": total_prompt,
                "output_tokens": total_output,
                "cache_read_tokens": total_cached,
                "ttft_ms": round(last_ttft, 1),
                "decode_tps": round(last_tps, 2),
            },
        }

    async def complete_text(
        self,
        ep: EndpointInfo,
        system: str,
        user: str,
        max_tokens: int = 4096,
        temperature: float = 0.2,
        timeout: float = 120.0,
    ) -> str:
        """One non-streaming completion on an already resolved endpoint (compaction, spec drafts)."""
        base = ep.base_url.rstrip("/")
        if ep.api_format == "anthropic":
            url = f"{base}/messages" if base.endswith("/v1") else f"{base}/v1/messages"
            headers = {
                "Content-Type": "application/json",
                "x-api-key": ep.api_key,
                "anthropic-version": "2023-06-01",
                **(ep.extra_headers or {}),
            }
            payload = {
                "model": ep.model,
                "system": system,
                "messages": [{"role": "user", "content": user}],
                "max_tokens": max_tokens,
                "temperature": temperature,
            }
            async with httpx.AsyncClient(timeout=timeout, trust_env=uses_env_proxy(ep)) as client:
                r = await client.post(url, json=payload, headers=headers)
                r.raise_for_status()
                data = r.json()
            blocks = data.get("content") or []
            summary = "\n".join(str(b.get("text") or "") for b in blocks if isinstance(b, dict) and b.get("type") == "text")
        else:
            payload = {
                "model": ep.model,
                "messages": [
                    {"role": "system", "content": system},
                    {"role": "user", "content": user},
                ],
                "stream": False,
                "temperature": temperature,
                "max_tokens": max_tokens,
            }
            headers = {"Content-Type": "application/json", **(ep.extra_headers or {})}
            if ep.api_key:
                headers["Authorization"] = f"Bearer {ep.api_key}"

            url = (
                base
                if base.endswith("/chat/completions")
                else (f"{base}/chat/completions" if (base.endswith("/v1") or base.endswith("/openai") or base.endswith("/inference")) else f"{base}/v1/chat/completions")
            )

            async with httpx.AsyncClient(timeout=timeout, trust_env=uses_env_proxy(ep)) as client:
                r = await client.post(url, json=payload, headers=headers)
                r.raise_for_status()
                data = r.json()

            summary = (((data.get("choices") or [{}])[0]).get("message") or {}).get("content") or ""
        return summary

    async def compact_session(
        self,
        session_id: str,
        endpoint_info: EndpointInfo,
        *,
        before: Optional[Callable[[list[dict[str, Any]]], Any]] = None,
    ) -> AgentSession:
        """Replace *session_id*'s history with a summary its model writes; the session as saved.

        The session is held for the whole compaction the way a turn holds it (`is_running` says True, and a turn that
        tries to start meanwhile waits for it, `run_turn`), and released however the compaction ends: done, failed,
        stopped or cancelled — to the waiting turn, if there is one. If a turn or another compaction holds it,
        `SessionBusy` is raised and nothing changes. `abort` stops it as it stops a turn: the summary's request is
        cancelled and `CompactionStopped` raised, nothing changed (once *before* runs it is too late to stop). While a
        turn waits for it, though, `abort` stops that turn's wait and the compaction goes on.

        Only the messages are replaced, in the session as it is then: a title or model chosen meanwhile stays, and a
        conversation deleted meanwhile isn't brought back (`ValueError`, as for one that never existed).

        The model reads the conversation and, after it, the facts the extensions give then
        (`HarnessExtension.compaction_facts`, under `COMPACTION_FACTS_HEADER`): what the product knows that the
        conversation doesn't say, e.g. a version the person accepted in its own panel right before this compaction.

        *before*, if given, is called (a plain function or a coroutine function) with a copy of the messages about to
        be replaced, once the summary is ready and just before they are, with the session still held: e.g. to keep the
        whole conversation somewhere. If it raises, nothing changes and its exception propagates. It isn't called when
        there is nothing to compact, the model fails or the compaction was stopped."""
        if not self._claim_turn(session_id, compaction=True):
            raise SessionBusy(SESSION_BUSY)
        abort_ev = asyncio.Event()
        self._abort_events[session_id] = abort_ev
        try:
            return await self._compact_held_session(session_id, endpoint_info, before, abort_ev)
        finally:
            self._abort_events.pop(session_id, None)
            self._release_turn(session_id)

    async def _compact_before_turn(
        self, session_id: str, endpoint_info: EndpointInfo, abort_ev: asyncio.Event
    ) -> AsyncIterator[dict[str, Any]]:
        """Compact the held session before the turn adds its message, when an extension asks
        (`HarnessExtension.compact_before_turn`; the first that does gives the `before`). It says so to the person
        with the event a waiting turn sends (`compaction_wait`, with `COMPACTING_BEFORE_TURN`); a failure only goes to
        the log and the turn goes on with the whole conversation. «Stop» (*abort_ev*, the turn's) stops both."""
        session = self.sessions.get_session(session_id)
        if session is None or not session.messages:
            return
        workspace = Path(self.turn_folder(session, self.get_config()))
        before = None
        for ext in self.extensions:
            before = ext.compact_before_turn(session, workspace.expanduser())
            if before is not None:
                break
        if before is None:
            return
        yield {"type": "compaction_wait", "message": COMPACTING_BEFORE_TURN}
        try:
            await self._compact_held_session(session_id, endpoint_info, before, abort_ev)
        except Exception as exc:  # noqa: BLE001 - the turn goes on with the whole conversation
            log.warning("No se pudo resumir la conversación %s antes del turno: %s", session_id, exc)

    @staticmethod
    async def _unless_aborted(work: Awaitable[Any], abort_ev: asyncio.Event) -> Any:
        """*work*'s result, or `CompactionStopped` (with *work* cancelled) once *abort_ev* is set."""
        task = asyncio.ensure_future(work)
        stop = asyncio.ensure_future(abort_ev.wait())
        try:
            await asyncio.wait({task, stop}, return_when=asyncio.FIRST_COMPLETED)
        finally:
            stop.cancel()
            if not task.done():
                task.cancel()
                await asyncio.wait({task})
        if task.cancelled():
            raise CompactionStopped(COMPACTION_STOPPED)
        return task.result()

    async def _compact_held_session(
        self,
        session_id: str,
        endpoint_info: EndpointInfo,
        before: Optional[Callable[[list[dict[str, Any]]], Any]],
        abort_ev: asyncio.Event,
    ) -> AgentSession:
        session = self.sessions.get_session(session_id)
        if session is None:
            raise ValueError(f"Sesión no encontrada: {session_id}")
        if not session.messages:
            return session

        ep = self.resolve_endpoint(endpoint_info)
        if not ep.ready or not ep.base_url:
            raise RuntimeError(ep.reason or "No hay endpoint LLM disponible para compactar.")
        cfg = self.get_config()
        ep = self.session_endpoint(ep, cfg, session)
        ep = self.with_session_model(ep, session)
        folder = self.turn_folder(session, cfg)
        nda = await self.turn_nda(session_id, folder, cfg)
        refusal = await self._nda_model_refusal(nda, folder, endpoint_info, session.chosen_model)
        if refusal:
            raise RuntimeError(refusal)
        if nda:
            private = await self.private_endpoint(ep)
            if private is None:
                raise RuntimeError(ROUTER_WITHOUT_NDA_KEY)
            ep = private
        ep = with_project_header(ep, await self.session_project(session_id, session.workspace or ""))
        if session.confidential or cfg.ck_confidential:
            await verify_remote_router(ep)
            if not is_verified_confidential_session(cfg.ck_confidential, ep):
                # The transcript would go to a model that isn't a verified local one.
                raise RuntimeError(confidential_session_refusal(ep.provider_name))

        compact_prompt = self.prompts.get_prompt("compaction").content
        transcript_lines: list[str] = []
        for m in session.messages:
            role = m.get("role", "unknown").upper()
            content = str(m.get("content") or "")
            if len(content) > 4000:
                content = content[:4000] + "\n... [truncado]"
            transcript_lines.append(f"[{role}]\n{content}")
        # Whole, after the conversation: they are the current facts, and a truncated fact would be a wrong one.
        workspace = Path(self.turn_folder(session, cfg)).expanduser()
        facts = self.extension_compaction_facts(session, workspace)
        if facts:
            transcript_lines.append(f"{COMPACTION_FACTS_HEADER}\n{facts}")

        summary = await self._unless_aborted(
            self.complete_text(ep, compact_prompt, "\n\n".join(transcript_lines)), abort_ev
        )
        if abort_ev.is_set():
            raise CompactionStopped(COMPACTION_STOPPED)
        if not summary.strip():
            raise RuntimeError("El modelo devolvió un resumen vacío al compactar.")

        if before is not None:
            result = before(copy.deepcopy(session.messages))
            if inspect.isawaitable(result):
                await result
        replaced = self.sessions.replace_messages(
            session_id,
            [
                stamp_message({
                    "role": "assistant",
                    "content": f"## Resumen de sesión compactada\n\n{summary.strip()}",
                })
            ],
        )
        if replaced is None:
            raise ValueError(f"Sesión no encontrada: {session_id}")
        return replaced
