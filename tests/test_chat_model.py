"""Each chat can choose its model (OmniLLm's router: any of its backends' models); without a choice, the agent's."""
from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import httpx
import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from micro_harness import EndpointInfo
from micro_harness.router import create_agent_router
from micro_harness.context_kernel import CONFIDENTIAL_HEADER

from test_nda_integration_fixes import PACKAGE, harness_with_engine, scripted_client

ROUTER = EndpointInfo(base_url="http://127.0.0.1:7870/v1", model="omnillm", api_key="omk_x", ready=True)


def test_the_chosen_model_is_kept_in_the_session(tmp_path: Path, monkeypatch) -> None:
    h, ws, _ = harness_with_engine(tmp_path, monkeypatch, (True, json.dumps(PACKAGE)))
    sess = h.sessions.create_session("x", str(ws))
    assert h.sessions.set_chosen_model(sess.id, "  anthropic/claude-opus-5-5 ").chosen_model == "anthropic/claude-opus-5-5"
    assert h.sessions.get_session(sess.id).chosen_model == "anthropic/claude-opus-5-5"  # read back from disk
    with pytest.raises(ValueError):
        h.sessions.set_chosen_model(sess.id, "a\nb")
    with pytest.raises(ValueError):
        h.sessions.set_chosen_model(sess.id, "x" * 201)
    assert h.sessions.set_chosen_model("no-existe", "m") is None


@pytest.mark.anyio
async def test_a_turn_uses_the_chats_model(tmp_path: Path, monkeypatch) -> None:
    h, ws, _ = harness_with_engine(tmp_path, monkeypatch, (True, json.dumps(PACKAGE)))
    seen: list[dict[str, Any]] = []
    monkeypatch.setattr(httpx, "AsyncClient", scripted_client(["hola"], seen))
    sess = h.sessions.create_session("x", str(ws))
    [ev async for ev in h.run_turn(sess.id, "hola", ROUTER)]
    assert seen[-1]["json"]["model"] == "omnillm"
    h.sessions.set_chosen_model(sess.id, "openai/gpt-6.2-sol")
    [ev async for ev in h.run_turn(sess.id, "otra", ROUTER)]
    assert seen[-1]["json"]["model"] == "openai/gpt-6.2-sol"
    assert h.sessions.get_session(sess.id).model == "openai/gpt-6.2-sol"
    # Another chat keeps the agent's model.
    other = h.sessions.create_session("y", str(ws))
    [ev async for ev in h.run_turn(other.id, "hola", ROUTER)]
    assert seen[-1]["json"]["model"] == "omnillm"


@pytest.mark.anyio
async def test_the_models_come_from_the_endpoint_and_respect_confidentiality(tmp_path: Path, monkeypatch) -> None:
    h, ws, _ = harness_with_engine(tmp_path, monkeypatch, (True, json.dumps(PACKAGE)))
    calls: list[httpx.Request] = []

    def router(request: httpx.Request) -> httpx.Response:
        calls.append(request)
        private_only = request.headers.get(CONFIDENTIAL_HEADER) == "1"
        data = [{"id": "omnillm", "omnillm": {"backend": "local", "privacy": "privado"}}]
        if not private_only:
            data.append({"id": "openai/gpt-6.2-sol", "omnillm": {"backend": "openai", "privacy": "publico"}})
        return httpx.Response(200, json={"object": "list", "data": data})

    real = httpx.AsyncClient
    monkeypatch.setattr(httpx, "AsyncClient", lambda *a, **k: real(transport=httpx.MockTransport(router), **{
        key: v for key, v in k.items() if key != "transport"}))
    sess = h.sessions.create_session("x", str(ws))
    out = await h.session_models(sess.id, ROUTER)
    assert [m["id"] for m in out["models"]] == ["omnillm", "openai/gpt-6.2-sol"]
    assert out["default"] == "omnillm" and out["chosen"] == "" and not out["error"]
    assert calls[-1].url == "http://127.0.0.1:7870/v1/models" and calls[-1].headers["authorization"] == "Bearer omk_x"
    assert out["models"][1] == {"id": "openai/gpt-6.2-sol", "backend": "openai", "privacy": "publico"}
    cfg = h.get_config()
    cfg.ck_confidential = True
    h.save_config(cfg)
    secret = await h.session_models(sess.id, ROUTER)
    assert [m["id"] for m in secret["models"]] == ["omnillm"]  # the router only lists private ones


def test_routes(tmp_path: Path, monkeypatch) -> None:
    h, ws, _ = harness_with_engine(tmp_path, monkeypatch, (True, json.dumps(PACKAGE)))
    sess = h.sessions.create_session("x", str(ws))
    app = FastAPI()
    app.include_router(create_agent_router(h, lambda: EndpointInfo(base_url="", model="m", ready=False, reason="sin modelo")),
                       prefix="/api/agent")
    c = TestClient(app)
    assert c.put(f"/api/agent/sessions/{sess.id}/model", json={"model": "openai/gpt-6.2-sol"}).json()["chosen_model"] == "openai/gpt-6.2-sol"
    assert c.put(f"/api/agent/sessions/{sess.id}/model", json={"model": "a\nb"}).status_code == 400
    assert c.put("/api/agent/sessions/nada/model", json={"model": "m"}).status_code == 404
    got = c.get(f"/api/agent/sessions/{sess.id}/models").json()
    assert got["chosen"] == "openai/gpt-6.2-sol" and got["error"] == "sin modelo"
    assert c.get("/api/agent/sessions/nada/models").status_code == 404


# ── NDA projects: only private models ───────────────────────────────────────────────────────────────
def _router_models(monkeypatch) -> list[httpx.Request]:
    calls: list[httpx.Request] = []

    def router(request: httpx.Request) -> httpx.Response:
        calls.append(request)
        data = [{"id": "omnillm", "omnillm": {"backend": "local", "privacy": "privado"}},
                {"id": "empresa/llama", "omnillm": {"backend": "empresa", "privacy": "privado"}}]
        if request.headers.get(CONFIDENTIAL_HEADER) != "1":
            data.append({"id": "openai/gpt-6.2-sol", "omnillm": {"backend": "openai", "privacy": "publico"}})
        return httpx.Response(200, json={"object": "list", "data": data})

    real = httpx.AsyncClient
    monkeypatch.setattr(httpx, "AsyncClient", lambda *a, **k: real(transport=httpx.MockTransport(router), **{
        key: v for key, v in k.items() if key != "transport"}))
    return calls


@pytest.mark.anyio
async def test_an_nda_chat_lists_and_accepts_only_private_models(tmp_path: Path, monkeypatch) -> None:
    h, ws, _ = harness_with_engine(tmp_path, monkeypatch, (True, json.dumps(PACKAGE)))
    calls = _router_models(monkeypatch)
    sess = h.sessions.create_session("x", str(ws))

    async def nda(session_id: str, workspace: str) -> list[str]:
        return ["cliente"]

    h.nda_resolver = nda
    out = await h.session_models(sess.id, ROUTER)
    assert out["nda"] == ["cliente"] and [m["id"] for m in out["models"]] == ["omnillm", "empresa/llama"]
    assert calls[-1].headers.get(CONFIDENTIAL_HEADER) == "1"  # asked as a confidential request
    assert await h.check_session_model(sess.id, ROUTER, "empresa/llama") == ""
    refusal = await h.check_session_model(sess.id, ROUTER, "openai/gpt-6.2-sol")
    assert refusal.startswith("[confidencial]") and "cliente" in refusal
    # A model typed by hand that the router doesn't list as private is refused too.
    assert (await h.check_session_model(sess.id, ROUTER, "openrouter/x")).startswith("[confidencial]")
    # A cloud API is never NDA-compliant; a declared local engine is.
    cloud = EndpointInfo(base_url="https://api.deepseek.com/v1", model="deepseek-chat", api_key="k", ready=True)
    assert (await h.check_session_model(sess.id, cloud, "")).startswith("[confidencial]")
    local = EndpointInfo(base_url="http://127.0.0.1:8080/v1", model="qwen", ready=True, local_engine=True)
    assert await h.check_session_model(sess.id, local, "") == ""


@pytest.mark.anyio
async def test_an_nda_chat_with_a_public_model_does_not_run(tmp_path: Path, monkeypatch) -> None:
    h, ws, _ = harness_with_engine(tmp_path, monkeypatch, (True, json.dumps(PACKAGE)))
    _router_models(monkeypatch)
    sess = h.sessions.create_session("x", str(ws))
    h.sessions.set_chosen_model(sess.id, "openai/gpt-6.2-sol")  # chosen before the project was NDA

    async def nda(session_id: str, workspace: str) -> list[str]:
        return ["cliente"]

    h.nda_resolver = nda
    events = [ev async for ev in h.run_turn(sess.id, "hola", ROUTER)]
    assert [e["error"] for e in events if e["type"] == "error"][0].startswith("[confidencial]")
    # Compacting sends the history to the model too: refused the same way.
    stored = h.sessions.get_session(sess.id)
    stored.messages = [{"role": "user", "content": "material NDA"}]
    h.sessions.save_session(stored)
    with pytest.raises(RuntimeError, match="confidencial"):
        await h.compact_session(sess.id, ROUTER)


def test_the_route_refuses_a_public_model_for_an_nda_chat(tmp_path: Path, monkeypatch) -> None:
    h, ws, _ = harness_with_engine(tmp_path, monkeypatch, (True, json.dumps(PACKAGE)))
    _router_models(monkeypatch)
    sess = h.sessions.create_session("x", str(ws))

    async def nda(session_id: str, workspace: str) -> list[str]:
        return ["cliente"]

    h.nda_resolver = nda
    app = FastAPI()
    app.include_router(create_agent_router(h, lambda: ROUTER), prefix="/api/agent")
    c = TestClient(app)
    r = c.put(f"/api/agent/sessions/{sess.id}/model", json={"model": "openai/gpt-6.2-sol"})
    assert r.status_code == 403 and "[confidencial]" in r.json()["detail"]
    assert c.put(f"/api/agent/sessions/{sess.id}/model", json={"model": "empresa/llama"}).status_code == 200
    assert c.put(f"/api/agent/sessions/{sess.id}/model", json={"model": ""}).status_code == 200  # back to the default


@pytest.mark.anyio
async def test_the_hub_tells_which_projects_are_nda(tmp_path: Path) -> None:
    from micro_harness.ck_hub import REGISTRY_UNREADABLE, SessionProjects, write_selection

    repo = tmp_path / "repo"
    repo.mkdir()

    class Hub:
        def __init__(self, items, fail=False):
            self.items, self.fail = items, fail

        def registry_files(self):
            return []

        def client(self, timeout: float = 0):
            hub = self

            class C:
                async def __aenter__(self):
                    return self

                async def __aexit__(self, *a):
                    return False

                async def get(self, path: str):
                    if hub.fail:
                        raise httpx.ConnectError("caído")
                    return httpx.Response(200, json={"items": hub.items})

            return C()

    items = [{"project_id": "nda", "repo_path": str(repo), "confidential": True},
             {"project_id": "normal", "repo_path": str(tmp_path / "otro"), "confidential": False}]
    sel = tmp_path / "sel.json"
    sp = SessionProjects(Hub(items), lambda: str(sel))
    assert await sp.nda("s1", str(repo)) == ["nda"]  # its workspace
    assert await sp.nda("s1", str(tmp_path)) == ["nda"]  # a folder that holds it: one `read` away
    assert await sp.nda("s1", str(tmp_path / "otro")) == []
    write_selection(str(sel), "s1", ["normal", "nda"])
    assert await sp.nda("s1", str(tmp_path / "otro")) == ["nda"]  # one of the chosen ones
    down = SessionProjects(Hub(items, fail=True), lambda: str(sel))
    # hub unreadable: the chosen ones count as NDA, with a doubt that doesn't mark the chat
    assert await down.nda("s1", str(tmp_path)) == [REGISTRY_UNREADABLE, "nda", "normal"]
