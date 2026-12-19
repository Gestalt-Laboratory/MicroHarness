"""Compacting a conversation holds it as a turn does (`AgentHarness.compact_session`): never while a turn or another
compaction runs (`SessionBusy`, 409 over HTTP), a turn that arrives meanwhile waits for it and then starts with the
compacted conversation (at most `COMPACT_WAIT_S`, «stop» stops the wait, one turn waits at a time), «stop» stops it, the
hold is always released, `before` sees the messages just before they are replaced, the summary's model reads the
extensions' facts after the conversation (`compaction_facts`), and only the messages are replaced (a title or model
chosen meanwhile stays, a conversation deleted meanwhile isn't brought back)."""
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
from micro_harness import engine as engine_module
from micro_harness.engine import (
    COMPACTING_BEFORE_TURN,
    COMPACT_WAIT_S,
    COMPACTION_FACTS_HEADER,
    COMPACTION_IN_PROGRESS,
    COMPACTION_STOPPED,
    COMPACTION_WAIT,
    SESSION_BUSY,
    STOPPED_BY_USER,
    TURN_IN_PROGRESS,
    CompactionStopped,
    SessionBusy,
)
from micro_harness.extensions import HarnessExtension
from micro_harness.router import create_agent_router
from micro_harness.sessions import AgentSession, stamp_message

from test_engine_turns import MODEL, blocking_client, drain, make
from test_nda_integration_fixes import scripted_client

HISTORY = [("user", "Quiero ordenar mi Excel"), ("assistant", "¿Qué columnas tiene?"), ("user", "Fecha e importe")]
SUMMARY = "La persona quiere ordenar un Excel con fecha e importe."


def with_history(h: AgentHarness, ws: Path) -> AgentSession:
    sess = h.sessions.create_session("x", str(ws))
    sess.messages = [stamp_message({"role": role, "content": text}) for role, text in HISTORY]
    return h.sessions.save_session(sess)


def contents(h: AgentHarness, session_id: str) -> list[str]:
    return [str(m.get("content")) for m in h.sessions.get_session(session_id).messages]


def compaction_client(
    summary: str = SUMMARY,
    *,
    status: int = 200,
    seen: Optional[list[dict[str, Any]]] = None,
    entered: Optional[asyncio.Event] = None,
    release: Optional[asyncio.Event] = None,
):
    """A model for `complete_text` (one non-streaming POST) that may wait until `release` is set."""

    class FakeResponse:
        status_code = status

        def raise_for_status(self) -> None:
            if status >= 400:
                request = httpx.Request("POST", "http://127.0.0.1:9/v1/chat/completions")
                raise httpx.HTTPStatusError("fallo del modelo", request=request, response=httpx.Response(status, request=request))

        def json(self) -> dict[str, Any]:
            return {"choices": [{"message": {"content": summary}}]}

    class FakeClient:
        def __init__(self, *a, **k) -> None:
            pass

        async def __aenter__(self):
            return self

        async def __aexit__(self, *a):
            return False

        async def post(self, url, json=None, headers=None):
            if seen is not None:
                seen.append(json or {})
            if entered is not None:
                entered.set()
            if release is not None:
                await release.wait()
            return FakeResponse()

    return FakeClient


def compacted(h: AgentHarness, session_id: str) -> bool:
    return contents(h, session_id) == [f"## Resumen de sesión compactada\n\n{SUMMARY}"]


# --------------------------------------------------------------------------- never next to a turn


@pytest.mark.anyio
async def test_compacting_while_a_turn_runs_raises_session_busy_and_changes_nothing(tmp_path: Path, monkeypatch) -> None:
    h, ws = make(tmp_path)
    sess = with_history(h, ws)
    entered, release = asyncio.Event(), asyncio.Event()
    monkeypatch.setattr(httpx, "AsyncClient", blocking_client(entered, release))
    turn = asyncio.ensure_future(drain(h.run_turn(sess.id, "Y ordénalo por fecha", MODEL)))
    await asyncio.wait_for(entered.wait(), 5)
    during = contents(h, sess.id)
    called: list[Any] = []

    with pytest.raises(SessionBusy) as busy:
        await h.compact_session(sess.id, MODEL, before=called.append)
    assert str(busy.value) == SESSION_BUSY and isinstance(busy.value, RuntimeError)
    assert called == [] and contents(h, sess.id) == during
    assert h.is_running(sess.id)  # the refused compaction didn't release the turn's hold

    release.set()
    assert (await asyncio.wait_for(turn, 5))[-1]["type"] == "done"
    assert not h.is_running(sess.id)
    # Free again: now it compacts.
    monkeypatch.setattr(httpx, "AsyncClient", compaction_client())
    await h.compact_session(sess.id, MODEL)
    assert compacted(h, sess.id) and not h.is_running(sess.id)


def turn_and_compaction_client(
    *,
    entered: Optional[asyncio.Event] = None,
    release: Optional[asyncio.Event] = None,
    status: int = 200,
    turns: Optional[list[dict[str, Any]]] = None,
):
    """The compaction's model (`compaction_client`, which may wait for `release`) and a turn's (one streamed answer,
    «Sigo aquí.», recording each request in `turns`) at once: a turn waiting for a compaction runs right after it."""
    compaction = compaction_client(entered=entered, release=release, status=status)
    streamed = scripted_client(["Sigo aquí."], turns if turns is not None else [])

    class Client(compaction):  # type: ignore[misc, valid-type]
        def stream(self, method, url, **kwargs):
            return streamed().stream(method, url, **kwargs)

    return Client


async def compaction_started(h: AgentHarness, session_id: str, entered: asyncio.Event, **kw: Any) -> asyncio.Future:
    task = asyncio.ensure_future(h.compact_session(session_id, MODEL, **kw))
    await asyncio.wait_for(entered.wait(), 5)
    return task


async def first_event(agen) -> dict[str, Any]:
    return await asyncio.wait_for(agen.__anext__(), 5)


@pytest.mark.anyio
async def test_a_turn_during_a_compaction_waits_and_starts_with_the_compacted_conversation(
    tmp_path: Path, monkeypatch
) -> None:
    h, ws = make(tmp_path)
    sess = with_history(h, ws)
    other = with_history(h, ws)
    entered, release = asyncio.Event(), asyncio.Event()
    turns: list[dict[str, Any]] = []
    monkeypatch.setattr(httpx, "AsyncClient", turn_and_compaction_client(entered=entered, release=release, turns=turns))
    task = await compaction_started(h, sess.id, entered)
    assert h.is_running(sess.id) and not h.is_running(other.id)

    # The turn says it waits, and waits: nothing of it reaches the history or the model meanwhile.
    agen = h.run_turn(sess.id, "¿Sigues?", MODEL)
    assert await first_event(agen) == {"type": "compaction_wait", "message": COMPACTION_WAIT}
    assert "resumen" in COMPACTION_WAIT and COMPACTION_WAIT != COMPACTION_IN_PROGRESS
    waiting = asyncio.ensure_future(drain(agen))
    await asyncio.sleep(0.05)
    assert not waiting.done() and turns == [] and contents(h, sess.id) == [text for _, text in HISTORY]
    # Two turns at once are still refused, at once and as before; a second compaction too.
    assert await drain(h.run_turn(sess.id, "¿Y ahora?", MODEL)) == [{"type": "error", "error": TURN_IN_PROGRESS}]
    with pytest.raises(SessionBusy):
        await h.compact_session(sess.id, MODEL)
    assert contents(h, sess.id) == [text for _, text in HISTORY]

    # The compaction ends: the turn starts with the compacted conversation, and holds the session until it ends.
    release.set()
    saved = await asyncio.wait_for(task, 5)
    assert saved.id == sess.id
    events = await asyncio.wait_for(waiting, 5)
    assert events[-1]["type"] == "done" and not any(e["type"] == "error" for e in events)
    assert len(turns) == 1
    sent = [m.get("content") for m in turns[0]["json"]["messages"] if m.get("role") != "system"]
    assert sent == [f"## Resumen de sesión compactada\n\n{SUMMARY}", "¿Sigues?"]
    assert contents(h, sess.id) == [f"## Resumen de sesión compactada\n\n{SUMMARY}", "¿Sigues?", "Sigo aquí."]
    assert not h.is_running(sess.id) and h._waiters == {}
    assert contents(h, other.id) == [text for _, text in HISTORY]  # another conversation is unaffected


@pytest.mark.anyio
async def test_the_session_passes_from_the_compaction_to_the_waiting_turn(tmp_path: Path, monkeypatch) -> None:
    """Nothing takes the conversation between the compaction's end and the waiting turn's start."""
    h, ws = make(tmp_path)
    sess = with_history(h, ws)
    entered, release = asyncio.Event(), asyncio.Event()
    monkeypatch.setattr(httpx, "AsyncClient", turn_and_compaction_client(entered=entered, release=release))
    task = await compaction_started(h, sess.id, entered)
    agen = h.run_turn(sess.id, "¿Sigues?", MODEL)
    assert (await first_event(agen))["type"] == "compaction_wait"
    waiting = asyncio.ensure_future(agen.__anext__())
    await asyncio.sleep(0.05)

    release.set()
    await asyncio.wait_for(task, 5)
    # The compaction is over and the turn hasn't run yet: the session is still held, for it.
    assert h.is_running(sess.id)
    assert await drain(h.run_turn(sess.id, "otro", MODEL)) == [{"type": "error", "error": TURN_IN_PROGRESS}]
    with pytest.raises(SessionBusy):
        await h.compact_session(sess.id, MODEL)
    assert (await asyncio.wait_for(waiting, 5))["type"] != "error"
    rest = await asyncio.wait_for(drain(agen), 5)
    assert rest[-1]["type"] == "done" and not h.is_running(sess.id)


@pytest.mark.anyio
async def test_a_compaction_that_ends_in_another_thread_wakes_the_waiting_turn(tmp_path: Path, monkeypatch) -> None:
    h, ws = make(tmp_path)
    sess = with_history(h, ws)
    monkeypatch.setattr(httpx, "AsyncClient", turn_and_compaction_client())
    assert h._claim_turn(sess.id, compaction=True)  # a compaction holds it (run by another thread or event loop)
    waiting = asyncio.ensure_future(drain(h.run_turn(sess.id, "¿Sigues?", MODEL)))
    await asyncio.sleep(0.05)
    assert not waiting.done() and sess.id in h._waiters
    await asyncio.to_thread(h._release_turn, sess.id)
    events = await asyncio.wait_for(waiting, 5)
    assert events[0]["type"] == "compaction_wait" and events[-1]["type"] == "done"
    assert not h.is_running(sess.id) and h._waiters == {}


@pytest.mark.anyio
async def test_a_turn_waits_for_a_compaction_that_fails_and_starts_with_the_conversation_as_it_was(
    tmp_path: Path, monkeypatch
) -> None:
    h, ws = make(tmp_path)
    sess = with_history(h, ws)
    entered, release = asyncio.Event(), asyncio.Event()
    turns: list[dict[str, Any]] = []
    monkeypatch.setattr(
        httpx, "AsyncClient", turn_and_compaction_client(entered=entered, release=release, status=500, turns=turns)
    )
    task = await compaction_started(h, sess.id, entered)
    waiting = asyncio.ensure_future(drain(h.run_turn(sess.id, "¿Sigues?", MODEL)))
    await asyncio.sleep(0.05)
    release.set()
    with pytest.raises(httpx.HTTPStatusError):
        await asyncio.wait_for(task, 5)
    events = await asyncio.wait_for(waiting, 5)
    assert events[0]["type"] == "compaction_wait" and events[-1]["type"] == "done"
    assert contents(h, sess.id) == [*(text for _, text in HISTORY), "¿Sigues?", "Sigo aquí."]
    assert not h.is_running(sess.id)


@pytest.mark.anyio
async def test_past_the_wait_the_turn_is_refused_as_before(tmp_path: Path, monkeypatch) -> None:
    h, ws = make(tmp_path)
    sess = with_history(h, ws)
    monkeypatch.setattr(engine_module, "COMPACT_WAIT_S", 0.1)
    assert COMPACT_WAIT_S == 300.0  # the setting itself
    entered, release = asyncio.Event(), asyncio.Event()
    turns: list[dict[str, Any]] = []
    monkeypatch.setattr(httpx, "AsyncClient", turn_and_compaction_client(entered=entered, release=release, turns=turns))
    task = await compaction_started(h, sess.id, entered)

    events = await asyncio.wait_for(drain(h.run_turn(sess.id, "¿Sigues?", MODEL)), 5)
    assert events == [
        {"type": "compaction_wait", "message": COMPACTION_WAIT},
        {"type": "error", "error": COMPACTION_IN_PROGRESS},
    ]
    assert contents(h, sess.id) == [text for _, text in HISTORY] and turns == []
    # The compaction still holds the conversation, and finishes as usual.
    assert h.is_running(sess.id) and h._waiters == {}
    release.set()
    await asyncio.wait_for(task, 5)
    assert compacted(h, sess.id) and not h.is_running(sess.id)
    # Another turn that arrives during another compaction waits again.
    entered.clear()
    release.clear()
    task = await compaction_started(h, sess.id, entered)
    monkeypatch.setattr(engine_module, "COMPACT_WAIT_S", 5.0)
    waiting = asyncio.ensure_future(drain(h.run_turn(sess.id, "¿Sigues?", MODEL)))
    await asyncio.sleep(0.05)
    release.set()
    await asyncio.wait_for(task, 5)
    assert (await asyncio.wait_for(waiting, 5))[-1]["type"] == "done"


@pytest.mark.anyio
async def test_stop_during_the_wait_stops_the_turn_and_the_compaction_goes_on(tmp_path: Path, monkeypatch) -> None:
    h, ws = make(tmp_path)
    sess = with_history(h, ws)
    entered, release = asyncio.Event(), asyncio.Event()
    turns: list[dict[str, Any]] = []
    monkeypatch.setattr(httpx, "AsyncClient", turn_and_compaction_client(entered=entered, release=release, turns=turns))
    task = await compaction_started(h, sess.id, entered)
    waiting = asyncio.ensure_future(drain(h.run_turn(sess.id, "¿Sigues?", MODEL)))
    await asyncio.sleep(0.05)

    assert h.abort(sess.id) is True
    events = await asyncio.wait_for(waiting, 5)
    assert events == [{"type": "compaction_wait", "message": COMPACTION_WAIT}, {"type": "error", "error": STOPPED_BY_USER}]
    assert not task.done() and h.is_running(sess.id) and h._waiters == {}
    # The compaction wasn't stopped: it ends as usual, without the message that was stopped.
    release.set()
    await asyncio.wait_for(task, 5)
    assert compacted(h, sess.id) and turns == [] and not h.is_running(sess.id)

    # With no turn waiting, «stop» stops the compaction itself, as before.
    entered.clear()
    release.clear()
    with_history(h, ws)
    task = await compaction_started(h, sess.id, entered)
    assert h.abort(sess.id) is True
    with pytest.raises(CompactionStopped):
        await asyncio.wait_for(task, 5)
    assert not h.is_running(sess.id)


@pytest.mark.anyio
async def test_stop_right_after_the_compaction_ends_stops_the_turn_before_it_starts(tmp_path: Path, monkeypatch) -> None:
    h, ws = make(tmp_path)
    sess = with_history(h, ws)
    entered, release = asyncio.Event(), asyncio.Event()
    turns: list[dict[str, Any]] = []
    monkeypatch.setattr(httpx, "AsyncClient", turn_and_compaction_client(entered=entered, release=release, turns=turns))
    task = await compaction_started(h, sess.id, entered)
    agen = h.run_turn(sess.id, "¿Sigues?", MODEL)
    assert (await first_event(agen))["type"] == "compaction_wait"
    waiting = asyncio.ensure_future(drain(agen))
    await asyncio.sleep(0.05)
    # The compaction ends and hands the conversation over, but the stop arrives before the turn wakes up.
    h._release_turn(sess.id)
    assert h.is_running(sess.id) and h._waiters[sess.id].handed
    assert h.abort(sess.id) is True
    events = await asyncio.wait_for(waiting, 5)
    assert events == [{"type": "error", "error": STOPPED_BY_USER}]
    assert not h.is_running(sess.id) and turns == []
    release.set()
    await asyncio.wait_for(task, 5)  # its own release finds nothing to release
    assert not h.is_running(sess.id)


@pytest.mark.anyio
@pytest.mark.parametrize("how", ["closed", "cancelled"])
async def test_a_waiting_turn_that_goes_away_leaves_nothing_held(tmp_path: Path, monkeypatch, how: str) -> None:
    h, ws = make(tmp_path)
    sess = with_history(h, ws)
    entered, release = asyncio.Event(), asyncio.Event()
    turns: list[dict[str, Any]] = []
    monkeypatch.setattr(httpx, "AsyncClient", turn_and_compaction_client(entered=entered, release=release, turns=turns))
    task = await compaction_started(h, sess.id, entered)
    agen = h.run_turn(sess.id, "¿Sigues?", MODEL)
    assert (await first_event(agen))["type"] == "compaction_wait"
    if how == "closed":
        await agen.aclose()  # the client stopped reading
    else:
        waiting = asyncio.ensure_future(agen.__anext__())
        await asyncio.sleep(0.05)
        waiting.cancel()  # the task running it was cancelled (the client went away)
        with pytest.raises(asyncio.CancelledError):
            await waiting
    assert h._waiters == {} and h.is_running(sess.id)  # the compaction still holds it
    release.set()
    await asyncio.wait_for(task, 5)
    assert compacted(h, sess.id) and not h.is_running(sess.id) and turns == []
    # And a turn after it runs as usual.
    assert (await drain(h.run_turn(sess.id, "¿Sigues?", MODEL)))[-1]["type"] == "done"


@pytest.mark.anyio
async def test_a_waiting_turn_is_refused_over_http_after_a_stop(tmp_path: Path, monkeypatch) -> None:
    """The route streams the wait as one more event, and «stop» answers it."""
    h, ws = make(tmp_path)
    sess = with_history(h, ws)
    entered, release = asyncio.Event(), asyncio.Event()
    monkeypatch.setattr(httpx, "AsyncClient", turn_and_compaction_client(entered=entered, release=release))
    task = await compaction_started(h, sess.id, entered)
    app = FastAPI()
    app.include_router(create_agent_router(h, lambda: MODEL), prefix="/api/agent")
    transport = httpx.ASGITransport(app=app)
    monkeypatch.undo()  # the test's own client talks to the app
    async with httpx.AsyncClient(transport=transport, base_url="http://127.0.0.1") as client:
        # The transport hands the response over once it is complete: the turn runs in its own task.
        run = asyncio.ensure_future(client.post(f"/api/agent/sessions/{sess.id}/run", json={"message": "¿Sigues?"}))
        for _ in range(500):
            if sess.id in h._waiters:
                break
            await asyncio.sleep(0.01)
        assert sess.id in h._waiters and not run.done()
        assert (await client.post(f"/api/agent/sessions/{sess.id}/abort")).json() == {"aborted": True}
        r = await asyncio.wait_for(run, 5)
    lines = [x.removeprefix("data: ") for x in r.text.splitlines() if x.startswith("data: ")]
    assert lines == [
        json.dumps({"type": "compaction_wait", "message": COMPACTION_WAIT}, ensure_ascii=False),
        json.dumps({"type": "error", "error": STOPPED_BY_USER}, ensure_ascii=False),
        "[DONE]",
    ]
    release.set()
    await asyncio.wait_for(task, 5)
    assert compacted(h, sess.id) and not h.is_running(sess.id)


# --------------------------------------------------------------------------- stop


@pytest.mark.anyio
async def test_stop_stops_a_compaction_and_changes_nothing(tmp_path: Path, monkeypatch) -> None:
    h, ws = make(tmp_path)
    sess = with_history(h, ws)
    assert h.abort(sess.id) is False  # nothing running
    entered, release = asyncio.Event(), asyncio.Event()
    monkeypatch.setattr(httpx, "AsyncClient", compaction_client(entered=entered, release=release))
    called: list[Any] = []
    task = asyncio.ensure_future(h.compact_session(sess.id, MODEL, before=called.append))
    await asyncio.wait_for(entered.wait(), 5)

    assert h.abort(sess.id) is True  # the summary's request is cancelled: `release` is never set
    with pytest.raises(CompactionStopped) as stopped:
        await asyncio.wait_for(task, 5)
    assert str(stopped.value) == COMPACTION_STOPPED and isinstance(stopped.value, RuntimeError)
    assert called == [] and contents(h, sess.id) == [t for _, t in HISTORY] and not h.is_running(sess.id)
    assert h.abort(sess.id) is False  # nothing left to stop

    # A later compaction isn't stopped by that one's «stop».
    monkeypatch.setattr(httpx, "AsyncClient", compaction_client())
    await h.compact_session(sess.id, MODEL)
    assert compacted(h, sess.id)


def test_the_route_answers_a_stopped_compaction_with_its_reason(tmp_path: Path, monkeypatch) -> None:
    h, ws = make(tmp_path)
    sess = with_history(h, ws)
    app = FastAPI()
    app.include_router(create_agent_router(h, lambda: MODEL), prefix="/api/agent")
    c = TestClient(app)

    async def stopped(session_id: str, endpoint_info: EndpointInfo, **kw: Any) -> AgentSession:
        raise CompactionStopped(COMPACTION_STOPPED)

    monkeypatch.setattr(h, "compact_session", stopped)
    r = c.post(f"/api/agent/sessions/{sess.id}/compact")
    assert r.status_code == 400 and r.json()["detail"] == COMPACTION_STOPPED


# --------------------------------------------------------------------------- only the messages are replaced


@pytest.mark.anyio
async def test_a_title_or_model_chosen_meanwhile_stays(tmp_path: Path, monkeypatch) -> None:
    h, ws = make(tmp_path)
    sess = with_history(h, ws)
    entered, release = asyncio.Event(), asyncio.Event()
    monkeypatch.setattr(httpx, "AsyncClient", compaction_client(entered=entered, release=release))
    task = asyncio.ensure_future(h.compact_session(sess.id, MODEL))
    await asyncio.wait_for(entered.wait(), 5)
    h.sessions.set_chosen_model(sess.id, "otro-modelo")
    h.sessions.rename_session(sess.id, "Título nuevo")
    release.set()
    saved = await asyncio.wait_for(task, 5)
    after = h.sessions.get_session(sess.id)
    assert compacted(h, sess.id) and after.chosen_model == "otro-modelo" and after.title == "Título nuevo"
    assert saved.chosen_model == "otro-modelo" and saved.title == "Título nuevo"


@pytest.mark.anyio
async def test_a_conversation_deleted_meanwhile_is_not_brought_back(tmp_path: Path, monkeypatch) -> None:
    h, ws = make(tmp_path)
    sess = with_history(h, ws)
    entered, release = asyncio.Event(), asyncio.Event()
    monkeypatch.setattr(httpx, "AsyncClient", compaction_client(entered=entered, release=release))
    task = asyncio.ensure_future(h.compact_session(sess.id, MODEL))
    await asyncio.wait_for(entered.wait(), 5)
    assert h.sessions.delete_session(sess.id)
    release.set()
    with pytest.raises(ValueError):
        await asyncio.wait_for(task, 5)
    assert h.sessions.get_session(sess.id) is None and not h.is_running(sess.id)
    assert sess.id not in {s.id for s in h.sessions.list_sessions()}


# --------------------------------------------------------------------------- before


@pytest.mark.anyio
@pytest.mark.parametrize("kind", ["sync", "async"])
async def test_before_gets_a_copy_of_the_messages_just_before_they_are_replaced(tmp_path: Path, monkeypatch, kind: str) -> None:
    h, ws = make(tmp_path)
    sess = with_history(h, ws)
    original = h.sessions.get_session(sess.id).messages
    seen: list[dict[str, Any]] = []
    monkeypatch.setattr(httpx, "AsyncClient", compaction_client(seen=seen))
    got: list[list[dict[str, Any]]] = []

    def check(messages: list[dict[str, Any]]) -> None:
        assert h.is_running(sess.id)  # still held
        assert len(seen) == 1  # the summary is ready
        assert contents(h, sess.id) == [text for _, text in HISTORY]  # not replaced yet
        got.append(messages)
        messages.append({"role": "user", "content": "añadido a la copia"})  # a copy: the session doesn't see it

    async def check_async(messages: list[dict[str, Any]]) -> None:
        await asyncio.sleep(0)
        check(messages)

    await h.compact_session(sess.id, MODEL, before=check if kind == "sync" else check_async)
    assert len(got) == 1 and got[0][: len(original)] == original
    assert compacted(h, sess.id) and not h.is_running(sess.id)


@pytest.mark.anyio
@pytest.mark.parametrize("kind", ["sync", "async"])
async def test_a_failing_before_changes_nothing_and_releases_the_session(tmp_path: Path, monkeypatch, kind: str) -> None:
    h, ws = make(tmp_path)
    sess = with_history(h, ws)
    original = h.sessions.get_session(sess.id).messages
    monkeypatch.setattr(httpx, "AsyncClient", compaction_client())

    def fails(messages: list[dict[str, Any]]) -> None:
        raise OSError("disco lleno")

    async def fails_async(messages: list[dict[str, Any]]) -> None:
        raise OSError("disco lleno")

    with pytest.raises(OSError, match="disco lleno"):
        await h.compact_session(sess.id, MODEL, before=fails if kind == "sync" else fails_async)
    assert h.sessions.get_session(sess.id).messages == original and not h.is_running(sess.id)
    await h.compact_session(sess.id, MODEL, before=lambda messages: None)
    assert compacted(h, sess.id)


# --------------------------------------------------------------------------- the product's facts


class _Facts(HarnessExtension):
    """A product that knows what the conversation doesn't say: the version accepted in its own panel."""

    def __init__(self, facts: str) -> None:
        self.facts = facts
        self.asked: list[tuple[str, Path]] = []

    def compaction_facts(self, session: AgentSession, workspace: Path) -> str:
        self.asked.append((session.id, workspace))
        return self.facts


@pytest.mark.anyio
async def test_the_summary_reads_the_products_facts_after_the_conversation(tmp_path: Path, monkeypatch) -> None:
    """Review of iteration 4: the Asesor's compaction right after accepting a version only had the conversation, whose
    last message explained the test; the summary could say «en prueba» or number the versions its own way."""
    facts = "Versiones de la herramienta: aceptadas por la persona: v1 (19 dic); ninguna en prueba."
    ext = _Facts(f"  {facts}\n")
    h, ws = make(tmp_path, extensions=(ext, _Facts(""), _Facts("Ajustes pendientes: ninguno.")))
    sess = with_history(h, ws)
    seen: list[dict[str, Any]] = []
    monkeypatch.setattr(httpx, "AsyncClient", compaction_client(seen=seen))

    await h.compact_session(sess.id, MODEL)
    assert compacted(h, sess.id) and ext.asked == [(sess.id, ws)]
    read = seen[0]["messages"][1]["content"]
    conversation = "\n\n".join(f"[{role.upper()}]\n{text}" for role, text in HISTORY)
    assert read == f"{conversation}\n\n{COMPACTION_FACTS_HEADER}\n{facts}\n\nAjustes pendientes: ninguno."


@pytest.mark.anyio
async def test_without_facts_the_summary_reads_only_the_conversation(tmp_path: Path, monkeypatch) -> None:
    h, ws = make(tmp_path, extensions=(_Facts("   "),))
    sess = with_history(h, ws)
    seen: list[dict[str, Any]] = []
    monkeypatch.setattr(httpx, "AsyncClient", compaction_client(seen=seen))
    await h.compact_session(sess.id, MODEL)
    assert seen[0]["messages"][1]["content"] == "\n\n".join(f"[{role.upper()}]\n{text}" for role, text in HISTORY)
    assert COMPACTION_FACTS_HEADER not in seen[0]["messages"][1]["content"]


@pytest.mark.anyio
async def test_facts_that_fail_change_nothing_and_release_the_session(tmp_path: Path, monkeypatch) -> None:
    class Broken(HarnessExtension):
        def compaction_facts(self, session: AgentSession, workspace: Path) -> str:
            raise OSError("ficha ilegible")

    h, ws = make(tmp_path, extensions=(Broken(),))
    sess = with_history(h, ws)
    seen: list[dict[str, Any]] = []
    monkeypatch.setattr(httpx, "AsyncClient", compaction_client(seen=seen))
    with pytest.raises(OSError, match="ficha ilegible"):
        await h.compact_session(sess.id, MODEL)
    assert seen == [] and contents(h, sess.id) == [t for _, t in HISTORY] and not h.is_running(sess.id)


# --------------------------------------------------------------------------- the hold is always released


@pytest.mark.anyio
async def test_the_hold_is_released_however_the_compaction_ends(tmp_path: Path, monkeypatch) -> None:
    h, ws = make(tmp_path)
    sess = with_history(h, ws)
    called: list[Any] = []

    # The model fails, or answers nothing: `before` isn't called, nothing changes.
    for client, error in ((compaction_client(status=500), httpx.HTTPStatusError), (compaction_client("  "), RuntimeError)):
        monkeypatch.setattr(httpx, "AsyncClient", client)
        with pytest.raises(error):
            await h.compact_session(sess.id, MODEL, before=called.append)
        assert not h.is_running(sess.id) and called == [] and contents(h, sess.id) == [t for _, t in HISTORY]

    # No model, or no such conversation.
    with pytest.raises(RuntimeError, match="Sin modelo"):
        await h.compact_session(sess.id, EndpointInfo(base_url="", ready=False, reason="Sin modelo."))
    assert not h.is_running(sess.id)
    with pytest.raises(ValueError):
        await h.compact_session("no-existe", MODEL)
    assert not h.is_running("no-existe")

    # Cancelled while the model writes the summary (the client went away).
    entered, release = asyncio.Event(), asyncio.Event()
    monkeypatch.setattr(httpx, "AsyncClient", compaction_client(entered=entered, release=release))
    task = asyncio.ensure_future(h.compact_session(sess.id, MODEL, before=called.append))
    await asyncio.wait_for(entered.wait(), 5)
    assert h.is_running(sess.id)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert not h.is_running(sess.id) and called == [] and contents(h, sess.id) == [t for _, t in HISTORY]

    # And after a compaction that worked.
    monkeypatch.setattr(httpx, "AsyncClient", compaction_client())
    await h.compact_session(sess.id, MODEL)
    assert compacted(h, sess.id) and not h.is_running(sess.id)


@pytest.mark.anyio
async def test_an_empty_conversation_is_left_as_is(tmp_path: Path) -> None:
    h, ws = make(tmp_path)
    sess = h.sessions.create_session("x", str(ws))
    called: list[Any] = []
    assert (await h.compact_session(sess.id, MODEL, before=called.append)).messages == []
    assert called == [] and not h.is_running(sess.id)


# --------------------------------------------------------------------------- over HTTP


def test_the_route_answers_409_while_the_conversation_is_busy(tmp_path: Path, monkeypatch) -> None:
    h, ws = make(tmp_path)
    sess = with_history(h, ws)
    app = FastAPI()
    app.include_router(create_agent_router(h, lambda: MODEL), prefix="/api/agent")
    c = TestClient(app)
    monkeypatch.setattr(httpx, "AsyncClient", compaction_client())

    assert h._claim_turn(sess.id)  # a turn is running
    r = c.post(f"/api/agent/sessions/{sess.id}/compact")
    assert r.status_code == 409 and r.json()["detail"] == SESSION_BUSY
    assert contents(h, sess.id) == [text for _, text in HISTORY]
    h._release_turn(sess.id)

    r = c.post(f"/api/agent/sessions/{sess.id}/compact")
    assert r.status_code == 200 and compacted(h, sess.id) and not h.is_running(sess.id)
    assert c.post("/api/agent/sessions/no-existe/compact").status_code == 404


class _Long(HarnessExtension):
    """Asks to compact before the turn, keeping the conversation it is given; or fails while saving it."""

    def __init__(self, fail: bool = False) -> None:
        self.kept: list[list[dict[str, Any]]] = []
        self.fail = fail

    def compact_before_turn(self, session: AgentSession, workspace: Path):
        def keep(messages: list[dict[str, Any]]) -> None:
            if self.fail:
                raise OSError("disco lleno")
            self.kept.append(messages)

        return keep


@pytest.mark.anyio
async def test_an_extension_compacts_before_the_turn_adds_its_message(tmp_path: Path, monkeypatch) -> None:
    # eval6: a long construction filled the context (131499/128000) and every message was cut without progress.
    ext = _Long()
    h, ws = make(tmp_path, extensions=(ext,))
    sess = with_history(h, ws)
    turns: list[dict[str, Any]] = []
    monkeypatch.setattr(httpx, "AsyncClient", turn_and_compaction_client(turns=turns))
    events = await drain(h.run_turn(sess.id, "¿Sigues?", MODEL))
    assert events[0] == {"type": "compaction_wait", "message": COMPACTING_BEFORE_TURN} and events[-1]["type"] == "done"
    assert [m["content"] for m in ext.kept[0]] == [text for _, text in HISTORY]
    sent = [m.get("content") for m in turns[0]["json"]["messages"] if m.get("role") != "system"]
    assert sent == [f"## Resumen de sesión compactada\n\n{SUMMARY}", "¿Sigues?"]
    assert not h.is_running(sess.id)


@pytest.mark.anyio
async def test_a_failed_compaction_before_the_turn_leaves_the_conversation_and_the_turn_goes_on(
    tmp_path: Path, monkeypatch
) -> None:
    h, ws = make(tmp_path, extensions=(_Long(fail=True),))
    sess = with_history(h, ws)
    turns: list[dict[str, Any]] = []
    monkeypatch.setattr(httpx, "AsyncClient", turn_and_compaction_client(turns=turns))
    events = await drain(h.run_turn(sess.id, "¿Sigues?", MODEL))
    assert events[-1]["type"] == "done"
    sent = [m.get("content") for m in turns[0]["json"]["messages"] if m.get("role") != "system"]
    assert sent == [text for _, text in HISTORY] + ["¿Sigues?"]
    assert not h.is_running(sess.id)


@pytest.mark.anyio
async def test_without_an_extension_that_asks_nothing_is_compacted_before_the_turn(tmp_path: Path, monkeypatch) -> None:
    h, ws = make(tmp_path)
    sess = with_history(h, ws)
    turns: list[dict[str, Any]] = []
    monkeypatch.setattr(httpx, "AsyncClient", turn_and_compaction_client(turns=turns))
    events = await drain(h.run_turn(sess.id, "¿Sigues?", MODEL))
    assert all(e.get("message") != COMPACTING_BEFORE_TURN for e in events)
    assert len(turns) == 1
