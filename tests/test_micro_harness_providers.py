import json
from pathlib import Path
from typing import Any

import httpx
import pytest
from fastapi.testclient import TestClient

import launch_micro_harness
from micro_harness import AgentHarness, EndpointInfo, ProviderUserConfig, get_provider_catalog
from micro_harness.__main__ import build_standalone_app
from micro_harness.providers import test_provider_connection as probe_provider_connection


def test_provider_catalog_has_featured_omnillm_and_cloud_providers():
    catalog = {p.id: p for p in get_provider_catalog()}
    assert catalog["omnillm"].category == "local"
    assert catalog["omnillm"].featured is True
    for p in catalog.values():
        assert p.suggested_models == []
        assert p.default_model == ""
    for expected_local in ("omnillm", "ollama", "llamacpp", "lmstudio", "vllm"):
        assert expected_local in catalog
        assert catalog[expected_local].category == "local"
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
        assert catalog[expected_remote].category == "remote"
    assert catalog["anthropic"].api_format == "anthropic"
    assert "X-Title" in catalog["openrouter"].extra_headers


def test_resolve_endpoint_for_standalone_and_providers(tmp_path: Path):
    harness = AgentHarness(agent_dir=tmp_path / "agent", default_workspace=tmp_path)

    # Embedded OmniLLm active endpoint
    embedded = EndpointInfo(base_url="http://127.0.0.1:8080", model="Qwen4", engine="basalt", ready=True)
    ep1 = harness.resolve_endpoint(embedded)
    assert ep1.provider_id == "omnillm"
    assert ep1.base_url == "http://127.0.0.1:8080"
    assert ep1.ready is True

    # Switch to Anthropic in config
    cfg = harness.get_config()
    cfg.active_provider = "anthropic"
    cfg.provider_configs["anthropic"] = ProviderUserConfig(
        base_url="https://api.anthropic.com",
        api_key="sk-ant-test",
        model="claude-sonnet-4-5",
        api_format="anthropic",
    )
    harness.save_config(cfg)

    standalone_base = EndpointInfo(base_url="http://127.0.0.1:8080/v1", model="default", engine="standalone", ready=True)
    ep2 = harness.resolve_endpoint(standalone_base)
    assert ep2.provider_id == "anthropic"
    assert ep2.api_format == "anthropic"
    assert ep2.api_key == "sk-ant-test"
    assert ep2.model == "claude-sonnet-4-5"
    assert ep2.ready is True


@pytest.mark.anyio
async def test_anthropic_streaming_tool_loop(monkeypatch, tmp_path: Path):
    ws = tmp_path / "ws"
    ws.mkdir()
    (ws / "readme.txt").write_text("MicroHarness Anthropic OK\n", encoding="utf-8")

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
    sess = harness.sessions.create_session("Anthropic Test", str(ws))

    step = 0

    class FakeAnthropicStream:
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

    class FakeAsyncClient:
        def __init__(self, *args, **kwargs) -> None:
            pass

        async def __aenter__(self):
            return self

        async def __aexit__(self, *args):
            return False

        def stream(self, method: str, url: str, **kwargs):
            nonlocal step
            step += 1
            assert url.endswith("/v1/messages")
            assert kwargs["headers"]["x-api-key"] == "sk-ant-dummy"
            if step == 1:
                events = [
                    {"type": "message_start", "message": {"usage": {"input_tokens": 40}}},
                    {"type": "content_block_start", "index": 0, "content_block": {"type": "thinking"}},
                    {"type": "content_block_delta", "index": 0, "delta": {"type": "thinking_delta", "thinking": "Leo el archivo."}},
                    {"type": "content_block_start", "index": 1, "content_block": {"type": "tool_use", "id": "toolu_1", "name": "read", "input": {}}},
                    {"type": "content_block_delta", "index": 1, "delta": {"type": "input_json_delta", "partial_json": '{"path": "readme.txt"}'}},
                    {"type": "message_delta", "usage": {"output_tokens": 12}},
                ]
                return FakeAnthropicStream([f"data: {json.dumps(e)}" for e in events])

            events2 = [
                {"type": "message_start", "message": {"usage": {"input_tokens": 70}}},
                {"type": "content_block_start", "index": 0, "content_block": {"type": "text"}},
                {"type": "content_block_delta", "index": 0, "delta": {"type": "text_delta", "text": "Contenido verificado."}},
                {"type": "message_delta", "usage": {"output_tokens": 6}},
            ]
            return FakeAnthropicStream([f"data: {json.dumps(e)}" for e in events2])

    monkeypatch.setattr(httpx, "AsyncClient", FakeAsyncClient)

    out_events: list[dict[str, Any]] = []
    async for ev in harness.run_turn(sess.id, "Lee readme.txt", EndpointInfo(base_url="", ready=False)):
        out_events.append(ev)

    tool_res = next(e for e in out_events if e["type"] == "tool_result")
    assert tool_res["ok"] is True
    assert "MicroHarness Anthropic OK" in tool_res["output"]
    text_out = "".join(e.get("delta", "") for e in out_events if e["type"] == "text_delta")
    assert "Contenido verificado." in text_out


def test_standalone_app_endpoints_and_launcher(tmp_path: Path):
    app = build_standalone_app(agent_dir=tmp_path / "agent", workspace=tmp_path)
    with TestClient(app, base_url="http://127.0.0.1:7860") as client:
        r_mode = client.get("/api/app/mode")
        assert r_mode.status_code == 200
        assert r_mode.json()["mode"] == "microharness"

        r_prov = client.get("/api/agent/providers")
        assert r_prov.status_code == 200
        pids = {p["id"] for p in r_prov.json()["providers"]}
        assert {"omnillm", "ollama", "github_copilot", "anthropic", "gemini", "openai", "openrouter", "opencode_go"} <= pids

        r_status = client.get("/api/agent/status")
        assert r_status.status_code == 200
        assert r_status.json()["standalone"] is True

        r_browse = client.get("/api/fs/browse", params={"mode": "folder"})
        assert r_browse.status_code == 200
        assert "entries" in r_browse.json()

    assert launch_micro_harness.select_webview_gui("win32") == "edgechromium"
    assert launch_micro_harness.select_webview_gui("darwin") == "cocoa"
    assert launch_micro_harness.select_webview_gui("linux") is None


@pytest.mark.anyio
async def test_dynamic_model_discovery_per_provider_format(monkeypatch):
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
                return FakeResp(200, {"data": [{"id": "gpt-4.1"}, {"id": "o4-mini"}]})
            if url == "https://api.anthropic.com/v1/models":
                assert headers.get("x-api-key") == "sk-ant-1"
                return FakeResp(200, {"data": [{"id": "claude-sonnet-4-5"}]})
            if url == "https://models.github.ai/catalog/models":
                return FakeResp(200, [{"id": "openai/gpt-4o"}, {"name": "deepseek/DeepSeek-R1"}])
            if url == "http://127.0.0.1:11434/v1/models":
                return FakeResp(404, {"error": "not found"})
            if url == "http://127.0.0.1:11434/api/tags":
                return FakeResp(200, {"models": [{"name": "qwen3:32b"}, {"name": "llama3.3:latest"}]})
            return FakeResp(404, {})

    monkeypatch.setattr(httpx, "AsyncClient", FakeClient)

    r_openai = await probe_provider_connection("openai", "https://api.openai.com/v1", "sk-1", "openai")
    assert r_openai["ok"] is True and r_openai["models"] == ["gpt-4.1", "o4-mini"]

    r_ant = await probe_provider_connection("anthropic", "https://api.anthropic.com", "sk-ant-1", "anthropic")
    assert r_ant["ok"] is True and r_ant["models"] == ["claude-sonnet-4-5"]

    r_gh = await probe_provider_connection("github_copilot", "https://models.github.ai/inference", "ghp_1", "openai")
    assert r_gh["ok"] is True and r_gh["models"] == ["openai/gpt-4o", "deepseek/DeepSeek-R1"]

    r_oll = await probe_provider_connection("ollama", "http://127.0.0.1:11434/v1", "", "openai")
    assert r_oll["ok"] is True and r_oll["models"] == ["qwen3:32b", "llama3.3:latest"]
