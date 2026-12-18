"""Native Context Kernel (MCP + ck-hub) integration and NDA confidentiality guard for MicroHarness.

Implements Phase 2 of ``context-kernel/spec/ecosistema.md`` (§2, §3.4, §5):
- Streamable-HTTP MCP client introducing itself as ``micro-harness`` (``get_context``, ``read_requirements``,
  ``read_standards``, ``hub_record_turn``).
- Local ``ck-hub`` REST client for project listing, JSONL session sync/materialization, and ``HandoffBundle`` import.
- ``[confidencial]`` signal detection and turn-level lockdown of file/shell tools unless the session is explicitly
  configured as confidential on a verified loopback inference endpoint.
"""
from __future__ import annotations

import json
import urllib.parse
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Optional

import httpx

from micro_harness.local_only import is_loopback_host

CLIENT_NAME = "micro-harness"
PROTOCOL_VERSION = "2025-06-18"
CONFIDENTIAL_MARK = "[confidencial]"
MAX_REQUIREMENT_LINES = 60

# Core/skill tools that read or mutate local files or execute commands: locked on [confidencial] refusal.
CONFIDENTIAL_LOCKED_TOOLS = frozenset(
    {"read", "list_dir", "glob", "grep", "write", "edit", "bash", "skill"}
)

_TIMEOUT = httpx.Timeout(connect=4.0, read=30.0, write=10.0, pool=5.0)


class ContextKernelBridgeError(RuntimeError):
    """Error communicating with Context Kernel MCP engine or ck-hub."""

    def __init__(self, message: str, *, confidential: bool = False) -> None:
        super().__init__(message)
        self.confidential = confidential


def has_confidential_mark(text: str) -> bool:
    """Return True if *text* carries Context Kernel's ``[confidencial]`` refusal marker."""
    return CONFIDENTIAL_MARK in (text or "")


def is_loopback_endpoint(base_url: str) -> bool:
    """Return True iff *base_url* targets a local loopback host (127.0.0.1, localhost, ::1)."""
    raw = (base_url or "").strip()
    if not raw:
        return False
    host = (urllib.parse.urlsplit(raw).hostname or "").strip().lower()
    if not host:
        return False
    return is_loopback_host(host) or host.startswith("127.")


def is_verified_confidential_session(ck_confidential: bool, endpoint_base_url: str) -> bool:
    """A session may handle NDA material only when explicitly marked confidential AND routed to loopback."""
    return bool(ck_confidential and is_loopback_endpoint(endpoint_base_url))


def format_context_package(project: str, package: dict[str, Any]) -> tuple[str, list[str]]:
    """Render ``get_context`` items as ``<contexto-del-proyecto>`` (spec/ecosistema.md §2)."""
    items = [i for i in (package.get("items") or []) if isinstance(i, dict)]
    note_ids: list[str] = []
    lines = [
        f'<contexto-del-proyecto proyecto="{project}" fuente="Context Kernel">',
        "Contexto recuperado para esta pregunta. Cita las notas por su id. "
        "Los avisos indican lo que no está verificado o puede estar desfasado.",
    ]
    if not items:
        lines.append("(No hay notas relevantes para esta pregunta.)")
    for it in items:
        nid = str(it.get("note_id") or "?").strip()
        if nid and nid != "?" and nid not in note_ids:
            note_ids.append(nid)
        head = f"### {nid}"
        if it.get("section"):
            head += f" — {it['section']}"
        if it.get("granularity"):
            head += f" ({it['granularity']})"
        lines.append("")
        lines.append(head)
        if it.get("warning"):
            lines.append(f"Aviso: {it['warning']}")
        meta: list[str] = []
        if it.get("source"):
            meta.append(f"Origen: {it['source']}")
        if it.get("citations"):
            meta.append("Citas: " + ", ".join(str(c) for c in it["citations"]))
        if meta:
            lines.append(" · ".join(meta))
        if it.get("content"):
            lines.append(str(it["content"]).strip())
    lines.append("</contexto-del-proyecto>")
    return "\n".join(lines), note_ids


def format_project_specs(
    project: str,
    reqs: Optional[dict[str, Any]],
    stds: Optional[dict[str, Any]],
) -> str:
    """Render ``<requisitos-del-proyecto>`` and ``<perfil-tecnico>`` blocks (spec/ecosistema.md §2)."""
    lines: list[str] = []
    if reqs and reqs.get("status") in ("vigente", "no-valido"):
        attrs = f'proyecto="{project}" estado="{reqs.get("status")}"'
        if reqs.get("digest"):
            attrs += f' huella="{str(reqs["digest"])[:12]}"'
        lines.append(f"<requisitos-del-proyecto {attrs}>")
        if reqs.get("status") == "no-valido":
            errs = "; ".join(str(e) for e in (reqs.get("errors") or []))
            lines.append(f"ATENCIÓN: las especificaciones del proyecto no son válidas: {errs}")
        lines.append("Todo cambio debe cumplir estos requisitos; cita sus ids.")
        count = 0
        for cap in reqs.get("capabilities") or []:
            if not isinstance(cap, dict):
                continue
            for r in cap.get("requirements") or []:
                if not isinstance(r, dict) or count >= MAX_REQUIREMENT_LINES:
                    break
                scenarios = len(r.get("scenarios") or [])
                suffix = "" if scenarios == 1 else "s"
                lines.append(f"- {r.get('id')}: {r.get('name')} ({scenarios} escenario{suffix})")
                count += 1
        total = int(reqs.get("count") or count)
        if total > count:
            lines.append(f"(y {total - count} más)")
        lines.append("</requisitos-del-proyecto>")

    if stds and stds.get("status") in ("vigente", "borrador", "no-valido"):
        lines.append(f'<perfil-tecnico proyecto="{project}" estado="{stds.get("status")}">')
        if stds.get("status") == "no-valido":
            errs = "; ".join(str(e) for e in (stds.get("errors") or []))
            lines.append(f"ATENCIÓN: el perfil técnico no es válido: {errs}")
        for c in stds.get("components") or []:
            if not isinstance(c, dict):
                continue
            naming = ", ".join(f"{k}={v}" for k, v in (c.get("naming") or {}).items())
            runtime = f" ({c['runtime']})" if c.get("runtime") else ""
            naming_part = f"; nombres: {naming}" if naming else ""
            lines.append(f"- {c.get('id')} [{c.get('path')}]: {c.get('language')}{runtime}{naming_part}")
        for r in stds.get("rules") or []:
            if not isinstance(r, dict):
                continue
            lines.append(f"- Prohibido ({r.get('id')}): {r.get('description')}")
        lines.append("</perfil-tecnico>")
    return "\n".join(lines)


@dataclass
class TurnContextResult:
    block: str = ""
    note_ids: list[str] = field(default_factory=list)
    notes_count: int = 0


class ContextKernelBridge:
    """Async client for Context Kernel streamable-HTTP MCP engines and ``ck-hub`` REST API."""

    def __init__(
        self,
        *,
        transport: Optional[httpx.AsyncBaseTransport] = None,
        client_version: str = "1.0.4",
    ) -> None:
        self._transport = transport
        self._client_version = client_version

    @staticmethod
    def _parse_mcp_response(resp: httpx.Response, request_id: int) -> dict[str, Any]:
        ctype = resp.headers.get("content-type", "").lower()
        messages: list[Any] = []
        if "text/event-stream" in ctype:
            for line in resp.text.splitlines():
                if line.startswith("data:"):
                    raw = line[5:].strip()
                    if raw:
                        try:
                            messages.append(json.loads(raw))
                        except ValueError:
                            continue
        else:
            try:
                parsed = resp.json()
            except ValueError as exc:
                raise ContextKernelBridgeError(
                    f"Respuesta no válida del motor Context Kernel (HTTP {resp.status_code})."
                ) from exc
            messages = parsed if isinstance(parsed, list) else [parsed]
        for msg in messages:
            if isinstance(msg, dict) and msg.get("id") == request_id:
                return msg
        raise ContextKernelBridgeError("El motor Context Kernel no devolvió respuesta JSON-RPC.")

    async def call_mcp_tool(
        self,
        mcp_url: str,
        token: str,
        tool_name: str,
        arguments: dict[str, Any],
    ) -> dict[str, Any]:
        clean_url = (mcp_url or "").strip()
        if not clean_url:
            raise ContextKernelBridgeError("URL del motor MCP de Context Kernel vacía.")
        headers = {
            "Content-Type": "application/json",
            "Accept": "application/json, text/event-stream",
        }
        if token:
            headers["Authorization"] = f"Bearer {token}"

        try:
            async with httpx.AsyncClient(
                timeout=_TIMEOUT,
                transport=self._transport,
                follow_redirects=False,
            ) as http:
                init_resp = await http.post(
                    clean_url,
                    headers=headers,
                    json={
                        "jsonrpc": "2.0",
                        "id": 1,
                        "method": "initialize",
                        "params": {
                            "protocolVersion": PROTOCOL_VERSION,
                            "capabilities": {},
                            "clientInfo": {"name": CLIENT_NAME, "version": self._client_version},
                        },
                    },
                )
                if init_resp.status_code == 401:
                    raise ContextKernelBridgeError("El motor Context Kernel rechazó el token Bearer (401).")
                if init_resp.status_code >= 400:
                    raise ContextKernelBridgeError(
                        f"El motor Context Kernel respondió HTTP {init_resp.status_code} al iniciar sesión."
                    )
                init_msg = self._parse_mcp_response(init_resp, 1)
                if "error" in init_msg:
                    err_txt = str(init_msg["error"].get("message") or "")
                    raise ContextKernelBridgeError(err_txt, confidential=has_confidential_mark(err_txt))

                sid = init_resp.headers.get("mcp-session-id") or init_resp.headers.get("Mcp-Session-Id")
                proto = str((init_msg.get("result") or {}).get("protocolVersion") or PROTOCOL_VERSION)
                call_headers = dict(headers)
                if sid:
                    call_headers["Mcp-Session-Id"] = sid
                    call_headers["MCP-Protocol-Version"] = proto

                await http.post(
                    clean_url,
                    headers=call_headers,
                    json={"jsonrpc": "2.0", "method": "notifications/initialized"},
                )

                call_resp = await http.post(
                    clean_url,
                    headers=call_headers,
                    json={
                        "jsonrpc": "2.0",
                        "id": 2,
                        "method": "tools/call",
                        "params": {"name": tool_name, "arguments": arguments},
                    },
                )
                if call_resp.status_code == 401:
                    raise ContextKernelBridgeError("El motor Context Kernel rechazó el token Bearer (401).")
                if call_resp.status_code >= 400:
                    raise ContextKernelBridgeError(f"El motor Context Kernel respondió HTTP {call_resp.status_code}.")
                msg = self._parse_mcp_response(call_resp, 2)
        except httpx.HTTPError as exc:
            raise ContextKernelBridgeError(
                f"No se pudo conectar con el motor Context Kernel ({type(exc).__name__})."
            ) from exc

        if "error" in msg:
            err_txt = str(msg["error"].get("message") or "")
            raise ContextKernelBridgeError(err_txt, confidential=has_confidential_mark(err_txt))

        result = msg.get("result") or {}
        texts = [
            str(c.get("text") or "")
            for c in (result.get("content") or [])
            if isinstance(c, dict) and c.get("type") == "text"
        ]
        joined = "\n".join(texts).strip()
        if result.get("isError"):
            raise ContextKernelBridgeError(
                joined or "Error del motor Context Kernel.",
                confidential=has_confidential_mark(joined),
            )
        structured = result.get("structuredContent")
        if isinstance(structured, dict):
            inner = structured.get("result")
            return inner if isinstance(inner, dict) and len(structured) == 1 else structured
        try:
            parsed = json.loads(joined)
        except ValueError as exc:
            raise ContextKernelBridgeError("El motor Context Kernel devolvió contenido no JSON.") from exc
        if not isinstance(parsed, dict):
            return {"result": parsed}
        return parsed

    async def fetch_turn_context(
        self,
        project: str,
        query: str,
        *,
        mcp_url: str,
        token: str = "",
        include_specs: bool = True,
        token_budget: int = 3200,
    ) -> TurnContextResult:
        clean_proj = (project or "").strip()
        clean_query = (query or "").strip()
        if not clean_proj or not clean_query:
            return TurnContextResult()

        package = await self.call_mcp_tool(
            mcp_url,
            token,
            "get_context",
            {"query": clean_query, "token_budget": max(400, int(token_budget)), "projects": [clean_proj]},
        )
        if package.get("confidencial"):
            raise ContextKernelBridgeError(
                f"{CONFIDENTIAL_MARK} {package['confidencial']}",
                confidential=True,
            )

        ctx_block, note_ids = format_context_package(clean_proj, package)
        parts = [ctx_block]
        if include_specs:
            reqs: Optional[dict[str, Any]] = None
            stds: Optional[dict[str, Any]] = None
            try:
                reqs = await self.call_mcp_tool(mcp_url, token, "read_requirements", {"project": clean_proj})
            except ContextKernelBridgeError as exc:
                if exc.confidential:
                    raise
            try:
                stds = await self.call_mcp_tool(mcp_url, token, "read_standards", {"project": clean_proj})
            except ContextKernelBridgeError as exc:
                if exc.confidential:
                    raise
            specs_block = format_project_specs(clean_proj, reqs, stds)
            if specs_block:
                parts.append(specs_block)

        return TurnContextResult(
            block="\n\n".join(parts),
            note_ids=note_ids,
            notes_count=len(package.get("items") or []),
        )

    async def record_turn_mcp(
        self,
        mcp_url: str,
        token: str,
        *,
        session_id: str,
        role: str,
        content: str,
        workspace: str = "",
        citations: Optional[list[str]] = None,
        files_touched: Optional[list[str]] = None,
        materialize: bool = False,
    ) -> dict[str, Any]:
        return await self.call_mcp_tool(
            mcp_url,
            token,
            "hub_record_turn",
            {
                "session_id": session_id,
                "agent": CLIENT_NAME,
                "role": role,
                "content": content,
                "workspace": workspace,
                "citations": citations,
                "files_touched": files_touched,
                "materialize": materialize,
            },
        )

    # ── ck-hub local REST API ────────────────────────────────────────────
    async def list_projects(self, hub_url: str) -> dict[str, Any]:
        base = (hub_url or "").strip().rstrip("/")
        if not base:
            return {"hub_reachable": False, "items": [], "count": 0, "error": "URL de ck-hub no configurada."}
        try:
            async with httpx.AsyncClient(
                timeout=httpx.Timeout(3.0),
                transport=self._transport,
                follow_redirects=False,
            ) as http:
                resp = await http.get(f"{base}/api/projects", headers={"Accept": "application/json"})
                if resp.status_code >= 400:
                    return {
                        "hub_reachable": False,
                        "items": [],
                        "count": 0,
                        "error": f"ck-hub respondió HTTP {resp.status_code}.",
                    }
                data = resp.json()
                items = data.get("items") if isinstance(data, dict) else []
                return {
                    "hub_reachable": True,
                    "items": items if isinstance(items, list) else [],
                    "count": int(data.get("count") or len(items or [])),
                }
        except (httpx.HTTPError, ValueError) as exc:
            return {"hub_reachable": False, "items": [], "count": 0, "error": str(exc)}

    async def sync_session_to_hub(
        self,
        hub_url: str,
        *,
        project_id: str,
        session_file: Path,
        materialize: bool = True,
    ) -> dict[str, Any]:
        base = (hub_url or "").strip().rstrip("/")
        if not base:
            raise ContextKernelBridgeError("URL de ck-hub vacía.")
        clean_pid = (project_id or "").strip()
        if not clean_pid:
            raise ContextKernelBridgeError("Falta project_id para sincronizar la sesión en ck-hub.")
        url = f"{base}/api/projects/{urllib.parse.quote(clean_pid, safe='')}/sessions/import"
        payload = {
            "path": str(session_file),
            "agent": CLIENT_NAME,
            "materialize": materialize,
            "force": True,
        }
        try:
            async with httpx.AsyncClient(
                timeout=_TIMEOUT,
                transport=self._transport,
                follow_redirects=False,
            ) as http:
                resp = await http.post(url, json=payload, headers={"Accept": "application/json"})
        except httpx.HTTPError as exc:
            raise ContextKernelBridgeError(f"No se pudo contactar con ck-hub ({type(exc).__name__}).") from exc

        try:
            data = resp.json()
        except ValueError:
            data = {"error": resp.text or f"HTTP {resp.status_code}"}
        if resp.status_code >= 400:
            msg = str(data.get("error") or data.get("detail") or f"HTTP {resp.status_code}")
            raise ContextKernelBridgeError(msg, confidential=has_confidential_mark(msg))
        return data if isinstance(data, dict) else {"result": data}

    async def fetch_handoff(
        self,
        hub_url: str,
        *,
        source_session_id: str,
        project_id: str = "",
        token_budget: int = 2000,
    ) -> dict[str, Any]:
        base = (hub_url or "").strip().rstrip("/")
        if not base:
            raise ContextKernelBridgeError("URL de ck-hub vacía.")
        sid = urllib.parse.quote((source_session_id or "").strip(), safe="")
        if not sid:
            raise ContextKernelBridgeError("Falta source_session_id para importar el relevo.")
        clean_pid = (project_id or "").strip()
        if clean_pid:
            pid = urllib.parse.quote(clean_pid, safe="")
            url = f"{base}/api/projects/{pid}/sessions/{sid}/handoff"
        else:
            url = f"{base}/api/sessions/{sid}/handoff"
        payload = {"target_agent": CLIENT_NAME, "token_budget": max(128, int(token_budget))}
        try:
            async with httpx.AsyncClient(
                timeout=_TIMEOUT,
                transport=self._transport,
                follow_redirects=False,
            ) as http:
                resp = await http.post(url, json=payload, headers={"Accept": "application/json"})
        except httpx.HTTPError as exc:
            raise ContextKernelBridgeError(f"No se pudo contactar con ck-hub ({type(exc).__name__}).") from exc

        try:
            data = resp.json()
        except ValueError:
            data = {"error": resp.text or f"HTTP {resp.status_code}"}
        if resp.status_code >= 400:
            msg = str(data.get("error") or data.get("detail") or f"HTTP {resp.status_code}")
            raise ContextKernelBridgeError(msg, confidential=has_confidential_mark(msg))
        if not isinstance(data, dict):
            raise ContextKernelBridgeError("Respuesta de relevo no válida desde ck-hub.")
        return data
