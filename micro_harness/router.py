"""FastAPI router exposing micro_harness (prompts, MCP, sessions, streaming run)."""
from __future__ import annotations

import json
from typing import Any, Callable, Literal, Optional

from fastapi import APIRouter, HTTPException, Query
from fastapi.responses import StreamingResponse
from pydantic import BaseModel

from micro_harness.engine import AgentConfig, AgentHarness, EndpointInfo
from micro_harness.mcp_client import MCPServerConfig
from micro_harness.providers import (
    detect_omnillm_server,
    get_provider_catalog,
    get_provider_info,
    test_provider_connection,
)
from micro_harness.secrets import is_masked_or_empty
from micro_harness.tools import CORE_TOOL_SCHEMAS


class ProviderTestBody(BaseModel):
    base_url: Optional[str] = None
    api_key: Optional[str] = None
    api_format: Optional[Literal["openai", "anthropic"]] = None


class PromptUpdateBody(BaseModel):
    content: str


class CreateSessionBody(BaseModel):
    title: str = "Nueva sesión"
    workspace: str = ""


class RunTurnBody(BaseModel):
    message: str
    workspace: Optional[str] = None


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
    router = APIRouter(tags=["micro-harness"])

    @router.get("/status")
    async def agent_status() -> dict[str, Any]:
        base_ep = endpoint_provider()
        ep = harness.resolve_endpoint(base_ep)
        cfg = harness.get_config()
        servers = harness.mcp.list_servers()
        return {
            "ready": ep.ready and bool(ep.base_url),
            "base_url": ep.base_url,
            "model": ep.model,
            "engine": ep.engine,
            "reason": ep.reason,
            "workspace_dir": cfg.workspace_dir,
            "mcp_count": len([s for s in servers if s.enabled]),
            "active_provider": ep.provider_id,
            "provider_name": ep.provider_name,
            "api_format": ep.api_format,
            "standalone": base_ep.engine == "standalone",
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
        base_url = (
            (body.base_url if body and body.base_url is not None else None)
            or (ucfg.base_url if ucfg else "")
            or (pinfo.default_base_url if pinfo else "")
        )
        incoming_key = body.api_key if body else None
        api_key = (
            incoming_key
            if (incoming_key is not None and not is_masked_or_empty(incoming_key))
            else (ucfg.api_key if ucfg else "")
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
        harness.save_config(cfg)
        return harness.get_config_masked()

    @router.get("/workspace/trust")
    async def get_workspace_trust(workspace: Optional[str] = Query(default=None)) -> dict[str, Any]:
        return harness.get_workspace_trust(workspace)

    @router.post("/workspace/trust")
    async def set_workspace_trust(body: WorkspaceTrustBody) -> dict[str, Any]:
        return harness.trust_workspace(body.workspace, trusted=body.trusted)

    @router.get("/approvals")
    async def list_approvals() -> list[dict[str, Any]]:
        return harness.list_pending_approvals()

    @router.post("/approvals/{approval_id}")
    async def respond_approval(approval_id: str, body: ToolApprovalBody) -> dict[str, bool]:
        ok = harness.resolve_approval(approval_id, body.decision)
        if not ok:
            raise HTTPException(status_code=404, detail="Solicitud de aprobación no encontrada")
        return {"ok": True}

    @router.get("/prompts")
    async def list_prompts() -> list[dict[str, Any]]:
        return [p.model_dump(mode="json") for p in harness.prompts.list_prompts()]

    @router.get("/prompts/rendered")
    async def preview_rendered_prompt(workspace: Optional[str] = Query(default=None)) -> dict[str, Any]:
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
        return [s.model_dump(mode="json") for s in harness.mcp.list_servers()]

    @router.put("/mcp")
    async def save_mcp_servers(servers: list[MCPServerConfig]) -> list[dict[str, Any]]:
        saved = harness.mcp.save_servers(servers)
        return [s.model_dump(mode="json") for s in saved]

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
            "mcp_tools": [t.model_dump(mode="json") for t in discovered],
            "warnings": warnings,
            "total": len(core) + len(mcp_schemas),
        }

    @router.get("/sessions")
    async def list_sessions() -> list[dict[str, Any]]:
        return [s.model_dump(mode="json") for s in harness.sessions.list_sessions()]

    @router.post("/sessions")
    async def create_session(body: CreateSessionBody) -> dict[str, Any]:
        cfg = harness.get_config()
        ws = body.workspace.strip() or cfg.workspace_dir or harness.default_workspace
        sess = harness.sessions.create_session(title=body.title, workspace=ws)
        return sess.model_dump(mode="json")

    @router.get("/sessions/{session_id}")
    async def get_session(session_id: str) -> dict[str, Any]:
        sess = harness.sessions.get_session(session_id)
        if sess is None:
            raise HTTPException(status_code=404, detail="Sesión no encontrada")
        return sess.model_dump(mode="json")

    @router.delete("/sessions/{session_id}")
    async def delete_session(session_id: str) -> dict[str, bool]:
        return {"deleted": harness.sessions.delete_session(session_id)}

    @router.post("/sessions/{session_id}/abort")
    async def abort_session(session_id: str) -> dict[str, bool]:
        return {"aborted": harness.abort(session_id)}

    @router.post("/sessions/{session_id}/compact")
    async def compact_session(session_id: str) -> dict[str, Any]:
        try:
            sess = await harness.compact_session(session_id, endpoint_provider())
            return sess.model_dump(mode="json")
        except ValueError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc
        except Exception as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc

    @router.post("/sessions/{session_id}/run")
    async def run_agent_turn(session_id: str, body: RunTurnBody):
        if not body.message.strip():
            raise HTTPException(status_code=400, detail="Mensaje vacío")
        if harness.sessions.get_session(session_id) is None:
            raise HTTPException(status_code=404, detail="Sesión no encontrada")

        async def sse_gen():
            async for event in harness.run_turn(
                session_id=session_id,
                user_message=body.message,
                endpoint_info=endpoint_provider(),
                workspace_override=body.workspace,
            ):
                yield f"data: {json.dumps(event, ensure_ascii=False)}\n\n"
            yield "data: [DONE]\n\n"

        return StreamingResponse(sse_gen(), media_type="text/event-stream")

    return router
