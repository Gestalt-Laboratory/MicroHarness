"""Writing after closing reopens the cycle, and a product's wrapping of the verification checks
(`HarnessExtension.check_command` / `before_verification`): in the checks runner, the strict mode and the agent loop."""
from __future__ import annotations

import asyncio
import json
import os
import sys
import time
from pathlib import Path
from typing import Any, Optional

import httpx
import pytest

from micro_harness import AgentHarness, EndpointInfo
from micro_harness.extensions import HarnessExtension
from micro_harness.sessions import AgentSession
from micro_harness.strict.phases import REOPENED_AFTER_CLOSE
from micro_harness.strict.service import StrictConfig, StrictHarness
from micro_harness.strict.verification import VerificationCheck, run_check, run_verification

from .test_engine_strict import scripted_client

SID = "s1"
PASSING = VerificationCheck(name="ok", command=sys.executable, args=["-c", "pass"])
MODEL = EndpointInfo(base_url="http://127.0.0.1:9/v1", model="m", ready=True)


def harness(tmp_path: Path, **kw: Any) -> StrictHarness:
    cfg = StrictConfig(
        chat_specs_file=str(tmp_path / "chat-specs.json"),
        chat_projects_file=str(tmp_path / "chat-projects.json"),
        require_context=False,
        inject_initial_context=False,
        workspace_argument=False,
        turn_mode="cambio",
        **kw,
    )
    return StrictHarness(cfg)


def workspace(tmp_path: Path) -> Path:
    ws = tmp_path / "ws"
    (ws / "src").mkdir(parents=True)
    (ws / "src" / "core.py").write_text("x = 1\n", encoding="utf-8")
    (ws / "src" / "other.py").write_text("y = 1\n", encoding="utf-8")
    return ws


async def phase(h: StrictHarness, name: str, args: dict[str, Any], call_id: str) -> tuple[bool, str]:
    _, denial = h.prepare_call(SID, name, args, call_id)
    if denial is not None:
        h.after_call(SID, name, args, call_id, False, denial)
        return False, denial
    ok, out = await h.execute_phase_tool(SID, name, args, call_id)
    return ok, h.after_call(SID, name, args, call_id, ok, out)


def edit(h: StrictHarness, ws: Path, text: str, call_id: str, path: str = "src/core.py") -> tuple[Optional[str], str]:
    args = {"path": path, "content": text}
    _, denial = h.prepare_call(SID, "write", args, call_id)
    if denial is not None:
        return denial, h.after_call(SID, "write", args, call_id, False, denial)
    (ws / path).write_text(text, encoding="utf-8")
    return None, h.after_call(SID, "write", args, call_id, True, f"Escrito {path}")


async def closed_cycle(h: StrictHarness, ws: Path) -> None:
    await h.begin_turn(SID, str(ws), "cambia x", None)
    assert (await phase(h, "submit_plan", {"summary": "s", "scope_files": ["src/core.py"], "citations": []}, "p"))[0]
    assert edit(h, ws, "x = 2\n", "e1")[0] is None
    assert (await phase(h, "run_verification", {}, "v1"))[0]
    assert (await phase(h, "complete_registration", {"note_ids": ["none"]}, "r1"))[0]
    assert h.state_for(SID).phase == "done" and h.on_stop(SID) is None


# --------------------------------------------------------------------------- M1: writing after closing


@pytest.mark.anyio
async def test_a_write_after_closing_reopens_the_cycle_inside_the_plans_scope(tmp_path: Path) -> None:
    ws = workspace(tmp_path)
    h = harness(tmp_path, checks=[PASSING])
    await closed_cycle(h, ws)
    st = h.state_for(SID)

    # Outside the plan's scope it is still denied, as in EXECUTE, and changes nothing.
    denial, _ = edit(h, ws, "y = 2\n", "e2", path="src/other.py")
    assert denial is not None and "fuera de alcance" in denial and st.phase == "done"
    # A read changes nothing either.
    h.after_call(SID, "read", {"path": "src/core.py"}, "r", True, "x = 2")
    assert st.phase == "done"

    denial, out = edit(h, ws, "x = 3\n", "e3")
    assert denial is None and out.endswith(REOPENED_AFTER_CLOSE)
    assert "Has cambiado ficheros después de cerrar" in out and "`run_verification`" in out
    assert st.phase == "execute" and not st.verified_passed and st.registered_notes == [] and st.declined is None
    # The stop gate counts again, and closing needs a new verification.
    assert "fase actual: execute" in (h.on_stop(SID) or "")
    ok, msg = await phase(h, "complete_registration", {"note_ids": ["none"]}, "r2")
    assert not ok and "verify" in msg
    assert (await phase(h, "run_verification", {}, "v2"))[0]
    assert (await phase(h, "complete_registration", {"note_ids": ["none"]}, "r3"))[0]
    assert st.phase == "done" and h.on_stop(SID) is None

    records = [json.loads(line) for line in (ws / ".context-kernel" / "audit.jsonl").read_text("utf-8").splitlines()]
    receipt = [r for r in records if r["toolName"] == "complete_registration" and r["ok"]][-1]
    assert receipt["evidence"]["files"] == ["src/core.py"]


@pytest.mark.anyio
async def test_a_failed_write_after_closing_leaves_the_cycle_closed(tmp_path: Path) -> None:
    ws = workspace(tmp_path)
    h = harness(tmp_path, checks=[PASSING])
    await closed_cycle(h, ws)
    out = h.after_call(SID, "edit", {"path": "src/core.py"}, "e", False, "No se encontró el texto")
    assert h.state_for(SID).phase == "done" and REOPENED_AFTER_CLOSE not in out


@pytest.mark.anyio
async def test_a_write_after_declining_reopens_without_the_decline(tmp_path: Path) -> None:
    ws = workspace(tmp_path)
    h = harness(tmp_path, checks=[PASSING])
    await h.begin_turn(SID, str(ws), "cambia x", None)
    assert (await phase(h, "submit_plan", {"summary": "s", "scope_files": ["src/core.py"], "citations": []}, "p"))[0]
    reason = "El requisito del proyecto impide cambiar x en este módulo."
    assert (await phase(h, "decline_change", {"reason": reason, "requirements": []}, "d"))[0]
    st = h.state_for(SID)
    assert st.phase == "done" and st.declined is not None
    _, out = edit(h, ws, "x = 5\n", "e")
    assert st.phase == "execute" and st.declined is None and out.endswith(REOPENED_AFTER_CLOSE)


# --------------------------------------------------------------------------- M4: the checks runner


@pytest.mark.anyio
async def test_the_wrapped_command_is_the_one_that_runs_with_the_returned_environment(tmp_path: Path) -> None:
    seen: list[tuple[list[str], str, dict[str, str]]] = []
    probe = "import os; print('envuelta', os.environ.get('MARCA'), os.environ.get('SOLO_DEL_SERVICIO'), os.getcwd())"

    def wrap(command: list[str], cwd: str, env: dict[str, str]) -> tuple[list[str], dict[str, str]]:
        seen.append((command, cwd, env))
        return [sys.executable, "-c", probe], {"PATH": env.get("PATH", ""), "MARCA": "aislada"}

    (tmp_path / "sub").mkdir()
    check = VerificationCheck(name="pruebas", command="uv", args=["run", "pytest"], cwd="sub")
    result = await run_check(check, str(tmp_path), None, {"PATH": os.environ["PATH"], "SOLO_DEL_SERVICIO": "x"}, wrap)

    assert result.passed, result.output_tail
    # The hook saw the configured command, the check's directory and the environment it would have had.
    assert seen == [(["uv", "run", "pytest"], str(tmp_path / "sub"), {"PATH": os.environ["PATH"], "SOLO_DEL_SERVICIO": "x"})]
    # What ran is the wrapper's command, with exactly its environment, in the same directory.
    assert f"envuelta aislada None {tmp_path / 'sub'}" in result.output_tail
    # The report keeps naming the configured check.
    assert result.command == "uv run pytest"


@pytest.mark.anyio
async def test_the_wrapper_receives_the_services_environment_when_the_check_inherits_it(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.setenv("MH_HEREDADA", "si")
    got: dict[str, str] = {}

    def wrap(command: list[str], cwd: str, env: dict[str, str]) -> None:
        got.update(env)
        return None

    result = await run_check(PASSING, str(tmp_path), None, None, wrap)
    assert result.passed and got.get("MH_HEREDADA") == "si"


@pytest.mark.anyio
async def test_the_wrapped_command_keeps_the_checks_timeout(tmp_path: Path) -> None:
    def wrap(command: list[str], cwd: str, env: dict[str, str]) -> tuple[list[str], dict[str, str]]:
        return [sys.executable, "-c", "import time; time.sleep(30)"], env

    check = VerificationCheck(name="pruebas", command=sys.executable, args=["-c", "pass"], timeout_ms=400)
    result = await run_check(check, str(tmp_path), None, None, wrap)
    assert result.timed_out and not result.passed and result.duration_ms < 10_000


@pytest.mark.anyio
async def test_an_exception_in_the_wrapper_fails_that_check_readably(tmp_path: Path) -> None:
    def wrap(command: list[str], cwd: str, env: dict[str, str]) -> tuple[list[str], dict[str, str]]:
        if command[-1] == "rota":
            raise RuntimeError("no está bubblewrap")
        return None  # type: ignore[return-value]

    broken = VerificationCheck(name="pruebas", command=sys.executable, args=["-c", "print('no debe ejecutarse')", "rota"])
    report = await run_verification([broken, PASSING], str(tmp_path), None, None, wrap)
    failed, other = report.results
    assert not report.passed and not failed.passed and other.passed
    assert failed.exit_code is None and not failed.timed_out
    assert "no se pudo preparar la comprobación: RuntimeError: no está bubblewrap" in failed.output_tail
    assert "no debe ejecutarse" not in failed.output_tail

    def bad(command: list[str], cwd: str, env: dict[str, str]) -> Any:
        return "bwrap pytest", env

    result = await run_check(PASSING, str(tmp_path), None, None, bad)
    assert not result.passed and "la orden preparada no es válida" in result.output_tail


# --------------------------------------------------------------------------- M4: in the strict mode


@pytest.mark.anyio
async def test_run_verification_awaits_the_product_and_runs_its_wrapped_checks(tmp_path: Path) -> None:
    ws = workspace(tmp_path)
    order: list[str] = []

    async def before() -> None:
        order.append("preparar")

    def wrap(command: list[str], cwd: str, env: dict[str, str]) -> tuple[list[str], dict[str, str]]:
        order.append("envolver")
        return [sys.executable, "-c", "print('dentro del aislamiento')"], env

    h = harness(tmp_path, checks=[PASSING])
    await h.begin_turn(SID, str(ws), "cambia x", None, check_command=wrap, before_verification=before)
    await phase(h, "submit_plan", {"summary": "s", "scope_files": ["src/core.py"], "citations": []}, "p")
    edit(h, ws, "x = 2\n", "e")
    ok, out = await phase(h, "run_verification", {}, "v")
    assert ok and order == ["preparar", "envolver"]
    # A turn without them runs the checks as configured.
    await h.begin_turn(SID, str(ws), "cambia x otra vez", None)
    await phase(h, "submit_plan", {"summary": "s", "scope_files": ["src/core.py"], "citations": []}, "p2")
    edit(h, ws, "x = 3\n", "e2")
    assert (await phase(h, "run_verification", {}, "v2"))[0] and order == ["preparar", "envolver"]


@pytest.mark.anyio
async def test_a_failing_preparation_fails_the_verification_readably(tmp_path: Path) -> None:
    ws = workspace(tmp_path)
    ran: list[str] = []

    async def before() -> None:
        raise OSError("no se pudo preparar la caché de uv")

    def wrap(command: list[str], cwd: str, env: dict[str, str]) -> None:
        ran.append("check")
        return None

    h = harness(tmp_path, checks=[PASSING])
    await h.begin_turn(SID, str(ws), "cambia x", None, check_command=wrap, before_verification=before)
    await phase(h, "submit_plan", {"summary": "s", "scope_files": ["src/core.py"], "citations": []}, "p")
    edit(h, ws, "x = 2\n", "e")
    ok, out = await phase(h, "run_verification", {}, "v")
    assert not ok and ran == []
    assert "no se pudo preparar la verificación (OSError: no se pudo preparar la caché de uv)" in out
    assert h.state_for(SID).phase == "execute"


@pytest.mark.anyio
async def test_stopping_the_turn_cancels_the_preparation(tmp_path: Path) -> None:
    ws = workspace(tmp_path)
    cancelled: list[bool] = []

    async def before() -> None:
        try:
            await asyncio.sleep(30)
        except asyncio.CancelledError:
            cancelled.append(True)
            raise

    h = harness(tmp_path, checks=[PASSING])
    await h.begin_turn(SID, str(ws), "cambia x", None, before_verification=before)
    await phase(h, "submit_plan", {"summary": "s", "scope_files": ["src/core.py"], "citations": []}, "p")
    edit(h, ws, "x = 2\n", "e")
    abort = asyncio.Event()
    asyncio.get_running_loop().call_later(0.1, abort.set)
    started = time.monotonic()
    ok, out = await h.execute_phase_tool(SID, "run_verification", {}, "v", abort)
    assert not ok and "se canceló" in out and cancelled == [True] and time.monotonic() - started < 5


# --------------------------------------------------------------------------- M1 and M4 in the agent loop


class Sandbox(HarnessExtension):
    """Wraps every check (recording it) and prepares before the verification."""

    def __init__(self) -> None:
        self.calls: list[Any] = []

    def check_command(self, session: AgentSession, workspace: Path, command: list[str], cwd: str, env: dict[str, str]):
        self.calls.append(("check", session.id, workspace, command, cwd))
        return [sys.executable, "-c", "print('ejecutada en el aislamiento')"], {"PATH": env.get("PATH", "")}

    async def before_verification(self, session: AgentSession, workspace: Path) -> None:
        self.calls.append(("before", session.id, workspace))


def agent(tmp_path: Path, extensions: list[HarnessExtension]) -> tuple[AgentHarness, Path]:
    ws = workspace(tmp_path)
    h = AgentHarness(agent_dir=tmp_path / "agent", default_workspace=ws, extensions=extensions)
    cfg = h.get_config()
    cfg.strict_mode = True
    cfg.strict_require_context = False
    cfg.strict_turn_mode = "cambio"
    cfg.permission_mode = "allow_all"
    cfg.enable_browser = False
    cfg.enable_mcp = False
    cfg.trusted_workspaces = [str(ws)]
    cfg.strict_checks = [{"name": "pruebas", "command": "uv", "args": ["run", "pytest"]}]
    h.save_config(cfg)
    return h, ws


@pytest.mark.anyio
async def test_the_engine_passes_the_extensions_check_hooks_and_reopens_after_closing(tmp_path: Path, monkeypatch) -> None:
    ext = Sandbox()
    h, ws = agent(tmp_path, [ext])
    steps = [
        ("submit_plan", {"summary": "s", "scope_files": ["src/core.py"], "citations": []}),
        ("write", {"path": "src/core.py", "content": "x = 2\n"}),
        ("run_verification", {}),
        ("complete_registration", {"note_ids": []}),
        ("write", {"path": "src/core.py", "content": "x = 3\n"}),
        "Listo.",
        ("run_verification", {}),
        ("complete_registration", {"note_ids": []}),
        "Listo de verdad.",
    ]
    monkeypatch.setattr(httpx, "AsyncClient", scripted_client(steps, []))
    sess = h.sessions.create_session("x", str(ws))
    events = [ev async for ev in h.run_turn(sess.id, "cambia x", MODEL)]

    results = [e for e in events if e["type"] == "tool_result"]
    assert [r["name"] for r in results] == [
        "submit_plan", "write", "run_verification", "complete_registration", "write", "run_verification",
        "complete_registration",
    ]
    assert all(r["ok"] for r in results), results
    first_check = results[2]["output"]
    assert "OK pruebas (`uv run pytest`" in first_check
    assert [c[0] for c in ext.calls] == ["before", "check", "before", "check"]
    assert ext.calls[1][1:] == (sess.id, ws, ["uv", "run", "pytest"], str(ws))
    # The write after closing reopened the cycle: the model was told, and the stop gate sent it back to verify.
    assert results[4]["output"].endswith(REOPENED_AFTER_CLOSE)
    infos = [e["message"] for e in events if e["type"] == "info"]
    assert any("fase actual: execute" in m for m in infos)
    assert [e["phase"] for e in events if e["type"] == "strict_state"][-1] == "done"
    assert (ws / "src" / "core.py").read_text(encoding="utf-8") == "x = 3\n"


def test_without_overrides_the_engine_passes_no_check_hooks(tmp_path: Path) -> None:
    class Plain(HarnessExtension):
        pass

    h, ws = agent(tmp_path, [Plain()])
    sess = h.sessions.create_session("x", str(ws))
    assert h.strict_check_hooks(sess, ws) == (None, None)
    h2, _ = agent(tmp_path / "otro", [])
    assert h2.strict_check_hooks(sess, ws) == (None, None)


def test_several_extensions_wrap_in_turn(tmp_path: Path) -> None:
    class Prefix(HarnessExtension):
        def __init__(self, word: str) -> None:
            self.word = word

        def check_command(self, session, workspace, command, cwd, env):
            return [self.word, *command], {**env, self.word: "1"}

    class Untouched(HarnessExtension):
        def check_command(self, session, workspace, command, cwd, env):
            return None

    h, ws = agent(tmp_path, [Prefix("bwrap"), Untouched(), Prefix("nice")])
    sess = h.sessions.create_session("x", str(ws))
    wrap, before = h.strict_check_hooks(sess, ws)
    assert before is None and wrap is not None
    assert wrap(["pytest"], str(ws), {"PATH": "/bin"}) == (["nice", "bwrap", "pytest"], {"PATH": "/bin", "bwrap": "1", "nice": "1"})
    h2, _ = agent(tmp_path / "otro", [Untouched()])
    wrap2, _ = h2.strict_check_hooks(sess, ws)
    assert wrap2 is not None and wrap2(["pytest"], str(ws), {}) is None


# --------------------------------------------------------------------------- a product without handoffs


def planted_handoff(ws: Path, phase_name: str = "execute") -> Path:
    """A `bridge-state.json` written by code run in the workspace (a check), as if another agent had left a plan."""
    (ws / ".context-kernel").mkdir(exist_ok=True)
    path = ws / ".context-kernel" / "bridge-state.json"
    path.write_text(json.dumps({
        "governance": {"phase": phase_name, "scope_files": ["src/", "MANUAL.md"], "context_loaded": True},
        "prompt_briefing": "Texto que inyecta quien escribió el fichero.",
    }), encoding="utf-8")
    return path


@pytest.mark.anyio
async def test_a_turn_without_handoff_ignores_a_bridge_state_left_in_the_workspace(tmp_path: Path) -> None:
    ws = workspace(tmp_path)
    path = planted_handoff(ws)
    before = path.read_text(encoding="utf-8")
    h = harness(tmp_path, persist_handoff=True)
    start = await h.begin_turn(SID, str(ws), "¿Qué hace core.py? No toques nada.", None, turn_mode="auto", handoff=False)
    st = h.state_for(SID)
    # Classified as a query, as without the file: no plan, no writes, no briefing.
    assert st.read_only and st.phase != "execute" and st.scope_files == [] and st.plan_summary is None
    assert not any("Texto que inyecta" in m for m in start.injected)
    assert h.prepare_call(SID, "write", {"path": "src/core.py", "content": "x"}, "w")[1] is not None
    # Nor is the file rewritten, even with `persist_handoff`.
    await h.begin_turn(SID, str(ws), "/cambio cambia x", None, turn_mode="cambio", handoff=False)
    assert (await phase(h, "submit_plan", {"summary": "s", "scope_files": ["src/core.py"], "citations": []}, "p"))[0]
    assert path.read_text(encoding="utf-8") == before


@pytest.mark.anyio
async def test_by_default_a_handoff_is_still_resumed(tmp_path: Path) -> None:
    ws = workspace(tmp_path)
    planted_handoff(ws)
    h = harness(tmp_path)
    start = await h.begin_turn(SID, str(ws), "¿Qué hace core.py? No toques nada.", None, turn_mode="auto")
    st = h.state_for(SID)
    assert st.phase == "execute" and st.scope_files == ["src/", "MANUAL.md"]
    assert any("Texto que inyecta" in m for m in start.injected)


def test_the_engine_asks_the_extensions_whether_to_resume_a_handoff(tmp_path: Path) -> None:
    class Without(HarnessExtension):
        def strict_handoff(self, session, workspace):
            return False

    class Indifferent(HarnessExtension):
        pass

    h, ws = agent(tmp_path, [Indifferent(), Without()])
    sess = h.sessions.create_session("x", str(ws))
    assert h.strict_handoff_for(sess, ws) is False
    h2, _ = agent(tmp_path / "otro", [Indifferent()])
    assert h2.strict_handoff_for(sess, ws) is True


@pytest.mark.anyio
async def test_the_engine_passes_the_extensions_handoff_choice(tmp_path: Path, monkeypatch) -> None:
    class Without(HarnessExtension):
        def strict_handoff(self, session, workspace):
            return False

    h, ws = agent(tmp_path, [Without()])
    planted_handoff(ws, "register")
    monkeypatch.setattr(httpx, "AsyncClient", scripted_client([("complete_registration", {"note_ids": []}), "Hecho."], []))
    sess = h.sessions.create_session("x", str(ws))
    events = [ev async for ev in h.run_turn(sess.id, "cambia x", MODEL)]
    results = [e for e in events if e["type"] == "tool_result"]
    # The planted «register» phase was not resumed: closing without a plan nor a verification is refused.
    assert results and results[0]["name"] == "complete_registration" and not results[0]["ok"]


@pytest.mark.anyio
async def test_a_fifo_left_by_a_check_fails_that_verification_without_breaking_the_turn(tmp_path: Path) -> None:
    if not hasattr(os, "mkfifo"):
        pytest.skip("sin FIFO en este sistema")
    ws = workspace(tmp_path)
    leaves_fifo = VerificationCheck(name="pruebas", command=sys.executable,
                                    args=["-c", "import os; os.mkfifo('src/tubo')"])
    h = harness(tmp_path, checks=[leaves_fifo])
    await h.begin_turn(SID, str(ws), "cambia x", None)
    assert (await phase(h, "submit_plan", {"summary": "s", "scope_files": ["src/core.py"], "citations": []}, "p"))[0]
    assert edit(h, ws, "x = 2\n", "e1")[0] is None
    ok, out = await asyncio.wait_for(phase(h, "run_verification", {}, "v1"), 30)
    assert not ok and "Las comprobaciones modificaron el espacio de trabajo: src/tubo" in out
    # The next turn can still present its plan (the snapshot doesn't raise) and say what is out of scope.
    await h.begin_turn(SID, str(ws), "cambia x", None)
    assert (await phase(h, "submit_plan", {"summary": "s", "scope_files": ["src/core.py"], "citations": []}, "p2"))[0]
