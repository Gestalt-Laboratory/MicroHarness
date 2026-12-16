"""Core streaming OpenAI tool-calling agent loop for micro_harness."""
from __future__ import annotations

import asyncio
import base64
import hashlib
import json
import mimetypes
import threading
import time
import uuid
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, AsyncIterator, Awaitable, Callable, Literal, Optional

import httpx
from pydantic import BaseModel, Field

from micro_harness.browser import BROWSER_TOOL_SCHEMA, NativeBrowserManager
from micro_harness.mcp_client import MCPManager
from micro_harness.permissions import (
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
from micro_harness.sessions import AgentSession, SessionStore
from micro_harness.skills import SKILL_TOOL_SCHEMA, SkillStore, execute_skill_tool
from micro_harness.tools import CORE_TOOL_NAMES, CORE_TOOL_SCHEMAS, describe_tools, execute_core_tool


def _normalize_url(url: str) -> str:
    return (url or "").strip().rstrip("/")


def _effective_provider_url(pid: str, base_url: str) -> str:
    explicit = _normalize_url(base_url)
    if explicit:
        return explicit
    pinfo = get_provider_info(pid)
    return _normalize_url(pinfo.default_base_url if pinfo else "")


def _provider_secret_key(pid: str, url: str) -> str:
    norm_url = _normalize_url(url)
    return f"provider:{pid}:{hashlib.sha256(norm_url.encode('utf-8')).hexdigest()[:16]}"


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


class AgentConfig(BaseModel):
    """Minimal configurable harness options persisted in `<agent_dir>/config.json`."""

    workspace_dir: str = ""
    max_steps: int = 20
    temperature: float = 0.3
    max_tokens: int = 8192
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
    extra_system_note: str = ""
    allowed_paths: list[str] = Field(default_factory=list)
    tool_approvals: dict[str, Literal["ask", "allow"]] = Field(
        default_factory=lambda: {"bash": "ask", "write": "ask", "edit": "ask"}
    )
    trusted_workspaces: list[str] = Field(default_factory=list)


class AgentHarness:
    """Self-contained lightweight agentic harness (MicroHarness)."""

    def __init__(
        self,
        agent_dir: Path,
        default_workspace: Optional[Path] = None,
        on_progress: Optional[Callable[[float, Optional[float]], None]] = None,
        on_complete: Optional[Callable[[int, int, float, Optional[float]], None]] = None,
        approval_timeout_s: float = 300.0,
    ) -> None:
        self.agent_dir = ensure_private_dir(agent_dir)
        self.config_file = self.agent_dir / "config.json"
        self.default_workspace = str(default_workspace or Path.cwd())
        self._lock = threading.Lock()
        self._secrets = SecretStore(service_name="micro_harness", fallback_file=self.agent_dir / ".secrets.json")
        self.prompts = PromptStore(self.agent_dir)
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
        self._abort_events: dict[str, asyncio.Event] = {}
        self._pending_approvals: dict[str, asyncio.Future[str]] = {}
        self._pending_approval_meta: dict[str, dict[str, Any]] = {}
        self._session_allowed_tools: dict[str, set[str]] = {}

    def _write_scrubbed_config(self, cfg: AgentConfig) -> None:
        scrubbed = cfg.model_copy(deep=True)
        scrubbed.api_key_override = ""
        for ucfg in scrubbed.provider_configs.values():
            ucfg.api_key = ""
        write_private_text(
            self.config_file,
            json.dumps(scrubbed.model_dump(mode="json"), indent=2, ensure_ascii=False) + "\n",
        )

    async def close(self) -> None:
        await self.browser.close()

    def _load_config(self) -> AgentConfig:
        if self.config_file.exists():
            try:
                raw = json.loads(self.config_file.read_text(encoding="utf-8"))
                cfg = AgentConfig.model_validate(raw)
                migrated = False
                if not cfg.workspace_dir:
                    cfg.workspace_dir = self.default_workspace
                override_url = _normalize_url(cfg.base_url_override)
                override_key_name = _provider_secret_key("__override__", override_url)
                if cfg.api_key_override and not is_masked_or_empty(cfg.api_key_override):
                    self._secrets.set_secret(override_key_name, cfg.api_key_override.strip())
                    self._secrets.delete_secret("provider:__override__")
                    migrated = True
                secret_override = self._secrets.get_secret(override_key_name)
                if not secret_override:
                    legacy_override = self._secrets.get_secret("provider:__override__")
                    if legacy_override:
                        self._secrets.set_secret(override_key_name, legacy_override)
                        self._secrets.delete_secret("provider:__override__")
                        secret_override = legacy_override
                cfg.api_key_override = secret_override

                for pid, ucfg in cfg.provider_configs.items():
                    eff_url = _effective_provider_url(pid, ucfg.base_url)
                    key_name = _provider_secret_key(pid, eff_url)
                    legacy_key = f"provider:{pid}"
                    if ucfg.api_key and not is_masked_or_empty(ucfg.api_key):
                        self._secrets.set_secret(key_name, ucfg.api_key.strip())
                        self._secrets.delete_secret(legacy_key)
                        migrated = True
                    secret_val = self._secrets.get_secret(key_name)
                    if not secret_val:
                        legacy_val = self._secrets.get_secret(legacy_key)
                        if legacy_val:
                            self._secrets.set_secret(key_name, legacy_val)
                            self._secrets.delete_secret(legacy_key)
                            secret_val = legacy_val
                    ucfg.api_key = secret_val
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
        with self._lock:
            prev_override_url = _normalize_url(self._config.base_url_override)
            next_override_url = _normalize_url(next_cfg.base_url_override)
            prev_override_key = _provider_secret_key("__override__", prev_override_url)
            next_override_key = _provider_secret_key("__override__", next_override_url)
            if next_cfg.api_key_override == CLEAR_SECRET_SENTINEL:
                self._secrets.delete_secret(prev_override_key)
                self._secrets.delete_secret(next_override_key)
                self._secrets.delete_secret("provider:__override__")
                next_cfg.api_key_override = ""
            elif is_masked_or_empty(next_cfg.api_key_override):
                if next_override_url != prev_override_url:
                    self._secrets.delete_secret(prev_override_key)
                    self._secrets.delete_secret(next_override_key)
                    self._secrets.delete_secret("provider:__override__")
                    next_cfg.api_key_override = ""
                else:
                    next_cfg.api_key_override = (
                        self._config.api_key_override or self._secrets.get_secret(next_override_key)
                    )
            else:
                if next_override_url != prev_override_url:
                    self._secrets.delete_secret(prev_override_key)
                self._secrets.delete_secret("provider:__override__")
                next_cfg.api_key_override = next_cfg.api_key_override.strip()
                self._secrets.set_secret(next_override_key, next_cfg.api_key_override)

            # Delete secrets of providers removed from provider_configs
            for removed_pid, removed_ucfg in self._config.provider_configs.items():
                if removed_pid not in next_cfg.provider_configs:
                    removed_url = _effective_provider_url(removed_pid, removed_ucfg.base_url)
                    self._secrets.delete_secret(_provider_secret_key(removed_pid, removed_url))
                    self._secrets.delete_secret(f"provider:{removed_pid}")

            for pid, ucfg in next_cfg.provider_configs.items():
                prev_ucfg = self._config.provider_configs.get(pid)
                prev_url = _effective_provider_url(pid, prev_ucfg.base_url) if prev_ucfg is not None else ""
                next_url = _effective_provider_url(pid, ucfg.base_url)
                prev_key_name = _provider_secret_key(pid, prev_url) if prev_ucfg is not None else ""
                next_key_name = _provider_secret_key(pid, next_url)
                legacy_key = f"provider:{pid}"
                url_changed = bool(prev_ucfg is not None and next_url != prev_url)
                if ucfg.api_key == CLEAR_SECRET_SENTINEL:
                    if prev_key_name:
                        self._secrets.delete_secret(prev_key_name)
                    self._secrets.delete_secret(next_key_name)
                    self._secrets.delete_secret(legacy_key)
                    ucfg.api_key = ""
                elif is_masked_or_empty(ucfg.api_key):
                    if prev_ucfg is None or url_changed:
                        if prev_key_name:
                            self._secrets.delete_secret(prev_key_name)
                        self._secrets.delete_secret(next_key_name)
                        self._secrets.delete_secret(legacy_key)
                        ucfg.api_key = ""
                    else:
                        ucfg.api_key = prev_ucfg.api_key or self._secrets.get_secret(next_key_name)
                else:
                    if url_changed and prev_key_name:
                        self._secrets.delete_secret(prev_key_name)
                    self._secrets.delete_secret(legacy_key)
                    ucfg.api_key = ucfg.api_key.strip()
                    self._secrets.set_secret(next_key_name, ucfg.api_key)

            self._config = next_cfg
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
        cancelled = self.permissions.cancel_session(session_id)
        ev = self._abort_events.get(session_id)
        if ev is not None:
            ev.set()
            return True
        return cancelled > 0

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
    ) -> tuple[list[dict[str, Any]], bool]:
        out: list[dict[str, Any]] = []
        used_images = False
        recent_tool_imgs = cls._recent_tool_image_indices(messages) if include_tool_images else set()
        pending_tool_img_parts: list[dict[str, Any]] = []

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
                item: dict[str, Any] = {"role": "assistant", "content": m.get("content", "")}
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
        chunk_count = 0

        async with client.stream("POST", url, json=payload, headers=headers) as resp:
            if resp.status_code >= 400:
                err_bytes = await resp.aread()
                raise LLMHTTPError(
                    resp.status_code,
                    f"HTTP {resp.status_code} de Anthropic: {err_bytes.decode('utf-8', 'replace')}",
                )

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
        chunk_count = 0

        async with client.stream("POST", url, json=payload, headers=headers) as resp:
            if resp.status_code >= 400:
                err_bytes = await resp.aread()
                raise LLMHTTPError(
                    resp.status_code,
                    f"HTTP {resp.status_code} del modelo: {err_bytes.decode('utf-8', 'replace')}",
                )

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
        session = self.sessions.get_session(session_id)
        if session is None:
            raise ValueError(f"Sesión no encontrada: {session_id}")

        ep = self.resolve_endpoint(endpoint_info)
        if not ep.ready or not ep.base_url:
            yield {"type": "error", "error": ep.reason or "No hay servidor LLM activo ni endpoint personalizado configurado."}
            return

        cfg = self.get_config()
        ws = (workspace_override or session.workspace or cfg.workspace_dir or self.default_workspace).strip()
        ws_path = Path(ws).expanduser()
        if not session.workspace:
            session.workspace = str(ws_path)
        if session.title == "Nueva sesión" and user_message.strip():
            session.title = user_message.strip().splitlines()[0][:56]

        user_rec: dict[str, Any] = {"role": "user", "content": user_message}
        if images:
            user_rec["images"] = images
        session.messages.append(user_rec)
        self.sessions.save_session(session)

        tools, mcp_warnings = await self.collect_tools()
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
        yield {
            "type": "system_prompt",
            "content": system_prompt,
            "tool_count": len(tools),
            "warnings": mcp_warnings,
            "workspace": str(ws_path),
        }

        abort_ev = asyncio.Event()
        self._abort_events[session_id] = abort_ev
        total_prompt = 0
        total_output = 0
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
            async with httpx.AsyncClient(timeout=stream_timeout) as client:
                for step in range(1, cfg.max_steps + 1):
                    if abort_ev.is_set():
                        yield {"type": "error", "error": "Ejecución detenida por el usuario."}
                        break

                    yield {"type": "step_start", "step": step, "max_steps": cfg.max_steps}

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
                                client, ep, system_prompt, api_msgs, tools, cfg, abort_ev
                            )
                        else:
                            sanitized, used_images = self._sanitize_history_for_api(
                                session.messages,
                                include_user_images=include_user_imgs,
                                include_tool_images=include_tool_imgs,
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
                            if tools:
                                payload["tools"] = tools
                                payload["tool_choice"] = "auto"
                            stream_iter = self._stream_completion(client, ep, payload, abort_ev)

                        try:
                            async for ev in stream_iter:
                                if ev.get("type") == "_step_complete":
                                    step_res = ev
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

                    total_prompt += int(step_res.get("prompt_tokens") or 0)
                    total_output += int(step_res.get("output_tokens") or 0)
                    last_ttft = float(step_res.get("ttft_ms") or last_ttft)
                    last_tps = float(step_res.get("decode_tps") or last_tps)

                    yield {
                        "type": "usage",
                        "prompt_tokens": total_prompt,
                        "output_tokens": total_output,
                        "ttft_ms": round(last_ttft, 1),
                        "decode_tps": round(last_tps, 2),
                    }

                    assistant_msg: dict[str, Any] = {
                        "role": "assistant",
                        "content": step_res.get("content") or "",
                    }
                    if step_res.get("reasoning"):
                        assistant_msg["reasoning"] = step_res["reasoning"]
                    tool_calls = step_res.get("tool_calls") or []
                    if tool_calls:
                        assistant_msg["tool_calls"] = tool_calls

                    session.messages.append(assistant_msg)
                    self.sessions.save_session(session)

                    if abort_ev.is_set():
                        yield {"type": "error", "error": "Ejecución detenida por el usuario."}
                        break

                    if not tool_calls:
                        break

                    for tc in tool_calls:
                        tc_id = str(tc.get("id") or "")
                        fn = tc.get("function") or {}
                        fn_name = str(fn.get("name") or "")
                        raw_args = fn.get("arguments") or "{}"
                        try:
                            parsed_args = json.loads(raw_args) if isinstance(raw_args, str) else (raw_args or {})
                            if not isinstance(parsed_args, dict):
                                parsed_args = {}
                        except json.JSONDecodeError:
                            parsed_args = {}

                        yield {
                            "type": "tool_call",
                            "id": tc_id,
                            "name": fn_name,
                            "arguments": parsed_args,
                        }

                        live_cfg = self.get_config()
                        if fn_name not in offered_tools:
                            tool_images = []
                            screenshot_url = ""
                            ok = False
                            output = f"Herramienta no disponible en este turno: {fn_name}"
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
                            allowed = True
                            deny_reason = ""
                            needs_perm = self.permissions.needs_confirmation(
                                live_cfg.permission_mode, session_id, risk, scope_key
                            )
                            if needs_perm and live_cfg.permission_mode != "strict":
                                if fn_name in ("bash", "write", "edit") and live_cfg.tool_approvals.get(fn_name) == "allow":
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
                                    yield {"type": "permission_request", **req_info}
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
                                    allowed_paths=live_cfg.allowed_paths,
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
                            elif fn_name == "browser":
                                if unread_external_origin:
                                    self.browser.record_session_opened_origin(session_id, unread_external_origin)
                                bres = await self.browser.execute_action(
                                    parsed_args,
                                    headless_default=live_cfg.browser_headless,
                                    custom_binary=live_cfg.browser_executable,
                                    session_id=session_id,
                                    allow_private_network=live_cfg.browser_allow_private_network,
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
                                ok, output = await self.mcp.call_tool(fn_name, parsed_args)

                        tr_event: dict[str, Any] = {
                            "type": "tool_result",
                            "tool_call_id": tc_id,
                            "name": fn_name,
                            "ok": ok,
                            "output": output,
                        }
                        if screenshot_url:
                            tr_event["screenshot_url"] = screenshot_url
                        if tool_images:
                            tr_event["images"] = tool_images
                        yield tr_event

                        tool_rec: dict[str, Any] = {
                            "role": "tool",
                            "tool_call_id": tc_id,
                            "name": fn_name,
                            "ok": ok,
                            "content": output,
                        }
                        if screenshot_url:
                            tool_rec["screenshot_url"] = screenshot_url
                        if tool_images:
                            tool_rec["images"] = tool_images
                        session.messages.append(tool_rec)
                        self.sessions.save_session(session)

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

        yield {
            "type": "done",
            "session": session.model_dump(mode="json"),
            "stats": {
                "prompt_tokens": total_prompt,
                "output_tokens": total_output,
                "ttft_ms": round(last_ttft, 1),
                "decode_tps": round(last_tps, 2),
            },
        }

    async def compact_session(self, session_id: str, endpoint_info: EndpointInfo) -> AgentSession:
        session = self.sessions.get_session(session_id)
        if session is None:
            raise ValueError(f"Sesión no encontrada: {session_id}")
        if not session.messages:
            return session

        ep = self.resolve_endpoint(endpoint_info)
        if not ep.ready or not ep.base_url:
            raise RuntimeError(ep.reason or "No hay endpoint LLM disponible para compactar.")

        compact_prompt = self.prompts.get_prompt("compaction").content
        transcript_lines: list[str] = []
        for m in session.messages:
            role = m.get("role", "unknown").upper()
            content = str(m.get("content") or "")
            if len(content) > 4000:
                content = content[:4000] + "\n... [truncado]"
            transcript_lines.append(f"[{role}]\n{content}")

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
                "system": compact_prompt,
                "messages": [{"role": "user", "content": "\n\n".join(transcript_lines)}],
                "max_tokens": 4096,
                "temperature": 0.2,
            }
            async with httpx.AsyncClient(timeout=120.0) as client:
                r = await client.post(url, json=payload, headers=headers)
                r.raise_for_status()
                data = r.json()
            blocks = data.get("content") or []
            summary = "\n".join(str(b.get("text") or "") for b in blocks if isinstance(b, dict) and b.get("type") == "text")
        else:
            payload = {
                "model": ep.model,
                "messages": [
                    {"role": "system", "content": compact_prompt},
                    {"role": "user", "content": "\n\n".join(transcript_lines)},
                ],
                "stream": False,
                "temperature": 0.2,
                "max_tokens": 4096,
            }
            headers = {"Content-Type": "application/json", **(ep.extra_headers or {})}
            if ep.api_key:
                headers["Authorization"] = f"Bearer {ep.api_key}"

            url = (
                base
                if base.endswith("/chat/completions")
                else (f"{base}/chat/completions" if (base.endswith("/v1") or base.endswith("/openai") or base.endswith("/inference")) else f"{base}/v1/chat/completions")
            )

            async with httpx.AsyncClient(timeout=120.0) as client:
                r = await client.post(url, json=payload, headers=headers)
                r.raise_for_status()
                data = r.json()

            summary = (((data.get("choices") or [{}])[0]).get("message") or {}).get("content") or ""
        if not summary.strip():
            raise RuntimeError("El modelo devolvió un resumen vacío al compactar.")

        session.messages = [
            {
                "role": "assistant",
                "content": f"## Resumen de sesión compactada\n\n{summary.strip()}",
            }
        ]
        return self.sessions.save_session(session)
