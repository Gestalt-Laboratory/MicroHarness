"""A conversation's turns as the engine runs them: one at a time, refused turns kept in the history, and the paths an
extension protects in a strict turn."""
from __future__ import annotations

import asyncio
import json
from pathlib import Path
from typing import Any, Optional

import httpx
import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from micro_harness import AgentHarness, EndpointInfo
from micro_harness.engine import TURN_IN_PROGRESS
from micro_harness.extensions import HarnessExtension
from micro_harness.router import create_agent_router
from micro_harness.sessions import AgentSession

from test_nda_integration_fixes import scripted_client

MODEL = EndpointInfo(base_url="http://127.0.0.1:9/v1", model="m", ready=True)


def make(tmp_path: Path, extensions: tuple[HarnessExtension, ...] = ()) -> tuple[AgentHarness, Path]:
    ws = tmp_path / "ws"
    ws.mkdir(parents=True)
    h = AgentHarness(agent_dir=tmp_path / "agent", default_workspace=ws, extensions=extensions)
    cfg = h.get_config()
    cfg.permission_mode = "allow_all"
    cfg.enable_browser = False
    cfg.enable_mcp = False
    cfg.trusted_workspaces = [str(ws)]
    h.save_config(cfg)
    return h, ws


def blocking_client(entered: asyncio.Event, release: asyncio.Event):
    """A model whose first answer waits until `release` is set (signalling `entered` when the request arrives)."""

    class FakeStream:
        status_code = 200
        headers = {"content-type": "text/event-stream"}

        async def __aenter__(self):
            return self

        async def __aexit__(self, *a):
            return False

        async def aiter_lines(self):
            entered.set()
            await release.wait()
            chunk = {"choices": [{"delta": {"content": "hecho"}}], "usage": {"prompt_tokens": 1, "completion_tokens": 1}}
            yield f"data: {json.dumps(chunk)}"
            yield "data: [DONE]"

    class FakeClient:
        def __init__(self, *a, **k) -> None:
            pass

        async def __aenter__(self):
            return self

        async def __aexit__(self, *a):
            return False

        def stream(self, method, url, **kwargs):
            return FakeStream()

    return FakeClient


async def drain(agen) -> list[dict[str, Any]]:
    return [ev async for ev in agen]


# --------------------------------------------------------------------------- one turn at a time


@pytest.mark.anyio
async def test_a_second_turn_of_the_same_conversation_is_refused_while_one_runs(tmp_path: Path, monkeypatch) -> None:
    h, ws = make(tmp_path)
    entered, release = asyncio.Event(), asyncio.Event()
    monkeypatch.setattr(httpx, "AsyncClient", blocking_client(entered, release))
    sess = h.sessions.create_session("x", str(ws))
    other = h.sessions.create_session("y", str(ws))
    assert not h.is_running(sess.id)

    first = asyncio.ensure_future(drain(h.run_turn(sess.id, "primero", MODEL)))
    await asyncio.wait_for(entered.wait(), 5)
    assert h.is_running(sess.id) and not h.is_running(other.id)
    before = h.sessions.get_session(sess.id).messages

    second = await drain(h.run_turn(sess.id, "segundo", MODEL))
    assert second == [{"type": "error", "error": TURN_IN_PROGRESS}]
    assert h.sessions.get_session(sess.id).messages == before  # the history is untouched
    assert h.is_running(sess.id)  # the refused turn didn't release the running one

    release.set()
    events = await asyncio.wait_for(first, 5)
    assert events[-1]["type"] == "done"
    assert not h.is_running(sess.id)
    contents = [m.get("content") for m in h.sessions.get_session(sess.id).messages]
    assert "primero" in contents and "segundo" not in contents
    # Free again: the next turn runs.
    assert (await drain(h.run_turn(sess.id, "tercero", MODEL)))[-1]["type"] == "done"


@pytest.mark.anyio
async def test_the_claim_is_released_however_the_turn_ends(tmp_path: Path, monkeypatch) -> None:
    h, ws = make(tmp_path)
    sess = h.sessions.create_session("x", str(ws))

    # The turn raises.
    async def broken():
        raise RuntimeError("roto")

    monkeypatch.setattr(h, "collect_tools", broken)
    with pytest.raises(RuntimeError, match="roto"):
        await drain(h.run_turn(sess.id, "hola", MODEL))
    assert not h.is_running(sess.id)
    with pytest.raises(ValueError):
        await drain(h.run_turn("no-existe", "hola", MODEL))
    assert not h.is_running("no-existe")
    monkeypatch.undo()

    # The caller stops reading after the first event (closes the stream).
    h, ws = make(tmp_path / "b")
    sess = h.sessions.create_session("x", str(ws))
    entered, release = asyncio.Event(), asyncio.Event()
    monkeypatch.setattr(httpx, "AsyncClient", blocking_client(entered, release))
    agen = h.run_turn(sess.id, "hola", MODEL)
    first = await agen.__anext__()
    assert first["type"] == "system_prompt" and h.is_running(sess.id)
    await agen.aclose()
    assert not h.is_running(sess.id)

    # The task running it is cancelled mid-request (the client went away).
    task = asyncio.ensure_future(drain(h.run_turn(sess.id, "otra", MODEL)))
    await asyncio.wait_for(entered.wait(), 5)
    assert h.is_running(sess.id)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert not h.is_running(sess.id)

    # Aborted by the person.
    entered.clear()
    task = asyncio.ensure_future(drain(h.run_turn(sess.id, "y otra", MODEL)))
    await asyncio.wait_for(entered.wait(), 5)
    assert h.abort(sess.id)
    release.set()
    events = await asyncio.wait_for(task, 5)
    assert any(e["type"] == "error" and "detenida" in e["error"] for e in events)
    assert not h.is_running(sess.id)


def test_the_session_route_says_whether_a_turn_is_running(tmp_path: Path) -> None:
    h, ws = make(tmp_path)
    sess = h.sessions.create_session("x", str(ws))
    app = FastAPI()
    app.include_router(create_agent_router(h, lambda: MODEL), prefix="/api/agent")
    c = TestClient(app)
    body = c.get(f"/api/agent/sessions/{sess.id}").json()
    assert body["running"] is False and body["id"] == sess.id
    assert h._claim_turn(sess.id)
    assert c.get(f"/api/agent/sessions/{sess.id}").json()["running"] is True
    h._release_turn(sess.id)
    assert c.get(f"/api/agent/sessions/{sess.id}").json()["running"] is False


# --------------------------------------------------------------------------- turns refused before the model


def assert_refusal_kept(h: AgentHarness, session_id: str, message: str, error: str) -> None:
    msgs = h.sessions.get_session(session_id).messages
    assert msgs[-2]["role"] == "user" and msgs[-2]["content"] == message
    assert msgs[-1]["role"] == "assistant" and msgs[-1]["content"] == error and msgs[-1]["error"] is True
    assert "timestamp" in msgs[-1]


@pytest.mark.anyio
async def test_a_turn_without_a_model_keeps_the_message_and_the_reason(tmp_path: Path) -> None:
    h, ws = make(tmp_path)
    sess = h.sessions.create_session("Nueva sesión", str(ws))
    none = EndpointInfo(base_url="", ready=False, reason="Inicia un modelo antes de escribir.")
    events = await drain(h.run_turn(sess.id, "Quiero ordenar mi Excel", none))
    assert events == [{"type": "error", "error": "Inicia un modelo antes de escribir."}]
    assert_refusal_kept(h, sess.id, "Quiero ordenar mi Excel", "Inicia un modelo antes de escribir.")
    assert h.sessions.get_session(sess.id).title == "Quiero ordenar mi Excel"
    assert not h.is_running(sess.id)


@pytest.mark.anyio
async def test_an_nda_refusal_keeps_the_message_and_the_reason(tmp_path: Path) -> None:
    h, ws = make(tmp_path)
    sess = h.sessions.create_session("x", str(ws))

    async def nda(session_id: str, workspace: str) -> list[str]:
        return ["cliente"]

    h.nda_resolver = nda
    cloud = EndpointInfo(base_url="https://api.deepseek.com/v1", model="deepseek-chat", api_key="k", ready=True)
    events = await drain(h.run_turn(sess.id, "Revisa el contrato", cloud))
    assert len(events) == 1 and events[0]["error"].startswith("[confidencial]")
    assert_refusal_kept(h, sess.id, "Revisa el contrato", events[0]["error"])

    # A confidential history on a model that isn't a verified local one: refused and kept the same way.
    h.nda_resolver = None
    stored = h.sessions.get_session(sess.id)
    stored.confidential = True
    h.sessions.save_session(stored)
    events = await drain(h.run_turn(sess.id, "¿Y ahora?", cloud))
    assert len(events) == 1 and events[0]["type"] == "error"
    assert_refusal_kept(h, sess.id, "¿Y ahora?", events[0]["error"])


@pytest.mark.anyio
async def test_a_strict_turn_without_its_engine_keeps_the_reason(tmp_path: Path) -> None:
    h, ws = make(tmp_path)
    cfg = h.get_config()
    cfg.strict_mode = True  # with the engine required and no MCP server
    h.save_config(cfg)
    sess = h.sessions.create_session("x", str(ws))
    events = await drain(h.run_turn(sess.id, "/cambio algo", MODEL))
    assert events[-1]["type"] == "error" and "context-kernel" in events[-1]["error"]
    assert_refusal_kept(h, sess.id, "/cambio algo", events[-1]["error"])


@pytest.mark.anyio
async def test_a_refusal_is_never_sent_to_the_model(tmp_path: Path, monkeypatch) -> None:
    h, ws = make(tmp_path)
    sess = h.sessions.create_session("x", str(ws))
    await drain(h.run_turn(sess.id, "primero", EndpointInfo(base_url="", ready=False, reason="Sin modelo.")))
    seen: list[dict[str, Any]] = []
    monkeypatch.setattr(httpx, "AsyncClient", scripted_client(["hola"], seen))
    await drain(h.run_turn(sess.id, "segundo", MODEL))
    sent = seen[0]["json"]["messages"]
    assert [m["content"] for m in sent if m["role"] == "user"] == ["primero", "segundo"]
    assert not any(m["role"] == "assistant" for m in sent)
    # The same for Anthropic's format.
    history = h.sessions.get_session(sess.id).messages
    anthropic, _ = AgentHarness._sanitize_history_for_anthropic(history)
    assert not any("Sin modelo." in json.dumps(m, ensure_ascii=False) for m in anthropic)
    assert any(m["role"] == "assistant" for m in anthropic)  # the model's own answer stays


# --------------------------------------------------------------------------- an extension's protected paths


class Building(HarnessExtension):
    """A product in its building phase: strict mode, and its own files protected."""

    def __init__(self, protected: list[str]) -> None:
        self.protected = protected

    def strict_mode(self, session: AgentSession, workspace: Path) -> Optional[bool]:
        return True

    def strict_protected_paths(self, session: AgentSession, workspace: Path) -> list[str]:
        return self.protected


@pytest.mark.anyio
async def test_the_extensions_protected_paths_govern_the_strict_turn(tmp_path: Path, monkeypatch) -> None:
    h, ws = make(tmp_path, (Building(["FICHA.md", "muestras/"]),))
    (ws / "FICHA.md").write_text("# Ficha\n", encoding="utf-8")
    (ws / "muestras").mkdir()
    (ws / "muestras" / "datos.csv").write_text("a;b\n", encoding="utf-8")
    cfg = h.get_config()
    cfg.strict_require_context = False
    cfg.strict_turn_mode = "cambio"
    h.save_config(cfg)
    assert h.strict_protected_paths(h.sessions.create_session("x", str(ws)), ws) == ["FICHA.md", "muestras/"]
    seen: list[dict[str, Any]] = []
    steps = [
        ("submit_plan", {"summary": "s", "scope_files": ["app.py", "FICHA.md"], "citations": []}),
        ("submit_plan", {"summary": "s", "scope_files": ["app.py"], "citations": []}),
        ("read", {"path": "FICHA.md"}),
        ("write", {"path": "FICHA.md", "content": "cambiada"}),
        ("write", {"path": "muestras/datos.csv", "content": "x"}),
        ("write", {"path": "app.py", "content": "print('hola')\n"}),
        "Hecho.",
    ]
    monkeypatch.setattr(httpx, "AsyncClient", scripted_client(steps, seen))
    sess = h.sessions.create_session("x", str(ws))
    events = await drain(h.run_turn(sess.id, "haz la herramienta", MODEL))

    results = [e for e in events if e["type"] == "tool_result"]
    assert [r["name"] for r in results] == ["submit_plan", "submit_plan", "read", "write", "write", "write"]
    assert not results[0]["ok"] and "FICHA.md" in results[0]["output"]
    assert results[1]["ok"] and results[2]["ok"] and "# Ficha" in results[2]["output"]
    assert results[3].get("blocked") and results[4].get("blocked")
    assert results[5]["ok"]
    assert (ws / "FICHA.md").read_text(encoding="utf-8") == "# Ficha\n"
    assert (ws / "muestras" / "datos.csv").read_text(encoding="utf-8") == "a;b\n"
    assert (ws / "app.py").exists()
    # Without the engine, the model never sees a KAG/CAG snapshot.
    assert not any("KAG/CAG" in str(m.get("content")) for p in seen for m in p["json"]["messages"])


@pytest.mark.anyio
async def test_without_extensions_nothing_is_protected(tmp_path: Path, monkeypatch) -> None:
    h, ws = make(tmp_path)
    (ws / "FICHA.md").write_text("# Ficha\n", encoding="utf-8")
    cfg = h.get_config()
    cfg.strict_mode = True
    cfg.strict_require_context = False
    cfg.strict_turn_mode = "cambio"
    h.save_config(cfg)
    seen: list[dict[str, Any]] = []
    steps = [
        ("submit_plan", {"summary": "s", "scope_files": ["FICHA.md"], "citations": []}),
        ("write", {"path": "FICHA.md", "content": "cambiada"}),
        "Hecho.",
    ]
    monkeypatch.setattr(httpx, "AsyncClient", scripted_client(steps, seen))
    sess = h.sessions.create_session("x", str(ws))
    assert h.strict_protected_paths(sess, ws) == []
    events = await drain(h.run_turn(sess.id, "cambia la ficha", MODEL))
    assert all(e["ok"] for e in events if e["type"] == "tool_result")
    assert (ws / "FICHA.md").read_text(encoding="utf-8") == "cambiada"


# --------------------------------------------------------------------------- stopping an extension's long tool


class LongTool(HarnessExtension):
    """A product tool that runs until it is cancelled (a test of what the agent built that hangs), with cleanup."""

    def __init__(self, *, ignores_cancel: bool = False) -> None:
        self.started = asyncio.Event()
        self.cleaned = False
        self.ignores_cancel = ignores_cancel

    def owns_tool(self, name: str) -> bool:
        return name == "probar"

    def tool_schemas(self, session: AgentSession, workspace: Path) -> list[dict[str, Any]]:
        schema = {"name": "probar", "description": "x", "parameters": {"type": "object"}}
        return [{"type": "function", "function": schema}]

    async def execute_tool(self, session, name, args, workspace):
        self.started.set()
        try:
            await asyncio.sleep(600)
        except asyncio.CancelledError:
            if not self.ignores_cancel:
                raise
            await asyncio.sleep(600)  # carries on regardless
        finally:
            self.cleaned = True  # e.g. the processes it started are stopped, its temporary folder removed
        return True, "probado"


@pytest.mark.anyio
async def test_stop_cancels_an_extension_tool_and_runs_its_cleanup(tmp_path: Path, monkeypatch) -> None:
    ext = LongTool()
    h, ws = make(tmp_path, (ext,))
    seen: list[dict[str, Any]] = []
    monkeypatch.setattr(httpx, "AsyncClient", scripted_client([("probar", {}), "No llega."], seen))
    sess = h.sessions.create_session("x", str(ws))
    task = asyncio.ensure_future(drain(h.run_turn(sess.id, "pruébala", MODEL)))
    await asyncio.wait_for(ext.started.wait(), 5)
    assert h.is_running(sess.id)
    assert h.abort(sess.id)
    events = await asyncio.wait_for(task, 5)  # not the tool's 600 s
    assert ext.cleaned and not h.is_running(sess.id)
    result = next(e for e in events if e["type"] == "tool_result")
    assert result["name"] == "probar" and not result["ok"] and "detenida" in result["output"]
    assert any(e["type"] == "error" and "detenida" in e["error"] for e in events)
    assert events[-1]["type"] == "done" and len(seen) == 1  # the model isn't asked again
    # The history keeps the call answered, as for any other tool.
    tools = [m for m in h.sessions.get_session(sess.id).messages if m.get("role") == "tool"]
    assert [m["name"] for m in tools] == ["probar"] and "detenida" in tools[0]["content"]


@pytest.mark.anyio
async def test_a_tool_that_ignores_the_stop_does_not_hold_the_turn(tmp_path: Path, monkeypatch) -> None:
    import micro_harness.engine as engine

    monkeypatch.setattr(engine, "EXTENSION_STOP_GRACE_S", 0.2)
    ext = LongTool(ignores_cancel=True)
    h, ws = make(tmp_path, (ext,))
    monkeypatch.setattr(httpx, "AsyncClient", scripted_client([("probar", {}), "No llega."], []))
    sess = h.sessions.create_session("x", str(ws))
    task = asyncio.ensure_future(drain(h.run_turn(sess.id, "pruébala", MODEL)))
    await asyncio.wait_for(ext.started.wait(), 5)
    h.abort(sess.id)
    events = await asyncio.wait_for(task, 5)
    assert events[-1]["type"] == "done" and not h.is_running(sess.id)


@pytest.mark.anyio
async def test_an_extension_tool_that_finishes_or_fails_is_unaffected(tmp_path: Path, monkeypatch) -> None:
    class Quick(LongTool):
        async def execute_tool(self, session, name, args, workspace):
            if args.get("falla"):
                raise RuntimeError("roto")
            return True, "probado"

    h, ws = make(tmp_path, (Quick(),))
    steps = [("probar", {}), ("probar", {"falla": True}), "Fin."]
    monkeypatch.setattr(httpx, "AsyncClient", scripted_client(steps, []))
    sess = h.sessions.create_session("x", str(ws))
    events = await drain(h.run_turn(sess.id, "pruébala", MODEL))
    results = [(e["ok"], e["output"]) for e in events if e["type"] == "tool_result"]
    assert results == [(True, "probado"), (False, "Error en probar: RuntimeError: roto")]
    assert events[-1]["type"] == "done"
