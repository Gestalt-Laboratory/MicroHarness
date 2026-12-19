"""Compacting a conversation holds it as a turn does (`AgentHarness.compact_session`): never while a turn or another
compaction runs (`SessionBusy`, 409 over HTTP), no turn starts meanwhile (with its own reason), «stop» stops it, the
hold is always released, `before` sees the messages just before they are replaced, and only the messages are replaced
(a title or model chosen meanwhile stays, a conversation deleted meanwhile isn't brought back)."""
from __future__ import annotations

import asyncio
from pathlib import Path
from typing import Any, Optional

import httpx
import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from micro_harness import AgentHarness, EndpointInfo
from micro_harness.engine import (
    COMPACTION_IN_PROGRESS,
    COMPACTION_STOPPED,
    SESSION_BUSY,
    TURN_IN_PROGRESS,
    CompactionStopped,
    SessionBusy,
)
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


@pytest.mark.anyio
async def test_a_turn_during_a_compaction_is_refused_with_its_own_reason(tmp_path: Path, monkeypatch) -> None:
    h, ws = make(tmp_path)
    sess = with_history(h, ws)
    other = with_history(h, ws)
    entered, release = asyncio.Event(), asyncio.Event()
    monkeypatch.setattr(httpx, "AsyncClient", compaction_client(entered=entered, release=release))
    task = asyncio.ensure_future(h.compact_session(sess.id, MODEL))
    await asyncio.wait_for(entered.wait(), 5)
    assert h.is_running(sess.id) and not h.is_running(other.id)

    # Refused as a second turn is while one runs, saying why, and the history untouched.
    assert COMPACTION_IN_PROGRESS != TURN_IN_PROGRESS and "resumiendo" in COMPACTION_IN_PROGRESS
    assert await drain(h.run_turn(sess.id, "¿Sigues?", MODEL)) == [{"type": "error", "error": COMPACTION_IN_PROGRESS}]
    assert contents(h, sess.id) == [text for _, text in HISTORY]
    # Nor a second compaction.
    with pytest.raises(SessionBusy):
        await h.compact_session(sess.id, MODEL)

    release.set()
    saved = await asyncio.wait_for(task, 5)
    assert saved.id == sess.id and compacted(h, sess.id) and not h.is_running(sess.id)
    assert contents(h, other.id) == [text for _, text in HISTORY]  # another conversation is unaffected
    # A turn runs again once it is done.
    monkeypatch.setattr(httpx, "AsyncClient", scripted_client(["Sigo aquí."], []))
    assert (await drain(h.run_turn(sess.id, "¿Sigues?", MODEL)))[-1]["type"] == "done"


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
