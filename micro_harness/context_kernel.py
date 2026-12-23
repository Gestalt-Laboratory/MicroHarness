"""Native Context Kernel (MCP + ck-hub) integration and NDA confidentiality guard for MicroHarness.

Implements Phase 2 of ``context-kernel/spec/ecosistema.md`` (§2, §3.4, §5):
- Streamable-HTTP MCP client introducing itself as ``micro-harness`` (``get_context``, ``read_requirements``,
  ``read_standards``, ``hub_record_turn``).
- Local ``ck-hub`` REST client for project listing, JSONL session sync/materialization, and ``HandoffBundle`` import.
- ``[confidencial]`` signal detection and turn-level lockdown of file/shell tools unless the session is explicitly
  configured as confidential on a verified local inference endpoint (``is_verified_confidential_endpoint``).
"""
from __future__ import annotations

import asyncio
import dataclasses
import hashlib
import ipaddress
import json
import os
import socket
import time
import urllib.parse
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Optional

import httpx

from micro_harness.local_only import is_loopback_host
from micro_harness.strict.phases import confidential_env

CLIENT_NAME = "micro-harness"
PROTOCOL_VERSION = "2025-06-18"
CONFIDENTIAL_MARK = "[confidencial]"
MAX_REQUIREMENT_LINES = 60

# Core/skill tools that read or mutate local files or execute commands. Kept for compatibility: light mode's lock
# (`confidential_lock_denial`) now denies every tool but the read-only Context Kernel ones.
CONFIDENTIAL_LOCKED_TOOLS = frozenset(
    {"read", "list_dir", "glob", "grep", "write", "edit", "bash", "skill"}
)

# Read-only Context Kernel engine tools (the strict gate's ENGINE_READ_TOOLS): still allowed under the lock.
CK_READ_ONLY_TOOLS = frozenset(
    {
        "get_context",
        "search",
        "read_note",
        "neighbors",
        "explain",
        "hub_search_sessions",
        "hub_get_handoff",
        "read_requirements",
        "read_standards",
    }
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
    """Return True iff *base_url* targets a local loopback host (`localhost`, 127.0.0.0/8, ``::1``)."""
    raw = (base_url or "").strip()
    if not raw:
        return False
    try:
        host = (urllib.parse.urlsplit(raw).hostname or "").strip().lower()
    except ValueError:
        return False
    return bool(host) and is_loopback_host(host)


# OmniLLm's unified router (spec/ecosistema.md §1). With `X-OmniLLm-Confidencial: 1` on a request it refuses with 403
# any backend that isn't private (§3): no automatic fallback to the cloud.
OMNILLM_ROUTER_PORT = 7870
CONFIDENTIAL_HEADER = "X-OmniLLm-Confidencial"
# The project a request is for, for OmniLLm's usage ledger (tokens and cost per project). Sent only to OmniLLm's
# routers: a third-party API never learns a project's name.
PROJECT_HEADER = "X-OmniLLm-Project"
# The context mode of each request (spec/ecosistema.md §2): «Laxo» = `ligero`, «Estricto» = `estricto`. The router
# injects the project's context with it (a project may fix it in the hub).
CONTEXT_MODE_HEADER = "X-OmniLLm-Context"
ROUTER_CONTEXT_TTL_S = 60.0
_router_context: dict[str, tuple[float, frozenset[str]]] = {}
# OmniLLm lets its router listen on another port: these name it (comma separated; `omnillm_router_ports` in the
# settings too, which only this machine can change). 7870, its default, always counts.
ROUTER_PORTS_ENV = "MICROHARNESS_OMNILLM_ROUTER_PORTS"
_configured_router_ports: frozenset[int] = frozenset()


def _valid_ports(values: Any) -> frozenset[int]:
    out: set[int] = set()
    for raw in values or []:
        try:
            port = int(str(raw).strip())
        except (TypeError, ValueError):
            continue
        if 0 < port < 65536:
            out.add(port)
    return frozenset(out)


def set_router_ports(ports: Any) -> None:
    """The router ports from the settings (`AgentConfig.omnillm_router_ports`), for this process."""
    global _configured_router_ports
    _configured_router_ports = _valid_ports(ports)


def omnillm_router_ports(environ: Optional[dict[str, str]] = None) -> frozenset[int]:
    src = os.environ if environ is None else environ
    from_env = _valid_ports(str(src.get(ROUTER_PORTS_ENV, "") or "").split(","))
    return frozenset({OMNILLM_ROUTER_PORT}) | from_env | _configured_router_ports


def is_omnillm_router_endpoint(base_url: str) -> bool:
    """True when *base_url* is OmniLLm's router on this machine: loopback and one of its ports (7870 by default,
    plus those named in MICROHARNESS_OMNILLM_ROUTER_PORTS or the settings)."""
    if not is_loopback_endpoint(base_url):
        return False
    try:
        return urllib.parse.urlsplit(base_url.strip()).port in omnillm_router_ports()
    except ValueError:
        return False


ROUTER_OF_ANOTHER_USER = (
    "En el puerto del router de OmniLLm de este equipo escucha un programa de otro usuario: no se le envían ni tu clave "
    "ni la conversación. Cierra ese programa, o arranca tu OmniLLm en otro puerto y declara ese puerto en Ajustes."
)
_TCP_TABLES = ("/proc/net/tcp", "/proc/net/tcp6")
_LOOPBACK_V6 = "0" * 24 + "01000000"


def router_of_another_user(base_url: str) -> bool:
    """Linux: whether a program of another user (root aside: it reads everything anyway) listens on the port of this
    machine's router; it would get the key and the chats. False where the system doesn't tell (macOS, Windows)."""
    if not is_omnillm_router_endpoint(base_url):
        return False
    port, uids = urllib.parse.urlsplit(base_url.strip()).port, set()
    for table in _TCP_TABLES:
        try:
            rows = Path(table).read_text(encoding="ascii").splitlines()[1:]
        except OSError:
            continue
        for cols in map(str.split, rows):
            address, _, hex_port = cols[1].rpartition(":")
            here = not address.strip("0") or address == _LOOPBACK_V6 or address.endswith("7F")  # any address, or 127.*
            if cols[3] == "0A" and int(hex_port, 16) == port and here:  # 0A: listening
                uids.add(int(cols[7]))
    return bool(uids) and not uids <= {0, os.getuid()}


# OmniLLm's router on another company machine (a server): only one the user declared in the settings
# (`omnillm_remote_routers`, changed only from this machine), on a private address, and only once it confirms that the
# session's key is one of its NDA clients — the router then sends that key only to private backends, whatever the
# request says (`GET /v1/omnillm/client`). The check is cached for a while per router and key.
REMOTE_VERIFY_TTL_S = 600.0
_remote_routers: tuple[tuple[str, str, int], ...] = ()
_remote_verified: dict[str, float] = {}


def _origin(url: str) -> Optional[tuple[str, str, int]]:
    try:
        parts = urllib.parse.urlsplit((url or "").strip())
        port = parts.port
    except ValueError:
        return None
    host = (parts.hostname or "").strip().lower().rstrip(".")
    if parts.scheme not in ("http", "https") or not host:
        return None
    return parts.scheme, host, port or (443 if parts.scheme == "https" else 80)


def remote_router_error(url: str) -> str:
    """Why *url* can't be a remote router, or "": an http(s) URL of another machine (no path needed)."""
    origin = _origin(url)
    if origin is None:
        return f"«{url}» no es una URL http(s) (p. ej. http://192.168.1.10:7870)."
    if is_loopback_host(origin[1]):
        return f"«{url}» es este equipo: el router local no hace falta declararlo."
    try:
        ip = ipaddress.ip_address(origin[1])
    except ValueError:
        return ""  # a name: its addresses are checked when it is verified
    if not _private_ip(ip):
        return f"«{url}» es una dirección pública: el material NDA no sale de los equipos de la compañía."
    return ""


def set_remote_routers(urls: Any) -> None:
    """The remote routers from the settings (`AgentConfig.omnillm_remote_routers`), for this process."""
    global _remote_routers
    found = []
    for raw in urls or []:
        origin = _origin(str(raw))
        if origin is not None and not remote_router_error(str(raw)) and origin not in found:
            found.append(origin)
    if tuple(found) != _remote_routers:
        _remote_verified.clear()
    _remote_routers = tuple(found)


def is_remote_router_endpoint(base_url: str) -> bool:
    origin = _origin(base_url)
    return origin is not None and origin in _remote_routers


def _private_ip(ip: Any) -> bool:
    if getattr(ip, "ipv4_mapped", None) is not None:
        ip = ip.ipv4_mapped
    return bool(ip.is_private or ip.is_loopback or ip.is_link_local) and not ip.is_unspecified


def _verified_key(base_url: str, api_key: str) -> str:
    origin = _origin(base_url)
    return hashlib.sha256(json.dumps([origin, api_key]).encode("utf-8")).hexdigest()


def is_remote_router_verified(base_url: str, api_key: str) -> bool:
    if not api_key or not is_remote_router_endpoint(base_url):
        return False
    expiry = _remote_verified.get(_verified_key(base_url, api_key))
    return expiry is not None and expiry > time.monotonic()


async def _resolves_privately(host: str, port: int) -> bool:
    try:
        ip = ipaddress.ip_address(host)
        return _private_ip(ip)
    except ValueError:
        pass
    try:
        infos = await asyncio.to_thread(socket.getaddrinfo, host, port, 0, socket.SOCK_STREAM)
    except OSError:
        return False
    addrs = {info[4][0] for info in infos}
    try:
        return bool(addrs) and all(_private_ip(ipaddress.ip_address(a.split("%", 1)[0])) for a in addrs)
    except ValueError:
        return False


def _client_url(base_url: str) -> str:
    base = base_url.strip().rstrip("/")
    return (base if base.endswith("/v1") else base + "/v1") + "/omnillm/client"


async def verify_remote_router(endpoint: Any, *, transport: Optional[httpx.AsyncBaseTransport] = None) -> bool:
    """Ask a declared remote router whether the endpoint's key is an NDA client; cache the answer (see above)."""
    base_url = str(getattr(endpoint, "base_url", "") or "")
    api_key = str(getattr(endpoint, "api_key", "") or "")
    if not api_key or not is_remote_router_endpoint(base_url):
        return False
    if is_remote_router_verified(base_url, api_key):
        return True
    key = _verified_key(base_url, api_key)
    _remote_verified.pop(key, None)
    origin = _origin(base_url)
    assert origin is not None
    if not await _resolves_privately(origin[1], origin[2]):
        return False
    try:
        async with httpx.AsyncClient(
            timeout=httpx.Timeout(5.0), transport=transport, follow_redirects=False, trust_env=False
        ) as http:
            resp = await http.get(_client_url(base_url), headers={"Authorization": f"Bearer {api_key}"})
        data = resp.json() if resp.status_code == 200 else {}
    except (httpx.HTTPError, ValueError):
        return False
    if isinstance(data, dict) and data.get("object") == "omnillm.client" and data.get("nda") is True:
        _remote_verified[key] = time.monotonic() + REMOTE_VERIFY_TTL_S
        return True
    return False


def with_confidential_header(endpoint: Any) -> Any:
    """The endpoint with ``X-OmniLLm-Confidencial: 1`` added when it is OmniLLm's router (a copy; else unchanged)."""
    base_url = str(getattr(endpoint, "base_url", "") or "")
    if not (is_omnillm_router_endpoint(base_url) or is_remote_router_endpoint(base_url)):
        return endpoint
    headers = dict(getattr(endpoint, "extra_headers", None) or {})
    if headers.get(CONFIDENTIAL_HEADER) == "1":
        return endpoint
    headers[CONFIDENTIAL_HEADER] = "1"
    return dataclasses.replace(endpoint, extra_headers=headers)


def uses_env_proxy(endpoint: Any) -> bool:
    """Whether requests to *endpoint* may go through `HTTP_PROXY`/`ALL_PROXY`: never to this machine, a private address
    or a declared router (httpx sends even `http://127.0.0.1` to the proxy, so another machine read «local» chats)."""
    base_url = str(getattr(endpoint, "base_url", endpoint) or "")
    if is_loopback_endpoint(base_url) or is_remote_router_endpoint(base_url):
        return False
    try:
        return not _private_ip(ipaddress.ip_address(urllib.parse.urlsplit(base_url).hostname or ""))
    except ValueError:
        return True  # a name: a cloud provider, maybe reachable only through the company's proxy


def is_router_endpoint(base_url: str) -> bool:
    return is_omnillm_router_endpoint(base_url) or is_remote_router_endpoint(base_url)


def with_project_header(endpoint: Any, project: str, mode: str = "") -> Any:
    """The endpoint with ``X-OmniLLm-Project: <project>`` (and ``X-OmniLLm-Context: <mode>``: ``ligero`` or
    ``estricto``) when it is one of OmniLLm's routers (a copy; else, or with no project, unchanged)."""
    base_url = str(getattr(endpoint, "base_url", "") or "")
    clean = (project or "").strip()
    if not clean or not is_router_endpoint(base_url):
        return endpoint
    headers = dict(getattr(endpoint, "extra_headers", None) or {})
    headers[PROJECT_HEADER] = clean
    if mode in ("ligero", "estricto", "off"):
        headers[CONTEXT_MODE_HEADER] = mode
    return dataclasses.replace(endpoint, extra_headers=headers)


CONTEXT_NOTES_HEADER = "X-OmniLLm-Context-Notes"


def server_context_notes(headers: Any) -> list[str]:
    """The note ids OmniLLm's router says it injected in this answer (`X-OmniLLm-Context-Notes`), or []."""
    try:
        raw = str(headers.get(CONTEXT_NOTES_HEADER) or "")
    except Exception:  # noqa: BLE001
        return []
    return [n.strip() for n in raw.split(",") if n.strip()][:200]


async def router_injects_context(
    endpoint: Any, project: str, *, transport: Optional[httpx.AsyncBaseTransport] = None
) -> bool:
    """Whether OmniLLm's router behind *endpoint* adds *project*'s context to the turns itself (its key's
    ``context_projects``, from ``GET /v1/omnillm/client``, cached a minute): then the harness doesn't add it too.
    Any doubt (not a router, no answer) is False: the harness keeps its own context."""
    base_url = str(getattr(endpoint, "base_url", "") or "")
    api_key = str(getattr(endpoint, "api_key", "") or "")
    clean = (project or "").strip()
    if not clean or not api_key or not is_router_endpoint(base_url):
        return False
    key = _verified_key(base_url, api_key)
    hit = _router_context.get(key)
    if hit is None or hit[0] < time.monotonic():
        projects: frozenset[str] = frozenset()
        try:
            async with httpx.AsyncClient(
                timeout=httpx.Timeout(3.0), transport=transport, follow_redirects=False, trust_env=False
            ) as http:
                resp = await http.get(_client_url(base_url), headers={"Authorization": f"Bearer {api_key}"})
            data = resp.json() if resp.status_code == 200 else {}
            if isinstance(data, dict) and data.get("object") == "omnillm.client":
                projects = frozenset(str(p) for p in data.get("context_projects") or [] if isinstance(p, str))
        except (httpx.HTTPError, ValueError):
            projects = frozenset()
        hit = (time.monotonic() + ROUTER_CONTEXT_TTL_S, projects)
        _router_context[key] = hit
    return "*" in hit[1] or clean in hit[1]


def is_verified_confidential_endpoint(endpoint: Any) -> bool:
    """Whether NDA material may be sent to this resolved endpoint.

    A loopback URL is not enough: a local proxy (LiteLLM, OmniLLm's router) may forward to the cloud. It must be
    loopback AND either a direct local engine the user declared as such (``local_engine``: «el endpoint es un motor
    local, no un proxy») or OmniLLm's router with ``X-OmniLLm-Confidencial: 1`` on its requests, which makes the
    router refuse non-private backends. A bare URL string carries neither, so it is never verified.

    On another machine only a declared remote router counts, once it confirmed (``verify_remote_router``) that the
    session's key is one of its NDA clients.
    """
    if isinstance(endpoint, str) or endpoint is None:
        return False
    base_url = str(getattr(endpoint, "base_url", "") or "")
    if not is_loopback_endpoint(base_url):
        return is_remote_router_verified(base_url, str(getattr(endpoint, "api_key", "") or ""))
    if bool(getattr(endpoint, "local_engine", False)):
        return True
    headers = getattr(endpoint, "extra_headers", None) or {}
    return is_omnillm_router_endpoint(base_url) and str(headers.get(CONFIDENTIAL_HEADER, "")) == "1"


def is_verified_confidential_session(ck_confidential: bool, endpoint: Any) -> bool:
    """A session may handle NDA material only when explicitly marked confidential AND its endpoint is verified."""
    return bool(ck_confidential and is_verified_confidential_endpoint(endpoint))


def confidential_session_refusal(provider_name: str = "", *, holds: bool = True) -> str:
    """The error for a session holding NDA material (or, if not *holds*, one that may receive it: «Sesión confidencial»
    is ticked) whose current model isn't a verified local one."""
    who = f" ({provider_name})" if provider_name else ""
    why = "Esta sesión contiene material confidencial (NDA)" if holds else "«Sesión confidencial» está activada"
    return (
        f"{CONFIDENTIAL_MARK} {why} y el modelo actual"
        f"{who} no es un modelo local verificado: no se le envía el historial. Vuelve a un modelo local verificado "
        "(«Sesión confidencial» activada y un motor local declarado como tal o el router de OmniLLm) o empieza una "
        "sesión nueva."
    )


def env_is_confidential(env: Optional[dict[str, str]]) -> bool:
    """Whether ``CK_CONFIDENTIAL`` in *env* turns confidential mode on (anything but empty, 0, false, no, off)."""
    return confidential_env(dict(env or {}))


def confidential_lock_denial(tool_name: str, ck_tool_prefix: str, reason: str) -> Optional[str]:
    """Light mode's lock after a ``[confidencial]`` mark: only read-only Context Kernel tools still run this turn."""
    if tool_name.startswith(ck_tool_prefix) and tool_name[len(ck_tool_prefix) :] in CK_READ_ONLY_TOOLS:
        return None
    return (
        f'{CONFIDENTIAL_MARK} Acceso denegado a "{tool_name}": Context Kernel ha marcado este trabajo como confidencial '
        "(NDA) y esta sesión no es confidencial con un modelo local verificado, así que durante el resto del turno "
        "sólo se permiten consultas de lectura al motor. Responde sin leer ni cambiar archivos: el proyecto se abre "
        f"en una sesión confidencial de MicroHarness con un modelo local. Motivo: {reason[:300]}"
    )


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
                trust_env=False,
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
                trust_env=False,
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
                trust_env=False,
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
                trust_env=False,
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
