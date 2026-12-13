import json
import sys
from pathlib import Path
from typing import Any

import httpx
import pytest
from fastapi.testclient import TestClient

import launch_micro_harness
from micro_harness import AgentHarness, EndpointInfo, MCPServerConfig, ProviderUserConfig, get_provider_catalog
from micro_harness.__main__ import build_standalone_app
from micro_harness.providers import test_provider_connection as probe_provider_connection
from micro_harness.tools import execute_core_tool


@pytest.mark.anyio
async def test_core_tools_and_prompts_transparency(tmp_path: Path):
    ws = tmp_path / "ws"
    ws.mkdir()
    (ws / "AGENTS.md").write_text("Usa pytest siempre.", encoding="utf-8")

    harness = AgentHarness(agent_dir=tmp_path / "agent", default_workspace=ws)

    ok_w, _ = await execute_core_tool(ws, "write", {"path": "src/hello.txt", "content": "hola\nmundo\n"})
    assert ok_w

    ok_r, msg_r = await execute_core_tool(ws, "read", {"path": "src/hello.txt", "offset": 1, "limit": 10})
    assert ok_r and "1: hola" in msg_r and "2: mundo" in msg_r

    ok_e, diff = await execute_core_tool(
        ws, "edit", {"path": "src/hello.txt", "old_text": "mundo", "new_text": "MicroHarness"}
    )
    assert ok_e and "+MicroHarness" in diff

    ok_b, out_b = await execute_core_tool(ws, "bash", {"command": "echo ok_bash"})
    assert ok_b and "ok_bash" in out_b

    harness.prompts.save_prompt("tool_guidelines", "MI_GUIA_PERSONALIZADA")
    rendered_untrusted, _, _ = await harness.preview_system_prompt(str(ws))
    assert "MI_GUIA_PERSONALIZADA" in rendered_untrusted
    assert "Usa pytest siempre." not in rendered_untrusted

    harness.trust_workspace(str(ws), trusted=True)
    rendered, tools, _ = await harness.preview_system_prompt(str(ws))
    assert "MI_GUIA_PERSONALIZADA" in rendered
    assert "Usa pytest siempre." in rendered
    assert len(tools) == 9
    assert {t["function"]["name"] for t in tools} == {
        "read",
        "list_dir",
        "glob",
        "grep",
        "write",
        "edit",
        "bash",
        "skill",
        "browser",
    }

    harness.prompts.reset_prompt("tool_guidelines")
    assert harness.prompts.get_prompt("tool_guidelines").is_customized is False


@pytest.mark.anyio
async def test_mcp_stdio_real_process(tmp_path: Path):
    mcp_script = tmp_path / "mini_mcp.py"
    mcp_script.write_text(
        """import json, sys
for line in sys.stdin:
    line = line.strip()
    if not line:
        continue
    msg = json.loads(line)
    mid = msg.get("id")
    method = msg.get("method")
    if method == "initialize":
        resp = {"jsonrpc": "2.0", "id": mid, "result": {"protocolVersion": "2024-11-05", "capabilities": {}}}
    elif method == "tools/list":
        resp = {"jsonrpc": "2.0", "id": mid, "result": {"tools": [{"name": "add_nums", "description": "Add two ints", "inputSchema": {"type": "object"}}]}}
    elif method == "tools/call":
        args = (msg.get("params") or {}).get("arguments") or {}
        total = int(args.get("a", 0)) + int(args.get("b", 0))
        resp = {"jsonrpc": "2.0", "id": mid, "result": {"content": [{"type": "text", "text": f"sum={total}"}]}}
    elif mid is None:
        continue
    else:
        resp = {"jsonrpc": "2.0", "id": mid, "result": {}}
    sys.stdout.write(json.dumps(resp) + "\\n")
    sys.stdout.flush()
""",
        encoding="utf-8",
    )

    harness = AgentHarness(agent_dir=tmp_path / "agent", default_workspace=tmp_path)
    harness.mcp.save_servers(
        [
            MCPServerConfig(
                name="calc",
                transport="stdio",
                enabled=True,
                command=sys.executable,
                args=[str(mcp_script)],
            )
        ]
    )
    schemas, discovered, errs = await harness.mcp.discover_all_tools()
    assert not errs and len(schemas) == 1
    assert discovered[0].qualified_name == "mcp__calc__add_nums"

    ok, out = await harness.mcp.call_tool("mcp__calc__add_nums", {"a": 17, "b": 25})
    assert ok is True and "sum=42" in out


def test_provider_catalog_starts_empty_without_preloaded_models():
    catalog = {p.id: p for p in get_provider_catalog()}
    assert catalog["omnillm"].category == "local" and catalog["omnillm"].featured is True
    for expected_remote in (
        "github_copilot",
        "anthropic",
        "gemini",
        "openai",
        "openrouter",
        "opencode_go",
        "deepseek",
        "groq",
        "mistral",
        "xai",
        "together",
        "custom",
    ):
        assert expected_remote in catalog
    for p in catalog.values():
        assert p.suggested_models == []
        assert p.default_model == ""


@pytest.mark.anyio
async def test_openai_and_anthropic_tool_loops(monkeypatch, tmp_path: Path):
    ws = tmp_path / "proj"
    ws.mkdir()
    (ws / "note.txt").write_text("MicroHarness OK\n", encoding="utf-8")

    harness = AgentHarness(agent_dir=tmp_path / "agent", default_workspace=ws)
    cfg = harness.get_config()
    cfg.active_provider = "anthropic"
    cfg.provider_configs["anthropic"] = ProviderUserConfig(
        base_url="https://api.anthropic.com",
        api_key="sk-ant-dummy",
        model="claude-sonnet-4-5",
        api_format="anthropic",
    )
    harness.save_config(cfg)
    sess = harness.sessions.create_session("Loop Test", str(ws))

    step = 0

    class FakeStream:
        def __init__(self, lines: list[str]) -> None:
            self.status_code = 200
            self.headers = {"content-type": "text/event-stream"}
            self._lines = lines

        async def __aenter__(self):
            return self

        async def __aexit__(self, *args):
            return False

        async def aiter_lines(self):
            for l in self._lines:
                yield l

    class FakeClient:
        def __init__(self, *args, **kwargs) -> None:
            pass

        async def __aenter__(self):
            return self

        async def __aexit__(self, *args):
            return False

        def stream(self, method: str, url: str, **kwargs):
            nonlocal step
            step += 1
            if step == 1:
                events = [
                    {"type": "message_start", "message": {"usage": {"input_tokens": 30}}},
                    {"type": "content_block_start", "index": 0, "content_block": {"type": "tool_use", "id": "t1", "name": "read", "input": {}}},
                    {"type": "content_block_delta", "index": 0, "delta": {"type": "input_json_delta", "partial_json": '{"path": "note.txt"}'}},
                    {"type": "message_delta", "usage": {"output_tokens": 10}},
                ]
                return FakeStream([f"data: {json.dumps(e)}" for e in events])
            events2 = [
                {"type": "message_start", "message": {"usage": {"input_tokens": 50}}},
                {"type": "content_block_delta", "index": 0, "delta": {"type": "text_delta", "text": "Leído MicroHarness OK."}},
                {"type": "message_delta", "usage": {"output_tokens": 6}},
            ]
            return FakeStream([f"data: {json.dumps(e)}" for e in events2])

    monkeypatch.setattr(httpx, "AsyncClient", FakeClient)

    events = [ev async for ev in harness.run_turn(sess.id, "Lee note.txt", EndpointInfo(base_url="", ready=False))]
    tool_res = next(e for e in events if e["type"] == "tool_result")
    assert tool_res["ok"] is True and "MicroHarness OK" in tool_res["output"]
    assert "Leído MicroHarness OK." in "".join(e.get("delta", "") for e in events if e["type"] == "text_delta")


@pytest.mark.anyio
async def test_dynamic_model_discovery_and_standalone_app(monkeypatch, tmp_path: Path):
    class FakeResp:
        def __init__(self, status_code: int, body: Any) -> None:
            self.status_code = status_code
            self._body = body
            self.text = json.dumps(body)

        def json(self):
            return self._body

    class FakeClient:
        def __init__(self, *args, **kwargs) -> None:
            pass

        async def __aenter__(self):
            return self

        async def __aexit__(self, *args):
            return False

        async def get(self, url: str, headers: dict[str, str]):
            if url == "https://api.openai.com/v1/models":
                return FakeResp(200, {"data": [{"id": "gpt-4.1"}]})
            if url == "http://127.0.0.1:11434/v1/models":
                return FakeResp(404, {})
            if url == "http://127.0.0.1:11434/api/tags":
                return FakeResp(200, {"models": [{"name": "qwen3:32b"}]})
            return FakeResp(404, {})

    monkeypatch.setattr(httpx, "AsyncClient", FakeClient)

    r1 = await probe_provider_connection("openai", "https://api.openai.com/v1", "sk-1", "openai")
    assert r1["ok"] is True and r1["models"] == ["gpt-4.1"]
    r2 = await probe_provider_connection("ollama", "http://127.0.0.1:11434/v1", "", "openai")
    assert r2["ok"] is True and r2["models"] == ["qwen3:32b"]

    app = build_standalone_app(agent_dir=tmp_path / "agent", workspace=tmp_path)
    with TestClient(app, base_url="http://127.0.0.1:8787") as client:
        assert client.get("/api/app/mode").json()["mode"] == "microharness"
        assert client.get("/api/agent/status").json()["standalone"] is True
        assert client.get("/api/agent/tools").json()["total"] == 9
        assert client.get("/api/fs/browse", params={"mode": "folder"}).status_code == 200

    assert launch_micro_harness.select_webview_gui("win32") == "edgechromium"
    assert launch_micro_harness.select_webview_gui("darwin") == "cocoa"
    assert launch_micro_harness.select_webview_gui("linux") is None
