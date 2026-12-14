from __future__ import annotations

import asyncio
import json
from pathlib import Path
from typing import Any

import httpx
import pytest
from fastapi.testclient import TestClient

from micro_harness.__main__ import build_standalone_app
from micro_harness.engine import AgentHarness, EndpointInfo
from micro_harness.permissions import PermissionManager, classify_tool_action
from micro_harness.providers import ProviderUserConfig


def test_classify_tool_actions_and_modes():
    assert classify_tool_action("read", {"path": "a.py"})[:2] == ("read", "tool:read")
    assert classify_tool_action("list_dir", {"path": "."})[:2] == ("read", "tool:list_dir")
    assert classify_tool_action("glob", {"pattern": "**/*.py"})[:2] == ("read", "tool:glob")
    assert classify_tool_action("grep", {"pattern": "foo"})[:2] == ("read", "tool:grep")
    assert classify_tool_action("write", {"path": "x.py"})[:2] == ("write", "tool:write")
    assert classify_tool_action("edit", {"path": "x.py"})[:2] == ("write", "tool:edit")
    assert classify_tool_action("bash", {"command": "pytest"})[:2] == ("execute", "tool:bash")

    assert classify_tool_action("skill", {"action": "list"})[:2] == ("read", "skill:read")
    assert classify_tool_action("skill", {"action": "read", "name": "s1"})[:2] == ("read", "skill:read")
    assert classify_tool_action("skill", {"action": "create", "name": "s1"})[:2] == ("write", "skill:write:workspace")
    assert classify_tool_action("skill", {"action": "create", "name": "s1", "scope": "global"})[:2] == ("write", "skill:write:global")

    assert classify_tool_action("browser", {"action": "snapshot"})[:2] == ("browser_read", "browser:read")
    assert classify_tool_action("browser", {"action": "screenshot"})[:2] == ("browser_read", "browser:read")
    assert classify_tool_action("browser", {"action": "tabs", "subaction": "list"})[:2] == ("browser_read", "browser:read")
    assert classify_tool_action("browser", {"action": "tabs", "subaction": "new"})[:2] == ("browser_interact", "browser:interact")
    assert classify_tool_action("browser", {"action": "open", "url": "https://example.com"})[:2] == ("browser_interact", "browser:interact:https://example.com")
    assert classify_tool_action("browser", {"action": "eval", "script": "1+1"})[:2] == ("execute", "browser:eval")

    assert classify_tool_action("mcp__calc__add", {"a": 1})[:2] == ("mcp", "mcp:mcp__calc__add")

    pm = PermissionManager()
    # strict: asks for everything unless allow_session granted
    assert pm.needs_confirmation("strict", "s1", "read", "tool:read") is True
    assert pm.needs_confirmation("strict", "s1", "execute", "tool:bash") is True

    # balanced: auto-allows read & browser_read, asks for write/execute/browser_interact/mcp
    assert pm.needs_confirmation("balanced", "s1", "read", "tool:read") is False
    assert pm.needs_confirmation("balanced", "s1", "browser_read", "browser:read") is False
    assert pm.needs_confirmation("balanced", "s1", "write", "tool:write") is True
    assert pm.needs_confirmation("balanced", "s1", "execute", "tool:bash") is True
    assert pm.needs_confirmation("balanced", "s1", "browser_interact", "browser:interact") is True
    assert pm.needs_confirmation("balanced", "s1", "mcp", "mcp:calc") is True

    # allow_all: never asks
    assert pm.needs_confirmation("allow_all", "s1", "execute", "tool:bash") is False
    assert pm.needs_confirmation("allow_all", "s1", "mcp", "mcp:calc") is False

    # session allow-list overrides strict/balanced
    pm.grant_session_allow("s1", "tool:write")
    assert pm.needs_confirmation("balanced", "s1", "write", "tool:write") is False
    assert pm.needs_confirmation("strict", "s1", "write", "tool:write") is False
    pm.clear_session_allows("s1")
    assert pm.needs_confirmation("balanced", "s1", "write", "tool:write") is True


def _make_mock_openai_client(monkeypatch, step_responses: list[list[dict[str, Any]]]):
    step_idx = 0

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

    class FakeAsyncClient:
        def __init__(self, *args, **kwargs) -> None:
            pass

        async def __aenter__(self):
            return self

        async def __aexit__(self, *args):
            return False

        def stream(self, method: str, url: str, **kwargs):
            nonlocal step_idx
            chunks = step_responses[min(step_idx, len(step_responses) - 1)]
            step_idx += 1
            return FakeStream([f"data: {json.dumps(c)}" for c in chunks] + ["data: [DONE]"])

    monkeypatch.setattr(httpx, "AsyncClient", FakeAsyncClient)


@pytest.mark.anyio
async def test_permission_sse_allow_once_allow_session_and_deny(monkeypatch, tmp_path: Path):
    ws = tmp_path / "ws"
    ws.mkdir()
    harness = AgentHarness(agent_dir=tmp_path / "agent", default_workspace=ws)
    cfg = harness.get_config()
    cfg.permission_mode = "balanced"
    cfg.active_provider = "openai"
    cfg.provider_configs["openai"] = ProviderUserConfig(
        base_url="https://api.openai.com/v1",
        api_key="sk-test",
        model="gpt-4.1",
    )
    harness.save_config(cfg)
    sess = harness.sessions.create_session("Perm Test", str(ws))

    # Step 1: write a.txt (denied with reason)
    # Step 2: write b.txt (allow_session)
    # Step 3: write c.txt (auto-allowed via session scope)
    # Step 4: final answer
    _make_mock_openai_client(
        monkeypatch,
        [
            [
                {
                    "choices": [
                        {
                            "delta": {
                                "tool_calls": [
                                    {
                                        "index": 0,
                                        "id": "call_1",
                                        "function": {"name": "write", "arguments": json.dumps({"path": "a.txt", "content": "no"})},
                                    }
                                ]
                            }
                        }
                    ]
                }
            ],
            [
                {
                    "choices": [
                        {
                            "delta": {
                                "tool_calls": [
                                    {
                                        "index": 0,
                                        "id": "call_2",
                                        "function": {"name": "write", "arguments": json.dumps({"path": "b.txt", "content": "si"})},
                                    }
                                ]
                            }
                        }
                    ]
                }
            ],
            [
                {
                    "choices": [
                        {
                            "delta": {
                                "tool_calls": [
                                    {
                                        "index": 0,
                                        "id": "call_3",
                                        "function": {"name": "write", "arguments": json.dumps({"path": "c.txt", "content": "auto"})},
                                    }
                                ]
                            }
                        }
                    ]
                }
            ],
            [{"choices": [{"delta": {"content": "Terminado."}}]}],
        ],
    )

    events: list[dict[str, Any]] = []
    perm_requests: list[dict[str, Any]] = []

    async def _consumer():
        async for ev in harness.run_turn(sess.id, "Escribe archivos", EndpointInfo(base_url="", ready=False)):
            events.append(ev)
            if ev.get("type") == "permission_request":
                perm_requests.append(ev)
                if len(perm_requests) == 1:
                    harness.permissions.resolve(ev["request_id"], "deny", "no sobrescribas a.txt")
                elif len(perm_requests) == 2:
                    harness.permissions.resolve(ev["request_id"], "allow_session", "")

    await asyncio.wait_for(_consumer(), timeout=5.0)

    # Only 2 permission prompts should have fired (3rd write was auto-allowed by allow_session)
    assert len(perm_requests) == 2
    assert not (ws / "a.txt").exists()
    assert (ws / "b.txt").read_text(encoding="utf-8") == "si"
    assert (ws / "c.txt").read_text(encoding="utf-8") == "auto"

    tool_results = [e for e in events if e["type"] == "tool_result"]
    assert tool_results[0]["ok"] is False
    assert "no sobrescribas a.txt" in tool_results[0]["output"]
    assert tool_results[1]["ok"] is True
    assert tool_results[2]["ok"] is True
    assert harness.permissions.get_session_allows(sess.id) == ["tool:write"]


@pytest.mark.anyio
async def test_abort_unblocks_pending_permission(monkeypatch, tmp_path: Path):
    ws = tmp_path / "ws"
    ws.mkdir()
    harness = AgentHarness(agent_dir=tmp_path / "agent", default_workspace=ws)
    cfg = harness.get_config()
    cfg.permission_mode = "strict"
    cfg.active_provider = "openai"
    cfg.provider_configs["openai"] = ProviderUserConfig(
        base_url="https://api.openai.com/v1",
        api_key="sk-test",
        model="gpt-4.1",
    )
    harness.save_config(cfg)
    sess = harness.sessions.create_session("Abort Test", str(ws))

    _make_mock_openai_client(
        monkeypatch,
        [
            [
                {
                    "choices": [
                        {
                            "delta": {
                                "tool_calls": [
                                    {
                                        "index": 0,
                                        "id": "call_1",
                                        "function": {"name": "bash", "arguments": json.dumps({"command": "echo hi"})},
                                    }
                                ]
                            }
                        }
                    ]
                }
            ],
            [{"choices": [{"delta": {"content": "unreachable"}}]}],
        ],
    )

    events: list[dict[str, Any]] = []

    async def _run():
        async for ev in harness.run_turn(sess.id, "Ejecuta echo", EndpointInfo(base_url="", ready=False)):
            events.append(ev)
            if ev.get("type") == "permission_request":
                assert harness.abort(sess.id) is True

    await asyncio.wait_for(_run(), timeout=5.0)
    assert any(e.get("type") == "done" for e in events)
    assert harness.permissions.list_pending(sess.id) == []


def test_permissions_rest_endpoints(tmp_path: Path):
    app = build_standalone_app(agent_dir=tmp_path / "agent", workspace=tmp_path)
    harness: AgentHarness = app.state.harness
    harness.permissions.grant_session_allow("sess1", "tool:write")

    with TestClient(app, base_url="http://127.0.0.1:8787") as client:
        assert client.get("/api/agent/permissions/pending").json() == []
        assert client.get("/api/agent/sessions/sess1/permissions").json() == {"allows": ["tool:write"]}
        assert client.delete("/api/agent/sessions/sess1/permissions").json() == {"cleared": True}
        assert client.get("/api/agent/sessions/sess1/permissions").json() == {"allows": []}
        assert client.post(
            "/api/agent/permissions/perm_missing/respond",
            json={"decision": "allow_once", "reason": ""},
        ).status_code == 404
