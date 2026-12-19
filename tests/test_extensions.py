"""Extension points for products built on the engine: prompt defaults, own tools, tool filter and strict per session."""
from __future__ import annotations

from pathlib import Path
from typing import Any, Optional

import httpx
import pytest

from micro_harness import AgentHarness, EndpointInfo
from micro_harness.extensions import HarnessExtension, tool_name
from micro_harness.sessions import AgentSession

from test_nda_integration_fixes import scripted_client

MODEL = EndpointInfo(base_url="http://127.0.0.1:9/v1", model="m", ready=True)


class Interview(HarnessExtension):
    """Offers only `read` plus its own `save_note`; strict only once `building` is set."""

    def __init__(self) -> None:
        self.calls: list[tuple[str, dict[str, Any]]] = []
        self.building = False

    def owns_tool(self, name: str) -> bool:
        return name == "save_note"

    def tool_schemas(self, session: AgentSession, workspace: Path) -> list[dict[str, Any]]:
        return [{"type": "function", "function": {"name": "save_note", "description": "x", "parameters": {"type": "object"}}}]

    def filter_tools(self, session, workspace, schemas):
        return [s for s in schemas if tool_name(s) == "read"]

    def system_prompt(self, session, workspace) -> str:
        return "FASE: entrevista"

    def strict_mode(self, session, workspace) -> Optional[bool]:
        return True if self.building else None

    async def execute_tool(self, session, name, args, workspace):
        self.calls.append((name, args))
        return True, "guardado"


def make(tmp_path: Path, ext: HarnessExtension) -> tuple[AgentHarness, Path]:
    ws = tmp_path / "ws"
    ws.mkdir()
    h = AgentHarness(
        agent_dir=tmp_path / "agent",
        default_workspace=ws,
        extensions=[ext],
        prompt_defaults={"system": "Eres Asesor. {{tools}}"},
    )
    cfg = h.get_config()
    cfg.permission_mode = "allow_all"
    cfg.enable_browser = False
    cfg.enable_mcp = False
    cfg.trusted_workspaces = [str(ws)]
    h.save_config(cfg)
    return h, ws


def test_prompt_defaults_replace_the_builtin_text(tmp_path: Path) -> None:
    h, _ = make(tmp_path, Interview())
    entry = h.prompts.get_prompt("system")
    assert entry.content.startswith("Eres Asesor.") and not entry.is_customized
    assert h.prompts.reset_prompt("system").content.startswith("Eres Asesor.")
    with pytest.raises(KeyError):
        AgentHarness(agent_dir=tmp_path / "b", prompt_defaults={"nope": "x"})


@pytest.mark.anyio
async def test_the_extension_shapes_the_turn_and_runs_its_tools(tmp_path: Path, monkeypatch) -> None:
    ext = Interview()
    h, ws = make(tmp_path, ext)
    seen: list[dict[str, Any]] = []
    monkeypatch.setattr(httpx, "AsyncClient", scripted_client([("save_note", {"texto": "hola"}), ("write", {"path": "a.txt", "content": "x"}), "fin"], seen))
    sess = h.sessions.create_session("x", str(ws))
    events = [ev async for ev in h.run_turn(sess.id, "hola", MODEL)]
    offered = [t["function"]["name"] for t in seen[0]["json"]["tools"]]
    assert offered == ["read", "save_note"]  # filtered, plus its own
    system = seen[0]["json"]["messages"][0]["content"]
    assert system.startswith("Eres Asesor.") and "FASE: entrevista" in system
    assert ext.calls == [("save_note", {"texto": "hola"})]
    results = [e for e in events if e.get("type") == "tool_result"]
    assert results[0]["name"] == "save_note" and "guardado" in str(results[0].get("output") or results[0])
    assert not (ws / "a.txt").exists()  # `write` wasn't offered: the engine refuses it
    assert "no disponible" in str(results[1])


@pytest.mark.anyio
async def test_the_extension_turns_the_strict_mode_on_per_session(tmp_path: Path, monkeypatch) -> None:
    ext = Interview()
    h, ws = make(tmp_path, ext)
    cfg = h.get_config()
    cfg.strict_require_context = False
    h.save_config(cfg)
    seen: list[dict[str, Any]] = []
    monkeypatch.setattr(httpx, "AsyncClient", scripted_client(["fin"], seen))
    sess = h.sessions.create_session("x", str(ws))
    [ev async for ev in h.run_turn(sess.id, "hola", MODEL)]
    assert "submit_plan" not in [t["function"]["name"] for t in seen[-1]["json"]["tools"]]
    ext.building = True
    [ev async for ev in h.run_turn(sess.id, "construye", MODEL)]
    names = [t["function"]["name"] for t in seen[-1]["json"]["tools"]]
    assert "submit_plan" in names and "save_note" in names
