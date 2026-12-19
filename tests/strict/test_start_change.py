"""The turn's mode a product chooses (`HarnessExtension.turn_mode`) and `start_change`, which turns a query the
classifier decided into a change: in the strict mode and in the agent loop."""
from __future__ import annotations

import json
import sys
from pathlib import Path
from typing import Any, Optional

import httpx
import pytest

from micro_harness import AgentHarness, EndpointInfo
from micro_harness.extensions import HarnessExtension
from micro_harness.strict.service import StrictConfig, StrictHarness, mcp_tool_prefix
from micro_harness.strict.verification import VerificationCheck

from .test_engine_strict import scripted_client

SID = "s1"
P = mcp_tool_prefix("context-kernel")
PASSING = VerificationCheck(name="ok", command=sys.executable, args=["-c", "pass"])
MODEL = EndpointInfo(base_url="http://127.0.0.1:9/v1", model="m", ready=True)
PACKAGE = {"items": [{"note_id": "l0-app-core", "title": "core.py", "content": "def run(): ..."}]}
QUESTION = "¿Qué hace la función run?"


def workspace(tmp_path: Path) -> Path:
    ws = tmp_path / "ws"
    (ws / "src").mkdir(parents=True)
    (ws / "src" / "core.py").write_text("def run():\n    return 1\n", encoding="utf-8")
    return ws


def harness(tmp_path: Path, *, engine: bool = False, **kw: Any) -> StrictHarness:
    extra: dict[str, Any] = {} if engine else {"require_context": False, "inject_initial_context": False, "workspace_argument": False}
    cfg = StrictConfig(
        chat_specs_file=str(tmp_path / "chat-specs.json"),
        chat_projects_file=str(tmp_path / "chat-projects.json"),
        checks=[PASSING],
        **extra,
        **kw,
    )
    return StrictHarness(cfg)


def names(h: StrictHarness) -> list[str]:
    return [t["function"]["name"] for t in h.turn_tool_schemas(SID)]


def engine_with(reply: tuple[bool, str]):
    async def call(name: str, args: dict[str, Any]) -> tuple[bool, str]:
        return reply

    return call


async def call(h: StrictHarness, name: str, args: dict[str, Any], call_id: str) -> tuple[bool, str]:
    _, denial = h.prepare_call(SID, name, args, call_id)
    if denial is not None:
        h.after_call(SID, name, args, call_id, False, denial)
        return False, denial
    ok, out = await h.execute_phase_tool(SID, name, args, call_id)
    return ok, h.after_call(SID, name, args, call_id, ok, out)


# --------------------------------------------------------------------------- when it is offered


@pytest.mark.anyio
async def test_only_a_products_auto_query_offers_start_change(tmp_path: Path) -> None:
    ws = workspace(tmp_path)
    h = harness(tmp_path)  # configured «auto»
    base = [t["function"]["name"] for t in h.tool_schemas()]
    assert "start_change" not in base

    # The configured «auto» keeps today's behaviour: no start_change, the `/cambio` advice.
    await h.begin_turn(SID, str(ws), QUESTION, None)
    assert h.state_for(SID).read_only and names(h) == base
    assert "`/cambio`" in h.system_prompt(SID, str(ws)) and "start_change" not in h.system_prompt(SID, str(ws))
    ok, msg = await call(h, "start_change", {"reason": "quiere cambiarlo"}, "c0")
    assert not ok and "no está disponible" in msg and h.state_for(SID).read_only

    # A product's «auto»: the classified query offers it, and the protocol says when to call it.
    await h.begin_turn(SID, str(ws), QUESTION, None, turn_mode="auto")
    assert h.state_for(SID).read_only and names(h) == [*base, "start_change"]
    prompt = h.system_prompt(SID, str(ws), turn_mode="auto")
    assert "acepta uno que le propusiste, llama a `start_change`" in prompt and "`/cambio`" not in prompt

    # Not in a query the user marked, nor in the product's «consulta» or «cambio», nor in a classified change.
    for text, mode in (("/consulta " + QUESTION, "auto"), (QUESTION, "consulta"), (QUESTION, "cambio"), ("Cambia run para que devuelva 2", "auto")):
        await h.begin_turn(SID, str(ws), text, None, turn_mode=mode)
        assert names(h) == base, (text, mode)
        ok, _ = await call(h, "start_change", {"reason": "x"}, f"c-{mode}")
        assert not ok


@pytest.mark.anyio
async def test_the_products_mode_overrides_the_configured_one(tmp_path: Path) -> None:
    ws = workspace(tmp_path)
    h = harness(tmp_path, turn_mode="consulta")
    await h.begin_turn(SID, str(ws), QUESTION, None, turn_mode="cambio")
    st = h.state_for(SID)
    assert not st.read_only and st.phase == "plan"
    assert "start_change" not in h.system_prompt(SID, str(ws), turn_mode="cambio")
    ok, msg = await call(h, "start_change", {"reason": "x"}, "c")
    assert not ok and "ya es un cambio" in msg
    await h.begin_turn(SID, str(ws), "Cambia run", None, turn_mode="consulta")
    assert h.state_for(SID).read_only
    await h.begin_turn(SID, str(ws), "Cambia run", None)  # None: the configured «consulta»
    assert h.state_for(SID).read_only


# --------------------------------------------------------------------------- what it does


@pytest.mark.anyio
async def test_start_change_turns_the_query_into_a_change_from_its_first_phase(tmp_path: Path) -> None:
    ws = workspace(tmp_path)
    h = harness(tmp_path)
    await h.begin_turn(SID, str(ws), QUESTION, None, turn_mode="auto")
    st = h.state_for(SID)
    assert h.on_stop(SID) is None  # a query may end at any time
    assert "La consulta es de solo lectura" in (h.prepare_call(SID, "write", {"path": "src/core.py", "content": "x"}, "w0")[1] or "")

    ok, msg = await call(h, "start_change", {"reason": "La persona acepta que run devuelva 2"}, "sc")
    assert ok and msg.startswith("Turno pasado a CAMBIO. Fase -> PLAN.")
    assert "`submit_plan`" in msg and "`run_verification`" in msg and "`complete_registration` (note_ids: [])" in msg
    assert not st.read_only and st.phase == "plan" and h.state_event(SID)["request_kind"] == "change"
    # It is gone from the turn's tools, and calling it again is denied.
    assert "start_change" not in names(h)
    ok, again = await call(h, "start_change", {"reason": "otra vez"}, "sc2")
    assert not ok and "ya es un cambio" in again
    # Now the change must be finished: the stop gate counts, and the cycle runs as in a change turn.
    assert "fase actual: plan" in (h.on_stop(SID) or "")
    assert (await call(h, "submit_plan", {"summary": "s", "scope_files": ["src/core.py"], "citations": []}, "p"))[0]
    (ws / "src" / "core.py").write_text("def run():\n    return 2\n", encoding="utf-8")
    h.after_call(SID, "write", {"path": "src/core.py"}, "w", True, "ok")
    assert (await call(h, "run_verification", {}, "v"))[0]
    assert (await call(h, "complete_registration", {"note_ids": []}, "r"))[0] and st.phase == "done"

    records = [json.loads(line) for line in (ws / ".context-kernel" / "audit.jsonl").read_text("utf-8").splitlines()]
    started = [r for r in records if r["toolName"] == "start_change"]
    assert started[0]["start_change"] == {"reason": "La persona acepta que run devuelva 2"}
    assert started[1]["decision"]["rule"] == "strict:start-change"


@pytest.mark.anyio
async def test_start_change_needs_a_reason(tmp_path: Path) -> None:
    ws = workspace(tmp_path)
    h = harness(tmp_path)
    await h.begin_turn(SID, str(ws), QUESTION, None, turn_mode="auto")
    ok, msg = await call(h, "start_change", {"reason": "  "}, "sc")
    assert not ok and "`reason`" in msg and h.state_for(SID).read_only and "start_change" in names(h)


@pytest.mark.anyio
async def test_with_the_engine_the_change_keeps_the_context_the_query_loaded(tmp_path: Path) -> None:
    ws = workspace(tmp_path)
    h = harness(tmp_path, engine=True)
    await h.begin_turn(SID, str(ws), QUESTION, engine_with((True, json.dumps(PACKAGE))), turn_mode="auto")
    st = h.state_for(SID)
    assert st.read_only and st.context_loaded and "l0-app-core" in st.delivered_notes
    ok, msg = await call(h, "start_change", {"reason": "acepta el cambio"}, "sc")
    assert ok and st.phase == "plan" and "citando las notas del motor" in msg
    ok, _ = await call(h, "submit_plan", {"summary": "s", "scope_files": ["src/core.py"], "citations": ["l0-app-core"]}, "p")
    assert ok and st.phase == "execute"


@pytest.mark.anyio
async def test_with_the_engine_but_no_context_yet_the_change_starts_understanding(tmp_path: Path) -> None:
    ws = workspace(tmp_path)
    h = harness(tmp_path, engine=True, inject_initial_context=False)
    await h.begin_turn(SID, str(ws), QUESTION, engine_with((True, json.dumps(PACKAGE))), turn_mode="auto")
    ok, msg = await call(h, "start_change", {"reason": "acepta el cambio"}, "sc")
    assert ok and h.state_for(SID).phase == "understand" and f"`{P}get_context`" in msg


@pytest.mark.anyio
async def test_outside_a_project_the_change_takes_the_reduced_cycle(tmp_path: Path) -> None:
    ws = workspace(tmp_path)
    h = harness(tmp_path, engine=True)
    refusal = (False, "[sin-proyecto] El workspace no es un proyecto registrado.")
    await h.begin_turn(SID, str(ws), QUESTION, engine_with(refusal), turn_mode="auto")
    st = h.state_for(SID)
    assert st.read_only and st.no_project is None
    ok, msg = await call(h, "start_change", {"reason": "acepta el cambio"}, "sc")
    assert ok and st.no_project is not None and not st.require_context and st.phase == "plan"
    assert "[Sin proyecto de Context Kernel]" in msg


@pytest.mark.anyio
async def test_a_confidential_lock_or_a_write_withdraws_the_offer(tmp_path: Path) -> None:
    ws = workspace(tmp_path)
    h = harness(tmp_path, engine=True)
    await h.begin_turn(SID, str(ws), QUESTION, engine_with((False, "[confidencial] Proyecto NDA.")), turn_mode="auto")
    assert h.state_for(SID).confidential_lock is not None and "start_change" not in names(h)
    assert not (await call(h, "start_change", {"reason": "x"}, "sc"))[0]

    h2 = harness(tmp_path / "b")
    await h2.begin_turn(SID, str(ws), QUESTION, None, turn_mode="auto")
    assert "start_change" in [t["function"]["name"] for t in h2.turn_tool_schemas(SID)]
    h2.after_call(SID, "write", {"path": "src/core.py"}, "w", True, "ok")  # something wrote in this query turn
    assert "start_change" not in [t["function"]["name"] for t in h2.turn_tool_schemas(SID)]


# --------------------------------------------------------------------------- in the agent loop


class Advisor(HarnessExtension):
    def __init__(self, mode: Optional[str]) -> None:
        self.mode = mode
        self.asked: list[str] = []

    def turn_mode(self, session, workspace, user_text):
        self.asked.append(user_text)
        return self.mode


def agent(tmp_path: Path, extensions: list[HarnessExtension]) -> tuple[AgentHarness, Path]:
    ws = workspace(tmp_path)
    h = AgentHarness(agent_dir=tmp_path / "agent", default_workspace=ws, extensions=extensions)
    cfg = h.get_config()
    cfg.strict_mode = True
    cfg.strict_require_context = False
    cfg.strict_turn_mode = "auto"
    cfg.permission_mode = "allow_all"
    cfg.enable_browser = False
    cfg.enable_mcp = False
    cfg.trusted_workspaces = [str(ws)]
    cfg.strict_checks = [{"name": "ok", "command": sys.executable, "args": ["-c", "pass"]}]
    h.save_config(cfg)
    return h, ws


def tools_of(payload: dict[str, Any]) -> list[str]:
    return [t["function"]["name"] for t in payload.get("tools") or []]


@pytest.mark.anyio
async def test_the_engine_offers_start_change_only_while_it_can_be_used(tmp_path: Path, monkeypatch) -> None:
    ext = Advisor("auto")
    h, ws = agent(tmp_path, [ext])
    steps = [
        "Te propongo que `run` devuelva 2. ¿Lo cambio?",
    ]
    payloads: list[dict[str, Any]] = []
    monkeypatch.setattr(httpx, "AsyncClient", scripted_client(steps, payloads))
    sess = h.sessions.create_session("x", str(ws))
    events = [ev async for ev in h.run_turn(sess.id, QUESTION, MODEL)]
    assert ext.asked == [QUESTION]
    assert "start_change" in tools_of(payloads[0])
    assert "llama a `start_change`" in payloads[0]["messages"][0]["content"]
    # A query: it may end after answering, without the stop gate.
    assert not [e for e in events if e["type"] == "info"]

    steps2 = [
        ("start_change", {"reason": "La persona acepta que run devuelva 2"}),
        ("submit_plan", {"summary": "s", "scope_files": ["src/core.py"], "citations": []}),
        ("write", {"path": "src/core.py", "content": "def run():\n    return 2\n"}),
        ("run_verification", {}),
        ("complete_registration", {"note_ids": []}),
        "Hecho: `run` devuelve 2.",
    ]
    payloads2: list[dict[str, Any]] = []
    monkeypatch.setattr(httpx, "AsyncClient", scripted_client(steps2, payloads2))
    events = [ev async for ev in h.run_turn(sess.id, "Sí, adelante", MODEL)]
    results = [e for e in events if e["type"] == "tool_result"]
    assert [r["name"] for r in results] == ["start_change", "submit_plan", "write", "run_verification", "complete_registration"]
    assert all(r["ok"] for r in results), results
    assert "start_change" in tools_of(payloads2[0])
    assert all("start_change" not in tools_of(p) for p in payloads2[1:])
    assert (ws / "src" / "core.py").read_text(encoding="utf-8") == "def run():\n    return 2\n"
    assert [e["phase"] for e in events if e["type"] == "strict_state"][-1] == "done"


@pytest.mark.anyio
async def test_without_a_products_mode_the_engine_offers_no_start_change(tmp_path: Path, monkeypatch) -> None:
    for extensions in ([], [Advisor(None)]):
        h, ws = agent(tmp_path / str(len(extensions)), extensions)
        payloads: list[dict[str, Any]] = []
        monkeypatch.setattr(httpx, "AsyncClient", scripted_client(["Hace esto."], payloads))
        sess = h.sessions.create_session("x", str(ws))
        [ev async for ev in h.run_turn(sess.id, QUESTION, MODEL)]
        assert "start_change" not in tools_of(payloads[0]) and "submit_plan" in tools_of(payloads[0])
        assert "`/cambio`" in payloads[0]["messages"][0]["content"]


@pytest.mark.anyio
async def test_the_products_change_mode_makes_a_question_a_change(tmp_path: Path, monkeypatch) -> None:
    h, ws = agent(tmp_path, [Advisor("cambio")])
    payloads: list[dict[str, Any]] = []
    monkeypatch.setattr(httpx, "AsyncClient", scripted_client(["Aún no."] * 10, payloads))
    sess = h.sessions.create_session("x", str(ws))
    events = [ev async for ev in h.run_turn(sess.id, QUESTION, MODEL)]
    states = [e for e in events if e["type"] == "strict_state"]
    assert states[0]["read_only"] is False and states[0]["phase"] == "plan"
    assert any("No puedes cerrar el turno todavía" in e["message"] for e in events if e["type"] == "info")
    assert "start_change" not in tools_of(payloads[0])
