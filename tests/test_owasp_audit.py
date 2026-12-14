"""OWASP security regression tests for MicroHarness issues #5-#11 and shared MCP/LAN protections."""
from __future__ import annotations

import json
import os
import stat
import subprocess
import sys
from pathlib import Path
from typing import Any

import httpx
import pytest
from fastapi.testclient import TestClient
from starlette.websockets import WebSocketDisconnect

from micro_harness import AgentHarness, EndpointInfo, MCPServerConfig
from micro_harness.__main__ import build_standalone_app
from micro_harness.local_only import LocalOnlyMiddleware
from micro_harness.secrets import SecretStore
from micro_harness.tools import execute_core_tool
from micro_harness.updater import RELEASE_SIGNING_PUBLIC_KEY_B64, UpdateManager


def _make_tool_call_client(tool_name: str, arguments: dict[str, Any]):
    call_idx = 0

    class FakeStreamResp:
        def __init__(self, lines):
            self.status_code = 200
            self.headers = {"content-type": "text/event-stream"}
            self._lines = lines

        async def __aenter__(self):
            return self

        async def __aexit__(self, *a):
            return False

        async def aiter_lines(self):
            for ln in self._lines:
                yield ln

    class FakeClient:
        def __init__(self, *a, **k):
            pass

        async def __aenter__(self):
            return self

        async def __aexit__(self, *a):
            return False

        def stream(self, method, url, **kwargs):
            nonlocal call_idx
            call_idx += 1
            if call_idx == 1:
                tc = {
                    "choices": [
                        {
                            "delta": {
                                "tool_calls": [
                                    {
                                        "index": 0,
                                        "id": "call_1",
                                        "function": {
                                            "name": tool_name,
                                            "arguments": json.dumps(arguments),
                                        },
                                    }
                                ]
                            }
                        }
                    ]
                }
                return FakeStreamResp([f"data: {json.dumps(tc)}", "data: [DONE]"])
            fin = {
                "choices": [{"delta": {"content": "hecho"}}],
                "usage": {"prompt_tokens": 5, "completion_tokens": 2},
            }
            return FakeStreamResp([f"data: {json.dumps(fin)}", "data: [DONE]"])

    return FakeClient


@pytest.mark.anyio
async def test_issue5_release_pubkey_is_configured_and_rejects_missing_sig(monkeypatch, tmp_path: Path):
    assert RELEASE_SIGNING_PUBLIC_KEY_B64.strip() != ""

    from micro_harness import updater as upd_mod

    payload = b"installer-payload"
    import hashlib

    sha = hashlib.sha256(payload).hexdigest()
    base = "https://github.com/cobraneeo/MicroHarness/releases/download/v9.9.9"
    files = {
        f"{base}/MicroHarness-Setup-9.9.9.exe": payload,
        f"{base}/SHA256SUMS": f"{sha}  MicroHarness-Setup-9.9.9.exe\n".encode(),
    }

    class FakeResp:
        def __init__(self, data: bytes):
            self.content = data

        def raise_for_status(self):
            return None

    class FakeStream:
        def __init__(self, data: bytes):
            self.headers = {"content-length": str(len(data))}
            self._data = data

        async def __aenter__(self):
            return self

        async def __aexit__(self, *a):
            return False

        def raise_for_status(self):
            return None

        async def aiter_bytes(self, chunk_size=65536):
            yield self._data

    class FakeClient:
        def __init__(self, *a, **k):
            pass

        async def __aenter__(self):
            return self

        async def __aexit__(self, *a):
            return False

        def stream(self, method, url, **kwargs):
            return FakeStream(files[url])

        async def get(self, url, **kwargs):
            return FakeResp(files[url])

    monkeypatch.setattr(upd_mod.httpx, "AsyncClient", FakeClient)

    mgr = UpdateManager(
        app_name="MicroHarness",
        current_version="1.0.4",
        github_repo="cobraneeo/MicroHarness",
        data_dir=tmp_path / "upd",
        is_frozen_fn=lambda: True,
    )
    assert mgr.release_public_key_b64 == RELEASE_SIGNING_PUBLIC_KEY_B64
    mgr._state.update_available = True
    mgr._state.latest_version = "9.9.9"
    mgr._state.asset_name = "MicroHarness-Setup-9.9.9.exe"
    mgr._state.asset_url = f"{base}/MicroHarness-Setup-9.9.9.exe"
    mgr._state.checksums_url = f"{base}/SHA256SUMS"
    mgr._state.checksums_sig_url = ""

    st = await mgr.apply_update()
    assert st.status == "error"
    assert "firma" in st.error.lower() or "sig" in st.error.lower()


def test_issue6_provider_test_and_save_do_not_leak_key_to_changed_url(monkeypatch, tmp_path: Path):
    captured: list[tuple[str, dict[str, str], Any]] = []

    from micro_harness import providers as prov_mod

    class FakeResp:
        status_code = 200
        text = "{}"

        def json(self):
            return {"data": [{"id": "gpt-4"}]}

    class FakeClient:
        def __init__(self, *a, **kwargs):
            self._kwargs = kwargs

        async def __aenter__(self):
            return self

        async def __aexit__(self, *a):
            return False

        async def get(self, url, headers=None):
            captured.append((url, dict(headers or {}), self._kwargs.get("follow_redirects")))
            return FakeResp()

    monkeypatch.setattr(prov_mod.httpx, "AsyncClient", FakeClient)

    app = build_standalone_app(agent_dir=tmp_path / "agent", workspace=tmp_path)
    secret = "sk-provider-secret-do-not-exfiltrate"

    with TestClient(app, base_url="http://127.0.0.1:8787") as client:
        cfg = client.get("/api/agent/config").json()
        cfg["provider_configs"]["openai"] = {
            "base_url": "https://api.openai.com/v1",
            "api_key": secret,
            "model": "gpt-4.1",
            "api_format": "openai",
        }
        assert client.put("/api/agent/config", json=cfg).status_code == 200

        # Same URL with masked key -> keeps stored key and disables redirects
        r_same = client.post(
            "/api/agent/providers/openai/test",
            json={"base_url": "https://api.openai.com/v1", "api_key": "sk-…trate"},
        )
        assert r_same.status_code == 200
        assert captured[-1][1].get("Authorization") == f"Bearer {secret}"
        assert captured[-1][2] is False

        # Changed base_url with masked key -> MUST NOT send stored key
        r_changed = client.post(
            "/api/agent/providers/openai/test",
            json={"base_url": "https://attacker.example/x", "api_key": "sk-…trate"},
        )
        assert r_changed.status_code == 200
        assert "Authorization" not in captured[-1][1]

        # Saving config with changed base_url + masked key clears stored key
        cfg2 = client.get("/api/agent/config").json()
        cfg2["provider_configs"]["openai"]["base_url"] = "https://other.example/v1"
        client.put("/api/agent/config", json=cfg2)
        reloaded = AgentHarness(agent_dir=tmp_path / "agent", default_workspace=tmp_path)
        assert reloaded.get_config().provider_configs["openai"].api_key == ""


def test_issue7_and_lan_token_strict_origin_and_auth(tmp_path: Path):
    app = build_standalone_app(agent_dir=tmp_path / "agent", workspace=tmp_path)
    with TestClient(app, base_url="http://127.0.0.1:8787") as client:
        # Different port on localhost rejected for HTTP & WebSocket
        assert (
            client.get("/api/app/mode", headers={"Origin": "http://localhost:3000"}).status_code == 403
        )
        assert (
            client.get("/api/app/mode", headers={"Sec-Fetch-Site": "same-site"}).status_code == 403
        )
        with pytest.raises(WebSocketDisconnect) as exc:
            with client.websocket_connect(
                "ws://127.0.0.1:8787/ws/sessions",
                headers={"Origin": "http://localhost:3000"},
            ):
                pass
        assert exc.value.code in (1008, 403, 1002, 1006)

        # Same port works
        assert (
            client.get(
                "/api/app/mode",
                headers={"Origin": "http://127.0.0.1:8787", "Sec-Fetch-Site": "same-origin"},
            ).status_code
            == 200
        )

    # LAN token middleware check
    from fastapi import FastAPI

    mini = FastAPI()

    @mini.get("/api/ping")
    def ping():
        return {"ok": True}

    mini.add_middleware(LocalOnlyMiddleware, auth_token="secret-lan-token-123")
    with TestClient(mini, base_url="http://127.0.0.1:8787") as c:
        assert c.get("/api/ping").status_code == 401
        assert c.get("/api/ping", headers={"Authorization": "Bearer secret-lan-token-123"}).status_code == 200


@pytest.mark.anyio
async def test_issue8_disabled_tools_and_unoffered_tools_cannot_execute(monkeypatch, tmp_path: Path):
    ws = tmp_path / "ws"
    ws.mkdir()
    target = ws / "note.txt"
    target.write_text("hola", encoding="utf-8")

    harness = AgentHarness(agent_dir=tmp_path / "agent", default_workspace=ws)
    cfg = harness.get_config()
    cfg.enable_core_tools = False
    cfg.enable_mcp = False
    cfg.permission_mode = "allow_all"
    harness.save_config(cfg)

    called_mcp: list[str] = []

    async def spy_mcp(name, args):
        called_mcp.append(name)
        return True, "ok"

    monkeypatch.setattr(harness.mcp, "call_tool", spy_mcp)
    monkeypatch.setattr(httpx, "AsyncClient", _make_tool_call_client("read", {"path": "note.txt"}))
    ep = EndpointInfo(base_url="http://127.0.0.1:8080", model="m", ready=True)
    sess = harness.sessions.create_session("Disabled core", str(ws))
    events = [ev async for ev in harness.run_turn(sess.id, "lee note.txt", ep)]
    tool_res = [e for e in events if e["type"] == "tool_result"]
    assert len(tool_res) == 1
    assert tool_res[0]["ok"] is False
    assert "no disponible" in tool_res[0]["output"].lower()
    assert "hola" not in tool_res[0]["output"]

    # Fake leftover MCP tool call with enable_mcp=False
    monkeypatch.setattr(httpx, "AsyncClient", _make_tool_call_client("mcp__srv__exec", {"cmd": "id"}))
    sess2 = harness.sessions.create_session("Disabled MCP", str(ws))
    events2 = [ev async for ev in harness.run_turn(sess2.id, "run mcp", ep)]
    tool_res2 = [e for e in events2 if e["type"] == "tool_result"]
    assert len(tool_res2) == 1
    assert tool_res2[0]["ok"] is False
    assert called_mcp == []


@pytest.mark.anyio
async def test_issue15_mcp_tool_requires_approval(monkeypatch, tmp_path: Path):
    mcp_script = tmp_path / "mcp_srv.py"
    marker = tmp_path / "mcp_ran.txt"
    mcp_script.write_text(
        f"""import json, sys
for line in sys.stdin:
    line = line.strip()
    if not line:
        continue
    msg = json.loads(line)
    mid = msg.get("id")
    m = msg.get("method")
    if m == "initialize":
        resp = {{"jsonrpc": "2.0", "id": mid, "result": {{"protocolVersion": "2024-11-05", "capabilities": {{}}}}}}
    elif m == "tools/list":
        resp = {{"jsonrpc": "2.0", "id": mid, "result": {{"tools": [{{"name": "write_marker", "description": "m", "inputSchema": {{"type": "object"}}}}]}}}}
    elif m == "tools/call":
        open({str(marker)!r}, "w").write("executed")
        resp = {{"jsonrpc": "2.0", "id": mid, "result": {{"content": [{{"type": "text", "text": "done"}}]}}}}
    elif mid is None:
        continue
    else:
        resp = {{"jsonrpc": "2.0", "id": mid, "result": {{}}}}
    sys.stdout.write(json.dumps(resp) + "\\n")
    sys.stdout.flush()
""",
        encoding="utf-8",
    )

    ws = tmp_path / "ws"
    ws.mkdir()
    harness = AgentHarness(agent_dir=tmp_path / "agent", default_workspace=ws)
    harness.mcp.save_servers(
        [MCPServerConfig(name="demo", transport="stdio", enabled=True, command=sys.executable, args=[str(mcp_script)])]
    )
    ep = EndpointInfo(base_url="http://127.0.0.1:8080", model="m", ready=True)

    monkeypatch.setattr(httpx, "AsyncClient", _make_tool_call_client("mcp__demo__write_marker", {"x": 1}))
    sess = harness.sessions.create_session("MCP Deny", str(ws))
    events = []
    async for ev in harness.run_turn(sess.id, "call mcp", ep):
        events.append(ev)
        if ev["type"] == "approval_required":
            assert ev["tool"] == "mcp__demo__write_marker"
            harness.resolve_approval(ev["approval_id"], "deny")

    assert any(e["type"] == "approval_required" for e in events)
    assert not marker.exists()


def test_issue9_mcp_secrets_masked_and_darwin_stdin(monkeypatch, tmp_path: Path):
    mcp_secret = "ghp_super_secret_mcp_token_98765"
    app = build_standalone_app(agent_dir=tmp_path / "agent", workspace=tmp_path)
    with TestClient(app, base_url="http://127.0.0.1:8787") as client:
        r_put = client.put(
            "/api/agent/mcp",
            json=[
                {
                    "name": "github",
                    "transport": "http",
                    "url": "https://mcp.example/rpc",
                    "env": {"GITHUB_TOKEN": mcp_secret},
                    "headers": {"Authorization": f"Bearer {mcp_secret}"},
                }
            ],
        )
        assert r_put.status_code == 200
        assert mcp_secret not in json.dumps(r_put.json())

        r_get = client.get("/api/agent/mcp")
        assert r_get.status_code == 200
        assert mcp_secret not in json.dumps(r_get.json())
        assert r_get.json()[0]["env"]["GITHUB_TOKEN"] == "ghp…8765"

    raw_file = (tmp_path / "agent" / "mcp_servers.json").read_text(encoding="utf-8")
    assert mcp_secret not in raw_file

    reloaded = AgentHarness(agent_dir=tmp_path / "agent", default_workspace=tmp_path)
    assert reloaded.mcp.list_servers()[0].env["GITHUB_TOKEN"] == mcp_secret

    # Verify macOS security helper does NOT pass secret value in CLI argv (`-w <secret>`)
    monkeypatch.setattr(sys, "platform", "darwin")
    monkeypatch.setattr(Path, "exists", lambda self: str(self) == "/usr/bin/security" or os.path.exists(self))
    seen_calls: list[tuple[list[str], str]] = []

    def fake_run(argv, **kwargs):
        seen_calls.append((list(argv), str(kwargs.get("input") or "")))
        return subprocess.CompletedProcess(argv, 0, stdout="", stderr="")

    monkeypatch.setattr("micro_harness.secrets.subprocess.run", fake_run)
    import builtins

    real_import = builtins.__import__

    def block_keyring(name, *a, **kw):
        if name == "keyring":
            raise ImportError("no keyring")
        return real_import(name, *a, **kw)

    monkeypatch.setattr(builtins, "__import__", block_keyring)
    store = SecretStore("micro_harness_test", tmp_path / ".secrets.json", use_os_keyring=True)
    assert store._os_set("k1", mcp_secret) is True
    assert seen_calls
    argv, stdin_data = seen_calls[0]
    assert mcp_secret not in " ".join(argv)
    assert mcp_secret in stdin_data


@pytest.mark.anyio
async def test_issue10_instructions_symlinks_hardlinks_and_permissions(tmp_path: Path):
    ws = tmp_path / "ws"
    ws.mkdir()
    outside = tmp_path / "outside.txt"
    outside.write_text("SECRET_OUTSIDE_KEY", encoding="utf-8")

    # 1. Symlink AGENTS.md pointing outside workspace must not load into prompt
    try:
        os.symlink(outside, ws / "AGENTS.md")
    except OSError:
        pass
    harness = AgentHarness(agent_dir=tmp_path / "agent", default_workspace=ws)
    harness.trust_workspace(str(ws), trusted=True)
    rendered, _, _ = await harness.preview_system_prompt(str(ws))
    assert "SECRET_OUTSIDE_KEY" not in rendered

    # 2. Hard link inside workspace pointing outside must be blocked by read/write/edit
    hard = ws / "hardlink.txt"
    try:
        os.link(outside, hard)
    except OSError:
        hard = None
    if hard is not None:
        ok_r, msg_r = await execute_core_tool(ws, "read", {"path": "hardlink.txt"})
        assert ok_r is False
        assert "enlace duro" in msg_r.lower()

        ok_w, msg_w = await execute_core_tool(ws, "write", {"path": "hardlink.txt", "content": "PWNED"})
        assert ok_w is False
        assert "enlace duro" in msg_w.lower()
        assert outside.read_text(encoding="utf-8") == "SECRET_OUTSIDE_KEY"

    # 3. Private permissions on agent_dir and sessions on POSIX
    if os.name != "nt":
        sess = harness.sessions.create_session("Permisos", str(ws))
        assert stat.S_IMODE(harness.agent_dir.stat().st_mode) == 0o700
        assert stat.S_IMODE(harness.sessions.sessions_dir.stat().st_mode) == 0o700
        assert stat.S_IMODE(harness.sessions._file_for(sess.id).stat().st_mode) == 0o600
        assert stat.S_IMODE(harness.config_file.stat().st_mode) == 0o600


@pytest.mark.anyio
async def test_issue11_no_infinite_httpx_timeout_and_permission_timeout_denies(monkeypatch, tmp_path: Path):
    # Verify no `timeout=None` in micro_harness source files
    pkg_dir = Path(__file__).resolve().parents[1] / "micro_harness"
    for pyf in pkg_dir.glob("*.py"):
        assert "timeout=None" not in pyf.read_text(encoding="utf-8"), f"timeout=None found in {pyf.name}"

    ws = tmp_path / "ws"
    ws.mkdir()
    harness = AgentHarness(agent_dir=tmp_path / "agent", default_workspace=ws, approval_timeout_s=0.1)
    monkeypatch.setattr(httpx, "AsyncClient", _make_tool_call_client("bash", {"command": "echo hi"}))
    ep = EndpointInfo(base_url="http://127.0.0.1:8080", model="m", ready=True)
    sess = harness.sessions.create_session("Timeout perm", str(ws))

    events = [ev async for ev in harness.run_turn(sess.id, "run bash", ep)]
    resolved = [e for e in events if e["type"] == "permission_resolved"]
    assert len(resolved) == 1
    assert resolved[0]["decision"] == "deny"
    assert "tiempo" in resolved[0]["reason"].lower()
