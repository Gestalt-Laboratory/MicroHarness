"""The strict mode as MicroHarness runs it: ports of the StrictPhaseService / gate / kag-context tests of
Context Kernel's ``harness/tests/harness.test.ts`` and ``requirements.test.ts`` that needed dsh."""
from __future__ import annotations

import json
import sys
from pathlib import Path
from typing import Any

import pytest

from micro_harness.strict.service import StrictConfig, StrictHarness, mcp_tool_prefix
from micro_harness.strict.verification import VerificationCheck

P = mcp_tool_prefix("context-kernel")
SID = "s1"

PACKAGE = {
    "items": [
        {
            "note_id": "l0-app-core",
            "title": "core.py",
            "section": "Símbolos clave",
            "source": "repo:app@abc:src/core.py",
            "provenance": "auto-extracted",
            "status": "vigente",
            "content": "def run(): ...",
        }
    ]
}

PASSING = VerificationCheck(name="ok", command=sys.executable, args=["-c", "pass"])
FAILING = VerificationCheck(name="lint", command=sys.executable, args=["-c", "import sys; print('E501'); sys.exit(3)"])


def make_engine(package: Any = PACKAGE, *, error: str = "") -> tuple[Any, list[tuple[str, dict[str, Any]]]]:
    calls: list[tuple[str, dict[str, Any]]] = []

    async def call(name: str, args: dict[str, Any]) -> tuple[bool, str]:
        calls.append((name, args))
        if error:
            return False, error
        return True, json.dumps(package)

    return call, calls


def workspace(tmp_path: Path) -> Path:
    ws = tmp_path / "ws"
    (ws / "src").mkdir(parents=True)
    (ws / "src" / "core.py").write_text("def run():\n    return 1\n", encoding="utf-8")
    (ws / "src" / "other.py").write_text("x = 1\n", encoding="utf-8")
    return ws


def touch(ws: Path) -> None:
    (ws / "src" / "core.py").write_text("def run():\n    return 2\n", encoding="utf-8")


def harness(tmp_path: Path, **kw: Any) -> StrictHarness:
    cfg = StrictConfig(
        chat_specs_file=str(tmp_path / "chat-specs.json"),
        chat_projects_file=str(tmp_path / "chat-projects.json"),
        **kw,
    )
    return StrictHarness(cfg)


def write(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")


def gate(h: StrictHarness, name: str, args: dict[str, Any], call_id: str = "c") -> str | None:
    return h.prepare_call(SID, name, args, call_id)[1]


async def plan(h: StrictHarness, scope: list[str], citations: list[str] | None = None, **extra: Any) -> tuple[bool, str]:
    args = {"summary": "cambio", "scope_files": scope, "citations": citations or ["l0-app-core"], **extra}
    return await h.execute_phase_tool(SID, "submit_plan", args, "plan-1")


@pytest.mark.anyio
async def test_full_lifecycle_with_initial_context_scope_verification_and_receipt(tmp_path: Path):
    ws = workspace(tmp_path)
    h = harness(tmp_path, checks=[PASSING])
    engine, calls = make_engine()
    start = await h.begin_turn(SID, str(ws), "/cambio renombra run en src/core.py", engine)
    st = h.state_for(SID)
    assert st is not None
    # The harness ran get_context with the user's words, with the workspace: the agent starts in PLAN.
    assert calls[0][0] == f"{P}get_context" and calls[0][1]["query"].startswith("/cambio")
    assert calls[0][1]["workspace"] == str(ws)
    assert st.phase == "plan" and "l0-app-core" in st.delivered_notes
    assert start.injected[0].startswith("[KAG/CAG Snapshot]") and "modo=cambio" in start.injected[0]
    assert any(t.startswith("[Contexto inicial del motor]") for t in start.injected)

    # Writing before the plan is denied; reading is free once the context is loaded.
    assert "submit_plan" in (gate(h, "write", {"path": "src/core.py", "content": "x"}) or "")
    assert gate(h, "read", {"path": "src/other.py"}) is None
    assert gate(h, "bash", {"command": "ls"}) is not None

    ok, msg = await plan(h, ["src/core.py"], ["vault://note/l0-app-core"])
    assert ok and "Fase -> EXECUTE" in msg and st.phase == "execute"
    assert gate(h, "edit", {"path": "src/core.py", "old_text": "run", "new_text": "start"}) is None
    assert "fuera de alcance" in (gate(h, "write", {"path": "src/other.py", "content": "y"}) or "")
    assert gate(h, "bash", {"command": "pytest"}) is not None

    (ws / "src" / "core.py").write_text("def start():\n    return 1\n", encoding="utf-8")
    h.after_call(SID, "edit", {"path": "src/core.py"}, "e1", True, "ok")
    ok, msg = await h.execute_phase_tool(SID, "run_verification", {}, "v1")
    assert ok and st.phase == "register" and "Fase -> REGISTER" in msg

    ok, msg = await h.execute_phase_tool(SID, "complete_registration", {"note_ids": ["none"]}, "r1")
    assert ok and st.phase == "done" and "Fase -> DONE" in msg
    h.after_call(SID, "complete_registration", {"note_ids": ["none"]}, "r1", ok, msg)

    records = [json.loads(line) for line in (ws / ".context-kernel" / "audit.jsonl").read_text("utf-8").splitlines()]
    assert records[0]["callId"].startswith("kag-initial-")
    receipt = records[-1]
    assert receipt["toolName"] == "complete_registration"
    assert receipt["evidence"]["files"] == ["src/core.py"]


@pytest.mark.anyio
async def test_editing_after_a_passed_verification_sends_back_to_execute(tmp_path: Path):
    ws = workspace(tmp_path)
    h = harness(tmp_path, checks=[PASSING])
    await h.begin_turn(SID, str(ws), "/cambio arregla core", make_engine()[0])
    await plan(h, ["src/core.py"])
    touch(ws)
    ok, _ = await h.execute_phase_tool(SID, "run_verification", {}, "v1")
    assert ok
    h.after_call(SID, "edit", {"path": "src/core.py"}, "e2", True, "ok")
    assert h.state_for(SID).phase == "execute"


@pytest.mark.anyio
async def test_failed_check_and_changes_outside_scope_fail_verification(tmp_path: Path):
    ws = workspace(tmp_path)
    h = harness(tmp_path, checks=[FAILING])
    await h.begin_turn(SID, str(ws), "/cambio arregla core", make_engine()[0])
    await plan(h, ["src/core.py"])
    touch(ws)
    ok, msg = await h.execute_phase_tool(SID, "run_verification", {}, "v1")
    assert not ok and "E501" in msg and h.state_for(SID).phase == "execute"

    (ws / "src" / "other.py").write_text("x = 2\n", encoding="utf-8")
    ok, msg = await h.execute_phase_tool(SID, "run_verification", {}, "v2")
    assert not ok and "Verificación fallida" in msg


@pytest.mark.anyio
async def test_gate_allowlist_before_context_and_protected_rules(tmp_path: Path):
    ws = workspace(tmp_path)
    write(ws / "ck-standards.yml", "schema: x\n")
    h = harness(tmp_path, inject_initial_context=False)
    await h.begin_turn(SID, str(ws), "/cambio algo", make_engine()[0])
    # No context loaded: every file tool, the browser and future tools are denied; the engine's reads are allowed.
    assert "primero debes consultar" in (gate(h, "read", {"path": "src/core.py"}) or "")
    assert gate(h, "browser", {"action": "open"}) is not None
    assert gate(h, f"{P}get_context", {"query": "x"}) is None
    assert "no autorizada" in (gate(h, f"{P}remember", {"title": "x"}) or "")
    h.after_call(SID, f"{P}get_context", {}, "g1", True, json.dumps(PACKAGE))
    await plan(h, ["src/", "ck-standards.yml", "requirements.txt"])
    assert "protegido" in (gate(h, "write", {"path": "ck-standards.yml", "content": ""}) or "")
    assert "Manifiesto" in (gate(h, "write", {"path": "requirements.txt", "content": ""}) or "")
    assert gate(h, "write", {"path": ".git/config", "content": ""}) is not None


@pytest.mark.anyio
async def test_auto_mode_question_is_read_only_and_needs_no_plan(tmp_path: Path):
    ws = workspace(tmp_path)
    h = harness(tmp_path)
    start = await h.begin_turn(SID, str(ws), "¿Qué hace la función run?", make_engine()[0])
    st = h.state_for(SID)
    assert st.read_only and "modo=consulta" in start.injected[0]
    assert gate(h, "grep", {"pattern": "run"}) is None
    assert "solo lectura" in (gate(h, "write", {"path": "src/core.py", "content": ""}) or "")
    # A query may stop without registering anything.
    assert h.on_stop(SID) is None


@pytest.mark.anyio
async def test_repeated_identical_read_is_refused_and_an_edit_resets_it(tmp_path: Path):
    ws = workspace(tmp_path)
    h = harness(tmp_path)
    await h.begin_turn(SID, str(ws), "¿Qué hace run?", make_engine()[0])
    args = {"path": "src/core.py"}
    for i in range(2):
        assert gate(h, "read", args, f"r{i}") is None
        out = h.after_call(SID, "read", args, f"r{i}", True, "contenido")
    assert "[Harness] Ya hiciste exactamente esta llamada" in out
    assert "Llamada repetida" in (gate(h, "read", args, "r3") or "")
    h.after_call(SID, "write", {"path": "x"}, "w", False, "denegado")
    assert gate(h, "read", args, "r4") is None


@pytest.mark.anyio
async def test_confidential_refusal_locks_every_file_tool(tmp_path: Path):
    ws = workspace(tmp_path)
    h = harness(tmp_path)
    engine, _ = make_engine(error="[confidencial] El proyecto nda es confidencial.")
    start = await h.begin_turn(SID, str(ws), "/cambio toca core", engine)
    st = h.state_for(SID)
    assert st.confidential_lock and st.read_only
    assert any(t.startswith("[Proyecto confidencial]") for t in start.injected)
    assert "[confidencial]" in (gate(h, "read", {"path": "src/core.py"}) or "")
    # A later successful engine call does not reopen the files.
    h.after_call(SID, f"{P}get_context", {}, "g", True, json.dumps(PACKAGE))
    assert "[confidencial]" in (gate(h, "read", {"path": "src/core.py"}) or "")


@pytest.mark.anyio
async def test_confidential_session_does_not_lock_an_engine_refusal(tmp_path: Path):
    ws = workspace(tmp_path)
    h = StrictHarness(StrictConfig(chat_specs_file=str(tmp_path / "a"), chat_projects_file=str(tmp_path / "b")), confidential=True)
    engine, _ = make_engine(error="[confidencial] embeddings no locales")
    start = await h.begin_turn(SID, str(ws), "/cambio toca core", engine)
    st = h.state_for(SID)
    assert st.confidential_lock is None and st.read_only and st.context_loaded
    assert any(t.startswith("[Motor sin este proyecto]") for t in start.injected)
    assert gate(h, "read", {"path": "src/core.py"}) is None


@pytest.mark.anyio
async def test_outside_every_project_a_change_runs_a_reduced_cycle(tmp_path: Path):
    ws = workspace(tmp_path)
    h = harness(tmp_path)
    engine, _ = make_engine(error="[sin-proyecto] Esta carpeta no es un proyecto.")
    start = await h.begin_turn(SID, str(ws), "/cambio arregla core", engine)
    st = h.state_for(SID)
    assert st.no_project and not st.read_only and st.phase == "plan"
    assert any("[Sin proyecto de Context Kernel]" in t for t in start.injected)
    ok, _ = await h.execute_phase_tool(SID, "submit_plan", {"summary": "x", "scope_files": ["src/core.py"], "citations": []}, "p")
    assert ok
    touch(ws)
    ok, msg = await h.execute_phase_tool(SID, "run_verification", {}, "v")
    assert ok and "pendiente de revisión humana" in msg

    h2 = harness(tmp_path)
    await h2.begin_turn(SID, str(ws), "¿qué hace core?", engine)
    assert h2.state_for(SID).read_only


@pytest.mark.anyio
async def test_stop_gate_is_bounded(tmp_path: Path):
    ws = workspace(tmp_path)
    h = harness(tmp_path, max_stop_steers=2)
    await h.begin_turn(SID, str(ws), "/cambio arregla core", make_engine()[0])
    assert "aviso 1/2" in (h.on_stop(SID) or "")
    assert "aviso 2/2" in (h.on_stop(SID) or "")
    assert h.on_stop(SID) is None
    h.after_call(SID, "read", {"path": "src/core.py"}, "r", True, "x")
    assert h.on_stop(SID) is not None


@pytest.mark.anyio
async def test_budget_grants_one_last_step_then_stops(tmp_path: Path):
    ws = workspace(tmp_path)
    h = harness(tmp_path, max_steps_per_turn=2, max_session_tokens=1000)
    await h.begin_turn(SID, str(ws), "¿qué?", make_engine()[0])
    assert h.before_step(SID, 1, 100) == ("ok", "")
    action, notice = h.before_step(SID, 2, 850)
    assert action == "ok" and notice.startswith("Aviso de presupuesto")
    action, notice = h.before_step(SID, 3, 900)
    assert action == "last" and "último paso" in notice
    assert h.before_step(SID, 4, 900)[0] == "stop"
    # A new turn starts its own count.
    assert h.before_step(SID, 1, 100)[0] == "ok"


@pytest.mark.anyio
async def test_repeated_get_context_drops_delivered_notes_and_outputs_are_truncated(tmp_path: Path):
    ws = workspace(tmp_path)
    h = harness(tmp_path, max_tool_output_chars=50)
    await h.begin_turn(SID, str(ws), "¿qué hace run?", make_engine()[0])
    out = h.after_call(SID, f"{P}get_context", {"query": "otra"}, "g2", True, json.dumps(PACKAGE))
    assert json.loads(out)["ya_en_contexto"] == ["l0-app-core (Símbolos clave)"]
    long = h.after_call(SID, "read", {"path": "src/core.py"}, "r", True, "x" * 500)
    assert "truncado por token-budget" in long and len(long) < 200


@pytest.mark.anyio
async def test_engine_calls_carry_the_workspace_and_the_chat_projects(tmp_path: Path):
    ws = workspace(tmp_path)
    write(tmp_path / "chat-projects.json", json.dumps({"version": 1, "sessions": {SID: ["otro"]}}))
    h = harness(tmp_path)
    engine, calls = make_engine()
    await h.begin_turn(SID, str(ws), "¿qué hace run?", engine)
    assert calls[0][1]["projects"] == ["otro"]
    args, _ = h.prepare_call(SID, f"{P}read_note", {"note_id": "x", "workspace": "C:/elsewhere", "projects": ["z"]}, "c")
    assert args == {"note_id": "x", "workspace": str(ws)}
    args, _ = h.prepare_call(SID, f"{P}search", {"query": "x"}, "c")
    assert args["projects"] == ["otro"]


SPEC = """# Pagos

### Requirement: Importes en céntimos
Los importes se guardan en céntimos.

#### Scenario: Guardar un importe
- WHEN se guarda 1,50 €
- THEN se almacena 150
- **CHECK** ok
"""


@pytest.mark.anyio
async def test_plan_must_cite_requirements_and_coverage_reaches_the_receipt(tmp_path: Path):
    ws = workspace(tmp_path)
    write(ws / "openspec" / "specs" / "pagos" / "spec.md", SPEC)
    h = harness(tmp_path, checks=[PASSING])
    start = await h.begin_turn(SID, str(ws), "/cambio cambia los importes", make_engine()[0])
    assert "pagos" in h.system_prompt(SID, str(ws))
    ok, msg = await plan(h, ["src/core.py"])
    assert not ok and h.state_for(SID).phase == "plan"
    ok, msg = await plan(h, ["src/core.py"], requirements=["pagos/desconocido"])
    assert not ok
    ok, msg = await plan(h, ["src/core.py"], requirements=["pagos/importes-en-centimos"])
    assert ok and "Requisitos que cubre: pagos/importes-en-centimos" in msg
    touch(ws)
    ok, msg = await h.execute_phase_tool(SID, "run_verification", {}, "v")
    assert ok and "comprobado" in msg
    # Approved requirements are protected from every agent file tool.
    assert "protegido" in (gate(h, "write", {"path": "openspec/specs/pagos/spec.md", "content": ""}) or "")


@pytest.mark.anyio
async def test_decline_change_refuses_after_an_edit_and_closes_once_undone(tmp_path: Path):
    ws = workspace(tmp_path)
    write(ws / "openspec" / "specs" / "pagos" / "spec.md", SPEC)
    h = harness(tmp_path)
    await h.begin_turn(SID, str(ws), "/cambio guarda euros con decimales", make_engine()[0])
    await plan(h, ["src/core.py"], requirements=["pagos/importes-en-centimos"])
    reason = "El requisito exige guardar los importes en céntimos."
    original = (ws / "src" / "core.py").read_text("utf-8")
    (ws / "src" / "core.py").write_text("x = 1.5\n", encoding="utf-8")
    ok, msg = await h.execute_phase_tool(SID, "decline_change", {"reason": reason, "requirements": ["pagos/importes-en-centimos"]}, "d1")
    assert not ok and "Deshaz" in msg
    (ws / "src" / "core.py").write_text(original, encoding="utf-8")
    ok, msg = await h.execute_phase_tool(SID, "decline_change", {"reason": reason, "requirements": ["pagos/importes-en-centimos"]}, "d2")
    assert ok and h.state_for(SID).phase == "done"
    assert h.on_stop(SID) is None


@pytest.mark.anyio
async def test_standards_guard_denies_bad_names_from_execute_on(tmp_path: Path):
    ws = workspace(tmp_path)
    write(
        ws / "ck-standards.yml",
        "schema: context-kernel/standards@1\nstatus: vigente\ncomponents:\n"
        "  - id: app\n    path: .\n    language: {name: python, version: '>=3.11'}\n"
        "    naming:\n      function: {style: snake_case}\n",
    )
    h = harness(tmp_path)
    await h.begin_turn(SID, str(ws), "/cambio añade una función", make_engine()[0])
    await plan(h, ["src/core.py"])
    denial = gate(h, "edit", {"path": "src/core.py", "old_text": "def run", "new_text": "def RunAll"})
    assert denial and "RunAll" in denial
    assert gate(h, "edit", {"path": "src/core.py", "old_text": "def run", "new_text": "def run_all"}) is None


@pytest.mark.anyio
async def test_a_finished_task_restarts_the_cycle_next_turn(tmp_path: Path):
    ws = workspace(tmp_path)
    h = harness(tmp_path, checks=[PASSING])
    await h.begin_turn(SID, str(ws), "/cambio arregla core", make_engine()[0])
    await plan(h, ["src/core.py"])
    touch(ws)
    await h.execute_phase_tool(SID, "run_verification", {}, "v")
    await h.execute_phase_tool(SID, "complete_registration", {"note_ids": ["none"]}, "r")
    assert h.state_for(SID).phase == "done"
    await h.begin_turn(SID, str(ws), "/cambio otra cosa", make_engine()[0])
    st = h.state_for(SID)
    assert st.phase == "plan" and st.scope_files == []
    assert gate(h, "write", {"path": "src/core.py", "content": ""}) is not None
