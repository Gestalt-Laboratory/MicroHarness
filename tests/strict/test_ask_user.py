"""`ask_user` (`strict_allow_ask_user`): a change turn that needs something only the person knows asks it and ends,
instead of being kept open by the stop gate. Without the setting nothing changes: a golden capture of today's
behaviour (tools offered, prompt and gate texts, events, the headless summary and the audit) must stay identical."""
from __future__ import annotations

import json
import os
import platform
import re
import sys
from datetime import date
from pathlib import Path, PurePosixPath, PureWindowsPath
from typing import Any, Optional

import httpx
import pytest

from micro_harness import AgentConfig, AgentHarness, EndpointInfo
from micro_harness.extensions import HarnessExtension
from micro_harness.headless import DELTA_EVENTS, HeadlessSummary
from micro_harness.strict.phases import ASK_USER_STEER, question_in_answer
from micro_harness.strict.service import StrictConfig, StrictHarness, mcp_tool_prefix
from micro_harness.strict.verification import VerificationCheck

from .test_engine_strict import scripted_client

SID = "s1"
P = mcp_tool_prefix("context-kernel")
PASSING = VerificationCheck(name="ok", command=sys.executable, args=["-c", "pass"])
FAILING = VerificationCheck(name="falla", command=sys.executable, args=["-c", "import sys; print('E   assert 1 == 2'); sys.exit(1)"])
MODEL = EndpointInfo(base_url="http://127.0.0.1:9/v1", model="m", ready=True)
PACKAGE = {"items": [{"note_id": "l0-app-core", "title": "core.py", "content": "def run(): ..."}]}
QUESTION = "¿Qué hace la función run?"
CHANGE = "Cambia run para que devuelva 2"
GOLDEN = Path(__file__).parent / "fixtures" / "sin_ask_user.json"


def workspace(tmp_path: Path) -> Path:
    ws = tmp_path / "ws"
    (ws / "src").mkdir(parents=True)
    (ws / "src" / "core.py").write_text("def run():\n    return 1\n", encoding="utf-8")
    return ws


def harness(tmp_path: Path, *, engine: bool = False, **kw: Any) -> StrictHarness:
    extra: dict[str, Any] = {} if engine else {"require_context": False, "inject_initial_context": False, "workspace_argument": False}
    kw.setdefault("checks", [PASSING])
    cfg = StrictConfig(
        chat_specs_file=str(tmp_path / "chat-specs.json"),
        chat_projects_file=str(tmp_path / "chat-projects.json"),
        **extra,
        **kw,
    )
    return StrictHarness(cfg)


def engine_with(reply: tuple[bool, str]):
    async def call(name: str, args: dict[str, Any]) -> tuple[bool, str]:
        return reply

    return call


def names(h: StrictHarness) -> list[str]:
    return [t["function"]["name"] for t in h.turn_tool_schemas(SID)]


async def call(h: StrictHarness, name: str, args: dict[str, Any], call_id: str, ws: Optional[Path] = None) -> tuple[bool, str]:
    """One model call as the agent loop makes it: the gate, then the phase tool or (for a write) the file."""
    _, denial = h.prepare_call(SID, name, args, call_id)
    if denial is not None:
        return False, h.after_call(SID, name, args, call_id, False, denial)
    if h.is_phase_tool(name):
        ok, out = await h.execute_phase_tool(SID, name, args, call_id)
        return ok, h.after_call(SID, name, args, call_id, ok, out)
    if name == "write" and ws is not None:
        (ws / args["path"]).write_text(args["content"], encoding="utf-8")
    return True, h.after_call(SID, name, args, call_id, True, "ok")


def audit(ws: Path) -> list[dict[str, Any]]:
    path = ws / ".context-kernel" / "audit.jsonl"
    if not path.exists():
        return []
    return [json.loads(line) for line in path.read_text("utf-8").splitlines()]


# --------------------------------------------------------------------------- golden: without the setting, as today


# A path under the test's temporary folder once it is `<TMP>`, written with Windows' separator (`\\` in the JSON text):
# its folders and file, up to a quote, a space or a backtick.
_TMP_SUBPATH = re.compile(r"<TMP>((?:\\\\[^\\\"\s`]+)+)")


def _normalize(value: Any, tmp_path: Path) -> Any:
    """The capture without what changes between runs and machines: paths (with `/` whatever the OS's separator),
    date, OS, durations, timestamps."""
    text = json.dumps(value, ensure_ascii=False, sort_keys=True, default=str)
    for raw, token in ((sys.executable, "<PY>"), (str(tmp_path), "<TMP>")):
        text = text.replace(json.dumps(raw)[1:-1], token)
    text = _TMP_SUBPATH.sub(lambda m: "<TMP>" + m.group(1).replace("\\\\", "/"), text)
    text = text.replace(date.today().isoformat(), "<DATE>").replace(json.dumps(platform.platform())[1:-1], "<OS>")
    text = re.sub(r"\b\d+ ms\)", "<N> ms)", text)
    data = json.loads(text)

    def scrub(v: Any) -> Any:
        if isinstance(v, dict):
            return {
                k: scrub(x)
                for k, x in v.items()
                if k not in ("timestamp", "ttft_ms", "decode_tps", "session", "seconds")
            }
        if isinstance(v, list):
            return [scrub(x) for x in v]
        return v

    return scrub(data)


async def _strict_capture(tmp_path: Path) -> dict[str, Any]:
    out: dict[str, Any] = {}
    ws = workspace(tmp_path / "base")

    # The system prompt for every configured and product mode, with and without the engine.
    for configured in ("auto", "cambio", "consulta"):
        for engine in (False, True):
            h = harness(tmp_path / f"p-{configured}-{engine}", engine=engine, turn_mode=configured)
            for product in (None, "auto", "cambio", "consulta"):
                out[f"prompt/{configured}/{engine}/{product}"] = h.system_prompt(SID, str(ws), turn_mode=product)
    out["tool_schemas"] = StrictHarness.tool_schemas()

    async def run(label: str, h: StrictHarness, ws: Path, text: str, engine: Any, mode: Optional[str], steps: list[Any]) -> None:
        start = await h.begin_turn(SID, str(ws), text, engine, turn_mode=mode)
        rec: dict[str, Any] = {"injected": start.injected, "events": start.events, "tools": h.turn_tool_schemas(SID)}
        rec["gate"] = [h.on_stop(SID) for _ in range(h.cfg.max_stop_steers + 1)]
        trail = []
        for n, (name, args) in enumerate(steps):
            ok, output = await call(h, name, args, f"{label}-{n}", ws)
            trail.append(
                {"call": name, "ok": ok, "output": output, "state": h.state_event(SID), "tools": names(h), "gate": h.on_stop(SID)}
            )
        rec["trail"] = trail
        rec["audit"] = audit(ws)
        out[label] = rec

    plan = ("submit_plan", {"summary": "devolver 2", "scope_files": ["src/core.py"], "citations": []})
    write = ("write", {"path": "src/core.py", "content": "def run():\n    return 2\n"})
    cycle = [
        ("ask_user", {"question": "¿Qué valor debe devolver?"}),
        ("write", {"path": "src/core.py", "content": "x"}),
        plan,
        ("ask_user", {"question": "¿Seguro?"}),
        write,
        ("ask_user", {"question": "¿Y ahora?"}),
        ("run_verification", {}),
        ("complete_registration", {"note_ids": []}),
        ("start_change", {"reason": "x"}),
    ]
    ws_change = workspace(tmp_path / "change")
    await run("change", harness(tmp_path / "change"), ws_change, CHANGE, None, "cambio", cycle)

    ws_engine = workspace(tmp_path / "engine")
    cited = ("submit_plan", {"summary": "devolver 2", "scope_files": ["src/core.py"], "citations": ["l0-app-core"]})
    await run(
        "engine",
        harness(tmp_path / "engine", engine=True),
        ws_engine,
        CHANGE,
        engine_with((True, json.dumps(PACKAGE))),
        None,
        [("ask_user", {"question": "¿Qué valor?"}), cited, write, ("run_verification", {}), ("decline_change", {"reason": "x"})],
    )

    ws_query = workspace(tmp_path / "query")
    await run(
        "query",
        harness(tmp_path / "query"),
        ws_query,
        QUESTION,
        None,
        "auto",
        [("ask_user", {"question": "¿Cuál?"}), ("start_change", {"reason": "La persona acepta"}), plan, write],
    )

    ws_stop = workspace(tmp_path / "stopped")
    await run(
        "stopped",
        harness(tmp_path / "stopped", checks=[FAILING], repeat_failure_limit=2, turn_mode="cambio"),
        ws_stop,
        CHANGE,
        None,
        None,
        [plan, write, ("run_verification", {}), ("run_verification", {}), ("ask_user", {"question": "¿Qué hago?"}), write],
    )
    return _normalize(out, tmp_path)


def _agent(tmp_path: Path, monkeypatch, *, engine: bool) -> tuple[AgentHarness, Path]:
    ws = workspace(tmp_path)
    monkeypatch.setenv("CK_HUB_DB_PATH", str(tmp_path / "hub" / "hub.db"))
    h = AgentHarness(agent_dir=tmp_path / "agent", default_workspace=ws)
    cfg = h.get_config()
    cfg.strict_mode = True
    cfg.strict_require_context = engine
    cfg.permission_mode = "allow_all"
    cfg.enable_browser = False
    cfg.enable_mcp = engine
    cfg.trusted_workspaces = [str(ws)]
    cfg.strict_checks = [{"name": "ok", "command": sys.executable, "args": ["-c", "pass"]}]
    h.save_config(cfg)
    if engine:
        schema = {"type": "function", "function": {"name": f"{P}get_context", "description": "ctx", "parameters": {"type": "object", "properties": {}}}}

        async def discover():
            return [schema], [], []

        async def call_tool(name: str, args: dict[str, Any]) -> tuple[bool, str]:
            return True, json.dumps(PACKAGE)

        monkeypatch.setattr(h.mcp, "discover_all_tools", discover)
        monkeypatch.setattr(h.mcp, "call_tool", call_tool)
    return h, ws


def _compact_payloads(payloads: list[dict[str, Any]]) -> dict[str, Any]:
    """The model requests without repeating them: each distinct system prompt and tool list once, and per request
    which ones it used and the messages it added to the previous request's."""
    systems: list[str] = []
    toolsets: list[list[dict[str, Any]]] = []
    requests: list[dict[str, Any]] = []
    previous: list[dict[str, Any]] = []
    for payload in payloads:
        messages = list(payload.get("messages") or [])
        system = messages.pop(0)["content"] if messages and messages[0].get("role") == "system" else ""
        tools = payload.get("tools") or []
        if system not in systems:
            systems.append(system)
        if tools not in toolsets:
            toolsets.append(tools)
        rest = {k: v for k, v in payload.items() if k not in ("messages", "tools")}
        prefix = messages[: len(previous)] == previous
        requests.append(
            {
                "system": systems.index(system),
                "tools": toolsets.index(tools),
                "params": rest,
                "added" if prefix else "messages": messages[len(previous) :] if prefix else messages,
            }
        )
        previous = messages
    return {"systems": systems, "toolsets": toolsets, "requests": requests}


async def _agent_capture(tmp_path: Path, monkeypatch) -> dict[str, Any]:
    out: dict[str, Any] = {}
    cycle = [
        "Necesito saber qué valor quieres. ¿Cuál?",
        ("ask_user", {"question": "¿Qué valor debe devolver run?"}),
        ("submit_plan", {"summary": "devolver 2", "scope_files": ["src/core.py"], "citations": []}),
        ("write", {"path": "src/core.py", "content": "def run():\n    return 2\n"}),
        ("run_verification", {}),
        ("complete_registration", {"note_ids": []}),
        "Hecho: `run` devuelve 2.",
    ]
    cited = [*cycle]
    cited[2] = ("submit_plan", {"summary": "devolver 2", "scope_files": ["src/core.py"], "citations": ["l0-app-core"]})
    cases = [
        ("agent-change", False, CHANGE, cycle),
        ("agent-gate", False, CHANGE, ["¿Qué valor quieres?"]),
        ("agent-query", False, QUESTION, [("read", {"path": "src/core.py"}), "`run` devuelve 1."]),
        ("agent-engine", True, CHANGE, cited),
    ]
    for label, engine, text, steps in cases:
        h, ws = _agent(tmp_path / label, monkeypatch, engine=engine)
        payloads: list[dict[str, Any]] = []
        monkeypatch.setattr(httpx, "AsyncClient", scripted_client(steps, payloads))
        sess = h.sessions.create_session("x", str(ws))
        events = [ev async for ev in h.run_turn(sess.id, text, MODEL)]
        summary = HeadlessSummary()
        for ev in events:
            summary.add(ev)
        out[label] = {
            "payloads": _compact_payloads(payloads),
            "events": [e for e in events if e.get("type") not in DELTA_EVENTS],
            "summary": summary.to_dict(0.0),
            "audit": audit(ws),
            "governance": h.sessions.get_session(sess.id).governance,
        }
    return _normalize(out, tmp_path)


@pytest.mark.anyio
async def test_without_the_setting_everything_is_as_today(tmp_path: Path, monkeypatch) -> None:
    """Golden capture taken from the code before `ask_user` existed (regenerate only for an intended change, with
    MH_REGENERAR_SIN_ASK_USER=1): offered tools, prompt and gate texts, phase outputs, events, headless summary,
    audit and the session's governance."""
    capture = {"strict": await _strict_capture(tmp_path / "s"), "agent": await _agent_capture(tmp_path / "a", monkeypatch)}
    if os.environ.get("MH_REGENERAR_SIN_ASK_USER"):
        GOLDEN.write_text(json.dumps(capture, ensure_ascii=False, indent=1, sort_keys=True) + "\n", encoding="utf-8")
        pytest.skip("captura regenerada")
    expected = json.loads(GOLDEN.read_text(encoding="utf-8"))
    for part in ("strict", "agent"):
        for key in sorted(set(expected[part]) | set(capture[part])):
            assert capture[part].get(key) == expected[part].get(key), f"{part}/{key}"
    assert AgentConfig().strict_allow_ask_user is False and StrictConfig().allow_ask_user is False


def test_the_capture_compares_paths_the_same_on_windows() -> None:
    """`build-windows` runs this suite too: a path under the temporary folder compares with `/` whatever separator
    the OS writes, and the rest of the text (a JSON escape inside a tool call's arguments) is left as it is."""
    tmp = PureWindowsPath(r"C:\Users\runner\AppData\Local\Temp\pytest-0\test_x0\a")
    arguments = json.dumps({"content": "def run():\n    return 2\n", "question": "¿Qué?"})
    windows = {
        "dir": f"{tmp}\\agent-change\\ws\\openspec",
        "prompt": f"Directorio de trabajo: `{tmp}\\agent-change\\ws`\n- Sistema operativo",
        "read": f"[{tmp}\\agent-query\\ws\\src\\core.py · líneas 1-2 de 2]",
        "write": f"Escrito {tmp}\\agent-change\\ws\\src\\core.py (2 líneas, 24 bytes).",
        "arguments": arguments,
    }
    expected = {
        "dir": "<TMP>/agent-change/ws/openspec",
        "prompt": "Directorio de trabajo: `<TMP>/agent-change/ws`\n- Sistema operativo",
        "read": "[<TMP>/agent-query/ws/src/core.py · líneas 1-2 de 2]",
        "write": "Escrito <TMP>/agent-change/ws/src/core.py (2 líneas, 24 bytes).",
        "arguments": arguments,
    }
    assert _normalize(windows, tmp) == expected  # type: ignore[arg-type]
    posix = PurePosixPath("/tmp/pytest-0/test_x0/a")
    as_posix = {k: v.replace(str(tmp), str(posix)).replace("\\", "/") if k != "arguments" else v for k, v in windows.items()}
    assert _normalize(as_posix, posix) == expected  # type: ignore[arg-type]
    assert "<TMP>\\" not in GOLDEN.read_text(encoding="utf-8")


# --------------------------------------------------------------------------- when it is offered


@pytest.mark.anyio
async def test_ask_user_is_listed_in_a_change_and_refused_once_it_has_written(tmp_path: Path) -> None:
    ws = workspace(tmp_path)
    base = [t["function"]["name"] for t in StrictHarness.tool_schemas()]

    # Without the setting: never offered, and the gate keeps its text.
    off = harness(tmp_path / "off")
    await off.begin_turn(SID, str(ws), CHANGE, None, turn_mode="cambio")
    assert names(off) == base and "ask_user" not in off.system_prompt(SID, str(ws), turn_mode="cambio")
    assert "Si de verdad falta información, pregúntaselo al usuario." in (off.on_stop(SID) or "")
    assert "awaiting_user" not in off.state_event(SID)

    # With it: offered in the change from its first phase, and named by the protocol and the gate.
    h = harness(tmp_path / "on", allow_ask_user=True)
    await h.begin_turn(SID, str(ws), CHANGE, None, turn_mode="cambio")
    assert names(h) == [*base, "ask_user"] and h.state_event(SID)["awaiting_user"] is None
    prompt = h.system_prompt(SID, str(ws), turn_mode="cambio")
    assert "llama a `ask_user` con la pregunta" in prompt
    gate = h.on_stop(SID) or ""
    assert ASK_USER_STEER in gate and "pregúntaselo al usuario" not in gate
    # Still offered once the plan is approved, until something is written; the gate says so there too, and has no
    # edit to undo.
    assert (await call(h, "submit_plan", {"summary": "s", "scope_files": ["src/core.py"], "citations": []}, "p", ws))[0]
    assert "ask_user" in names(h)
    gate = h.on_stop(SID) or ""
    assert "fase actual: execute" in gate and ASK_USER_STEER in gate
    assert "deshaz lo editado" not in gate and "`decline_change` citándolo, sin cambiar código" in gate
    ok, out = await call(h, "write", {"path": "src/core.py", "content": "def run():\n    return 2\n"}, "w", ws)
    # Written: still listed (the tool list doesn't change within the turn), but refused, and the gate drops it.
    assert ok and names(h) == [*base, "ask_user"]
    ok, out = await call(h, "ask_user", {"question": "¿Seguro?"}, "a")
    assert not ok and "ya has cambiado ficheros" in out and "`run_verification`" in out and "`complete_registration`" in out
    assert h.state_for(SID).awaiting_user is None
    assert [r["decision"]["rule"] for r in audit(ws) if r["toolName"] == "ask_user"] == ["strict:ask-user"]
    gate = h.on_stop(SID) or ""
    assert "pregúntaselo al usuario" not in gate and "`ask_user`" not in gate and "deshaz lo editado" in gate


@pytest.mark.anyio
async def test_a_query_a_stopped_or_a_closed_cycle_cannot_ask(tmp_path: Path) -> None:
    ws = workspace(tmp_path)
    # A query, configured or classified: not even listed.
    for mode, text in (("consulta", CHANGE), ("auto", QUESTION)):
        h = harness(tmp_path / mode, allow_ask_user=True)
        await h.begin_turn(SID, str(ws), text, None, turn_mode=mode)
        assert "ask_user" not in names(h)
        ok, out = await call(h, "ask_user", {"question": "¿Cuál?"}, "a")
        assert not ok and "consulta" in out and h.state_for(SID).awaiting_user is None
        assert "ask_user" not in h.system_prompt(SID, str(ws), turn_mode="consulta")

    # A query that becomes a change may ask, as a change turn.
    h = harness(tmp_path / "start", allow_ask_user=True)
    await h.begin_turn(SID, str(ws), QUESTION, None, turn_mode="auto")
    assert "ask_user" not in names(h)
    assert (await call(h, "start_change", {"reason": "La persona acepta el cambio"}, "sc"))[0]
    assert "ask_user" in names(h) and "start_change" not in names(h)

    # A confidential lock makes the turn a query.
    h = harness(tmp_path / "nda", engine=True, allow_ask_user=True)
    await h.begin_turn(SID, str(ws), CHANGE, engine_with((False, "[confidencial] Proyecto NDA.")), turn_mode="cambio")
    assert h.state_for(SID).confidential_lock is not None and "ask_user" not in names(h)

    # A cycle stopped after repeated identical failures: it may end and explain, no need to ask (listed, refused).
    ws_stop = workspace(tmp_path / "stop")
    h = harness(tmp_path / "stop", allow_ask_user=True, checks=[FAILING], repeat_failure_limit=1)
    await h.begin_turn(SID, str(ws_stop), CHANGE, None, turn_mode="cambio")
    await call(h, "submit_plan", {"summary": "s", "scope_files": ["src/core.py"], "citations": []}, "p", ws_stop)
    await call(h, "run_verification", {}, "v")
    assert h.state_for(SID).stopped is not None and "ask_user" in names(h)
    ok, out = await call(h, "ask_user", {"question": "¿Qué hago?"}, "a")
    assert not ok and "parado" in out

    # A cycle already closed (declined without changes): it may end and ask in the answer (listed, refused).
    h = harness(tmp_path / "declined", allow_ask_user=True)
    await h.begin_turn(SID, str(ws), CHANGE, None, turn_mode="cambio")
    reason = "El requisito del proyecto impide cambiar lo que devuelve run."
    assert (await call(h, "decline_change", {"reason": reason, "requirements": []}, "d"))[0]
    assert h.state_for(SID).phase == "done" and "ask_user" in names(h)
    ok, out = await call(h, "ask_user", {"question": "¿Lo cambio igual?"}, "a")
    assert not ok and "cerrado" in out


# --------------------------------------------------------------------------- what asking does


@pytest.mark.anyio
async def test_asking_lets_the_turn_end_and_holds_the_cycle_until_the_next_turn(tmp_path: Path) -> None:
    ws = workspace(tmp_path)
    h = harness(tmp_path, allow_ask_user=True)
    await h.begin_turn(SID, str(ws), CHANGE, None, turn_mode="cambio")
    st = h.state_for(SID)
    listed = names(h)

    ok, out = await call(h, "ask_user", {"question": "   "}, "a0")
    assert not ok and "`question`" in out and st.awaiting_user is None and "ask_user" in names(h)

    question = "¿Qué valor debe devolver run: 2 o 20?"
    ok, out = await call(h, "ask_user", {"question": question}, "a1")
    assert ok and f"«{question}»" in out and "en lenguaje llano" in out and "termina el turno" in out
    assert st.awaiting_user == question and h.state_event(SID)["awaiting_user"] == question
    assert h.on_stop(SID) is None  # the turn may end now
    assert names(h) == listed  # the same tool list: asking again is refused below

    # From now on nothing that writes or moves the cycle on; reading still works.
    for name, args in (
        ("write", {"path": "src/core.py", "content": "x"}),
        ("edit", {"path": "src/core.py", "old_text": "1", "new_text": "2"}),
        ("bash", {"command": "ls"}),
        ("submit_plan", {"summary": "s", "scope_files": ["src/core.py"], "citations": []}),
        ("run_verification", {}),
        ("complete_registration", {"note_ids": []}),
        ("start_change", {"reason": "x"}),
        ("ask_user", {"question": "¿Y además?"}),
    ):
        ok, out = await call(h, name, args, f"d-{name}", ws)
        assert not ok and "Has preguntado a la persona: termina el turno y espera su respuesta" in out, name
        if h.is_phase_tool(name):  # refused by the phase tool itself too, not only by the gate
            ok, out = await h.execute_phase_tool(SID, name, args, f"x-{name}")
            assert not ok and "Has preguntado a la persona" in out, name
    assert h.prepare_call(SID, "read", {"path": "src/core.py"}, "r")[1] is None
    assert (await call(h, "read_requirements", {}, "rq"))[0]
    assert st.awaiting_user == question and st.phase == "plan" and h.on_stop(SID) is None
    assert (ws / "src" / "core.py").read_text(encoding="utf-8") == "def run():\n    return 1\n"

    records = audit(ws)
    asked = [r for r in records if r["toolName"] == "ask_user"]
    assert asked[0]["decision"]["rule"] == "strict:ask-user" and asked[0]["decision"]["outcome"] == "rechazado"
    assert asked[1]["ok"] and asked[1]["ask_user"] == {"question": question} and "decision" not in asked[1]
    waiting = [r for r in records if r.get("decision", {}).get("rule") == "strict:esperando"]
    assert {r["toolName"] for r in waiting} == {
        "write", "edit", "bash", "submit_plan", "run_verification", "complete_registration", "start_change", "ask_user"
    }

    # The next turn (the person's answer) starts clean: the change goes on as usual.
    await h.begin_turn(SID, str(ws), "Que devuelva 2", None, turn_mode="cambio")
    assert st.awaiting_user is None and h.state_event(SID)["awaiting_user"] is None and "ask_user" in names(h)
    assert "fase actual: plan" in (h.on_stop(SID) or "")
    assert (await call(h, "submit_plan", {"summary": "s", "scope_files": ["src/core.py"], "citations": []}, "p", ws))[0]
    assert (await call(h, "write", {"path": "src/core.py", "content": "def run():\n    return 2\n"}, "w", ws))[0]
    assert (await call(h, "run_verification", {}, "v"))[0]
    assert (await call(h, "complete_registration", {"note_ids": []}, "r"))[0] and st.phase == "done"


@pytest.mark.anyio
async def test_asking_after_the_plan_but_before_writing_is_allowed(tmp_path: Path) -> None:
    ws = workspace(tmp_path)
    h = harness(tmp_path, allow_ask_user=True)
    await h.begin_turn(SID, str(ws), CHANGE, None, turn_mode="cambio")
    assert (await call(h, "submit_plan", {"summary": "s", "scope_files": ["src/core.py"], "citations": []}, "p", ws))[0]
    # A write the gate refused (outside the scope) is no write.
    assert not (await call(h, "write", {"path": "src/otro.py", "content": "x"}, "w", ws))[0]
    ok, _ = await call(h, "ask_user", {"question": "¿2 o 20?"}, "a")
    assert ok and h.state_for(SID).phase == "execute" and h.on_stop(SID) is None


def test_the_question_counts_as_asked_whatever_its_punctuation_or_case() -> None:
    question = "¿Qué valor debe devolver run: 2 o 20?"
    assert question_in_answer(question, f"Antes de seguir necesito saberlo.\n\n**{question}**")
    assert question_in_answer(question, "Una duda: qué  valor debe devolver `run` — 2 o 20.")
    assert question_in_answer(question, "¿QUÉ VALOR DEBE DEVOLVER RUN, 2 O 20?")
    for answer in ("", "   ", "Necesito saber el valor.", "¿Qué valor debe devolver run: 2 o 200?", "¿Qué valor?"):
        assert not question_in_answer(question, answer), answer
    assert question_in_answer("¿?", "")  # nothing to look for


@pytest.mark.anyio
async def test_after_asking_the_gate_wants_the_question_in_the_answer_once(tmp_path: Path) -> None:
    ws = workspace(tmp_path)
    h = harness(tmp_path, allow_ask_user=True)
    await h.begin_turn(SID, str(ws), CHANGE, None, turn_mode="cambio")
    question = "¿Qué valor debe devolver run?"
    assert (await call(h, "ask_user", {"question": question}, "a"))[0]
    # An answer that puts it lets the turn end; nothing to add.
    assert h.on_stop(SID, answer=f"Necesito saber una cosa: {question}") is None
    assert h.unasked_question(SID, f"Necesito saber una cosa: {question}") is None
    # One without it: told once, with the question; after that the turn may end and the host adds it.
    reminder = h.on_stop(SID, answer="")
    assert reminder is not None and f"«{question}»" in reminder and "sólo lee tu respuesta" in reminder
    assert h.on_stop(SID, answer="") is None and h.on_stop(SID, answer="Vale.") is None
    assert h.unasked_question(SID, "") == question and h.unasked_question(SID, "Vale.") == question
    # A new turn starts over; a turn that asked nothing has nothing to add.
    await h.begin_turn(SID, str(ws), CHANGE, None, turn_mode="cambio")
    assert h.unasked_question(SID, "") is None
    assert (await call(h, "ask_user", {"question": question}, "a2"))[0]
    assert h.on_stop(SID, answer="Hecho.") is not None


@pytest.mark.anyio
async def test_a_question_put_in_other_words_counts_and_is_what_waits(tmp_path: Path) -> None:
    # eval4: the model asked in its own words; the reminder and the host's addition made the person read it three
    # times, the last with the English word the model left in the tool argument.
    ws = workspace(tmp_path)
    h = harness(tmp_path, allow_ask_user=True)
    await h.begin_turn(SID, str(ws), CHANGE, None, turn_mode="cambio")
    assert (await call(h, "ask_user", {"question": "¿Recorto los nombres largos adding puntos suspensivos?"}, "a"))[0]
    answer = "Una duda antes de seguir.\n\n¿Quieres que corte los nombres muy largos con puntos suspensivos al final?"
    assert h.on_stop(SID, answer=answer) is None
    assert h.unasked_question(SID, answer) is None
    assert h.state_for(SID).awaiting_user == "¿Quieres que corte los nombres muy largos con puntos suspensivos al final?"
    # An answer that asks nothing is still reminded once.
    await h.begin_turn(SID, str(ws), CHANGE, None, turn_mode="cambio")
    assert (await call(h, "ask_user", {"question": "¿2 o 20?"}, "a2"))[0]
    assert h.on_stop(SID, answer="Lo miro.") is not None


@pytest.mark.anyio
async def test_after_ask_user_a_request_without_a_question_mark_counts(tmp_path: Path) -> None:
    # eval5: the answer ended «Cuéntame…» without a «?»; the reminder made the person read the question twice.
    ws = workspace(tmp_path)
    h = harness(tmp_path, allow_ask_user=True)
    await h.begin_turn(SID, str(ws), CHANGE, None, turn_mode="cambio")
    assert (await call(h, "ask_user", {"question": "¿Qué columna marca el mínimo?"}, "a"))[0]
    answer = "Tengo una duda antes de seguir.\n\nCuéntame qué columna usas para el mínimo de cada artículo."
    assert h.on_stop(SID, answer=answer) is None and h.unasked_question(SID, answer) is None
    assert h.state_for(SID).awaiting_user == "Cuéntame qué columna usas para el mínimo de cada artículo."
    # Alone, without ask_user, it is no question: a change turn that ends so is still steered.
    h = harness(tmp_path / "solo", allow_ask_user=True)
    await h.begin_turn(SID, str(ws), CHANGE, None, turn_mode="cambio")
    assert h.on_stop(SID, answer=answer) is not None and h.state_for(SID).awaiting_user is None


@pytest.mark.anyio
async def test_the_answer_is_a_change_in_the_configured_auto(tmp_path: Path) -> None:
    """The configured «auto» can't turn a query into a change (no `start_change`): the turn after `ask_user` brings
    the answer the change waits for, so it is a change whatever its words, unless marked `/consulta`."""
    ws = workspace(tmp_path)
    question = "¿Qué valor debe devolver run: 2 o 20?"
    for answer in ("20", "Que devuelva 2", "La columna B", "Usa el formato dd/mm/aaaa", "Sí, hazlo así"):
        h = harness(tmp_path / "auto", allow_ask_user=True)
        assert h.cfg.turn_mode == "auto"
        await h.begin_turn(SID, str(ws), CHANGE, None)
        assert (await call(h, "ask_user", {"question": question}, "a"))[0]
        start = await h.begin_turn(SID, str(ws), answer, None)
        st = h.state_for(SID)
        assert not st.read_only and h.state_event(SID)["request_kind"] == "change", answer
        assert "responde a lo que preguntaste con `ask_user`" in start.injected[0] and question in start.injected[0]
        assert "start_change" not in names(h) and "ask_user" in names(h)
        assert (await call(h, "submit_plan", {"summary": "s", "scope_files": ["src/core.py"], "citations": []}, "p", ws))[0]
        # Only that turn: the one after it is classified again.
        await h.begin_turn(SID, str(ws), answer, None)
        assert h.state_for(SID).read_only, answer

    # Marked as a query, it is one; without a question before, «20» is a query as always.
    h = harness(tmp_path / "consulta", allow_ask_user=True)
    await h.begin_turn(SID, str(ws), CHANGE, None)
    assert (await call(h, "ask_user", {"question": question}, "a"))[0]
    await h.begin_turn(SID, str(ws), "/consulta ¿Qué diferencia hay?", None)
    assert h.state_for(SID).read_only
    h = harness(tmp_path / "fresh", allow_ask_user=True)
    await h.begin_turn(SID, str(ws), "20", None)
    assert h.state_for(SID).read_only

    # A product's «auto» keeps its own way: a query that offers `start_change`.
    h = harness(tmp_path / "product", allow_ask_user=True)
    await h.begin_turn(SID, str(ws), CHANGE, None, turn_mode="auto")
    assert (await call(h, "ask_user", {"question": question}, "a"))[0]
    await h.begin_turn(SID, str(ws), "20", None, turn_mode="auto")
    assert h.state_for(SID).read_only and "start_change" in names(h)


# --------------------------------------------------------------------------- the setting and the agent loop


def test_the_agent_setting_reaches_the_strict_mode(tmp_path: Path) -> None:
    h = AgentHarness(agent_dir=tmp_path / "agent", default_workspace=tmp_path)
    assert h.strict_for(h.get_config(), MODEL).cfg.allow_ask_user is False
    cfg = h.get_config()
    cfg.strict_allow_ask_user = True
    assert h.save_config(cfg).strict_allow_ask_user is True
    assert h.strict_for(h.get_config(), MODEL).cfg.allow_ask_user is True
    assert json.loads((tmp_path / "agent" / "config.json").read_text("utf-8"))["strict_allow_ask_user"] is True
    # Kept by a later save that doesn't touch it, and read back by a new process.
    cfg = h.get_config()
    cfg.max_steps = 7
    h.save_config(cfg)
    again = AgentHarness(agent_dir=tmp_path / "agent", default_workspace=tmp_path)
    assert again.get_config().strict_allow_ask_user is True


def _asking_agent(tmp_path: Path, monkeypatch) -> tuple[AgentHarness, Path]:
    h, ws = _agent(tmp_path, monkeypatch, engine=False)
    cfg = h.get_config()
    cfg.strict_allow_ask_user = True
    h.save_config(cfg)
    return h, ws


def tools_of(payload: dict[str, Any]) -> list[str]:
    return [t["function"]["name"] for t in payload.get("tools") or []]


@pytest.mark.anyio
async def test_the_agent_asks_and_the_turn_ends_without_the_gate(tmp_path: Path, monkeypatch) -> None:
    h, ws = _asking_agent(tmp_path, monkeypatch)
    question = "¿Qué valor debe devolver run?"
    steps = [
        "Necesito saber el valor.",  # the gate steers, now pointing at `ask_user`
        ("ask_user", {"question": question}),
        ("write", {"path": "src/core.py", "content": "x"}),  # denied: it asked
        f"Antes de cambiarlo necesito saber una cosa: {question}",
    ]
    payloads: list[dict[str, Any]] = []
    monkeypatch.setattr(httpx, "AsyncClient", scripted_client(steps, payloads))
    sess = h.sessions.create_session("x", str(ws))
    events = [ev async for ev in h.run_turn(sess.id, CHANGE, MODEL)]

    assert len(payloads) == 4 and events[-1]["type"] == "done"
    assert "ask_user" in tools_of(payloads[0]) and "llama a `ask_user` con la pregunta" in payloads[0]["messages"][0]["content"]
    # The same tools in every request of the turn (the provider's prompt cache): asking again is refused instead.
    assert all(p["tools"] == payloads[0]["tools"] for p in payloads)
    steers = [e["message"] for e in events if e["type"] == "info"]
    assert len(steers) == 1 and "llama a `ask_user` con la pregunta y termina" in steers[0]
    results = [e for e in events if e["type"] == "tool_result"]
    assert [(r["name"], r["ok"]) for r in results] == [("ask_user", True), ("write", False)]
    assert results[1].get("blocked") and "Has preguntado a la persona" in results[1]["output"]
    assert (ws / "src" / "core.py").read_text(encoding="utf-8") == "def run():\n    return 1\n"
    states = [e for e in events if e["type"] == "strict_state"]
    assert states[0]["awaiting_user"] is None and states[-1]["awaiting_user"] == question
    summary = HeadlessSummary()
    for ev in events:
        summary.add(ev)
    assert summary.to_dict(0.0)["strict"]["awaiting_user"] == question
    assert summary.to_dict(0.0)["answer"].endswith(question)
    assert h.sessions.get_session(sess.id).messages[-1]["content"] == steps[-1]  # nothing added: it asked
    records = audit(ws)
    assert [r["ask_user"] for r in records if "ask_user" in r] == [{"question": question}]
    assert [r["decision"]["rule"] for r in records if r["toolName"] == "write"] == ["strict:esperando"]

    # The answer comes in the next turn, as the person writes it (no `/cambio`): the configured «auto» takes the
    # answer to the agent's question as a change, which starts clean and is finished.
    steps2 = [
        ("submit_plan", {"summary": "devolver 2", "scope_files": ["src/core.py"], "citations": []}),
        ("write", {"path": "src/core.py", "content": "def run():\n    return 2\n"}),
        ("run_verification", {}),
        ("complete_registration", {"note_ids": []}),
        "Hecho: `run` devuelve 2.",
    ]
    payloads2: list[dict[str, Any]] = []
    monkeypatch.setattr(httpx, "AsyncClient", scripted_client(steps2, payloads2))
    events = [ev async for ev in h.run_turn(sess.id, "Que devuelva 2", MODEL)]
    results = [e for e in events if e["type"] == "tool_result"]
    assert all(r["ok"] for r in results) and len(results) == 4, results
    assert "ask_user" in tools_of(payloads2[0]) and all(p["tools"] == payloads2[0]["tools"] for p in payloads2)
    states = [e for e in events if e["type"] == "strict_state"]
    assert states[0]["awaiting_user"] is None and states[0]["read_only"] is False
    assert states[0]["request_kind"] == "change" and states[-1]["phase"] == "done"
    assert (ws / "src" / "core.py").read_text(encoding="utf-8") == "def run():\n    return 2\n"


@pytest.mark.anyio
@pytest.mark.parametrize(
    ("later", "shown"),
    [
        (["", ""], "{q}"),  # nothing written, twice: the question alone
        (["Vale, lo miro.", "Lo dicho."], "Lo dicho.\n\n{q}"),  # about something else, twice: added after it
        (["", "Me falta un dato: {q}"], "Me falta un dato: {q}"),  # written after the reminder: nothing added
    ],
)
async def test_an_answer_without_the_question_is_steered_once_and_then_completed(
    tmp_path: Path, monkeypatch, later: list[str], shown: str
) -> None:
    """After `ask_user` the turn waits for the person: the question must reach her even if the model forgets to
    write it — one reminder, then the harness adds it to the last answer."""
    h, ws = _asking_agent(tmp_path, monkeypatch)
    question = "¿Qué valor debe devolver run?"
    steps = [("ask_user", {"question": question}), *(s.format(q=question) for s in later)]
    payloads: list[dict[str, Any]] = []
    monkeypatch.setattr(httpx, "AsyncClient", scripted_client(steps, payloads))
    sess = h.sessions.create_session("x", str(ws))
    events = [ev async for ev in h.run_turn(sess.id, CHANGE, MODEL)]

    assert len(payloads) == 3 and events[-1]["type"] == "done"
    steers = [e["message"] for e in events if e["type"] == "info"]
    assert len(steers) == 1 and f"«{question}»" in steers[0]
    final = h.sessions.get_session(sess.id).messages[-1]
    assert final["role"] == "assistant" and final["content"] == shown.format(q=question)
    summary = HeadlessSummary()
    for ev in events:
        summary.add(ev)
    assert summary.to_dict(0.0)["answer"].endswith(question)  # the streamed text carries it too


class _Product(HarnessExtension):
    """A product with two tools of its own: `ver` only reads, `entregar` changes the workspace (`tool_writes`)."""

    def __init__(self) -> None:
        self.ran: list[str] = []

    def owns_tool(self, name: str) -> bool:
        return name in ("ver", "entregar")

    def tool_schemas(self, session, workspace):
        empty = {"type": "object", "properties": {}}
        return [{"type": "function", "function": {"name": n, "description": n, "parameters": empty}} for n in ("ver", "entregar")]

    def tool_writes(self, name: str) -> bool:
        return name == "entregar"

    async def execute_tool(self, session, name, args, workspace):
        self.ran.append(name)
        if name == "entregar":
            (Path(workspace) / "src" / "core.py").write_text("def run():\n    return 99\n", encoding="utf-8")
        return True, "hecho"


@pytest.mark.anyio
async def test_a_product_tool_stops_after_asking_and_its_writes_count(tmp_path: Path, monkeypatch) -> None:
    question = "¿Qué valor debe devolver run?"

    # After `ask_user` a product's tool is refused too (audited), until the next turn.
    h, ws = _asking_agent(tmp_path / "ver", monkeypatch)
    product = _Product()
    h.extensions = [product]
    steps = [("ver", {}), ("ask_user", {"question": question}), ("ver", {}), ("entregar", {}), question]
    monkeypatch.setattr(httpx, "AsyncClient", scripted_client(steps, []))
    sess = h.sessions.create_session("x", str(ws))
    events = [ev async for ev in h.run_turn(sess.id, CHANGE, MODEL)]
    results = [e for e in events if e["type"] == "tool_result"]
    assert [(r["name"], r["ok"]) for r in results] == [("ver", True), ("ask_user", True), ("ver", False), ("entregar", False)]
    assert all(r.get("blocked") and "Has preguntado a la persona" in r["output"] for r in results[2:])
    assert product.ran == ["ver"] and (ws / "src" / "core.py").read_text(encoding="utf-8") == "def run():\n    return 1\n"
    assert [r["toolName"] for r in audit(ws) if r.get("decision", {}).get("rule") == "strict:esperando"] == ["ver", "entregar"]

    # A product's tool that writes counts as a write of the turn: no asking after it.
    h, ws = _asking_agent(tmp_path / "entregar", monkeypatch)
    product = _Product()
    h.extensions = [product]
    steps = [("entregar", {}), ("ask_user", {"question": question}), question]
    monkeypatch.setattr(httpx, "AsyncClient", scripted_client(steps, []))
    sess = h.sessions.create_session("x", str(ws))
    events = [ev async for ev in h.run_turn(sess.id, CHANGE, MODEL)]
    results = [e for e in events if e["type"] == "tool_result"]
    assert [(r["name"], r["ok"]) for r in results[:2]] == [("entregar", True), ("ask_user", False)]
    assert "ya has cambiado ficheros" in results[1]["output"]
    assert all(e.get("awaiting_user") is None for e in events if e["type"] == "strict_state")

    # One that only reads doesn't.
    h, ws = _asking_agent(tmp_path / "solo-ver", monkeypatch)
    h.extensions = [_Product()]
    steps = [("ver", {}), ("ask_user", {"question": question}), question]
    monkeypatch.setattr(httpx, "AsyncClient", scripted_client(steps, []))
    sess = h.sessions.create_session("x", str(ws))
    events = [ev async for ev in h.run_turn(sess.id, CHANGE, MODEL)]
    assert [(e["name"], e["ok"]) for e in events if e["type"] == "tool_result"] == [("ver", True), ("ask_user", True)]


@pytest.mark.anyio
async def test_without_the_setting_the_agent_cannot_ask_and_the_gate_insists(tmp_path: Path, monkeypatch) -> None:
    h, ws = _agent(tmp_path, monkeypatch, engine=False)
    steps = [("ask_user", {"question": "¿Qué valor?"}), "¿Qué valor quieres?"]
    payloads: list[dict[str, Any]] = []
    monkeypatch.setattr(httpx, "AsyncClient", scripted_client(steps, payloads))
    sess = h.sessions.create_session("x", str(ws))
    events = [ev async for ev in h.run_turn(sess.id, CHANGE, MODEL)]
    assert all("ask_user" not in tools_of(p) for p in payloads)
    result = next(e for e in events if e["type"] == "tool_result")
    assert not result["ok"] and result["output"] == "Herramienta no disponible en este turno: ask_user"
    steers = [e["message"] for e in events if e["type"] == "info"]
    assert len(steers) == 5 and all("pregúntaselo al usuario" in s for s in steers)
    assert all("awaiting_user" not in e for e in events if e["type"] == "strict_state")


@pytest.mark.anyio
async def test_a_query_turn_refuses_a_plan_and_a_closed_cycle_takes_a_new_one(tmp_path: Path) -> None:
    # eval6: a plan «approved» in a query turn, then every edit denied; and, after the cycle closed and the product
    # rejected the delivery, 23 plans refused one after another until the budget ran out.
    ws = workspace(tmp_path)
    h = harness(tmp_path)
    plan = {"summary": "devolver 2", "scope_files": ["src/core.py"], "citations": []}
    await h.begin_turn(SID, str(ws), "¿Qué hace run?", None, turn_mode="auto")
    assert h.state_for(SID).read_only
    ok, out = await call(h, "submit_plan", plan, "p0", ws)
    assert not ok and "Este turno es de consulta" in out and "`start_change`" in out
    assert h.state_for(SID).phase != "execute"

    await h.begin_turn(SID, str(ws), CHANGE, None, turn_mode="cambio")
    assert (await call(h, "submit_plan", plan, "p1", ws))[0]
    assert (await call(h, "write", {"path": "src/core.py", "content": "def run():\n    return 2\n"}, "w1", ws))[0]
    assert (await call(h, "run_verification", {}, "v1", ws))[0]
    ok, out = await call(h, "submit_plan", plan, "p2", ws)
    assert not ok and "termina el ciclo" in out
    assert (await call(h, "complete_registration", {"note_ids": []}, "r1", ws))[0]
    assert h.state_for(SID).phase == "done"
    # Closed: a new plan starts the change over, with a wider scope if it needs it.
    wider = {**plan, "scope_files": ["src/core.py", "src/otro.py"]}
    assert (await call(h, "submit_plan", wider, "p3", ws))[0]
    st = h.state_for(SID)
    assert st.phase == "execute" and not st.verified_passed and st.scope_files == ["src/core.py", "src/otro.py"]
