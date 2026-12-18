"""The Plataforma's Context Kernel engine, MCP servers kept running, workspaces from the LAN and the router's ports."""
from __future__ import annotations

import asyncio
import json
import sys
from pathlib import Path

import httpx
import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from micro_harness import context_kernel
from micro_harness.context_kernel import (
    is_omnillm_router_endpoint,
    is_verified_confidential_endpoint,
    omnillm_router_ports,
    set_router_ports,
)
from micro_harness.engine import AgentHarness, EndpointInfo
from micro_harness.mcp_client import (
    MANAGED_ENGINE_TOKEN,
    MANAGED_ENGINE_URL,
    MCPManager,
    MCPServerConfig,
    _http_exchange,
    managed_engine_from_env,
)
from micro_harness.router import create_agent_router

ENGINE = "http://127.0.0.1:8770/mcp"


# ── the Plataforma's engine ──────────────────────────────────────────────


def test_the_platform_engine_is_taken_only_from_a_loopback_url():
    srv = managed_engine_from_env(environ={MANAGED_ENGINE_URL: ENGINE, MANAGED_ENGINE_TOKEN: "t0k"})
    assert srv is not None and srv.transport == "http" and srv.url == ENGINE
    assert srv.headers == {"Authorization": "Bearer t0k"}
    assert srv.name == "context-kernel"
    assert managed_engine_from_env(environ={}) is None
    assert managed_engine_from_env(environ={MANAGED_ENGINE_URL: "http://10.0.0.5:8770/mcp"}) is None
    assert managed_engine_from_env(environ={MANAGED_ENGINE_URL: "file:///tmp/x"}) is None


def _manager(tmp_path: Path, environ: dict[str, str]) -> MCPManager:
    mgr = MCPManager(tmp_path / "agent", environ=environ)
    mgr.save_servers(
        [
            MCPServerConfig(name="context-kernel", command="uv", args=["run", "context-kernel"], env={"CK_CONFIDENTIAL": "1"}),
            MCPServerConfig(name="otro", command="otro-mcp"),
        ]
    )
    return mgr


def test_the_platform_engine_replaces_the_configured_one_without_writing_it(tmp_path: Path):
    mgr = _manager(tmp_path / "a", {MANAGED_ENGINE_URL: ENGINE, MANAGED_ENGINE_TOKEN: "t0k"})
    active = {s.name: s for s in mgr.active_servers()}
    assert active["context-kernel"].url == ENGINE and active["context-kernel"].transport == "http"
    assert active["otro"].command == "otro-mcp"
    # Saved settings are untouched: the UI keeps showing (and saving) the user's own server.
    stored = {s.name: s for s in mgr.list_servers()}
    assert stored["context-kernel"].transport == "stdio"
    assert ENGINE not in (tmp_path / "a" / "agent" / "mcp_servers.json").read_text(encoding="utf-8")
    assert "t0k" not in (tmp_path / "a" / "agent" / "mcp_servers.json").read_text(encoding="utf-8")
    assert not mgr.server_is_confidential("context-kernel")
    assert mgr.managed_engine_status() == {
        "managed": True, "url": ENGINE, "server_name": "context-kernel", "in_use": True,
    }


def test_a_confidential_session_keeps_its_own_engine(tmp_path: Path):
    mgr = _manager(tmp_path, {MANAGED_ENGINE_URL: ENGINE})
    mgr.select_context_engine("context-kernel", use_managed=False)
    active = {s.name: s for s in mgr.active_servers()}
    assert active["context-kernel"].transport == "stdio"
    assert mgr.server_is_confidential("context-kernel")
    assert mgr.managed_engine_status()["in_use"] is False


def test_the_platform_engine_takes_the_configured_server_name(tmp_path: Path):
    mgr = MCPManager(tmp_path / "agent", environ={MANAGED_ENGINE_URL: ENGINE})
    mgr.select_context_engine("ck", use_managed=True)
    assert [(s.name, s.url) for s in mgr.active_servers()] == [("ck", ENGINE)]


def test_explicit_servers_never_get_the_platform_engine(tmp_path: Path):
    mgr = MCPManager(tmp_path / "agent", environ={MANAGED_ENGINE_URL: ENGINE})
    mgr.use_servers([MCPServerConfig(name="context-kernel", command="uv")])
    assert [s.transport for s in mgr.active_servers()] == ["stdio"]


def test_the_harness_picks_the_engine_per_turn(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setenv(MANAGED_ENGINE_URL, ENGINE)
    harness = AgentHarness(agent_dir=tmp_path / "agent", default_workspace=tmp_path)
    seen: list[str] = []

    async def fake_discover():
        seen.append(next(s.transport for s in harness.mcp.active_servers() if s.name == "context-kernel"))
        return [], [], []

    harness.mcp.save_servers([MCPServerConfig(name="context-kernel", command="uv")])
    monkeypatch.setattr(harness.mcp, "discover_all_tools", fake_discover)
    asyncio.run(harness.collect_tools())
    cfg = harness.get_config()
    cfg.ck_confidential = True
    harness.use_config(cfg)
    asyncio.run(harness.collect_tools())
    assert seen == ["http", "stdio"]


# ── HTTP sessions reused ─────────────────────────────────────────────────


def _engine_transport(calls: list[tuple[str, str]], forget_after: int = 0) -> httpx.MockTransport:
    state = {"sessions": 0, "requests": 0}

    def handler(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content or b"{}")
        method = body.get("method", "")
        calls.append((method, request.headers.get("mcp-session-id", "")))
        if method == "initialize":
            state["sessions"] += 1
            sid = f"s{state['sessions']}"
            return httpx.Response(
                200,
                json={"jsonrpc": "2.0", "id": body["id"], "result": {"protocolVersion": "2025-06-18"}},
                headers={"mcp-session-id": sid},
            )
        if "id" not in body:
            return httpx.Response(202)
        state["requests"] += 1
        if forget_after and state["requests"] == forget_after + 1 and request.headers.get("mcp-session-id") == "s1":
            return httpx.Response(404, json={"error": "session not found"})
        return httpx.Response(200, json={"jsonrpc": "2.0", "id": body["id"], "result": {"tools": []}})

    return httpx.MockTransport(handler)


def _patch_client(monkeypatch: pytest.MonkeyPatch, transport: httpx.MockTransport) -> None:
    real = httpx.AsyncClient
    monkeypatch.setattr(httpx, "AsyncClient", lambda *a, **k: real(*a, transport=transport, **k))


def test_an_http_session_is_opened_once_and_reused(monkeypatch: pytest.MonkeyPatch):
    calls: list[tuple[str, str]] = []
    _patch_client(monkeypatch, _engine_transport(calls))
    srv = MCPServerConfig(name="context-kernel", transport="http", url=ENGINE)
    session: dict = {}
    for _ in range(3):
        assert asyncio.run(_http_exchange(srv, "tools/list", {}, session=session)) == {"tools": []}
    assert [m for m, _ in calls].count("initialize") == 1
    assert ("notifications/initialized", "s1") in calls
    assert [sid for m, sid in calls if m == "tools/list"] == ["s1", "s1", "s1"]


def test_a_forgotten_http_session_is_reopened_once(monkeypatch: pytest.MonkeyPatch):
    calls: list[tuple[str, str]] = []
    _patch_client(monkeypatch, _engine_transport(calls, forget_after=1))
    srv = MCPServerConfig(name="context-kernel", transport="http", url=ENGINE)
    session: dict = {}
    asyncio.run(_http_exchange(srv, "tools/list", {}, session=session))
    assert asyncio.run(_http_exchange(srv, "tools/list", {}, session=session)) == {"tools": []}
    assert [m for m, _ in calls].count("initialize") == 2
    assert [sid for m, sid in calls if m == "tools/list"] == ["s1", "s1", "s2"]


# ── stdio servers kept running ───────────────────────────────────────────

FAKE_SERVER = """
import json, os, sys
open(sys.argv[1], 'a').write(f"{os.getpid()}\\n")
for line in sys.stdin:
    msg = json.loads(line)
    if 'id' not in msg:
        continue
    if msg['method'] == 'tools/call' and msg['params']['name'] == 'hang':
        import time; time.sleep(60)
    res = {'tools': [{'name': 'eco'}]} if msg['method'] == 'tools/list' else {'content': [{'type': 'text', 'text': str(os.getpid())}]}
    print(json.dumps({'jsonrpc': '2.0', 'id': msg['id'], 'result': res}), flush=True)
"""


def _stdio_manager(tmp_path: Path, environ: dict[str, str] | None = None) -> tuple[MCPManager, Path]:
    script = tmp_path / "srv.py"
    script.write_text(FAKE_SERVER, encoding="utf-8")
    starts = tmp_path / "starts.txt"
    starts.write_text("", encoding="utf-8")
    mgr = MCPManager(tmp_path / "agent", environ=environ or {})
    mgr.save_servers(
        [MCPServerConfig(name="eco", command=sys.executable, args=[str(script), str(starts)], inherit_env=True, timeout_s=5)]
    )
    asyncio.run(mgr.discover_all_tools())
    return mgr, starts


def _starts(path: Path) -> list[str]:
    return [line for line in path.read_text(encoding="utf-8").splitlines() if line.strip()]


def test_a_stdio_server_is_started_once_for_many_calls(tmp_path: Path):
    mgr, starts = _stdio_manager(tmp_path)
    try:
        answers = [asyncio.run(mgr.call_tool("mcp__eco__eco", {})) for _ in range(3)]
        assert all(ok for ok, _ in answers)
        assert len({text for _, text in answers}) == 1
        assert len(_starts(starts)) == 1
        assert mgr.running_stdio_servers() == ["eco"]
    finally:
        mgr.close()
    assert mgr.running_stdio_servers() == []


def test_a_changed_configuration_restarts_the_server(tmp_path: Path):
    mgr, starts = _stdio_manager(tmp_path)
    try:
        asyncio.run(mgr.call_tool("mcp__eco__eco", {}))
        srv = mgr.list_servers()[0]
        mgr.save_servers([srv.model_copy(update={"timeout_s": 6})])
        assert mgr.running_stdio_servers() == []
        asyncio.run(mgr.discover_all_tools())
        assert len(_starts(starts)) == 2
    finally:
        mgr.close()


def test_an_idle_server_is_stopped_and_started_again_when_needed(tmp_path: Path):
    mgr, starts = _stdio_manager(tmp_path)
    try:
        assert mgr.reap_idle(now=0) == 0  # just used
        assert mgr.reap_idle(now=10**9) == 1
        assert mgr.running_stdio_servers() == []
        ok, _ = asyncio.run(mgr.call_tool("mcp__eco__eco", {}))
        assert ok and len(_starts(starts)) == 2
    finally:
        mgr.close()


def test_a_server_that_times_out_is_replaced_on_the_next_call(tmp_path: Path):
    mgr, starts = _stdio_manager(tmp_path)
    try:
        srv = mgr.list_servers()[0]
        mgr.save_servers([srv.model_copy(update={"timeout_s": 2})])
        asyncio.run(mgr.discover_all_tools())
        mgr._tool_map["mcp__eco__hang"] = ("eco", "hang")
        ok, text = asyncio.run(mgr.call_tool("mcp__eco__hang", {}))
        assert not ok and "no respondió" in text
        assert mgr.running_stdio_servers() == []
        ok, _ = asyncio.run(mgr.call_tool("mcp__eco__eco", {}))
        assert ok and len(_starts(starts)) == 3
    finally:
        mgr.close()


def test_idle_zero_keeps_one_process_per_call(tmp_path: Path):
    mgr, starts = _stdio_manager(tmp_path, {"MICROHARNESS_MCP_IDLE_S": "0"})
    try:
        asyncio.run(mgr.call_tool("mcp__eco__eco", {}))
        assert len(_starts(starts)) == 2  # discovery + call
        assert mgr.running_stdio_servers() == []
    finally:
        mgr.close()


# ── workspaces chosen from the LAN ───────────────────────────────────────


def _lan_app(tmp_path: Path) -> tuple[FastAPI, AgentHarness, Path]:
    ws = tmp_path / "ws"
    ws.mkdir()
    harness = AgentHarness(agent_dir=tmp_path / "agent", default_workspace=ws)
    app = FastAPI()
    app.include_router(create_agent_router(harness, lambda: EndpointInfo(base_url="")), prefix="/api/agent")
    return app, harness, ws


def test_a_lan_client_can_only_use_the_configured_or_trusted_workspaces(tmp_path: Path):
    app, harness, ws = _lan_app(tmp_path)
    other = tmp_path / "otra"
    (other / "sub").mkdir(parents=True)
    remote = TestClient(app, base_url="http://127.0.0.1:8787", client=("192.168.1.50", 50000))
    assert remote.post("/api/agent/sessions", json={"title": "x", "workspace": str(ws / ".")}).status_code == 200
    r = remote.post("/api/agent/sessions", json={"title": "x", "workspace": str(other)})
    assert r.status_code == 403 and "otro equipo" in r.json()["detail"]
    assert remote.get("/api/agent/skills", params={"workspace": str(other)}).status_code == 403
    assert remote.get("/api/agent/workspace/trust", params={"workspace": str(other)}).status_code == 403
    assert remote.post("/api/agent/sessions/x/run", json={"message": "hola", "workspace": str(other)}).status_code == 403
    # A folder trusted on this machine may be used from the LAN, inside it too.
    cfg = harness.get_config()
    cfg.trusted_workspaces = [str(other)]
    harness.use_config(cfg)
    assert remote.post("/api/agent/sessions", json={"title": "x", "workspace": str(other / "sub")}).status_code == 200
    # This machine chooses any folder.
    local = TestClient(app, base_url="http://127.0.0.1:8787")
    assert local.post("/api/agent/sessions", json={"title": "x", "workspace": str(tmp_path)}).status_code == 200


@pytest.mark.skipif(sys.platform == "win32", reason="symlinks")
def test_a_link_inside_the_workspace_does_not_lead_out_of_it(tmp_path: Path):
    app, _, ws = _lan_app(tmp_path)
    outside = tmp_path / "fuera"
    outside.mkdir()
    (ws / "enlace").symlink_to(outside, target_is_directory=True)
    remote = TestClient(app, base_url="http://127.0.0.1:8787", client=("192.168.1.50", 50000))
    assert remote.post("/api/agent/sessions", json={"title": "x", "workspace": str(ws / "enlace")}).status_code == 403


# ── OmniLLm's router on another port ─────────────────────────────────────


@pytest.fixture
def no_router_ports(monkeypatch: pytest.MonkeyPatch):
    monkeypatch.delenv(context_kernel.ROUTER_PORTS_ENV, raising=False)
    set_router_ports([])
    yield
    set_router_ports([])


def _router_endpoint(port: int) -> EndpointInfo:
    return EndpointInfo(
        base_url=f"http://127.0.0.1:{port}/v1", extra_headers={context_kernel.CONFIDENTIAL_HEADER: "1"}
    )


def test_the_router_counts_on_7870_and_on_the_ports_given(no_router_ports, monkeypatch: pytest.MonkeyPatch):
    assert is_omnillm_router_endpoint("http://127.0.0.1:7870/v1")
    assert not is_omnillm_router_endpoint("http://127.0.0.1:7871/v1")
    assert not is_verified_confidential_endpoint(_router_endpoint(7871))
    monkeypatch.setenv(context_kernel.ROUTER_PORTS_ENV, "7871, x, 99999")
    assert omnillm_router_ports() == {7870, 7871}
    assert is_verified_confidential_endpoint(_router_endpoint(7871))
    monkeypatch.delenv(context_kernel.ROUTER_PORTS_ENV)
    set_router_ports([7872])
    assert is_omnillm_router_endpoint("http://localhost:7872/v1")
    # Never another machine, whatever the port.
    assert not is_omnillm_router_endpoint("http://192.168.1.9:7872/v1")


def test_the_settings_set_the_router_ports(no_router_ports, tmp_path: Path):
    harness = AgentHarness(agent_dir=tmp_path / "agent", default_workspace=tmp_path)
    cfg = harness.get_config()
    cfg.omnillm_router_ports = [7875]
    harness.save_config(cfg)
    assert is_omnillm_router_endpoint("http://127.0.0.1:7875/v1")
    reloaded = AgentHarness(agent_dir=tmp_path / "agent", default_workspace=tmp_path)
    assert reloaded.get_config().omnillm_router_ports == [7875]
