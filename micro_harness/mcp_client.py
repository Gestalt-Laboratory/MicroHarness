"""Lightweight pure-Python MCP client (stdio + HTTP JSON-RPC 2.0)."""
from __future__ import annotations

import asyncio
import json
import os
import re
import shutil
import signal
import subprocess
import sys
import threading
from collections import deque
from pathlib import Path
from typing import Any, Literal, Mapping, Optional

import httpx
from pydantic import BaseModel, Field

from micro_harness.context_kernel import CONFIDENTIAL_MARK, env_is_confidential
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


def _stdio_exchange_sync(
    server: MCPServerConfig,
    method: str,
    params: Optional[dict[str, Any]] = None,
    timeout_s: Optional[float] = None,
) -> dict[str, Any]:
    cmd = (server.command or "").strip()
    if not cmd:
        raise ValueError(f"Servidor MCP `{server.name}` sin comando configurado.")

    resolved_cmd = shutil.which(cmd) or cmd
    argv = [resolved_cmd, *(server.args or [])]
    env = build_mcp_env(server)

    popen_kwargs: dict[str, Any] = {
        "stdin": subprocess.PIPE,
        "stdout": subprocess.PIPE,
        "stderr": subprocess.PIPE,
        "env": env,
    }
    if os.name == "nt":
        popen_kwargs["creationflags"] = getattr(subprocess, "CREATE_NO_WINDOW", 0)
    else:
        # Its own process group, so a timeout or the end of the call stops the server's children too.
        popen_kwargs["start_new_session"] = True

    proc = subprocess.Popen(argv, **popen_kwargs)
    assert proc.stdin is not None
    assert proc.stdout is not None
    stderr_tail: deque = deque(maxlen=STDERR_TAIL_BYTES)
    drainer = threading.Thread(target=_drain, args=(proc.stderr, stderr_tail), daemon=True)
    drainer.start()
    timed_out = threading.Event()

    def on_timeout() -> None:
        timed_out.set()
        _kill_process_tree(proc, force=True)

    timeout = effective_timeout(server) if timeout_s is None else timeout_s
    watchdog = threading.Timer(timeout, on_timeout)
    watchdog.daemon = True
    watchdog.start()

    def send(payload: dict[str, Any]) -> None:
        data = (json.dumps(payload, ensure_ascii=False) + "\n").encode("utf-8")
        proc.stdin.write(data)
        proc.stdin.flush()

    try:
        try:
            send(
                {
                    "jsonrpc": "2.0",
                    "id": 1,
                    "method": "initialize",
                    "params": {
                        "protocolVersion": "2024-11-05",
                        "capabilities": {},
                        "clientInfo": {"name": "micro-harness", "version": "1.0.0"},
                    },
                }
            )
            init_resp = _read_jsonrpc_message(proc.stdout, 1)
            if "error" in init_resp:
                raise RuntimeError(f"MCP initialize error: {init_resp['error']}")

            send({"jsonrpc": "2.0", "method": "notifications/initialized", "params": {}})
            req: dict[str, Any] = {"jsonrpc": "2.0", "id": 2, "method": method}
            if params is not None:
                req["params"] = params
            send(req)

            resp = _read_jsonrpc_message(proc.stdout, 2)
        except (RuntimeError, OSError, ValueError) as exc:
            if timed_out.is_set():
                raise TimeoutError(
                    f"El servidor MCP `{server.name}` no respondió en {round(timeout)} s; se detuvo su proceso."
                ) from exc
            if isinstance(exc, RuntimeError) and str(exc).startswith("El servidor MCP cerró stdout"):
                detail = bytes(stderr_tail).decode("utf-8", errors="replace").strip()
                if detail:
                    raise RuntimeError(f"{exc} stderr: {detail[-800:]}") from exc
            raise
        if "error" in resp:
            raise RuntimeError(f"MCP `{method}` error: {resp['error']}")
        return resp.get("result") or {}
    finally:
        watchdog.cancel()
        try:
            proc.stdin.close()
        except Exception:
            pass
        _kill_process_tree(proc)
        try:
            proc.wait(timeout=1.5)
        except Exception:
            _kill_process_tree(proc, force=True)
            try:
                proc.wait(timeout=1.5)
            except Exception:
                pass
        for pipe in (proc.stdout, proc.stderr):
            try:
                pipe.close()  # type: ignore[union-attr]
            except Exception:
                pass


async def _http_exchange(
    server: MCPServerConfig,
    method: str,
    params: Optional[dict[str, Any]] = None,
) -> dict[str, Any]:
    url = (server.url or "").strip()
    if not url:
        raise ValueError(f"Servidor MCP `{server.name}` sin URL configurada.")

    headers = {
        "Content-Type": "application/json",
        "Accept": "application/json, text/event-stream",
        **(server.headers or {}),
    }

    async with httpx.AsyncClient(timeout=server.timeout_s) as client:
        # Best-effort initialize for stateful Streamable HTTP MCP servers
        init_payload = {
            "jsonrpc": "2.0",
            "id": 1,
            "method": "initialize",
            "params": {
                "protocolVersion": "2024-11-05",
                "capabilities": {},
                "clientInfo": {"name": "micro-harness", "version": "1.0.0"},
            },
        }
        try:
            init_r = await client.post(url, json=init_payload, headers=headers)
            sid = init_r.headers.get("Mcp-Session-Id") or init_r.headers.get("mcp-session-id")
            if sid:
                headers["Mcp-Session-Id"] = sid
        except Exception:
            pass

        req: dict[str, Any] = {"jsonrpc": "2.0", "id": 2, "method": method}
        if params is not None:
            req["params"] = params
        r = await client.post(url, json=req, headers=headers)
        r.raise_for_status()

        ctype = r.headers.get("content-type", "").lower()
        body_text = r.text
        data: dict[str, Any] = {}
        if "text/event-stream" in ctype:
            for line in body_text.splitlines():
                if line.startswith("data:"):
                    chunk = line[5:].strip()
                    if not chunk:
                        continue
                    try:
                        parsed = json.loads(chunk)
                        if isinstance(parsed, dict) and ("result" in parsed or "error" in parsed):
                            data = parsed
                    except json.JSONDecodeError:
                        continue
        else:
            data = r.json()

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

    def __init__(self, agent_dir: Path, secrets: Optional[SecretStore] = None) -> None:
        self.config_file = agent_dir / "mcp_servers.json"
        self._secrets = secrets or SecretStore(
            service_name="micro_harness",
            fallback_file=agent_dir / ".secrets.json",
        )
        self._lock = threading.Lock()
        self._tool_map: dict[str, tuple[str, str]] = {}
        self._servers = self._load()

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

    def list_servers(self) -> list[MCPServerConfig]:
        with self._lock:
            return [s.model_copy(deep=True) for s in self._servers]

    def list_servers_masked(self) -> list[MCPServerConfig]:
        with self._lock:
            return [self._mask_server(s) for s in self._servers]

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

                for section, new_map, prev_map in (
                    ("env", next_srv.env, prev.env if prev else {}),
                    ("header", next_srv.headers, prev.headers if prev else {}),
                ):
                    resolved: dict[str, str] = {}
                    # Delete secrets whose keys were removed
                    for old_k in prev_map.keys():
                        if old_k not in new_map:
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

            self._servers = cleaned
            self._write_scrubbed_servers(cleaned)
            return [s.model_copy(deep=True) for s in self._servers]

    def use_servers(self, servers: list[MCPServerConfig]) -> None:
        """Use these servers in this process only: nothing is written to mcp_servers.json or the credential store."""
        with self._lock:
            self._servers = [s.model_copy(deep=True) for s in servers]
            self._tool_map.clear()

    def server_is_confidential(self, server_name: str) -> bool:
        """Whether this server's configured env starts it as a confidential engine (`CK_CONFIDENTIAL` truthy)."""
        with self._lock:
            srv = next((s for s in self._servers if s.name == server_name), None)
        return srv is not None and env_is_confidential(srv.env)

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
            return await _http_exchange(server, method, params)
        # The exchange enforces its own timeout and kills the server's process tree when it fires: cancelling
        # the awaiting task alone would leave the thread blocked on stdout and the server running.
        return await asyncio.to_thread(_stdio_exchange_sync, server, method, params)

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
        servers = {s.name: s for s in self.list_servers()}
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

        for srv in self.list_servers():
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
        servers = {s.name: s for s in self.list_servers()}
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
