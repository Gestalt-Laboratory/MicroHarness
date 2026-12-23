"""Three-mode action permission system (strict, balanced, allow_all) for MicroHarness."""
from __future__ import annotations

import asyncio
import threading
import time
import uuid
from dataclasses import dataclass, field
from typing import Any, Literal, Optional

from micro_harness.browser import extract_url_origin, validate_browser_url

PermissionMode = Literal["strict", "balanced", "allow_all"]
RiskLevel = Literal["read", "write", "execute", "browser_read", "browser_interact", "mcp"]
PermissionDecision = Literal["allow_once", "allow_session", "deny"]

# Asked every time: a global skill, a browser action whose site isn't known (it would approve any site), and a file with
# credentials or that runs by itself (`tools.guarded_access`).
GUARDED_SCOPE = "tool:guarded"
NEVER_SESSION_ALLOW_SCOPES: frozenset[str] = frozenset(
    {"skill:write:global", "browser:interact", "browser:eval", GUARDED_SCOPE}
)

PERMISSION_MODE_LABELS: dict[PermissionMode, str] = {
    "strict": "Estricto (pedir permiso por acción)",
    "balanced": "Laxo (lecturas automáticas, pedir cambios/ejecución)",
    "allow_all": "Todo permitido (autónomo)",
}


def _short_arg(val: Any, max_len: int = 80) -> str:
    txt = str(val or "").strip().replace("\n", " ")
    return txt if len(txt) <= max_len else txt[: max_len - 3] + "..."


def _opened_origin(raw_url: str) -> str:
    """The site `open` goes to, read from the address the browser is given (`foro.es` is `https://foro.es`), or ""."""
    try:
        return extract_url_origin(validate_browser_url(raw_url, allow_private_network=True))
    except ValueError:
        return ""


def classify_tool_action(
    tool_name: str,
    arguments: dict[str, Any],
    mcp_target: Optional[tuple[str, str]] = None,
    *,
    browser_current_origin: str = "",
    skill_scope_hint: str = "",
) -> tuple[RiskLevel, str, str]:
    """Classify a tool call into `(risk_level, session_scope_key, human_summary)`."""
    args = arguments or {}

    if tool_name in ("read", "list_dir", "glob", "grep"):
        target = _short_arg(args.get("path") or args.get("pattern") or ".")
        return "read", f"tool:{tool_name}", f"Lectura con `{tool_name}` en `{target}`"

    if tool_name in ("write", "edit"):
        target = _short_arg(args.get("path") or "")
        verb = "Escribir archivo" if tool_name == "write" else "Editar archivo"
        return "write", f"tool:{tool_name}", f"{verb} `{target}`"

    if tool_name == "bash":
        cmd = _short_arg(args.get("command") or "", 100)
        return "execute", "tool:bash", f"Ejecutar comando: `{cmd}`"

    if tool_name == "skill":
        action = str(args.get("action") or "list").strip().lower()
        name = _short_arg(args.get("name") or "")
        if action in ("list", "read"):
            label = "Listar skills" if action == "list" else f"Leer skill `{name}`"
            return "read", "skill:read", label
        raw_scope = str(args.get("scope") or "").strip().lower()
        eff_scope = raw_scope if raw_scope in ("global", "workspace") else (skill_scope_hint or "workspace")
        if eff_scope == "global":
            preview = _short_arg(args.get("description") or args.get("content") or "", 100)
            detail = f" — {preview}" if preview else ""
            return (
                "write",
                "skill:write:global",
                f"[ÁMBITO GLOBAL] Skill `{action}` `{name}` (afecta a todas las sesiones){detail}".strip(),
            )
        return "write", "skill:write:workspace", f"[workspace] Skill `{action}` {f'`{name}`' if name else ''}".strip()

    if tool_name == "browser":
        action = str(args.get("action") or "snapshot").strip().lower()
        subaction = str(args.get("subaction") or "list").strip().lower()
        opens = action == "open" or (action == "tabs" and subaction == "new")
        # Only those go to the model's `url`: any other action happens in the page the session has open, so an approval
        # for one site can't be spent on another by writing its address in `url`.
        target_origin = _opened_origin(str(args.get("url") or "")) if opens else browser_current_origin
        if action in ("snapshot", "screenshot", "get_text"):
            return "browser_read", "browser:read", f"Navegador: lectura ({action})"
        if action == "tabs" and subaction == "list":
            return "browser_read", "browser:read", "Navegador: listar pestañas"
        if action == "eval":
            snippet = _short_arg(args.get("script") or "", 80)
            scope_key = f"browser:eval:{target_origin}" if target_origin else "browser:eval"
            return "execute", scope_key, f"Navegador: ejecutar JS (`{snippet}`)"
        detail = _short_arg((args.get("url") if opens else "") or args.get("selector") or args.get("text") or args.get("ref") or "")
        if not opens and target_origin:
            detail = f"{detail} en {target_origin}".strip()
        scope_key = f"browser:interact:{target_origin}" if target_origin else "browser:interact"
        return (
            "browser_interact",
            scope_key,
            f"Navegador: {action}" + (f" ({detail})" if detail else ""),
        )

    args_preview = _short_arg(args, 100) if args else ""
    if mcp_target is not None:
        srv_name, orig_tool = mcp_target
        detail = f"({args_preview})" if args_preview else "()"
        return "mcp", f"mcp:{srv_name}/{orig_tool}", f"Ejecutar herramienta MCP `{srv_name}.{orig_tool}` {detail}".strip()
    detail = f" con {args_preview}" if args_preview else ""
    return "mcp", f"mcp:{tool_name}", f"Ejecutar herramienta MCP `{tool_name}`{detail}"


@dataclass
class PendingPermission:
    request_id: str
    session_id: str
    tool_name: str
    arguments: dict[str, Any]
    risk: RiskLevel
    scope_key: str
    summary: str
    created_at: float
    future: asyncio.Future[tuple[PermissionDecision, str]]
    loop: asyncio.AbstractEventLoop = field(repr=False)

    def to_public_dict(self) -> dict[str, Any]:
        return {
            "request_id": self.request_id,
            "session_id": self.session_id,
            "tool_name": self.tool_name,
            "arguments": self.arguments,
            "risk": self.risk,
            "scope_key": self.scope_key,
            "summary": self.summary,
            "created_at": self.created_at,
        }


class PermissionManager:
    """Manages interactive per-action approvals and per-session allow-lists."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._session_allows: dict[str, set[str]] = {}
        self._pending: dict[str, PendingPermission] = {}

    def needs_confirmation(
        self,
        mode: PermissionMode,
        session_id: str,
        risk: RiskLevel,
        scope_key: str,
    ) -> bool:
        if mode == "allow_all":
            return False
        if scope_key in NEVER_SESSION_ALLOW_SCOPES:
            return True
        with self._lock:
            if scope_key in self._session_allows.get(session_id, set()):
                return False
        if mode == "strict":
            return True
        # "balanced" (laxo): auto-allow safe read-only operations
        return risk not in ("read", "browser_read")

    def grant_session_allow(self, session_id: str, scope_key: str) -> None:
        if scope_key in NEVER_SESSION_ALLOW_SCOPES:
            return
        with self._lock:
            self._session_allows.setdefault(session_id, set()).add(scope_key)

    def get_session_allows(self, session_id: str) -> list[str]:
        with self._lock:
            return sorted(self._session_allows.get(session_id, set()))

    def clear_session_allows(self, session_id: str) -> None:
        with self._lock:
            self._session_allows.pop(session_id, None)

    def create_request(
        self,
        session_id: str,
        tool_name: str,
        arguments: dict[str, Any],
        risk: RiskLevel,
        scope_key: str,
        summary: str,
    ) -> tuple[dict[str, Any], asyncio.Future[tuple[PermissionDecision, str]]]:
        loop = asyncio.get_running_loop()
        fut: asyncio.Future[tuple[PermissionDecision, str]] = loop.create_future()
        req = PendingPermission(
            request_id=f"perm_{uuid.uuid4().hex[:12]}",
            session_id=session_id,
            tool_name=tool_name,
            arguments=dict(arguments or {}),
            risk=risk,
            scope_key=scope_key,
            summary=summary,
            created_at=time.time(),
            future=fut,
            loop=loop,
        )
        with self._lock:
            self._pending[req.request_id] = req
        return req.to_public_dict(), fut

    def resolve(self, request_id: str, decision: PermissionDecision, reason: str = "") -> bool:
        with self._lock:
            req = self._pending.pop(request_id, None)
            if req is None:
                return False
            if decision == "allow_session":
                self._session_allows.setdefault(req.session_id, set()).add(req.scope_key)

        def _set_result() -> None:
            if not req.future.done():
                req.future.set_result((decision, reason.strip()))

        try:
            running = asyncio.get_running_loop()
            if running is req.loop:
                _set_result()
            else:
                req.loop.call_soon_threadsafe(_set_result)
        except RuntimeError:
            req.loop.call_soon_threadsafe(_set_result)
        return True

    def cancel_session(self, session_id: str, reason: str = "Ejecución detenida por el usuario.") -> int:
        to_cancel: list[PendingPermission] = []
        with self._lock:
            for rid, req in list(self._pending.items()):
                if req.session_id == session_id:
                    to_cancel.append(self._pending.pop(rid))
        for req in to_cancel:
            def _cancel(r: PendingPermission = req) -> None:
                if not r.future.done():
                    r.future.set_result(("deny", reason))

            try:
                running = asyncio.get_running_loop()
                if running is req.loop:
                    _cancel()
                else:
                    req.loop.call_soon_threadsafe(_cancel)
            except RuntimeError:
                req.loop.call_soon_threadsafe(_cancel)
        return len(to_cancel)

    def get_pending(self, request_id: str) -> Optional[PendingPermission]:
        with self._lock:
            return self._pending.get(request_id)

    def list_pending(self, session_id: Optional[str] = None) -> list[dict[str, Any]]:
        with self._lock:
            items = [
                req.to_public_dict()
                for req in self._pending.values()
                if session_id is None or req.session_id == session_id
            ]
        items.sort(key=lambda x: x["created_at"])
        return items
