from __future__ import annotations

import base64
import json
from pathlib import Path
from typing import Any

import httpx
import pytest
from fastapi.testclient import TestClient

from micro_harness.__main__ import build_standalone_app
from micro_harness.engine import AgentHarness, EndpointInfo
from micro_harness.providers import ProviderUserConfig
from micro_harness.skills import SkillStore, execute_skill_tool
from micro_harness.tools import execute_core_tool


@pytest.mark.anyio
async def test_list_dir_glob_grep_tools(tmp_path: Path):
    ws = tmp_path / "proj"
    (ws / "src" / "sub").mkdir(parents=True)
    (ws / "node_modules" / "pkg").mkdir(parents=True)
    (ws / "root.py").write_text("def hello():\n    return 'MicroHarness'\n", encoding="utf-8")
    (ws / "src" / "app.py").write_text("VALUE = 42\n# microharness\n", encoding="utf-8")
    (ws / "src" / "sub" / "notes.md").write_text("# Notes\n", encoding="utf-8")
    (ws / "src" / "bin.dat").write_bytes(b"\x00\x01\x02binary")
    (ws / "node_modules" / "pkg" / "ignored.py").write_text("MICROHARNESS\n", encoding="utf-8")

    ok_ld, out_ld = await execute_core_tool(ws, "list_dir", {"path": ".", "max_depth": 3})
    assert ok_ld is True
    assert "src/ [dir]" in out_ld
    assert "root.py" in out_ld
    assert "node_modules" not in out_ld

    ok_gl, out_gl = await execute_core_tool(ws, "glob", {"pattern": "**/*.py"})
    assert ok_gl is True
    assert "root.py" in out_gl
    assert "src/app.py" in out_gl
    assert "ignored.py" not in out_gl

    ok_gr, out_gr = await execute_core_tool(ws, "grep", {"pattern": "microharness", "glob_filter": "*.py"})
    assert ok_gr is True
    assert "root.py:2:" in out_gr
    assert "src/app.py:2:" in out_gr
    assert "ignored.py" not in out_gr
    assert "bin.dat" not in out_gr

    ok_bad, err_bad = await execute_core_tool(ws, "grep", {"pattern": "[invalid("})
    assert ok_bad is False and "inválida" in err_bad


@pytest.mark.anyio
async def test_skills_store_tool_and_prompt_injection(tmp_path: Path):
    ws = tmp_path / "ws"
    ws.mkdir()
    harness = AgentHarness(agent_dir=tmp_path / "agent", default_workspace=ws)

    # Create global and workspace skills via tool
    ok_c1, out_c1 = await execute_skill_tool(
        harness.skills,
        ws,
        {
            "action": "create",
            "name": "FastAPI Testing",
            "description": "Cómo probar endpoints locales",
            "content": "Usa siempre `TestClient(app, base_url='http://127.0.0.1:8787')`.",
            "tags": ["fastapi", "pytest"],
            "scope": "global",
        },
    )
    assert ok_c1 is True and "fastapi-testing" in out_c1

    ok_c2, _ = await execute_skill_tool(
        harness.skills,
        ws,
        {
            "action": "create",
            "name": "deploy-local",
            "description": "Pasos de build del proyecto",
            "content": "Ejecuta `npm run build` en frontend.",
            "scope": "workspace",
        },
    )
    assert ok_c2 is True
    assert (ws / ".microharness" / "skills" / "deploy-local" / "SKILL.md").exists()

    ok_l, out_l = await execute_skill_tool(harness.skills, ws, {"action": "list"})
    assert ok_l is True and "fastapi-testing" in out_l and "deploy-local" in out_l

    ok_r, out_r = await execute_skill_tool(harness.skills, ws, {"action": "read", "name": "fastapi-testing"})
    assert ok_r is True and "TestClient" in out_r

    ok_u, _ = await execute_skill_tool(
        harness.skills,
        ws,
        {"action": "update", "name": "deploy-local", "content": "Nuevo contenido build"},
    )
    assert ok_u is True
    assert harness.skills.get_skill("deploy-local", workspace=ws).content == "Nuevo contenido build"

    # Agent-created skills start disabled until user activates them (#15); trust workspace (#14)
    assert harness.skills.get_skill("fastapi-testing", workspace=ws).enabled is False
    harness.skills.save_skill(
        "fastapi-testing",
        "Cómo probar endpoints locales",
        "Usa siempre `TestClient(app, base_url='http://127.0.0.1:8787')`.",
        enabled=True,
        scope="global",
    )
    harness.skills.save_skill(
        "deploy-local",
        "Pasos de build del proyecto",
        "Nuevo contenido build",
        enabled=True,
        scope="workspace",
        workspace=ws,
    )
    harness.trust_workspace(str(ws), True)

    # Prompt injection with {{skills}} and fallback when customized system prompt omits {{skills}}
    rendered, _, _ = await harness.preview_system_prompt(str(ws))
    assert "fastapi-testing" in rendered and "deploy-local" in rendered

    harness.prompts.save_prompt("system", "Custom system without skills placeholder\n{{tools}}")
    rendered_fallback, _, _ = await harness.preview_system_prompt(str(ws))
    assert "fastapi-testing" in rendered_fallback

    # Path traversal blocked
    with pytest.raises(ValueError):
        harness.skills.save_skill("../evil", "desc", "body")

    ok_d, _ = await execute_skill_tool(harness.skills, ws, {"action": "delete", "name": "deploy-local"})
    assert ok_d is True
    assert harness.skills.get_skill("deploy-local", workspace=ws) is None


def test_skills_session_rename_and_upload_endpoints(tmp_path: Path):
    app = build_standalone_app(agent_dir=tmp_path / "agent", workspace=tmp_path)
    with TestClient(app, base_url="http://127.0.0.1:8787") as client:
        # Skills CRUD
        r_put = client.put(
            "/api/agent/skills/my-skill",
            json={
                "description": "Skill REST",
                "content": "Paso 1: verificar.",
                "enabled": True,
                "tags": ["rest"],
                "scope": "global",
            },
        )
        assert r_put.status_code == 200
        assert r_put.json()["name"] == "my-skill"
        assert len(client.get("/api/agent/skills").json()) == 1
        assert client.get("/api/agent/skills/my-skill").json()["content"] == "Paso 1: verificar."
        assert client.delete("/api/agent/skills/my-skill").json()["deleted"] is True

        # Session rename
        sess = client.post("/api/agent/sessions", json={"title": "Inicial", "workspace": str(tmp_path)}).json()
        renamed = client.patch(f"/api/agent/sessions/{sess['id']}", json={"title": "Renombrada"}).json()
        assert renamed["title"] == "Renombrada"

        # Upload valid image and reject invalid mime
        png_1x1 = base64.b64encode(
            b"\x89PNG\r\n\x1a\n\x00\x00\x00\rIHDR\x00\x00\x00\x01\x00\x00\x00\x01\x08\x06\x00\x00\x00\x1f\x15c4"
        ).decode("ascii")
        up = client.post(
            "/api/agent/uploads",
            json={"filename": "shot.png", "data_base64": png_1x1, "mime": "image/png"},
        )
        assert up.status_code == 200
        up_data = up.json()
        assert client.get(up_data["url"]).status_code == 200

        bad_up = client.post(
            "/api/agent/uploads",
            json={"filename": "bad.txt", "data_base64": png_1x1, "mime": "text/plain"},
        )
        assert bad_up.status_code == 400


@pytest.mark.anyio
async def test_multimodal_sanitization_and_http_400_fallback(monkeypatch, tmp_path: Path):
    img_path = tmp_path / "img.png"
    img_path.write_bytes(b"\x89PNG\r\n\x1a\nfakepng")

    msgs = [
        {"role": "user", "content": "Mira esto", "images": [{"path": str(img_path), "mime": "image/png"}]},
        {"role": "assistant", "content": "", "tool_calls": [{"id": "c1", "type": "function", "function": {"name": "browser", "arguments": "{}"}}]},
        {"role": "tool", "tool_call_id": "c1", "name": "browser", "ok": True, "content": "ok1", "images": [{"path": str(img_path), "mime": "image/png"}]},
        {"role": "tool", "tool_call_id": "c2", "name": "browser", "ok": True, "content": "ok2", "images": [{"path": str(img_path), "mime": "image/png"}]},
        {"role": "tool", "tool_call_id": "c3", "name": "browser", "ok": True, "content": "ok3", "images": [{"path": str(img_path), "mime": "image/png"}]},
    ]
    oai_msgs, used_oai = AgentHarness._sanitize_history_for_api(msgs, include_user_images=True, include_tool_images=True)
    assert used_oai is True
    assert isinstance(oai_msgs[0]["content"], list)
    # Synthetic user image message appended after contiguous tool block with at most 2 tool images
    assert oai_msgs[-1]["role"] == "user"
    img_parts = [p for p in oai_msgs[-1]["content"] if p.get("type") == "image_url"]
    assert len(img_parts) == 2

    ant_msgs, used_ant = AgentHarness._sanitize_history_for_anthropic(msgs, include_user_images=True, include_tool_images=True)
    assert used_ant is True
    tool_results = ant_msgs[-1]["content"]
    assert isinstance(tool_results[0]["content"], str)  # 1st tool image pruned (only last 2 kept)
    assert isinstance(tool_results[1]["content"], list)
    assert isinstance(tool_results[2]["content"], list)

    # Test automatic fallback when endpoint returns 400 on multimodal payload
    harness = AgentHarness(agent_dir=tmp_path / "agent", default_workspace=tmp_path)
    cfg = harness.get_config()
    cfg.active_provider = "openai"
    cfg.provider_configs["openai"] = ProviderUserConfig(
        base_url="https://api.openai.com/v1",
        api_key="sk-test",
        model="text-only-model",
    )
    harness.save_config(cfg)
    sess = harness.sessions.create_session("Fallback", str(tmp_path))

    seen_payloads: list[dict[str, Any]] = []

    class FakeErrStream:
        status_code = 400
        headers = {"content-type": "application/json"}

        async def __aenter__(self):
            return self

        async def __aexit__(self, *args):
            return False

        async def aread(self):
            return b'{"error": "images not supported"}'

    class FakeOkStream:
        status_code = 200
        headers = {"content-type": "text/event-stream"}

        async def __aenter__(self):
            return self

        async def __aexit__(self, *args):
            return False

        async def aiter_lines(self):
            yield 'data: {"choices": [{"delta": {"content": "Respondido sin imagen."}}]}'
            yield "data: [DONE]"

    class FakeClient:
        def __init__(self, *args, **kwargs) -> None:
            pass

        async def __aenter__(self):
            return self

        async def __aexit__(self, *args):
            return False

        def stream(self, method: str, url: str, **kwargs):
            payload = kwargs["json"]
            seen_payloads.append(payload)
            if len(seen_payloads) == 1:
                return FakeErrStream()
            return FakeOkStream()

    monkeypatch.setattr(httpx, "AsyncClient", FakeClient)

    events = [
        ev
        async for ev in harness.run_turn(
            sess.id,
            "Analiza",
            EndpointInfo(base_url="", ready=False),
            images=[{"path": str(img_path), "url": "/api/agent/uploads/img.png", "mime": "image/png"}],
        )
    ]
    assert len(seen_payloads) == 2
    assert isinstance(seen_payloads[0]["messages"][1]["content"], list)
    assert isinstance(seen_payloads[1]["messages"][1]["content"], str)
    assert any(e.get("type") == "info" and "solo texto" in e.get("message", "") for e in events)
    assert "Respondido sin imagen." in "".join(e.get("delta", "") for e in events if e.get("type") == "text_delta")
