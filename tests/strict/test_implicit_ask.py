"""An answer that asks the person something without `ask_user` (`strict_allow_ask_user`): a change turn that could still
ask and ends its answer with a question asked it. The stop gate lets the turn end, the question waits for the next
turn and the audit records it as an implicit `ask_user`. Without the setting, or once the turn can't ask, nothing
changes (the golden capture in `test_ask_user.py` covers the setting off)."""
from __future__ import annotations

from pathlib import Path
from typing import Any

import httpx
import pytest

from micro_harness.extensions import HarnessExtension
from micro_harness.headless import HeadlessSummary
from micro_harness.strict.phases import implicit_question, question_in_answer

from .test_ask_user import (
    CHANGE,
    FAILING,
    MODEL,
    QUESTION,
    SID,
    _agent,
    _asking_agent,
    audit,
    call,
    harness,
    tools_of,
    workspace,
)
from .test_engine_strict import scripted_client

PLAN = ("submit_plan", {"summary": "devolver 2", "scope_files": ["src/core.py"], "citations": []})
ASKS = "He mirado el código. Hay dos formas de hacerlo:\n\n1. Cambiar `run`.\n2. Añadir otra función.\n\n¿Qué prefieres?"


# --------------------------------------------------------------------------- what counts as a question


@pytest.mark.parametrize(
    ("answer", "question"),
    [
        (ASKS, "¿Qué prefieres?"),
        ("**¿Qué prefieres?**", "¿Qué prefieres?"),
        ("Puedo hacerlo así. ¿Te parece bien? Si no, dime.", "¿Te parece bien?"),
        ("Dos opciones: A (rápida) o B (completa). ¿Cuál prefieres?", "¿Cuál prefieres?"),
        ("Antes de seguir, ¿me explicas qué columnas tiene `datos.xlsx`?", "Antes de seguir, ¿me explicas qué columnas tiene datos.xlsx?"),
        ("Necesito saber:\n- ¿Qué columnas?\n- ¿Qué formato?", "¿Qué columnas? ¿Qué formato?"),
        ("> ¿Qué prefieres, «A» o «B»?", "¿Qué prefieres, «A» o «B»?"),
        ("He visto la carpeta.\r\n\r\n¿La uso?\r\n", "¿La uso?"),
        ("¿Uso https://ejemplo.org/?a=1?", "¿Uso https://ejemplo.org/?a=1?"),
        ("Which one do you prefer?", "Which one do you prefer?"),
        # After the question, only what waits for her answer.
        ("¿Prefieres A o B? Dímelo y sigo.", "¿Prefieres A o B?"),
        ("¿Lo hago así? (Si no, dime.)", "¿Lo hago así?"),
        ("¿Uso la columna B? Cuando puedas, me confirmas.", "¿Uso la columna B?"),
        # Only the questions that end it, and parentheses inside the question don't hide it.
        ("¿El motivo? Las devoluciones no se restan. ¿Lo corrijo ahora?", "¿Lo corrijo ahora?"),
        ("¿Lo hago con la columna B (la de importes)?", "¿Lo hago con la columna B (la de importes)?"),
    ],
)
def test_the_question_an_answer_ends_with(answer: str, question: str) -> None:
    assert implicit_question(answer) == question
    assert question_in_answer(question, answer)  # the host never adds it to the answer again


@pytest.mark.parametrize(
    "answer",
    [
        "",
        "   ",
        "Hecho: `run` devuelve 2.",
        "¿Por qué fallaba?\n\nYa está arreglado.",  # the question isn't in the last paragraph
        "Uso `a ? b : c` para eso.",  # code is no question
        "```python\nx = a if b else c  # ¿seguro?\n```",
        "¿Te parece bien?\n\n```python\nx = 1\n```",  # the last paragraph is code
        "Lo dejo en https://ejemplo.org/?a=1",
    ],
)
def test_answers_that_ask_nothing(answer: str) -> None:
    assert implicit_question(answer) is None


# Rhetorical questions and asides (review of iteration 4): the answer goes on to say what the agent does, or the `?`
# is inside parentheses. Taking them as questions ended the turn without the change it announced, and the panel said
# «Te ha preguntado: «¿El motivo?»».
RHETORICAL = (
    "He mirado el cálculo del total.\n\n¿El motivo? Las devoluciones no se restan. Lo corrijo ahora en el cálculo y "
    "en sus pruebas."
)


@pytest.mark.parametrize(
    "answer",
    [
        RHETORICAL,
        "¿El motivo? Las devoluciones no se restan. Lo corrijo ahora…",
        "He revisado la carpeta. ¿Por qué se perdían? Se guardaban junto a la herramienta. Ahora cambio el código.",
        "Ya sé qué pasa con las fechas (salen como texto, ¿recuerdas el Excel de marzo?). Voy a corregirlo.",
        "Las fechas salen como texto (¿recuerdas el Excel de marzo?)",
        # A sentence that only tells something, even with a verb that could ask in another sentence.
        "¿El motivo? Faltaba restarlas; la prueba confirma que ahora cuadra.",
        "He mirado el total. ¿El motivo? Las devoluciones. Si quieres, lo corrijo.",
    ],
)
def test_rhetorical_questions_and_asides_ask_nothing(answer: str) -> None:
    assert implicit_question(answer) is None


def test_a_long_question_keeps_its_last_words() -> None:
    answer = "Hola. Antes de seguir, " + "dime " * 400 + "qué valor quieres?"
    question = implicit_question(answer, limit=200)
    assert question is not None and len(question) <= 200
    assert question.endswith("qué valor quieres?") and not question.startswith("ime")
    assert question_in_answer(question, answer)


# --------------------------------------------------------------------------- the stop gate


@pytest.mark.anyio
async def test_a_change_that_ends_asking_waits_for_the_answer(tmp_path: Path) -> None:
    ws = workspace(tmp_path)
    h = harness(tmp_path, allow_ask_user=True)
    await h.begin_turn(SID, str(ws), CHANGE, None, turn_mode="cambio")
    st = h.state_for(SID)

    # An answer that asks nothing is steered as always; one that asks ends the turn.
    assert "fase actual: plan" in (h.on_stop(SID, answer="Voy a mirarlo.") or "")
    assert st.awaiting_user is None
    assert h.on_stop(SID, answer=ASKS) is None
    assert st.awaiting_user == "¿Qué prefieres?" and h.state_event(SID)["awaiting_user"] == "¿Qué prefieres?"
    assert h.unasked_question(SID, ASKS) is None  # it is in the answer: nothing to add
    assert h.on_stop(SID, answer=ASKS) is None and h.on_stop(SID) is None

    records = [r for r in audit(ws) if r["toolName"] == "ask_user"]
    assert len(records) == 1 and records[0]["ok"] is True and "decision" not in records[0]
    assert records[0]["ask_user"] == {"question": "¿Qué prefieres?", "implicit": True}
    assert records[0]["callId"].startswith("ask-user-implicit-") and records[0]["phase"] == "plan"

    # As after `ask_user`: nothing that writes or moves the cycle on until the next turn.
    ok, out = await call(h, "write", {"path": "src/core.py", "content": "x"}, "w", ws)
    assert not ok and "Has preguntado a la persona" in out
    assert (ws / "src" / "core.py").read_text(encoding="utf-8") == "def run():\n    return 1\n"

    # The next turn brings the answer and starts clean.
    await h.begin_turn(SID, str(ws), "La primera", None, turn_mode="cambio")
    assert st.awaiting_user is None and "fase actual: plan" in (h.on_stop(SID, answer="Vale.") or "")


@pytest.mark.anyio
async def test_a_change_that_announces_after_a_rhetorical_question_is_steered(tmp_path: Path) -> None:
    """«¿El motivo? … Lo corrijo ahora» doesn't wait for the person: the gate keeps the change open, as without the
    setting, and nothing is recorded as asked."""
    ws = workspace(tmp_path)
    h = harness(tmp_path, allow_ask_user=True)
    await h.begin_turn(SID, str(ws), CHANGE, None, turn_mode="cambio")
    assert "fase actual: plan" in (h.on_stop(SID, answer=RHETORICAL) or "")
    assert h.state_for(SID).awaiting_user is None and h.state_event(SID)["awaiting_user"] is None
    assert not [r for r in audit(ws) if r["toolName"] == "ask_user"]


@pytest.mark.anyio
@pytest.mark.parametrize("phase", ["understand", "execute"])
async def test_it_asks_from_understanding_to_executing(tmp_path: Path, phase: str) -> None:
    ws = workspace(tmp_path)
    h = harness(tmp_path, engine=phase == "understand", allow_ask_user=True)
    await h.begin_turn(SID, str(ws), CHANGE, None, turn_mode="cambio")
    if phase == "execute":
        assert (await call(h, *PLAN, "p", ws))[0]
    assert h.state_for(SID).phase == phase
    assert h.on_stop(SID, answer="¿Lo cambio en `run` o en otra función?") is None
    assert h.state_for(SID).awaiting_user == "¿Lo cambio en run o en otra función?"
    assert [r["phase"] for r in audit(ws) if "ask_user" in r] == [phase]


@pytest.mark.anyio
async def test_without_the_setting_the_gate_insists_as_before(tmp_path: Path) -> None:
    ws = workspace(tmp_path)
    h = harness(tmp_path)
    await h.begin_turn(SID, str(ws), CHANGE, None, turn_mode="cambio")
    steers = [h.on_stop(SID, answer=ASKS) for _ in range(h.cfg.max_stop_steers + 1)]
    assert all(steers[:-1]) and steers[-1] is None
    assert h.state_for(SID).awaiting_user is None and audit(ws) == []


@pytest.mark.anyio
async def test_a_turn_that_cannot_ask_is_not_taken_as_asking(tmp_path: Path) -> None:
    def unchanged(h, ws: Path) -> None:
        assert h.state_for(SID).awaiting_user is None
        assert not [r for r in audit(ws) if r["toolName"] == "ask_user"]

    # A query: the answer may ask; the turn ends anyway, and nothing waits.
    ws = workspace(tmp_path / "q")
    h = harness(tmp_path / "q", allow_ask_user=True)
    await h.begin_turn(SID, str(ws), QUESTION, None, turn_mode="consulta")
    assert h.on_stop(SID, answer=ASKS) is None
    unchanged(h, ws)

    # Something written in this turn: it finishes the cycle and asks at the end.
    ws = workspace(tmp_path / "w")
    h = harness(tmp_path / "w", allow_ask_user=True)
    await h.begin_turn(SID, str(ws), CHANGE, None, turn_mode="cambio")
    assert (await call(h, *PLAN, "p", ws))[0]
    assert (await call(h, "write", {"path": "src/core.py", "content": "def run():\n    return 2\n"}, "w", ws))[0]
    assert "fase actual: execute" in (h.on_stop(SID, answer=ASKS) or "")
    unchanged(h, ws)

    # Past the phases that may ask (VERIFY, REGISTER), even without a write of this turn (a handoff may resume there).
    for phase in ("verify", "register"):
        ws = workspace(tmp_path / phase)
        h = harness(tmp_path / phase, allow_ask_user=True)
        await h.begin_turn(SID, str(ws), CHANGE, None, turn_mode="cambio")
        h.state_for(SID).phase = phase  # type: ignore[assignment]
        assert f"fase actual: {phase}" in (h.on_stop(SID, answer=ASKS) or "")
        unchanged(h, ws)

    # A cycle stopped after repeated identical failures, or closed: the turn may end and ask in its answer.
    ws = workspace(tmp_path / "s")
    h = harness(tmp_path / "s", allow_ask_user=True, checks=[FAILING], repeat_failure_limit=1)
    await h.begin_turn(SID, str(ws), CHANGE, None, turn_mode="cambio")
    assert (await call(h, *PLAN, "p", ws))[0]
    await call(h, "run_verification", {}, "v")
    assert h.state_for(SID).stopped is not None and h.on_stop(SID, answer=ASKS) is None
    unchanged(h, ws)
    ws = workspace(tmp_path / "d")
    h = harness(tmp_path / "d", allow_ask_user=True)
    await h.begin_turn(SID, str(ws), CHANGE, None, turn_mode="cambio")
    assert (await call(h, "decline_change", {"reason": "El requisito lo impide.", "requirements": []}, "d"))[0]
    assert h.on_stop(SID, answer=ASKS) is None
    unchanged(h, ws)

    # Already asked with `ask_user`: that question is the one it waits for.
    ws = workspace(tmp_path / "a")
    h = harness(tmp_path / "a", allow_ask_user=True)
    await h.begin_turn(SID, str(ws), CHANGE, None, turn_mode="cambio")
    assert (await call(h, "ask_user", {"question": "¿Qué valor debe devolver run?"}, "a"))[0]
    assert h.on_stop(SID, answer="¿Qué valor debe devolver run?") is None
    assert h.state_for(SID).awaiting_user == "¿Qué valor debe devolver run?"
    assert [r["ask_user"] for r in audit(ws) if "ask_user" in r] == [{"question": "¿Qué valor debe devolver run?"}]


# --------------------------------------------------------------------------- the agent loop


@pytest.mark.anyio
async def test_the_agent_that_asks_in_its_answer_ends_the_turn_without_the_gate(tmp_path: Path, monkeypatch) -> None:
    h, ws = _asking_agent(tmp_path, monkeypatch)
    steps = [("read", {"path": "src/core.py"}), ASKS, "No debería llegar aquí."]
    payloads: list[dict[str, Any]] = []
    monkeypatch.setattr(httpx, "AsyncClient", scripted_client(steps, payloads))
    sess = h.sessions.create_session("x", str(ws))
    events = [ev async for ev in h.run_turn(sess.id, CHANGE, MODEL)]

    assert len(payloads) == 2 and events[-1]["type"] == "done"
    assert not [e for e in events if e["type"] in ("info", "error")]  # no notice of the gate
    states = [e for e in events if e["type"] == "strict_state"]
    assert states[0]["awaiting_user"] is None and states[-1]["awaiting_user"] == "¿Qué prefieres?"
    assert h.strict_state(sess.id).awaiting_user == "¿Qué prefieres?"
    assert h.sessions.get_session(sess.id).messages[-1]["content"] == ASKS  # nothing added: it asked
    summary = HeadlessSummary()
    for ev in events:
        summary.add(ev)
    assert summary.to_dict(0.0)["strict"]["awaiting_user"] == "¿Qué prefieres?"
    assert summary.to_dict(0.0)["answer"] == ASKS
    assert [r["ask_user"] for r in audit(ws) if "ask_user" in r] == [{"question": "¿Qué prefieres?", "implicit": True}]

    # The person answers as she would (no `/cambio`): the configured «auto» takes it as the change it waited for.
    steps2 = [
        PLAN,
        ("write", {"path": "src/core.py", "content": "def run():\n    return 2\n"}),
        ("run_verification", {}),
        ("complete_registration", {"note_ids": []}),
        "Hecho: `run` devuelve 2.",
    ]
    monkeypatch.setattr(httpx, "AsyncClient", scripted_client(steps2, []))
    events = [ev async for ev in h.run_turn(sess.id, "La primera", MODEL)]
    states = [e for e in events if e["type"] == "strict_state"]
    assert states[0]["request_kind"] == "change" and states[0]["awaiting_user"] is None
    assert states[-1]["phase"] == "done" and h.strict_state(sess.id).awaiting_user is None
    assert (ws / "src" / "core.py").read_text(encoding="utf-8") == "def run():\n    return 2\n"


class _ForcedChange(HarnessExtension):
    """A product that makes every turn a change (the turn right after approving, or «Hay que arreglar algo»)."""

    def turn_mode(self, session, workspace, user_text):
        return "cambio"


@pytest.mark.anyio
async def test_a_forced_change_that_only_explains_and_asks_ends_without_building(tmp_path: Path, monkeypatch) -> None:
    """eval3: «Explícame…, no toques nada todavía» in a turn forced to change: the gate insisted until it built."""
    h, ws = _asking_agent(tmp_path, monkeypatch)
    h.extensions = [_ForcedChange()]
    answer = "Haría esto: guardar los datos en tu carpeta de documentos y avisarte al terminar. ¿Te parece bien así?"
    steps = [answer, PLAN, ("write", {"path": "src/core.py", "content": "x"})]
    payloads: list[dict[str, Any]] = []
    monkeypatch.setattr(httpx, "AsyncClient", scripted_client(steps, payloads))
    sess = h.sessions.create_session("x", str(ws))
    events = [ev async for ev in h.run_turn(sess.id, "Antes de cambiar nada, explícame qué harías; no toques nada todavía", MODEL)]
    assert len(payloads) == 1 and not [e for e in events if e["type"] == "info"]
    assert "ask_user" in tools_of(payloads[0])
    assert h.strict_state(sess.id).awaiting_user == "¿Te parece bien así?"
    assert (ws / "src" / "core.py").read_text(encoding="utf-8") == "def run():\n    return 1\n"


@pytest.mark.anyio
async def test_without_the_setting_the_agent_loop_is_as_before(tmp_path: Path, monkeypatch) -> None:
    h, ws = _agent(tmp_path, monkeypatch, engine=False)
    payloads: list[dict[str, Any]] = []
    monkeypatch.setattr(httpx, "AsyncClient", scripted_client([ASKS], payloads))
    sess = h.sessions.create_session("x", str(ws))
    events = [ev async for ev in h.run_turn(sess.id, CHANGE, MODEL)]
    steers = [e["message"] for e in events if e["type"] == "info"]
    assert len(steers) == 5 and len(payloads) == 6
    assert all("awaiting_user" not in e for e in events if e["type"] == "strict_state")
    assert not [r for r in audit(ws) if r["toolName"] == "ask_user"]
