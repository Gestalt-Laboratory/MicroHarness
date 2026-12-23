"""FastAPI router exposing micro_harness (prompts, skills, permissions, browser, MCP, sessions, streaming run)."""
from __future__ import annotations

import base64
import json
import re
import uuid
from pathlib import Path
from typing import Any, Callable, Literal, Optional

from fastapi import APIRouter, Depends, HTTPException, Query, Request
from fastapi.responses import FileResponse, StreamingResponse
from pydantic import BaseModel, Field

from micro_harness.browser import BROWSER_TOOL_SCHEMA
from micro_harness.engine import AgentConfig, AgentHarness, EndpointInfo, SessionBusy, audit_log_path_error
from micro_harness.context_kernel import remote_router_error
from micro_harness.local_only import (
    is_remote_scope,
    platform_account,
    platform_nda,
    platform_projects,
    platform_user,
    sees_confidential_projects,
    workspace_within,
)
from micro_harness.mcp_client import MCPServerConfig
from micro_harness.permissions import PermissionDecision
from micro_harness.providers import (
    detect_omnillm_server,
    get_provider_catalog,
    get_provider_info,
    test_provider_connection,
)
from micro_harness.secrets import is_masked_or_empty
from micro_harness.skills import SKILL_TOOL_SCHEMA, SkillScope
from micro_harness.tools import CORE_TOOL_SCHEMAS

_ALLOWED_UPLOAD_MIMES = {
    "image/png": ".png",
    "image/jpeg": ".jpg",
    "image/webp": ".webp",
    "image/gif": ".gif",
}
_MAX_UPLOAD_BYTES = 10 * 1024 * 1024


class ProviderTestBody(BaseModel):
    base_url: Optional[str] = None
    api_key: Optional[str] = None
    api_format: Optional[Literal["openai", "anthropic"]] = None


class PromptUpdateBody(BaseModel):
    content: str


class CreateSessionBody(BaseModel):
    title: str = "Nueva sesión"
    workspace: str = ""


class ChooseModelBody(BaseModel):
    model: str = ""


class RenameSessionBody(BaseModel):
    title: str


class RunTurnBody(BaseModel):
    message: str = ""
    workspace: Optional[str] = None
    images: list[dict[str, str]] = Field(default_factory=list)


class PermissionRespondBody(BaseModel):
    decision: PermissionDecision
    reason: str = ""


class SkillSaveBody(BaseModel):
    description: str = ""
    content: str
    enabled: bool = True
    tags: list[str] = Field(default_factory=list)
    scope: SkillScope = "global"
    workspace: str = ""


class BrowserActionBody(BaseModel):
    action: str
    session_id: Optional[str] = None  # the open chat: its page and cookies; none: the panel's own
    url: Optional[str] = None
    ref: Optional[int] = None
    selector: Optional[str] = None
    x: Optional[float] = None
    y: Optional[float] = None
    text: Optional[str] = None
    clear: Optional[bool] = None
    submit: Optional[bool] = None
    key: Optional[str] = None
    direction: Optional[str] = None
    amount: Optional[int] = None
    seconds: Optional[float] = None
    script: Optional[str] = None
    annotate: Optional[bool] = None
    full_page: Optional[bool] = None
    subaction: Optional[str] = None
    tab_index: Optional[int] = None
    headless: Optional[bool] = None


class UploadImageBody(BaseModel):
    filename: str = "image.png"
    data_base64: str
    mime: str = "image/png"


class WorkspaceTrustBody(BaseModel):
    workspace: str
    trusted: bool = True


class ToolApprovalBody(BaseModel):
    decision: Literal["deny", "allow_once", "allow_session", "allow_always"]


def create_agent_router(
    harness: AgentHarness,
    endpoint_provider: Callable[[], EndpointInfo],
) -> APIRouter:
    """Create mountable FastAPI router for micro_harness."""

    def _owned(request: Request, session_id: str) -> bool:
        account = platform_account(request.scope)
        if account is None:
            return True
        session = harness.sessions.get_session(session_id) if session_id and account else None
        return session is not None and session.owner == account

    def _session_access(request: Request) -> None:
        """Every route with a chat: an account that isn't an administrator reaches only its own (404 for the others',
        as if they didn't exist)."""
        session_id = request.path_params.get("session_id")
        if session_id is not None and not _owned(request, session_id):
            raise HTTPException(status_code=404, detail="Sesión no encontrada")

    def _browser_panel(request: Request) -> Optional[str]:
        """The browser session (cookies included) of the panel a person drives by hand: each account has its own."""
        account = platform_account(request.scope)
        return None if account is None else f"panel:{account}"

    def _pending_of(request: Request, request_id: str) -> None:
        pending = harness.permissions.get_pending(request_id)
        if pending is not None and not _owned(request, pending.session_id):
            raise HTTPException(status_code=404, detail="Solicitud de aprobación no encontrada")

    router = APIRouter(tags=["micro-harness"], dependencies=[Depends(_session_access)])

    def _check_remote_workspace(request: Request, workspace: Optional[str]) -> None:
        """From another machine (the UI exposed on the LAN) only the configured workspace or a trusted one — chosen on
        this machine — can be used: any other folder would let a LAN client read and write wherever it likes."""
        raw = (workspace or "").strip()
        if not raw or not is_remote_scope(request.scope):
            return
        cfg = harness.get_config()
        roots = [cfg.workspace_dir, harness.default_workspace, *cfg.trusted_workspaces]
        if not workspace_within(raw, roots):
            raise HTTPException(
                status_code=403,
                detail="Desde otro equipo, o sin ser administrador de la Plataforma, sólo se puede usar el workspace "
                "configurado o uno de confianza; las demás carpetas las elige un administrador en este equipo.",
            )

    async def _check_account_folder(request: Request, folder: str) -> None:
        """A Plataforma account limited to some projects doesn't open a chat in the repository of another one; one that
        isn't marked NDA, in a folder of a confidential project."""
        if harness.folder_project is None:
            return
        if not sees_confidential_projects(request.scope) and await harness.session_nda("", folder):
            raise HTTPException(
                status_code=403,
                detail="Esa carpeta es de un proyecto confidencial (NDA) y tu cuenta no está marcada como NDA.",
            )
        allowed = platform_projects(request.scope)
        if allowed is None:
            return
        project = await harness.folder_project(folder)
        if project and project not in allowed:
            raise HTTPException(
                status_code=403,
                detail=f"Esa carpeta es del proyecto «{project}», que no está entre los de tu cuenta.",
            )

    @router.get("/status")
    async def agent_status(request: Request) -> dict[str, Any]:
        base_ep = endpoint_provider()
        ep = harness.resolve_endpoint(base_ep)
        cfg = harness.get_config()
        harness.mcp.select_context_engine(cfg.ck_server_name, use_managed=not cfg.ck_confidential)
        servers = harness.mcp.active_servers()
        ws_path = Path((cfg.workspace_dir or harness.default_workspace).strip()).expanduser()
        skills = harness.skills.list_skills(ws_path) if cfg.enable_skills else []
        bstate = harness.browser.get_state(session_id=_browser_panel(request))
        return {
            "ready": ep.ready and bool(ep.base_url),
            "base_url": ep.base_url,
            "model": ep.model,
            "engine": ep.engine,
            "reason": ep.reason,
            "workspace_dir": cfg.workspace_dir,
            "mcp_count": len([s for s in servers if s.enabled]),
            "permission_mode": cfg.permission_mode,
            "skills_count": len([s for s in skills if s.enabled]),
            "browser_running": bool(bstate.get("running")),
            "browser_url": str(bstate.get("url") or ""),
            "active_provider": ep.provider_id,
            "provider_name": ep.provider_name,
            "api_format": ep.api_format,
            "standalone": base_ep.engine == "standalone",
            # The Plataforma's Context Kernel engine (MICROHARNESS_CK_ENGINE_URL), when it replaces the configured one.
            "ck_engine": harness.mcp.managed_engine_status(),
        }

    @router.get("/providers")
    async def list_providers() -> dict[str, Any]:
        cfg = harness.get_config_masked()
        base_ep = endpoint_provider()
        return {
            "active_provider": cfg.active_provider,
            "standalone": base_ep.engine == "standalone",
            "providers": [p.model_dump(mode="json") for p in get_provider_catalog()],
            "provider_configs": {k: v.model_dump(mode="json") for k, v in cfg.provider_configs.items()},
        }

    @router.post("/providers/omnillm/detect")
    async def detect_omnillm() -> dict[str, Any]:
        return await detect_omnillm_server()

    @router.post("/providers/{provider_id}/test")
    async def test_provider(provider_id: str, body: Optional[ProviderTestBody] = None) -> dict[str, Any]:
        pinfo = get_provider_info(provider_id)
        cfg = harness.get_config()
        ucfg = cfg.provider_configs.get(provider_id)
        saved_base_url = (
            (ucfg.base_url if ucfg else "")
            or (pinfo.default_base_url if pinfo else "")
        ).strip().rstrip("/")
        base_url = (
            (body.base_url if body and body.base_url is not None else None)
            or (ucfg.base_url if ucfg else "")
            or (pinfo.default_base_url if pinfo else "")
        )
        same_url = (
            body is None
            or body.base_url is None
            or body.base_url.strip().rstrip("/") == saved_base_url
        )
        incoming_key = body.api_key if body else None
        api_key = (
            incoming_key
            if (incoming_key is not None and not is_masked_or_empty(incoming_key))
            else (ucfg.api_key if (ucfg and same_url) else "")
        )
        api_format = (
            (body.api_format if body and body.api_format is not None else None)
            or (ucfg.api_format if ucfg else None)
            or (pinfo.api_format if pinfo else "openai")
        )
        extra_headers = pinfo.extra_headers if pinfo else {}
        return await test_provider_connection(
            provider_id=provider_id,
            base_url=base_url,
            api_key=api_key,
            api_format=api_format,
            extra_headers=extra_headers,
        )

    @router.get("/config")
    async def get_config() -> AgentConfig:
        return harness.get_config_masked()

    @router.put("/config")
    async def update_config(cfg: AgentConfig) -> AgentConfig:
        # Over the API the audit log stays inside the workspace (the headless runner and tests may set any path).
        audit_error = audit_log_path_error(cfg.strict_audit_log)
        if audit_error:
            raise HTTPException(status_code=400, detail=audit_error)
        for url in cfg.omnillm_remote_routers:
            router_error = remote_router_error(url)
            if router_error:
                raise HTTPException(status_code=400, detail=router_error)
        harness.save_config(cfg)
        return harness.get_config_masked()

    @router.get("/workspace/trust")
    async def get_workspace_trust(request: Request, workspace: Optional[str] = Query(default=None)) -> dict[str, Any]:
        _check_remote_workspace(request, workspace)
        return harness.get_workspace_trust(workspace)

    @router.post("/workspace/trust")
    async def set_workspace_trust(body: WorkspaceTrustBody) -> dict[str, Any]:
        return harness.trust_workspace(body.workspace, trusted=body.trusted)

    @router.get("/approvals")
    async def list_approvals(request: Request) -> list[dict[str, Any]]:
        return [p for p in harness.list_pending_approvals() if _owned(request, p["session_id"])]

    @router.post("/approvals/{approval_id}")
    async def respond_approval(request: Request, approval_id: str, body: ToolApprovalBody) -> dict[str, bool]:
        if body.decision == "allow_always" and is_remote_scope(request.scope):
            # It writes `tool_approvals` in the agent's settings, for every account: as restricted as PUT /config.
            raise HTTPException(
                status_code=403,
                detail="«Permitir siempre» cambia los ajustes del agente para todos: sólo lo hace un administrador en "
                "este equipo. Aprueba esta vez o en esta sesión.",
            )
        _pending_of(request, approval_id)
        ok = harness.resolve_approval(approval_id, body.decision)
        if not ok:
            raise HTTPException(status_code=404, detail="Solicitud de aprobación no encontrada")
        return {"ok": True}

    @router.get("/prompts")
    async def list_prompts() -> list[dict[str, Any]]:
        return [p.model_dump(mode="json") for p in harness.prompts.list_prompts()]

    @router.get("/prompts/rendered")
    async def preview_rendered_prompt(request: Request, workspace: Optional[str] = Query(default=None)) -> dict[str, Any]:
        _check_remote_workspace(request, workspace)
        rendered, tools, warnings = await harness.preview_system_prompt(workspace=workspace)
        return {
            "rendered": rendered,
            "tool_count": len(tools),
            "warnings": warnings,
        }

    @router.put("/prompts/{name}")
    async def update_prompt(name: str, body: PromptUpdateBody) -> dict[str, Any]:
        try:
            return harness.prompts.save_prompt(name, body.content).model_dump(mode="json")
        except KeyError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc

    @router.post("/prompts/{name}/reset")
    async def reset_prompt(name: str) -> dict[str, Any]:
        try:
            return harness.prompts.reset_prompt(name).model_dump(mode="json")
        except KeyError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc

    @router.get("/mcp")
    async def list_mcp_servers() -> list[dict[str, Any]]:
        return [s.model_dump(mode="json") for s in harness.mcp.list_servers_masked()]

    @router.put("/mcp")
    async def save_mcp_servers(servers: list[MCPServerConfig]) -> list[dict[str, Any]]:
        harness.mcp.save_servers(servers)
        return [s.model_dump(mode="json") for s in harness.mcp.list_servers_masked()]

    @router.post("/mcp/{name}/test")
    async def test_mcp_server(name: str) -> dict[str, Any]:
        try:
            return await harness.mcp.test_server(name)
        except KeyError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc
        except Exception as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc

    @router.get("/tools")
    async def list_all_tools() -> dict[str, Any]:
        cfg = harness.get_config()
        core = CORE_TOOL_SCHEMAS if cfg.enable_core_tools else []
        skill_tools = [SKILL_TOOL_SCHEMA] if cfg.enable_skills else []
        browser_tools = [BROWSER_TOOL_SCHEMA] if cfg.enable_browser else []
        harness.mcp.select_context_engine(cfg.ck_server_name, use_managed=not cfg.ck_confidential)
        mcp_schemas, discovered, warnings = await harness.mcp.discover_all_tools() if cfg.enable_mcp else ([], [], [])
        return {
            "core_tools": [
                {
                    "name": t["function"]["name"],
                    "description": t["function"]["description"],
                    "source": "core",
                }
                for t in core
            ],
            "skill_tools": [
                {
                    "name": t["function"]["name"],
                    "description": t["function"]["description"],
                    "source": "skill",
                }
                for t in skill_tools
            ],
            "browser_tools": [
                {
                    "name": t["function"]["name"],
                    "description": t["function"]["description"],
                    "source": "browser",
                }
                for t in browser_tools
            ],
            "mcp_tools": [t.model_dump(mode="json") for t in discovered],
            "warnings": warnings,
            "total": len(core) + len(skill_tools) + len(browser_tools) + len(mcp_schemas),
        }

    @router.get("/permissions/pending")
    async def list_pending_permissions(
        request: Request, session_id: Optional[str] = Query(default=None)
    ) -> list[dict[str, Any]]:
        return [p for p in harness.permissions.list_pending(session_id=session_id) if _owned(request, p["session_id"])]

    @router.post("/permissions/{request_id}/respond")
    async def respond_permission(request: Request, request_id: str, body: PermissionRespondBody) -> dict[str, bool]:
        _pending_of(request, request_id)
        ok = harness.permissions.resolve(request_id, body.decision, body.reason)
        if not ok:
            raise HTTPException(status_code=404, detail="Solicitud de permiso no encontrada o ya resuelta")
        return {"resolved": True}

    @router.get("/sessions/{session_id}/permissions")
    async def get_session_permissions(session_id: str) -> dict[str, list[str]]:
        return {"allows": harness.permissions.get_session_allows(session_id)}

    @router.delete("/sessions/{session_id}/permissions")
    async def clear_session_permissions(session_id: str) -> dict[str, bool]:
        harness.permissions.clear_session_allows(session_id)
        return {"cleared": True}

    def _resolve_ws(workspace: Optional[str], request: Optional[Request] = None) -> Path:
        if request is not None:
            _check_remote_workspace(request, workspace)
        cfg = harness.get_config()
        raw = (workspace or cfg.workspace_dir or harness.default_workspace).strip()
        return Path(raw).expanduser()

    @router.get("/skills")
    async def list_skills(request: Request, workspace: Optional[str] = Query(default=None)) -> list[dict[str, Any]]:
        ws_path = _resolve_ws(workspace, request)
        return [s.model_dump(mode="json") for s in harness.skills.list_skills(ws_path)]

    @router.get("/skills/{name}")
    async def get_skill(
        request: Request,
        name: str,
        workspace: Optional[str] = Query(default=None),
        scope: Optional[SkillScope] = Query(default=None),
    ) -> dict[str, Any]:
        ws_path = _resolve_ws(workspace, request)
        try:
            entry = harness.skills.get_skill(name, workspace=ws_path, scope=scope)
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        if entry is None:
            raise HTTPException(status_code=404, detail=f"Skill no encontrada: {name}")
        return entry.model_dump(mode="json")

    @router.put("/skills/{name}")
    async def save_skill(request: Request, name: str, body: SkillSaveBody) -> dict[str, Any]:
        ws_path = _resolve_ws(body.workspace or None, request)
        try:
            saved = harness.skills.save_skill(
                name=name,
                description=body.description,
                content=body.content,
                enabled=body.enabled,
                tags=body.tags,
                scope=body.scope,
                workspace=ws_path,
            )
            return saved.model_dump(mode="json")
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc

    @router.delete("/skills/{name}")
    async def delete_skill(
        request: Request,
        name: str,
        scope: SkillScope = Query(default="global"),
        workspace: str = Query(default=""),
    ) -> dict[str, bool]:
        ws_path = _resolve_ws(workspace or None, request)
        try:
            deleted = harness.skills.delete_skill(name, scope=scope, workspace=ws_path)
            return {"deleted": deleted}
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc

    @router.get("/browser/state")
    async def get_browser_state(request: Request, session_id: Optional[str] = Query(default=None)) -> dict[str, Any]:
        if session_id and not _owned(request, session_id):
            raise HTTPException(status_code=404, detail="Sesión no encontrada")
        return harness.browser.get_state(session_id=session_id or _browser_panel(request))

    @router.post("/browser/action")
    async def run_browser_action(request: Request, body: BrowserActionBody) -> dict[str, Any]:
        if body.session_id and not _owned(request, body.session_id):
            raise HTTPException(status_code=404, detail="Sesión no encontrada")
        cfg = harness.get_config()
        args = body.model_dump(exclude_none=True, exclude={"session_id"})
        res = await harness.browser.execute_action(
            args,
            headless_default=cfg.browser_headless,
            custom_binary=cfg.browser_executable,
            allow_private_network=cfg.browser_allow_private_network,
            session_id=body.session_id or _browser_panel(request) or "default",
        )
        return {
            "ok": res.ok,
            "output": res.output,
            "screenshot_url": res.screenshot_url,
            "state": res.state,
        }

    @router.get("/browser/screenshots/{filename}")
    async def get_browser_screenshot(filename: str):
        path = harness.browser.resolve_screenshot_path(filename)
        if path is None:
            raise HTTPException(status_code=404, detail="Captura no encontrada")
        return FileResponse(path, media_type="image/png")

    @router.post("/uploads")
    async def upload_image(body: UploadImageBody) -> dict[str, str]:
        mime = body.mime.strip().lower()
        raw_b64 = body.data_base64.strip()
        if raw_b64.startswith("data:") and ";base64," in raw_b64:
            hdr, raw_b64 = raw_b64.split(";base64,", 1)
            mime = hdr[5:].strip().lower() or mime
        ext = _ALLOWED_UPLOAD_MIMES.get(mime)
        if ext is None:
            raise HTTPException(status_code=400, detail=f"Formato de imagen no soportado: {mime}")
        try:
            data = base64.b64decode(raw_b64, validate=True)
        except Exception as exc:
            raise HTTPException(status_code=400, detail="Base64 inválido") from exc
        if not data or len(data) > _MAX_UPLOAD_BYTES:
            raise HTTPException(status_code=400, detail="Imagen vacía o supera el límite de 10 MiB")

        stem = re.sub(r"[^A-Za-z0-9_-]+", "_", Path(body.filename or "image").stem).strip("_")[:32] or "img"
        fname = f"{uuid.uuid4().hex[:10]}_{stem}{ext}"
        root = harness.uploads_dir.resolve()
        dest = (root / fname).resolve()
        if not dest.is_relative_to(root):
            raise HTTPException(status_code=400, detail="Nombre de archivo inválido")
        dest.write_bytes(data)
        return {
            "filename": fname,
            "path": str(dest),
            "url": f"/api/agent/uploads/{fname}",
            "mime": mime,
        }

    @router.get("/uploads/{filename}")
    async def get_uploaded_image(filename: str):
        if not re.fullmatch(r"[A-Za-z0-9_.-]+", filename):
            raise HTTPException(status_code=404, detail="Archivo no encontrado")
        root = harness.uploads_dir.resolve()
        target = (root / filename).resolve()
        if not target.is_relative_to(root) or not target.is_file():
            raise HTTPException(status_code=404, detail="Archivo no encontrado")
        return FileResponse(target)

    @router.get("/sessions")
    async def list_sessions(request: Request) -> list[dict[str, Any]]:
        account = platform_account(request.scope)
        return [
            s.model_dump(mode="json")
            for s in harness.sessions.list_sessions()
            if account is None or (account and s.owner == account)
        ]

    @router.post("/sessions")
    async def create_session(request: Request, body: CreateSessionBody) -> dict[str, Any]:
        _check_remote_workspace(request, body.workspace)
        cfg = harness.get_config()
        ws = body.workspace.strip() or cfg.workspace_dir or harness.default_workspace
        await _check_account_folder(request, ws)
        # Always who opened it: an administrator sees every chat, and must keep its own if the role changes.
        sess = harness.sessions.create_session(
            title=body.title, workspace=ws, owner=platform_user(request.scope), nda_account=platform_nda(request.scope)
        )
        return sess.model_dump(mode="json")

    @router.get("/sessions/{session_id}")
    async def get_session(session_id: str) -> dict[str, Any]:
        sess = harness.sessions.get_session(session_id)
        if sess is None:
            raise HTTPException(status_code=404, detail="Sesión no encontrada")
        # Whether a turn of it is running now (one at a time per session): a page reloaded mid-turn knows to wait.
        return {**sess.model_dump(mode="json"), "running": harness.is_running(session_id)}

    @router.patch("/sessions/{session_id}")
    async def rename_session(session_id: str, body: RenameSessionBody) -> dict[str, Any]:
        try:
            sess = harness.sessions.rename_session(session_id, body.title)
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        if sess is None:
            raise HTTPException(status_code=404, detail="Sesión no encontrada")
        return sess.model_dump(mode="json")

    @router.get("/sessions/{session_id}/models")
    async def session_models(session_id: str) -> dict[str, Any]:
        try:
            return await harness.session_models(session_id, endpoint_provider())
        except ValueError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc

    @router.put("/sessions/{session_id}/model")
    async def choose_session_model(session_id: str, body: ChooseModelBody) -> dict[str, Any]:
        # An NDA chat only takes a private model (the agent's default is checked when a turn starts).
        refusal = await harness.check_session_model(session_id, endpoint_provider(), body.model) if body.model.strip() else ""
        if refusal.startswith("[confidencial]"):
            raise HTTPException(status_code=403, detail=refusal)
        try:
            sess = harness.sessions.set_chosen_model(session_id, body.model)
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        if sess is None:
            raise HTTPException(status_code=404, detail="Sesión no encontrada")
        return {"id": sess.id, "chosen_model": sess.chosen_model}

    @router.delete("/sessions/{session_id}")
    async def delete_session(session_id: str) -> dict[str, bool]:
        harness.abort(session_id)
        deleted = harness.sessions.delete_session(session_id)
        if deleted:
            await harness.browser.close_session(session_id)  # what it had logged into goes with it
        return {"deleted": deleted}

    @router.post("/sessions/{session_id}/abort")
    async def abort_session(session_id: str) -> dict[str, bool]:
        return {"aborted": harness.abort(session_id)}

    @router.post("/sessions/{session_id}/compact")
    async def compact_session(session_id: str) -> dict[str, Any]:
        try:
            sess = await harness.compact_session(session_id, endpoint_provider())
            return sess.model_dump(mode="json")
        except SessionBusy as exc:
            # A turn (or another compaction) holds the conversation: nothing changed, try again later.
            raise HTTPException(status_code=409, detail=str(exc)) from exc
        except ValueError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc
        except Exception as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc

    @router.post("/sessions/{session_id}/run")
    async def run_agent_turn(request: Request, session_id: str, body: RunTurnBody):
        _check_remote_workspace(request, body.workspace)
        if not body.message.strip() and not body.images:
            raise HTTPException(status_code=400, detail="Mensaje vacío")
        session = harness.sessions.get_session(session_id)
        if session is None:
            raise HTTPException(status_code=404, detail="Sesión no encontrada")
        await _check_account_folder(request, harness.turn_folder(session, harness.get_config(), body.workspace))

        try:
            images = [harness.uploaded_image(img) for img in body.images]
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        if platform_nda(request.scope):
            harness.sessions.mark_nda_account(session_id)

        async def sse_gen():
            async for event in harness.run_turn(
                session_id=session_id,
                user_message=body.message,
                endpoint_info=endpoint_provider(),
                workspace_override=body.workspace,
                images=images or None,
            ):
                yield f"data: {json.dumps(event, ensure_ascii=False)}\n\n"
            yield "data: [DONE]\n\n"

        return StreamingResponse(sse_gen(), media_type="text/event-stream")

    return router
