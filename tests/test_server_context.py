"""The team's single context: OmniLLm's router injects the project's context with the chat's mode, and the harness
doesn't inject it too (spec/ecosistema.md §2 in Context Kernel)."""
from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import httpx
import pytest

from micro_harness import EndpointInfo
from micro_harness.context_kernel import (
    CONTEXT_MODE_HEADER,
    PROJECT_HEADER,
    _router_context,
    router_injects_context,
    server_context_notes,
    with_project_header,
)
from micro_harness.strict.service import StrictConfig, StrictHarness, mcp_tool_prefix

from test_nda_integration_fixes import PACKAGE, harness_with_engine, scripted_client

ROUTER = EndpointInfo(base_url="http://127.0.0.1:7870/v1", model="omnillm", api_key="omk_prueba", ready=True)
CLOUD = EndpointInfo(base_url="https://api.deepseek.com/v1", model="deepseek-chat", api_key="sk-x", ready=True)
P = mcp_tool_prefix("context-kernel")


@pytest.fixture(autouse=True)
def _fresh_cache():
    _router_context.clear()
    yield
    _router_context.clear()


def test_the_mode_goes_with_the_project_and_only_to_routers() -> None:
    ep = with_project_header(ROUTER, "vc-platform", "estricto")
    assert ep.extra_headers == {PROJECT_HEADER: "vc-platform", CONTEXT_MODE_HEADER: "estricto"}
    assert with_project_header(ROUTER, "vc-platform", "raro").extra_headers == {PROJECT_HEADER: "vc-platform"}
    assert with_project_header(CLOUD, "vc-platform", "estricto") is CLOUD


def _router(projects: list[str] | None, status: int = 200):
    calls: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        calls.append(request)
        if status != 200:
            return httpx.Response(status)
        body: dict[str, Any] = {"object": "omnillm.client", "id": "dev", "nda": False}
        if projects is not None:
            body["context_projects"] = projects
        return httpx.Response(200, json=body)

    return httpx.MockTransport(handler), calls


@pytest.mark.anyio
async def test_the_router_says_which_projects_it_injects() -> None:
    transport, calls = _router(["vc-platform"])
    assert await router_injects_context(ROUTER, "vc-platform", transport=transport) is True
    assert await router_injects_context(ROUTER, "otro", transport=transport) is False
    assert len(calls) == 1  # cached
    assert calls[0].headers["authorization"] == "Bearer omk_prueba"


@pytest.mark.anyio
async def test_any_doubt_keeps_the_harness_context() -> None:
    for projects, status in ((None, 200), ([], 200), (["*"], 401)):
        _router_context.clear()
        transport, _ = _router(projects, status)
        assert await router_injects_context(ROUTER, "vc-platform", transport=transport) is False
    _router_context.clear()
    star, _ = _router(["*"])
    assert await router_injects_context(ROUTER, "cualquiera", transport=star) is True
    assert await router_injects_context(CLOUD, "x", transport=star) is False  # not a router: never asked


def test_notes_header() -> None:
    assert server_context_notes({"X-OmniLLm-Context-Notes": "@demo/a, @demo/b,,"}) == ["@demo/a", "@demo/b"]
    assert server_context_notes(httpx.Headers({"x-omnillm-context-notes": "n1"})) == ["n1"]
    assert server_context_notes({}) == []


@pytest.mark.anyio
async def test_strict_mode_with_server_context_doesnt_fetch_it_and_accepts_its_notes(tmp_path: Path) -> None:
    ws = tmp_path / "ws"
    (ws / "src").mkdir(parents=True)
    (ws / "src" / "core.py").write_text("x = 1\n", encoding="utf-8")
    h = StrictHarness(StrictConfig(chat_specs_file=str(tmp_path / "a.json"), chat_projects_file=str(tmp_path / "b.json")))
    calls: list[tuple[str, dict[str, Any]]] = []

    async def engine(name: str, args: dict[str, Any]) -> tuple[bool, str]:
        calls.append((name, args))
        return True, json.dumps(PACKAGE)

    start = await h.begin_turn("s1", str(ws), "/cambio arregla core", engine, server_context="demo")
    st = h.state_for("s1")
    assert st is not None and st.phase == "plan" and st.context_loaded
    assert not any(n == f"{P}get_context" for n, _ in calls)
    assert any(t.startswith("[Contexto del proyecto demo]") for t in start.injected)
    # The router's notes arrive with the answer: then the plan may cite them.
    ok, msg = await h.execute_phase_tool("s1", "submit_plan", {"summary": "s", "scope_files": ["src/core.py"],
                                                               "citations": ["l0-nda-core"]}, "p1")
    assert not ok and "no entregadas" in msg
    h.add_server_notes("s1", ["l0-nda-core"])
    ok, msg = await h.execute_phase_tool("s1", "submit_plan", {"summary": "s", "scope_files": ["src/core.py"],
                                                               "citations": ["l0-nda-core"]}, "p2")
    assert ok, msg


@pytest.mark.anyio
async def test_a_light_turn_sends_the_mode_to_the_router(tmp_path: Path, monkeypatch) -> None:
    h, ws, _ = harness_with_engine(tmp_path, monkeypatch, (True, json.dumps(PACKAGE)))
    seen: list[dict[str, Any]] = []
    monkeypatch.setattr(httpx, "AsyncClient", scripted_client(["hola"], seen))

    async def resolver(session_id: str, workspace: str) -> str:
        return "demo"

    async def injects(endpoint: Any, project: str, **kw: Any) -> bool:
        return True

    import micro_harness.engine as engine_mod

    monkeypatch.setattr(engine_mod, "router_injects_context", injects)
    h.project_resolver = resolver
    sess = h.sessions.create_session("normal", str(ws))
    [ev async for ev in h.run_turn(sess.id, "hola", ROUTER)]
    assert seen[-1]["headers"].get(CONTEXT_MODE_HEADER) == "ligero"
    assert seen[-1]["headers"].get(PROJECT_HEADER) == "demo"
