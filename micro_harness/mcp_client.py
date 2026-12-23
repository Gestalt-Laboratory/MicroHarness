"""Lightweight pure-Python MCP client (stdio + HTTP JSON-RPC 2.0)."""
from __future__ import annotations

import asyncio
import atexit
import json
import os
import re
import shutil
import signal
import subprocess
import sys
import threading
import time
import urllib.parse
from collections import deque
from pathlib import Path
from typing import Any, Literal, Mapping, Optional

import httpx
from pydantic import BaseModel, Field

from micro_harness.context_kernel import CONFIDENTIAL_MARK, env_is_confidential, uses_env_proxy
from micro_harness.local_only import is_loopback_host
from micro_harness.secrets import (
    CLEAR_SECRET_SENTINEL,
    SecretStore,
    is_masked_or_empty,
    mask_secret,
    write_private_text,
)

MCP_SAFE_ENV_KEYS = frozenset(
    {
        "PATH",
        "HOME",
        "USERPROFILE",
        "SYSTEMROOT",
        "COMSPEC",
        "TEMP",
        "TMP",
        "TMPDIR",
        "LANG",
        "LC_ALL",
        "LC_CTYPE",
        "APPDATA",
        "LOCALAPPDATA",
        "XDG_CONFIG_HOME",
        "XDG_CACHE_HOME",
        "XDG_DATA_HOME",
        "USER",
        "USERNAME",
        "SHELL",
        "TERM",
        "PATHEXT",
        "WINDIR",
        "PROGRAMFILES",
        "PROGRAMFILES(X86)",
        "SSL_CERT_FILE",
        "SSL_CERT_DIR",
        "NODE_PATH",
    }
)


DEFAULT_TIMEOUT_S = 20.0
# Context Kernel's engine is started for each call and checks (and, the first time, builds) its index before it
# answers: a large vault takes well over 20 s on the first call (vc-platform ~21 s with `hash`, more with a semantic
# embedder). A server with this name that keeps the generic default gets this one instead.
CONTEXT_KERNEL_SERVER = "context-kernel"
CONTEXT_KERNEL_TIMEOUT_S = 120.0
# Last bytes of a stdio server's stderr kept for error messages (the rest is drained and dropped).
STDERR_TAIL_BYTES = 4096
# A stdio server is started once and reused by later calls (its index stays open: Context Kernel's engine used to pay
# `uv run` plus the index check on every call). One idle this long is stopped; MICROHARNESS_MCP_IDLE_S changes it
# (0: one process per call, as before).
STDIO_IDLE_S = 600.0
STDIO_REAP_EVERY_S = 30.0
# Context Kernel engine started by the Plataforma (its supervised, persistent HTTP engine). With the URL set, the
# Context Kernel server (`ck_server_name`) is that engine instead of the one in mcp_servers.json — except in a
# confidential session, which keeps its own local engine: the Plataforma's is not confidential.
MANAGED_ENGINE_URL = "MICROHARNESS_CK_ENGINE_URL"
MANAGED_ENGINE_TOKEN = "MICROHARNESS_CK_ENGINE_TOKEN"


def stdio_idle_seconds(environ: Optional[Mapping[str, str]] = None) -> float:
    raw = str((os.environ if environ is None else environ).get("MICROHARNESS_MCP_IDLE_S", "") or "").strip()
    if not raw:
        return STDIO_IDLE_S
    try:
        return max(0.0, float(raw))
    except ValueError:
        return STDIO_IDLE_S


def effective_timeout(server: "MCPServerConfig") -> float:
    timeout = float(server.timeout_s or DEFAULT_TIMEOUT_S)
    if server.name == CONTEXT_KERNEL_SERVER and timeout == DEFAULT_TIMEOUT_S:
        timeout = CONTEXT_KERNEL_TIMEOUT_S
    return max(2.0, timeout)


def mcp_confidential_refusal(server_name: str) -> str:
    return (
        f"{CONFIDENTIAL_MARK} El servidor MCP «{server_name}» es un motor confidencial de Context Kernel "
        "(CK_CONFIDENTIAL) y esta sesión no es confidencial con un modelo local verificado: no se le llama. Activa "
        "«Sesión confidencial» con un motor local declarado como tal (o el router de OmniLLm) o usa el motor normal."
    )


class MCPServerConfig(BaseModel):
    name: str
    transport: Literal["stdio", "http"] = "stdio"
    enabled: bool = True
    command: str = ""
    args: list[str] = Field(default_factory=list)
    env: dict[str, str] = Field(default_factory=dict)
    inherit_env: bool = False
    # Names of variables copied from MicroHarness's own environment (e.g. an API key the server needs), so the value
    # never has to be written in mcp_servers.json.
    inherit_env_keys: list[str] = Field(default_factory=list)
    url: str = ""
    headers: dict[str, str] = Field(default_factory=dict)
    timeout_s: float = DEFAULT_TIMEOUT_S


def build_mcp_env(
    server: MCPServerConfig,
    base_environ: Optional[Mapping[str, str]] = None,
) -> dict[str, str]:
    """Build a minimal environment for an MCP stdio server unless inherit_env=True."""
    src = os.environ if base_environ is None else base_environ
    if server.inherit_env:
        env = {str(k): str(v) for k, v in src.items()}
    else:
        env = {str(k): str(v) for k, v in src.items() if str(k).upper() in MCP_SAFE_ENV_KEYS}
        for key in server.inherit_env_keys or []:
            if key in src:
                env[str(key)] = str(src[key])
    for k, v in (server.env or {}).items():
        env[str(k)] = str(v)
    return env


def managed_engine_from_env(
    name: str = CONTEXT_KERNEL_SERVER, environ: Optional[Mapping[str, str]] = None
) -> Optional[MCPServerConfig]:
    """The Plataforma's Context Kernel engine as an HTTP MCP server named *name*, or None.

    Only a loopback URL is taken (the engine and MicroHarness run on the same machine; anything else is ignored rather
    than sending workspaces and queries to another host)."""
    src = os.environ if environ is None else environ
    url = str(src.get(MANAGED_ENGINE_URL, "") or "").strip()
    if not url:
        return None
    try:
        parts = urllib.parse.urlsplit(url)
        host = (parts.hostname or "").strip().lower()
    except ValueError:
        return None
    if parts.scheme not in ("http", "https") or not host or not is_loopback_host(host):
        return None
    token = str(src.get(MANAGED_ENGINE_TOKEN, "") or "").strip()
    return MCPServerConfig(
        name=name or CONTEXT_KERNEL_SERVER,
        transport="http",
        url=url,
        headers={"Authorization": f"Bearer {token}"} if token else {},
        timeout_s=CONTEXT_KERNEL_TIMEOUT_S,
    )


class DiscoveredMCPTool(BaseModel):
    qualified_name: str
    server_name: str
    tool_name: str
    description: str = ""
    input_schema: dict[str, Any] = Field(default_factory=lambda: {"type": "object", "properties": {}})


def _sanitize_ident(raw: str) -> str:
    clean = re.sub(r"[^a-zA-Z0-9_-]+", "_", raw.strip()).strip("_")
    return clean or "tool"


def _read_jsonrpc_message(stdout_pipe: Any, expected_id: int) -> dict[str, Any]:
    """Read lines from MCP stdio pipe until JSON-RPC response with expected_id arrives."""
    while True:
        raw_line = stdout_pipe.readline()
        if not raw_line:
            raise RuntimeError("El servidor MCP cerró stdout antes de responder.")
        line = raw_line.decode("utf-8", errors="replace").strip()
        if not line:
            continue

        # Handle optional LSP-style Content-Length framing
        if line.lower().startswith("content-length:"):
            try:
                length = int(line.split(":", 1)[1].strip())
            except ValueError:
                continue
            while True:
                hdr = stdout_pipe.readline()
                if not hdr or hdr in (b"\r\n", b"\n"):
                    break
            body = stdout_pipe.read(length).decode("utf-8", errors="replace")
            try:
                msg = json.loads(body)
            except json.JSONDecodeError:
                continue
        else:
            if not line.startswith("{"):
                continue
            try:
                msg = json.loads(line)
            except json.JSONDecodeError:
                continue

        if isinstance(msg, dict) and msg.get("id") == expected_id:
            return msg


def _kill_process_tree(proc: subprocess.Popen, force: bool = False) -> None:
    """Stop a stdio server and its children (`uv run` → venv launcher → Python): its process group on POSIX,
    `taskkill /T` on Windows (as `HubService.stop` does)."""
    if proc.poll() is not None:
        return
    try:
        if sys.platform == "win32":
            subprocess.run(
                ["taskkill", "/pid", str(proc.pid), "/T", "/F"],
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
            )
        else:
            os.killpg(proc.pid, signal.SIGKILL if force else signal.SIGTERM)
    except Exception:
        try:
            proc.kill()
        except Exception:
            pass


def _drain(pipe: Any, tail: deque) -> None:
    """Read a pipe to its end keeping only its last bytes: a full, unread stderr pipe blocks the server."""
    try:
        for chunk in iter(lambda: pipe.read1(1024) if hasattr(pipe, "read1") else pipe.read(1024), b""):
            tail.extend(chunk)
    except Exception:
        pass


INITIALIZE_PARAMS: dict[str, Any] = {
    "protocolVersion": "2024-11-05",
    "capabilities": {},
    "clientInfo": {"name": "micro-harness", "version": "1.0.0"},
}


class StdioServerProcess:
    """One running stdio MCP server, initialized once and reused by every request until it is closed.

    Requests are serialized (one JSON-RPC exchange at a time). Each request has its own timeout: when it fires, the
    server's process tree is killed and the process can't be used again (`alive` is False)."""

    def __init__(self, server: MCPServerConfig, key: str = "") -> None:
        cmd = (server.command or "").strip()
        if not cmd:
            raise ValueError(f"Servidor MCP `{server.name}` sin comando configurado.")
        self.server = server
        self.key = key
        argv = [shutil.which(cmd) or cmd, *(server.args or [])]
        popen_kwargs: dict[str, Any] = {
            "stdin": subprocess.PIPE,
            "stdout": subprocess.PIPE,
            "stderr": subprocess.PIPE,
            "env": build_mcp_env(server),
        }
        if os.name == "nt":
            popen_kwargs["creationflags"] = getattr(subprocess, "CREATE_NO_WINDOW", 0)
        else:
            # Its own process group, so a timeout or closing the server stops its children too.
            popen_kwargs["start_new_session"] = True
        self.proc = subprocess.Popen(argv, **popen_kwargs)
        self.lock = threading.Lock()
        self.last_used = time.monotonic()
        self._initialized = False
        self._broken = False
        self._next_id = 0
        self._stderr_tail: deque = deque(maxlen=STDERR_TAIL_BYTES)
        threading.Thread(target=_drain, args=(self.proc.stderr, self._stderr_tail), daemon=True).start()

    @property
    def alive(self) -> bool:
        return not self._broken and self.proc.poll() is None

    def _send(self, payload: dict[str, Any]) -> None:
        assert self.proc.stdin is not None
        self.proc.stdin.write((json.dumps(payload, ensure_ascii=False) + "\n").encode("utf-8"))
        self.proc.stdin.flush()

    def _call(self, method: str, params: Optional[dict[str, Any]]) -> dict[str, Any]:
        self._next_id += 1
        req: dict[str, Any] = {"jsonrpc": "2.0", "id": self._next_id, "method": method}
        if params is not None:
            req["params"] = params
        self._send(req)
        return _read_jsonrpc_message(self.proc.stdout, self._next_id)

    def request(
        self, method: str, params: Optional[dict[str, Any]] = None, timeout_s: Optional[float] = None
    ) -> dict[str, Any]:
        timeout = effective_timeout(self.server) if timeout_s is None else timeout_s
        with self.lock:
            if not self.alive:
                raise RuntimeError(f"El servidor MCP `{self.server.name}` ya no está en marcha.")
            timed_out = threading.Event()

            def on_timeout() -> None:
                timed_out.set()
                self._broken = True
                _kill_process_tree(self.proc, force=True)

            watchdog = threading.Timer(timeout, on_timeout)
            watchdog.daemon = True
            watchdog.start()
            try:
                if not self._initialized:
                    init_resp = self._call("initialize", INITIALIZE_PARAMS)
                    if "error" in init_resp:
                        self._broken = True
                        raise RuntimeError(f"MCP initialize error: {init_resp['error']}")
                    self._send({"jsonrpc": "2.0", "method": "notifications/initialized", "params": {}})
                    self._initialized = True
                resp = self._call(method, params)
            except (RuntimeError, OSError, ValueError) as exc:
                # Whatever happened, the stream may be out of step: this process isn't reused.
                self._broken = True
                if timed_out.is_set():
                    raise TimeoutError(
                        f"El servidor MCP `{self.server.name}` no respondió en {round(timeout)} s; se detuvo su proceso."
                    ) from exc
                if isinstance(exc, RuntimeError) and str(exc).startswith("El servidor MCP cerró stdout"):
                    detail = bytes(self._stderr_tail).decode("utf-8", errors="replace").strip()
                    if detail:
                        raise RuntimeError(f"{exc} stderr: {detail[-800:]}") from exc
                raise
            finally:
                watchdog.cancel()
                self.last_used = time.monotonic()
        if "error" in resp:
            raise RuntimeError(f"MCP `{method}` error: {resp['error']}")
        return resp.get("result") or {}

    def close(self) -> None:
        self._broken = True
        try:
            self.proc.stdin.close()  # type: ignore[union-attr]
        except Exception:
            pass
        _kill_process_tree(self.proc)
        try:
            self.proc.wait(timeout=1.5)
        except Exception:
            _kill_process_tree(self.proc, force=True)
            try:
                self.proc.wait(timeout=1.5)
            except Exception:
                pass
        for pipe in (self.proc.stdout, self.proc.stderr):
            try:
                pipe.close()  # type: ignore[union-attr]
            except Exception:
                pass


def _stdio_exchange_sync(
    server: MCPServerConfig,
    method: str,
    params: Optional[dict[str, Any]] = None,
    timeout_s: Optional[float] = None,
) -> dict[str, Any]:
    """One request on a server started for it and stopped afterwards."""
    proc = StdioServerProcess(server)
    try:
        return proc.request(method, params, timeout_s)
    finally:
        proc.close()


def _parse_http_rpc(r: httpx.Response) -> dict[str, Any]:
    ctype = r.headers.get("content-type", "").lower()
    if "text/event-stream" not in ctype:
        return r.json()
    data: dict[str, Any] = {}
    for line in r.text.splitlines():
        if line.startswith("data:"):
            chunk = line[5:].strip()
            if not chunk:
                continue
            try:
                parsed = json.loads(chunk)
            except json.JSONDecodeError:
                continue
            if isinstance(parsed, dict) and ("result" in parsed or "error" in parsed):
                data = parsed
    return data


async def _http_initialize(client: httpx.AsyncClient, url: str, headers: dict[str, str]) -> dict[str, str]:
    """Open a Streamable HTTP session: the headers later requests carry (its `Mcp-Session-Id`, if any)."""
    out = dict(headers)
    init_r = await client.post(
        url, json={"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": INITIALIZE_PARAMS}, headers=headers
    )
    if init_r.status_code in (401, 403):
        init_r.raise_for_status()
    sid = init_r.headers.get("Mcp-Session-Id") or init_r.headers.get("mcp-session-id")
    if sid:
        out["Mcp-Session-Id"] = sid
        try:
            proto = str((_parse_http_rpc(init_r).get("result") or {}).get("protocolVersion") or "")
        except ValueError:
            proto = ""
        if proto:
            out["MCP-Protocol-Version"] = proto
        try:
            await client.post(url, json={"jsonrpc": "2.0", "method": "notifications/initialized"}, headers=out)
        except httpx.HTTPError:
            pass
    return out


async def _http_exchange(
    server: MCPServerConfig,
    method: str,
    params: Optional[dict[str, Any]] = None,
    session: Optional[dict[str, Any]] = None,
) -> dict[str, Any]:
    """One request to an HTTP MCP server. With *session* (a dict the caller keeps) the MCP session opened by the
    first request is reused by later ones, and reopened once if the server no longer knows it."""
    url = (server.url or "").strip()
    if not url:
        raise ValueError(f"Servidor MCP `{server.name}` sin URL configurada.")

    headers = {
        "Content-Type": "application/json",
        "Accept": "application/json, text/event-stream",
        **(server.headers or {}),
    }
    key = json.dumps([url, sorted(headers.items())])
    req: dict[str, Any] = {"jsonrpc": "2.0", "id": 2, "method": method}
    if params is not None:
        req["params"] = params

    async with httpx.AsyncClient(timeout=effective_timeout(server), trust_env=uses_env_proxy(url)) as client:
        cached = session.get(key) if session is not None else None
        call_headers = cached if isinstance(cached, dict) else await _http_initialize(client, url, headers)
        r = await client.post(url, json=req, headers=call_headers)
        if cached is not None and r.status_code in (400, 404):
            # The server restarted or dropped the session: open a new one and retry once.
            call_headers = await _http_initialize(client, url, headers)
            r = await client.post(url, json=req, headers=call_headers)
        r.raise_for_status()
        if session is not None:
            session[key] = call_headers
        data = _parse_http_rpc(r)

    if "error" in data:
        raise RuntimeError(f"MCP `{method}` error: {data['error']}")
    return data.get("result") or {}


def _format_mcp_result(result: dict[str, Any]) -> tuple[bool, str]:
    is_err = bool(result.get("isError", False))
    content = result.get("content")
    if isinstance(content, list):
        parts: list[str] = []
        for item in content:
            if isinstance(item, dict):
                if item.get("type") == "text":
                    parts.append(str(item.get("text") or ""))
                else:
                    parts.append(json.dumps(item, ensure_ascii=False))
            else:
                parts.append(str(item))
        text = "\n".join(parts).strip()
        return (not is_err), (text or json.dumps(result, ensure_ascii=False))
    return (not is_err), json.dumps(result, ensure_ascii=False)


class MCPManager:
    """Manages configured MCP servers (`<agent_dir>/mcp_servers.json`) and tool calls."""

    def __init__(
        self,
        agent_dir: Path,
        secrets: Optional[SecretStore] = None,
        environ: Optional[Mapping[str, str]] = None,
    ) -> None:
        self.config_file = agent_dir / "mcp_servers.json"
        self._secrets = secrets or SecretStore(
            service_name="micro_harness",
            fallback_file=agent_dir / ".secrets.json",
        )
        self._lock = threading.Lock()
        self._tool_map: dict[str, tuple[str, str]] = {}
        self._servers = self._load()
        # The Plataforma's Context Kernel engine (MICROHARNESS_CK_ENGINE_URL), used in place of the configured
        # Context Kernel server while `_use_managed` (`select_context_engine`).
        self._managed_template = managed_engine_from_env(environ=environ)
        self._context_server = CONTEXT_KERNEL_SERVER
        self._use_managed = True
        # Running stdio servers by name, reused across calls; MCP session headers of HTTP servers.
        self._stdio: dict[str, StdioServerProcess] = {}
        self._stdio_lock = threading.Lock()
        self._http_sessions: dict[str, Any] = {}
        self._idle_s = stdio_idle_seconds(environ)
        self._reaper: Optional[threading.Thread] = None
        self._closed = threading.Event()
        atexit.register(self.close)

    @staticmethod
    def _secret_key(server_name: str, section: str, key: str) -> str:
        return f"mcp:{server_name}:{section}:{key}"

    @staticmethod
    def _scrub_server(srv: MCPServerConfig) -> MCPServerConfig:
        scrubbed = srv.model_copy(deep=True)
        scrubbed.env = {str(k): "" for k in scrubbed.env.keys()}
        scrubbed.headers = {str(k): "" for k in scrubbed.headers.keys()}
        return scrubbed

    @staticmethod
    def _mask_server(srv: MCPServerConfig) -> MCPServerConfig:
        masked = srv.model_copy(deep=True)
        masked.env = {str(k): mask_secret(v) for k, v in masked.env.items()}
        masked.headers = {str(k): mask_secret(v) for k, v in masked.headers.items()}
        return masked

    def _write_scrubbed_servers(self, servers: list[MCPServerConfig]) -> None:
        payload = json.dumps(
            [self._scrub_server(s).model_dump(mode="json") for s in servers],
            indent=2,
            ensure_ascii=False,
        ) + "\n"
        write_private_text(self.config_file, payload)

    def _load(self) -> list[MCPServerConfig]:
        if not self.config_file.exists():
            self._write_scrubbed_servers([])
            return []
        try:
            raw = json.loads(self.config_file.read_text(encoding="utf-8"))
            parsed: list[MCPServerConfig] = []
            if isinstance(raw, list):
                parsed = [MCPServerConfig.model_validate(item) for item in raw]
            elif isinstance(raw, dict) and isinstance(raw.get("mcpServers"), dict):
                for name, cfg in raw["mcpServers"].items():
                    if isinstance(cfg, dict):
                        parsed.append(
                            MCPServerConfig.model_validate(
                                {
                                    "name": name,
                                    "transport": "http" if cfg.get("url") else "stdio",
                                    **cfg,
                                }
                            )
                        )
            migrated = False
            for srv in parsed:
                for section, mapping in (("env", srv.env), ("header", srv.headers)):
                    for k in list(mapping.keys()):
                        val = str(mapping.get(k) or "")
                        skey = self._secret_key(srv.name, section, k)
                        if val and not is_masked_or_empty(val):
                            self._secrets.set_secret(skey, val)
                            mapping[k] = val
                            migrated = True
                        else:
                            mapping[k] = self._secrets.get_secret(skey)
            if migrated:
                self._write_scrubbed_servers(parsed)
            return parsed
        except Exception:
            pass
        return []

    # ── the Plataforma's engine ─────────────────────────────────────────
    def select_context_engine(self, server_name: str, *, use_managed: bool) -> None:
        """Which server is Context Kernel's (`ck_server_name`) and whether the Plataforma's engine replaces it.

        The host calls it with each turn's settings: a confidential session passes ``use_managed=False`` and keeps
        its own (local, `CK_CONFIDENTIAL`) engine from mcp_servers.json."""
        with self._lock:
            name = (server_name or CONTEXT_KERNEL_SERVER).strip() or CONTEXT_KERNEL_SERVER
            if name != self._context_server or bool(use_managed) != self._use_managed:
                self._tool_map.clear()
            self._context_server = name
            self._use_managed = bool(use_managed)

    def managed_engine(self) -> Optional[MCPServerConfig]:
        """The Plataforma's engine as the Context Kernel server, when there is one and it is in use."""
        with self._lock:
            if self._managed_template is None or not self._use_managed:
                return None
            return self._managed_template.model_copy(update={"name": self._context_server}, deep=True)

    def managed_engine_status(self) -> dict[str, Any]:
        with self._lock:
            tpl = self._managed_template
            return {
                "managed": tpl is not None,
                "url": tpl.url if tpl is not None else "",
                "server_name": self._context_server,
                "in_use": tpl is not None and self._use_managed,
            }

    def active_servers(self) -> list[MCPServerConfig]:
        """The servers calls go to: the configured ones, with the Context Kernel server replaced by the Plataforma's
        engine while it is in use (nothing is written to mcp_servers.json)."""
        managed = self.managed_engine()
        servers = self.list_servers()
        if managed is None:
            return servers
        out = [managed if s.name == managed.name else s for s in servers]
        if not any(s.name == managed.name for s in servers):
            out.append(managed)
        return out

    # ── stdio servers kept running ──────────────────────────────────────
    def _stdio_request(
        self, server: MCPServerConfig, method: str, params: Optional[dict[str, Any]] = None
    ) -> dict[str, Any]:
        if self._idle_s <= 0:
            return _stdio_exchange_sync(server, method, params)
        key = server.model_dump_json()
        for attempt in (1, 2):
            stale: list[StdioServerProcess] = []
            with self._stdio_lock:
                proc = self._stdio.get(server.name)
                if proc is not None and (proc.key != key or not proc.alive):
                    stale.append(self._stdio.pop(server.name))
                    proc = None
                if proc is None:
                    proc = StdioServerProcess(server, key)
                    self._stdio[server.name] = proc
                self._closed.clear()
                self._ensure_reaper()
            for old in stale:
                old.close()
            fresh = proc.last_used
            try:
                return proc.request(method, params)
            except RuntimeError as exc:
                # Stopped as idle between being picked and being used: start it again once.
                if attempt == 1 and str(exc).endswith("ya no está en marcha.") and proc.last_used == fresh:
                    continue
                raise
            finally:
                if not proc.alive:
                    with self._stdio_lock:
                        if self._stdio.get(server.name) is proc:
                            del self._stdio[server.name]
                    proc.close()
        raise RuntimeError(f"El servidor MCP `{server.name}` no se pudo arrancar.")

    def _ensure_reaper(self) -> None:
        if self._reaper is not None and self._reaper.is_alive():
            return
        self._reaper = threading.Thread(target=self._reap_loop, name="mcp-stdio-reaper", daemon=True)
        self._reaper.start()

    def _reap_loop(self) -> None:
        while not self._closed.wait(min(STDIO_REAP_EVERY_S, max(1.0, self._idle_s / 2))):
            self.reap_idle()

    def reap_idle(self, now: Optional[float] = None) -> int:
        """Stop the stdio servers idle for longer than the idle limit (never one answering a request)."""
        current = time.monotonic() if now is None else now
        idle: list[StdioServerProcess] = []
        with self._stdio_lock:
            for name, proc in list(self._stdio.items()):
                if not proc.alive or current - proc.last_used >= self._idle_s:
                    if proc.lock.acquire(blocking=False):
                        proc.lock.release()
                        idle.append(self._stdio.pop(name))
        for proc in idle:
            proc.close()
        return len(idle)

    def _close_stale(self) -> None:
        """Stop running servers whose configuration changed or that are no longer configured."""
        wanted = {s.name: s.model_dump_json() for s in self.active_servers()}
        stale: list[StdioServerProcess] = []
        with self._stdio_lock:
            for name, proc in list(self._stdio.items()):
                if wanted.get(name) != proc.key:
                    stale.append(self._stdio.pop(name))
        for proc in stale:
            proc.close()
        self._http_sessions.clear()

    def running_stdio_servers(self) -> list[str]:
        with self._stdio_lock:
            return [name for name, proc in self._stdio.items() if proc.alive]

    def close(self) -> None:
        """Stop every stdio server this manager started."""
        self._closed.set()
        with self._stdio_lock:
            procs = list(self._stdio.values())
            self._stdio.clear()
        for proc in procs:
            proc.close()
        self._http_sessions.clear()

    def list_servers(self) -> list[MCPServerConfig]:
        with self._lock:
            return [s.model_copy(deep=True) for s in self._servers]

    def list_servers_masked(self) -> list[MCPServerConfig]:
        with self._lock:
            return [self._mask_server(s) for s in self._servers]

    @staticmethod
    def _target_changed(prev: Optional[MCPServerConfig], nxt: MCPServerConfig) -> bool:
        """Return True when the server's destination or execution target changed."""
        if prev is None:
            return True
        return (
            prev.transport != nxt.transport
            or (prev.command or "").strip() != (nxt.command or "").strip()
            or [str(a) for a in (prev.args or [])] != [str(a) for a in (nxt.args or [])]
            or (prev.url or "").strip() != (nxt.url or "").strip()
        )

    def save_servers(self, servers: list[MCPServerConfig]) -> list[MCPServerConfig]:
        cleaned: list[MCPServerConfig] = []
        seen: set[str] = set()
        with self._lock:
            prev_by_name = {s.name: s for s in self._servers}
            for srv in servers:
                key = srv.name.strip()
                if not key or key in seen:
                    continue
                seen.add(key)
                prev = prev_by_name.get(key)
                next_srv = srv.model_copy(update={"name": key}, deep=True)
                target_changed = self._target_changed(prev, next_srv)

                for section, new_map, prev_map in (
                    ("env", next_srv.env, prev.env if prev else {}),
                    ("header", next_srv.headers, prev.headers if prev else {}),
                ):
                    resolved: dict[str, str] = {}
                    clean_new_keys = {str(k).strip() for k in new_map.keys() if str(k).strip()}
                    # Delete secrets whose keys were removed
                    for old_k in prev_map.keys():
                        if old_k not in clean_new_keys:
                            self._secrets.delete_secret(self._secret_key(key, section, old_k))
                    for item_k, item_v in new_map.items():
                        k_clean = str(item_k).strip()
                        if not k_clean:
                            continue
                        v_str = str(item_v or "")
                        skey = self._secret_key(key, section, k_clean)
                        if v_str == CLEAR_SECRET_SENTINEL:
                            self._secrets.delete_secret(skey)
                            resolved[k_clean] = ""
                        elif is_masked_or_empty(v_str):
                            # Discard masked/empty secrets if server target changed so secrets cannot be redirected.
                            if target_changed:
                                self._secrets.delete_secret(skey)
                                resolved[k_clean] = ""
                            else:
                                existing_val = prev_map.get(k_clean, "") or self._secrets.get_secret(skey)
                                resolved[k_clean] = existing_val
                        else:
                            self._secrets.set_secret(skey, v_str)
                            resolved[k_clean] = v_str
                    if section == "env":
                        next_srv.env = resolved
                    else:
                        next_srv.headers = resolved
                cleaned.append(next_srv)

            # Delete stored secrets for servers removed from the configuration
            for removed_name, removed_srv in prev_by_name.items():
                if removed_name not in seen:
                    for section, old_map in (("env", removed_srv.env), ("header", removed_srv.headers)):
                        for old_k in old_map.keys():
                            self._secrets.delete_secret(self._secret_key(removed_name, section, old_k))

            self._servers = cleaned
            self._write_scrubbed_servers(cleaned)
            out = [s.model_copy(deep=True) for s in self._servers]
        self._close_stale()
        return out

    def use_servers(self, servers: list[MCPServerConfig]) -> None:
        """Use these servers in this process only: nothing is written to mcp_servers.json or the credential store."""
        with self._lock:
            self._servers = [s.model_copy(deep=True) for s in servers]
            self._tool_map.clear()
            # Servers given explicitly (the headless runner) are exactly the ones used: no Plataforma engine.
            self._managed_template = None
        self._close_stale()

    def server_is_confidential(self, server_name: str) -> bool:
        """Whether this server's configured env starts it as a confidential engine (`CK_CONFIDENTIAL` truthy)."""
        srv = next((s for s in self.active_servers() if s.name == server_name), None)
        return srv is not None and srv.transport == "stdio" and env_is_confidential(srv.env)

    def clear_tool_map(self) -> None:
        with self._lock:
            self._tool_map.clear()

    def resolve_tool_target(self, qualified_name: str) -> Optional[tuple[str, str]]:
        with self._lock:
            return self._tool_map.get(qualified_name)

    async def _rpc(
        self,
        server: MCPServerConfig,
        method: str,
        params: Optional[dict[str, Any]] = None,
    ) -> dict[str, Any]:
        if server.transport == "http":
            return await _http_exchange(server, method, params, session=self._http_sessions)
        # The exchange enforces its own timeout and kills the server's process tree when it fires: cancelling
        # the awaiting task alone would leave the thread blocked on stdout and the server running.
        return await asyncio.to_thread(self._stdio_request, server, method, params)

    async def list_server_tools(self, server: MCPServerConfig) -> list[DiscoveredMCPTool]:
        res = await self._rpc(server, "tools/list", {})
        raw_tools = res.get("tools") or []
        out: list[DiscoveredMCPTool] = []
        s_slug = _sanitize_ident(server.name)
        for t in raw_tools:
            if not isinstance(t, dict) or not t.get("name"):
                continue
            orig_name = str(t["name"])
            qname = f"mcp__{s_slug}__{_sanitize_ident(orig_name)}"[:64]
            schema = t.get("inputSchema") or t.get("input_schema") or {"type": "object", "properties": {}}
            out.append(
                DiscoveredMCPTool(
                    qualified_name=qname,
                    server_name=server.name,
                    tool_name=orig_name,
                    description=str(t.get("description") or f"MCP {server.name}: {orig_name}"),
                    input_schema=schema,
                )
            )
        return out

    async def test_server(self, name: str) -> dict[str, Any]:
        servers = {s.name: s for s in self.active_servers()}
        srv = servers.get(name)
        if srv is None:
            raise KeyError(f"Servidor MCP no encontrado: {name}")
        tools = await self.list_server_tools(srv)
        return {
            "name": srv.name,
            "ok": True,
            "tool_count": len(tools),
            "tools": [t.model_dump(mode="json") for t in tools],
        }

    async def discover_all_tools(self) -> tuple[list[dict[str, Any]], list[DiscoveredMCPTool], list[str]]:
        schemas: list[dict[str, Any]] = []
        discovered: list[DiscoveredMCPTool] = []
        errors: list[str] = []
        new_map: dict[str, tuple[str, str]] = {}

        for srv in self.active_servers():
            if not srv.enabled:
                continue
            try:
                tools = await self.list_server_tools(srv)
                for t in tools:
                    discovered.append(t)
                    new_map[t.qualified_name] = (t.server_name, t.tool_name)
                    schemas.append(
                        {
                            "type": "function",
                            "function": {
                                "name": t.qualified_name,
                                "description": f"[MCP:{t.server_name}] {t.description}",
                                "parameters": t.input_schema,
                            },
                        }
                    )
            except Exception as exc:
                errors.append(f"MCP `{srv.name}`: {exc}")

        with self._lock:
            self._tool_map = new_map
        return schemas, discovered, errors

    async def call_tool(self, qualified_name: str, arguments: dict[str, Any]) -> tuple[bool, str]:
        with self._lock:
            target = self._tool_map.get(qualified_name)
        if target is None:
            return False, f"Herramienta MCP no registrada: {qualified_name}"
        server_name, orig_tool = target
        servers = {s.name: s for s in self.active_servers()}
        srv = servers.get(server_name)
        if srv is None or not srv.enabled:
            return False, f"Servidor MCP deshabilitado o no encontrado: {server_name}"

        try:
            res = await self._rpc(
                srv,
                "tools/call",
                {"name": orig_tool, "arguments": arguments},
            )
            return _format_mcp_result(res)
        except Exception as exc:
            return False, f"Error llamando MCP `{server_name}.{orig_tool}`: {exc}"
