"""NDA (confidential) guarantees and Context Kernel integration fixes: verified local endpoints, sticky confidential
sessions, the `[confidencial]` lock in light mode, confidential engines, the stdio MCP client, session metadata,
LAN-restricted settings and the hub's environment."""
from __future__ import annotations

import json
import os
import sys
import time
from pathlib import Path
from typing import Any

import httpx
import pytest
from fastapi import FastAPI, Request
from fastapi.testclient import TestClient

from micro_harness import AgentHarness, EndpointInfo, MCPServerConfig
from micro_harness.ck_hub import HubService, hub_service_env, is_local_request
from micro_harness.context_kernel import (
    CONFIDENTIAL_HEADER,
    is_loopback_endpoint,
    is_verified_confidential_endpoint,
    is_verified_confidential_session,
    with_confidential_header,
)
from micro_harness.engine import audit_log_path_error
from micro_harness.local_only import LocalOnlyMiddleware, is_loopback_host
from micro_harness.mcp_client import (
    CONTEXT_KERNEL_TIMEOUT_S,
    _stdio_exchange_sync,
    effective_timeout,
)
from micro_harness.providers import ProviderUserConfig

CK = "mcp__context-kernel__"
PACKAGE = {"items": [{"note_id": "l0-nda-core", "title": "core.cs", "content": "secreto"}]}


def scripted_client(steps: list[Any], seen: list[dict[str, Any]]):
    """httpx.AsyncClient stand-in: one scripted step per request (`(tool, args)` or a final text); records headers."""
    idx = 0

    class FakeStream:
        def __init__(self, lines: list[str]) -> None:
            self.status_code = 200
            self.headers = {"content-type": "text/event-stream"}
            self._lines = lines

        async def __aenter__(self):
            return self

        async def __aexit__(self, *a):
            return False

        async def aiter_lines(self):
            for line in self._lines:
                yield line

    class FakeClient:
        def __init__(self, *a, **k) -> None:
            pass

        async def __aenter__(self):
            return self

        async def __aexit__(self, *a):
            return False

        def stream(self, method, url, **kwargs):
            nonlocal idx
            seen.append({"url": url, "headers": dict(kwargs.get("headers") or {}), "json": kwargs.get("json") or {}})
            step = steps[min(idx, len(steps) - 1)]
            idx += 1
            if isinstance(step, str):
                chunk = {"choices": [{"delta": {"content": step}}], "usage": {"prompt_tokens": 10, "completion_tokens": 2}}
            else:
                name, args = step
                call = {"index": 0, "id": f"call_{idx}", "function": {"name": name, "arguments": json.dumps(args)}}
                chunk = {"choices": [{"delta": {"tool_calls": [call]}}], "usage": {"prompt_tokens": 10, "completion_tokens": 2}}
            return FakeStream([f"data: {json.dumps(chunk)}", "data: [DONE]"])

    return FakeClient


def harness_with_engine(tmp_path: Path, monkeypatch, engine_reply: tuple[bool, str], *, ck_env: dict[str, str] | None = None):
    """A light-mode harness whose `context-kernel` MCP server is faked; returns (harness, workspace, engine calls)."""
    ws = tmp_path / "ws"
    ws.mkdir()
    (ws / "secret.txt").write_text("contenido NDA\n", encoding="utf-8")
    h = AgentHarness(agent_dir=tmp_path / "agent", default_workspace=ws)
    cfg = h.get_config()
    cfg.permission_mode = "allow_all"
    cfg.enable_browser = False
    cfg.trusted_workspaces = [str(ws)]
    h.save_config(cfg)
    h.mcp.use_servers([MCPServerConfig(name="context-kernel", command="true", env=ck_env or {})])
    schemas = [
        {"type": "function", "function": {"name": f"{CK}{n}", "description": n, "parameters": {"type": "object"}}}
        for n in ("get_context", "remember")
    ]
    calls: list[tuple[str, dict[str, Any]]] = []

    async def discover():
        with h.mcp._lock:
            h.mcp._tool_map = {f"{CK}{n}": ("context-kernel", n) for n in ("get_context", "remember")}
        return schemas, [], []

    async def call_tool(name: str, args: dict[str, Any]) -> tuple[bool, str]:
        calls.append((name, args))
        return engine_reply

    monkeypatch.setattr(h.mcp, "discover_all_tools", discover)
    monkeypatch.setattr(h.mcp, "call_tool", call_tool)
    return h, ws, calls


def header_of(h: AgentHarness, session_id: str) -> dict[str, Any]:
    first = (h.sessions.sessions_dir / f"{session_id}.jsonl").read_text(encoding="utf-8").splitlines()[0]
    return json.loads(first)


LOCAL_ENGINE = EndpointInfo(base_url="http://127.0.0.1:8080/v1", model="local-m", ready=True, local_engine=True)


# 1. Loopback hosts ----------------------------------------------------------------------------------------------


def test_loopback_host_is_an_address_not_a_name_prefix():
    for host in ("127.0.0.1", "127.0.0.2:8080", "localhost", "LOCALHOST:1", "::1", "[::1]", "[::1]:8766"):
        assert is_loopback_host(host), host
    for host in ("127.evil.example", "127.0.0.1.nip.io", "localhost.evil", "0.0.0.0", "10.0.0.1", "", "2130706433"):
        assert not is_loopback_host(host), host
    assert is_loopback_endpoint("http://[::1]:1234/v1")
    assert not is_loopback_endpoint("http://127.evil.example/v1")
    assert not is_loopback_endpoint("http://[bad")


# 2. Verified confidential endpoints ------------------------------------------------------------------------------


def test_a_loopback_url_alone_is_not_a_verified_local_model():
    proxy = EndpointInfo(base_url="http://127.0.0.1:4000/v1")  # e.g. LiteLLM forwarding to the cloud
    assert not is_verified_confidential_endpoint(proxy)
    assert not is_verified_confidential_endpoint("http://127.0.0.1:8080/v1")
    assert is_verified_confidential_endpoint(LOCAL_ENGINE)
    # Declaring a cloud URL a local engine verifies nothing.
    assert not is_verified_confidential_endpoint(EndpointInfo(base_url="https://api.openai.com/v1", local_engine=True))
    router = EndpointInfo(base_url="http://127.0.0.1:7870/v1")
    assert not is_verified_confidential_endpoint(router)
    marked = with_confidential_header(router)
    assert marked.extra_headers[CONFIDENTIAL_HEADER] == "1" and not router.extra_headers
    assert is_verified_confidential_endpoint(marked)
    # The header is only added for OmniLLm's router, and never verifies another proxy.
    assert with_confidential_header(proxy) is proxy
    spoofed = EndpointInfo(base_url="http://127.0.0.1:4000/v1", extra_headers={CONFIDENTIAL_HEADER: "1"})
    assert not is_verified_confidential_endpoint(spoofed)
    assert not is_verified_confidential_session(False, LOCAL_ENGINE)


def test_providers_declare_a_local_engine_explicitly(tmp_path: Path):
    h = AgentHarness(agent_dir=tmp_path / "agent", default_workspace=tmp_path)
    cfg = h.get_config()
    cfg.active_provider = "ollama"
    h.save_config(cfg)
    base = EndpointInfo(base_url="", engine="standalone")
    assert h.resolve_endpoint(base).local_engine is False  # a «local» catalog entry is not enough
    cfg.provider_configs["ollama"] = ProviderUserConfig(local_engine=True)
    h.save_config(cfg)
    assert h.resolve_endpoint(base).local_engine is True
    cfg.base_url_override = "http://127.0.0.1:9999/v1"
    h.save_config(cfg)
    assert h.resolve_endpoint(base).local_engine is False
    cfg.base_url_override_local_engine = True
    h.save_config(cfg)
    assert h.resolve_endpoint(base).local_engine is True


@pytest.mark.anyio
async def test_a_confidential_session_sends_the_omnillm_header_to_the_router(tmp_path: Path, monkeypatch):
    h, ws, _ = harness_with_engine(tmp_path, monkeypatch, (True, json.dumps(PACKAGE)))
    seen: list[dict[str, Any]] = []
    monkeypatch.setattr(httpx, "AsyncClient", scripted_client(["hola"], seen))
    router = EndpointInfo(base_url="http://127.0.0.1:7870/v1", model="m", ready=True)

    sess = h.sessions.create_session("normal", str(ws))
    [ev async for ev in h.run_turn(sess.id, "hola", router)]
    assert CONFIDENTIAL_HEADER not in seen[-1]["headers"]

    cfg = h.get_config()
    cfg.ck_confidential = True
    h.save_config(cfg)
    sess2 = h.sessions.create_session("nda", str(ws))
    [ev async for ev in h.run_turn(sess2.id, "hola", router)]
    assert seen[-1]["headers"].get(CONFIDENTIAL_HEADER) == "1"
    assert h.strict_for(h.get_config(), h.session_endpoint(router, h.get_config())).confidential is True
    assert h.strict_for(h.get_config(), router).confidential is False


# 3. Sticky confidential sessions --------------------------------------------------------------------------------


@pytest.mark.anyio
async def test_nda_context_makes_the_session_confidential_for_good(tmp_path: Path, monkeypatch):
    h, ws, _ = harness_with_engine(tmp_path, monkeypatch, (True, json.dumps(PACKAGE)))
    cfg = h.get_config()
    cfg.ck_confidential = True
    h.save_config(cfg)
    seen: list[dict[str, Any]] = []
    monkeypatch.setattr(httpx, "AsyncClient", scripted_client([(f"{CK}get_context", {"query": "q"}), "listo"], seen))
    sess = h.sessions.create_session("nda", str(ws))
    events = [ev async for ev in h.run_turn(sess.id, "explica core", LOCAL_ENGINE)]
    assert not [e for e in events if e["type"] == "error"], events
    assert header_of(h, sess.id)["confidential"] is True

    # The user switches to a cloud provider: the history is not sent anywhere.
    cfg = h.get_config()
    cfg.active_provider = "openai"
    cfg.provider_configs["openai"] = ProviderUserConfig(api_key="sk-test", model="gpt-x")
    h.save_config(cfg)
    before = len(seen)
    cloud = EndpointInfo(base_url="", engine="standalone")
    events = [ev async for ev in h.run_turn(sess.id, "sigue", cloud)]
    assert [e["type"] for e in events] == ["error"]
    assert "[confidencial]" in events[0]["error"] and "sesión nueva" in events[0]["error"]
    assert len(seen) == before
    with pytest.raises(RuntimeError, match="confidencial"):
        await h.compact_session(sess.id, cloud)
    # Turning the confidential switch off does not unlock it either, even on the local engine.
    cfg.active_provider = "omnillm"
    cfg.ck_confidential = False
    h.save_config(cfg)
    events = [ev async for ev in h.run_turn(sess.id, "sigue", LOCAL_ENGINE)]
    assert [e["type"] for e in events] == ["error"]
    # A new session is not affected.
    fresh = h.sessions.create_session("otra", str(ws))
    events = [ev async for ev in h.run_turn(fresh.id, "hola", cloud)]
    assert not [e for e in events if e["type"] == "error"], events


@pytest.mark.anyio
async def test_engine_context_in_a_normal_session_does_not_make_it_confidential(tmp_path: Path, monkeypatch):
    h, ws, _ = harness_with_engine(tmp_path, monkeypatch, (True, json.dumps(PACKAGE)))
    monkeypatch.setattr(httpx, "AsyncClient", scripted_client([(f"{CK}get_context", {"query": "q"}), "ok"], []))
    sess = h.sessions.create_session("normal", str(ws))
    [ev async for ev in h.run_turn(sess.id, "explica", EndpointInfo(base_url="http://127.0.0.1:8080/v1", model="m"))]
    assert "confidential" not in header_of(h, sess.id)
    assert h.sessions.get_session(sess.id).confidential is False


# 4. Confidential engines need a verified session ----------------------------------------------------------------


@pytest.mark.anyio
async def test_a_confidential_engine_is_only_called_from_a_verified_session(tmp_path: Path, monkeypatch):
    h, ws, calls = harness_with_engine(
        tmp_path, monkeypatch, (True, json.dumps(PACKAGE)), ck_env={"CK_CONFIDENTIAL": "yes"}
    )
    assert h.mcp.server_is_confidential("context-kernel")
    monkeypatch.setattr(httpx, "AsyncClient", scripted_client([(f"{CK}get_context", {"query": "q"}), "ok"], []))
    sess = h.sessions.create_session("cloud", str(ws))
    events = [ev async for ev in h.run_turn(sess.id, "explica", EndpointInfo(base_url="http://127.0.0.1:4000/v1", model="m"))]
    result = next(e for e in events if e["type"] == "tool_result")
    assert result["ok"] is False and "[confidencial]" in result["output"] and "CK_CONFIDENTIAL" in result["output"]
    assert calls == []

    cfg = h.get_config()
    cfg.ck_confidential = True
    h.save_config(cfg)
    monkeypatch.setattr(httpx, "AsyncClient", scripted_client([(f"{CK}get_context", {"query": "q"}), "ok"], []))
    sess2 = h.sessions.create_session("nda", str(ws))
    events = [ev async for ev in h.run_turn(sess2.id, "explica", LOCAL_ENGINE)]
    assert next(e for e in events if e["type"] == "tool_result")["ok"] is True
    assert len(calls) == 1


def test_off_values_of_ck_confidential_leave_the_server_normal(tmp_path: Path):
    h = AgentHarness(agent_dir=tmp_path / "agent", default_workspace=tmp_path)
    servers = [MCPServerConfig(name=f"s{i}", command="x", env={"CK_CONFIDENTIAL": v}) for i, v in enumerate(["", "0", "False", " no ", "off"])]
    h.mcp.use_servers([*servers, MCPServerConfig(name="plain", command="x")])
    assert not any(h.mcp.server_is_confidential(s.name) for s in h.mcp.list_servers())


# 5. Light mode honours [confidencial] ---------------------------------------------------------------------------


@pytest.mark.anyio
async def test_light_mode_locks_the_turn_after_a_confidential_refusal(tmp_path: Path, monkeypatch):
    refusal = "[confidencial] El proyecto «nda» es confidencial y este proceso no lo abre."
    h, ws, calls = harness_with_engine(tmp_path, monkeypatch, (False, refusal))
    steps = [
        (f"{CK}get_context", {"query": "q"}),
        ("read", {"path": "secret.txt"}),
        ("bash", {"command": "echo hola"}),
        (f"{CK}remember", {"text": "x"}),
        (f"{CK}get_context", {"query": "otra"}),
        "No puedo leer ese proyecto.",
    ]
    monkeypatch.setattr(httpx, "AsyncClient", scripted_client(steps, []))
    sess = h.sessions.create_session("cloud", str(ws))
    events = [ev async for ev in h.run_turn(sess.id, "lee secret.txt", EndpointInfo(base_url="http://127.0.0.1:4000/v1", model="m"))]
    results = [e for e in events if e["type"] == "tool_result"]
    assert [r["name"] for r in results] == [f"{CK}get_context", "read", "bash", f"{CK}remember", f"{CK}get_context"]
    for blocked in results[1:4]:
        assert blocked["ok"] is False and blocked.get("blocked") and "[confidencial]" in blocked["output"]
        assert "contenido NDA" not in blocked["output"]
    assert [c[0] for c in calls] == [f"{CK}get_context", f"{CK}get_context"]  # read-only engine calls still run
    # The refusal made the session confidential: the next turn on this (unverified) endpoint is refused.
    assert header_of(h, sess.id)["confidential"] is True

    # The lock is per turn: a fresh session's next turn runs tools again.
    monkeypatch.setattr(httpx, "AsyncClient", scripted_client([("read", {"path": "secret.txt"}), "ok"], []))
    other = h.sessions.create_session("otra", str(ws))
    events = [ev async for ev in h.run_turn(other.id, "lee", EndpointInfo(base_url="http://127.0.0.1:4000/v1", model="m"))]
    assert next(e for e in events if e["type"] == "tool_result")["ok"] is True


@pytest.mark.anyio
async def test_the_verified_confidential_session_is_not_locked(tmp_path: Path, monkeypatch):
    refusal = "[confidencial] Proyecto normal con embeddings en la nube: no se abre en modo confidencial."
    h, ws, _ = harness_with_engine(tmp_path, monkeypatch, (False, refusal))
    cfg = h.get_config()
    cfg.ck_confidential = True
    h.save_config(cfg)
    monkeypatch.setattr(httpx, "AsyncClient", scripted_client([(f"{CK}get_context", {}), ("read", {"path": "secret.txt"}), "ok"], []))
    sess = h.sessions.create_session("nda", str(ws))
    events = [ev async for ev in h.run_turn(sess.id, "lee", LOCAL_ENGINE)]
    assert [e["ok"] for e in events if e["type"] == "tool_result"] == [False, True]


# 6. stdio MCP client --------------------------------------------------------------------------------------------


def _pid_alive(pid: int) -> bool:
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    # A zombie still answers kill(0): check its state where /proc exists.
    stat = Path(f"/proc/{pid}/stat")
    if stat.exists():
        return stat.read_text().split(")")[-1].split()[0] != "Z"
    return True


@pytest.mark.skipif(sys.platform == "win32", reason="process groups are POSIX")
def test_a_stdio_server_that_hangs_is_killed_with_its_children(tmp_path: Path):
    pid_file = tmp_path / "child.pid"
    script = tmp_path / "hang.py"
    script.write_text(
        "import subprocess, sys, time\n"
        f"child = subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(60)'])\n"
        f"open({str(pid_file)!r}, 'w').write(str(child.pid))\n"
        "time.sleep(60)\n",
        encoding="utf-8",
    )
    srv = MCPServerConfig(name="hang", command=sys.executable, args=[str(script)], inherit_env=True)
    start = time.monotonic()
    with pytest.raises(TimeoutError, match="no respondió"):
        _stdio_exchange_sync(srv, "tools/list", {}, timeout_s=2.0)
    assert time.monotonic() - start < 10
    deadline = time.monotonic() + 5
    child = int(pid_file.read_text())
    while _pid_alive(child) and time.monotonic() < deadline:
        time.sleep(0.1)
    assert not _pid_alive(child)


def test_a_chatty_stderr_does_not_block_the_server(tmp_path: Path):
    script = tmp_path / "chatty.py"
    script.write_text(
        "import json, sys\n"
        "sys.stderr.write('x' * 1_000_000); sys.stderr.flush()\n"
        "for line in sys.stdin:\n"
        "    msg = json.loads(line)\n"
        "    if 'id' in msg:\n"
        "        res = {'tools': []} if msg['method'] == 'tools/list' else {}\n"
        "        print(json.dumps({'jsonrpc': '2.0', 'id': msg['id'], 'result': res}), flush=True)\n",
        encoding="utf-8",
    )
    srv = MCPServerConfig(name="chatty", command=sys.executable, args=[str(script)], inherit_env=True)
    assert _stdio_exchange_sync(srv, "tools/list", {}, timeout_s=15.0) == {"tools": []}


def test_an_early_exit_reports_the_tail_of_stderr(tmp_path: Path):
    script = tmp_path / "dies.py"
    script.write_text("import sys\nsys.stderr.write('motor: falta el vault')\nsys.exit(3)\n", encoding="utf-8")
    srv = MCPServerConfig(name="dies", command=sys.executable, args=[str(script)], inherit_env=True)
    with pytest.raises(RuntimeError, match="falta el vault"):
        _stdio_exchange_sync(srv, "tools/list", {}, timeout_s=15.0)


def test_the_context_kernel_server_gets_a_longer_default_timeout():
    assert effective_timeout(MCPServerConfig(name="context-kernel")) == CONTEXT_KERNEL_TIMEOUT_S
    assert effective_timeout(MCPServerConfig(name="context-kernel", timeout_s=45)) == 45
    assert effective_timeout(MCPServerConfig(name="otro")) == 20.0


# 7. Session JSONL metadata --------------------------------------------------------------------------------------


@pytest.mark.anyio
async def test_messages_carry_timestamps_and_the_header_the_model(tmp_path: Path, monkeypatch):
    h, ws, _ = harness_with_engine(tmp_path, monkeypatch, (True, json.dumps(PACKAGE)))
    monkeypatch.setattr(httpx, "AsyncClient", scripted_client([(f"{CK}get_context", {"query": "q"}), "fin"], []))
    sess = h.sessions.create_session("meta", str(ws))
    t0 = time.time()
    [ev async for ev in h.run_turn(sess.id, "hola", EndpointInfo(base_url="http://127.0.0.1:8080/v1", model="qwen-x"))]
    lines = [json.loads(x) for x in (h.sessions.sessions_dir / f"{sess.id}.jsonl").read_text(encoding="utf-8").splitlines()]
    assert lines[0]["model"] == "qwen-x"
    stamps = [rec["message"]["timestamp"] for rec in lines[1:]]
    assert len(stamps) == 4 and all(isinstance(s, float) and s >= t0 - 1 for s in stamps)
    assert stamps == sorted(stamps)


def test_old_session_files_still_load(tmp_path: Path):
    h = AgentHarness(agent_dir=tmp_path / "agent", default_workspace=tmp_path)
    old = h.sessions.sessions_dir / "vieja.jsonl"
    old.write_text(
        json.dumps({"type": "session", "id": "vieja", "title": "t", "workspace": "", "created_at": 1.0, "updated_at": 2.0})
        + "\n"
        + json.dumps({"type": "message", "message": {"role": "user", "content": "hola"}})
        + "\n",
        encoding="utf-8",
    )
    sess = h.sessions.get_session("vieja")
    assert sess is not None and sess.confidential is False and sess.model == "" and sess.governance is None
    h.sessions.save_session(sess)
    header = header_of(h, "vieja")
    assert "timestamp" not in json.loads(old.read_text(encoding="utf-8").splitlines()[1])["message"]
    assert "confidential" not in header and "model" not in header and "governance" not in header


@pytest.mark.anyio
async def test_the_header_keeps_the_strict_governance_snapshot(tmp_path: Path, monkeypatch):
    h, ws, _ = harness_with_engine(tmp_path, monkeypatch, (True, json.dumps(PACKAGE)))
    (ws / "core.py").write_text("x = 1\n", encoding="utf-8")
    cfg = h.get_config()
    cfg.strict_mode = True
    cfg.strict_checks = [{"name": "ok", "command": sys.executable, "args": ["-c", "pass"]}]
    h.save_config(cfg)
    steps = [("submit_plan", {"summary": "cambiar x", "scope_files": ["core.py"], "citations": ["l0-nda-core"]}), "plan listo"]
    monkeypatch.setattr(httpx, "AsyncClient", scripted_client(steps, []))
    sess = h.sessions.create_session("gov", str(ws))
    [ev async for ev in h.run_turn(sess.id, "/cambio haz que x valga 2", EndpointInfo(base_url="http://127.0.0.1:8080/v1", model="m"))]
    gov = header_of(h, sess.id)["governance"]
    assert gov["phase"] == "execute"
    assert gov["scope_files"] == ["core.py"] and gov["citations"] == ["l0-nda-core"]
    assert gov["verified_passed"] is False


# 8. LAN exposure ------------------------------------------------------------------------------------------------


@pytest.mark.anyio
async def test_settings_writes_are_local_only_when_exposed_on_the_lan(monkeypatch, tmp_path: Path):
    from micro_harness.__main__ import LAN_RESTRICTED_PREFIXES

    monkeypatch.setenv("MICROHARNESS_LAN_TOKEN", "t0k")

    async def inner(scope, receive, send):
        await send({"type": "http.response.start", "status": 200, "headers": []})
        await send({"type": "http.response.body", "body": b"ok"})

    mw = LocalOnlyMiddleware(inner, auth_token_env_var="MICROHARNESS_LAN_TOKEN", lan_restricted_prefixes=LAN_RESTRICTED_PREFIXES)

    async def receive():
        return {"type": "http.request", "body": b"", "more_body": False}

    async def status(method: str, path: str, client: str) -> int:
        sent: list[dict[str, Any]] = []

        async def send(msg):
            sent.append(msg)

        scope = {
            "type": "http",
            "method": method,
            "path": path,
            "headers": [(b"host", b"127.0.0.1:8787"), (b"authorization", b"Bearer t0k")],
            "client": (client, 5000),
        }
        await mw(scope, receive, send)
        return sent[0]["status"]

    assert await status("PUT", "/api/agent/config", "192.168.1.66") == 403
    assert await status("POST", "/api/agent/workspace/trust", "192.168.1.66") == 403
    assert await status("GET", "/api/agent/config", "192.168.1.66") == 200
    assert await status("PUT", "/api/agent/mcp", "192.168.1.66") == 403
    assert await status("PUT", "/api/agent/config", "127.0.0.1") == 200


def test_the_audit_log_stays_inside_the_workspace(tmp_path: Path):
    from micro_harness.__main__ import build_standalone_app

    for bad in ("/etc/cron.d/x", "C:\\Windows\\x.jsonl", "\\\\srv\\share\\a", "../fuera.jsonl", "a/../../b", "logs\\..\\..\\x"):
        assert audit_log_path_error(bad), bad
    for good in ("", ".context-kernel/audit.jsonl", "logs/a..b.jsonl"):
        assert audit_log_path_error(good) == "", good

    app = build_standalone_app(tmp_path / "agent", tmp_path, frontend_dist=tmp_path / "nodist")
    with TestClient(app, base_url="http://127.0.0.1:8787") as client:
        cfg = client.get("/api/agent/config").json()
        cfg["strict_audit_log"] = "../../etc/x.jsonl"
        res = client.put("/api/agent/config", json=cfg)
        assert res.status_code == 400 and "workspace" in res.json()["detail"]
        cfg["strict_audit_log"] = "logs/audit.jsonl"
        assert client.put("/api/agent/config", json=cfg).status_code == 200


# 9. ck-hub serve's environment ----------------------------------------------------------------------------------


def test_the_hub_gets_a_scrubbed_environment():
    env = hub_service_env(
        {
            "PATH": "/usr/bin",
            "HOME": "/home/u",
            "LC_ALL": "es_ES.UTF-8",
            "UV_CACHE_DIR": "/c",
            "CK_HUB_DB_PATH": "/h/hub.db",
            "CK_REPO_DIR": "/ck",
            "CK_CONFIDENTIAL": "1",
            "MICROHARNESS_LAN_TOKEN": "x",
            "OMNILLM_API_TOKEN": "x",
            "OPENAI_API_KEY": "x",
            "ANTHROPIC_API_KEY": "x",
            "GEMINI_API_KEY": "x",
            "HF_TOKEN": "x",
        }
    )
    assert env == {
        "PATH": "/usr/bin",
        "HOME": "/home/u",
        "LC_ALL": "es_ES.UTF-8",
        "UV_CACHE_DIR": "/c",
        "CK_HUB_DB_PATH": "/h/hub.db",
        "CK_REPO_DIR": "/ck",
        # Embedding keys a normal project may use through the hub (Context Kernel refuses them for NDA projects).
        "OPENAI_API_KEY": "x",
        "GEMINI_API_KEY": "x",
    }


@pytest.mark.anyio
async def test_the_hub_is_started_with_the_scrubbed_environment(tmp_path: Path, monkeypatch):
    (tmp_path / "hub").mkdir()
    monkeypatch.setenv("MICROHARNESS_LAN_TOKEN", "secreto")
    monkeypatch.setenv("ANTHROPIC_API_KEY", "secreto")
    state = {"up": False}
    launched: list[dict[str, Any]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        if not state["up"]:
            raise httpx.ConnectError("down")
        return httpx.Response(200, json={"items": []})

    class Child:
        pid = 1

        def poll(self):
            return None

    def popen(cmd, **kwargs):
        launched.append(kwargs)
        state["up"] = True
        return Child()

    hub = HubService("http://127.0.0.1:8765", str(tmp_path), transport=httpx.MockTransport(handler), popen=popen, timeout_s=5)
    assert await hub.ensure()
    env = launched[0]["env"]
    assert "PATH" in env and "MICROHARNESS_LAN_TOKEN" not in env and "ANTHROPIC_API_KEY" not in env


def test_a_request_without_a_client_address_is_not_local():
    app = FastAPI()

    @app.get("/x")
    async def x(request: Request) -> dict[str, bool]:
        return {"local": is_local_request(request)}

    def call(client: Any) -> bool:
        scope = {"type": "http", "method": "GET", "path": "/x", "headers": [(b"host", b"127.0.0.1:8787")], "client": client}
        req = Request(scope)
        return is_local_request(req)

    assert call(None) is False
    assert call(("", 0)) is False
    assert call(("127.0.0.1", 1)) is True
    assert call(("::1", 1)) is True
    assert call(("192.168.1.2", 1)) is False
    with TestClient(app, base_url="http://127.0.0.1:8787") as client:
        assert client.get("/x").json() == {"local": True}
