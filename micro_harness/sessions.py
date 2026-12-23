"""JSONL session persistence for micro_harness."""
from __future__ import annotations

import json
import re
import threading
import time
import uuid
from pathlib import Path
from typing import Any, Optional

from pydantic import BaseModel, Field

from micro_harness.secrets import ensure_private_dir, write_private_text


class AgentSessionSummary(BaseModel):
    id: str
    title: str
    workspace: str
    created_at: float
    updated_at: float
    message_count: int
    owner: str = ""


class AgentSession(BaseModel):
    id: str
    title: str = "Nueva sesión"
    workspace: str = ""
    created_at: float = 0.0
    updated_at: float = 0.0
    messages: list[dict[str, Any]] = Field(default_factory=list)
    # Sticky: material from Context Kernel's confidential (NDA) side entered the history. From then on the session
    # only runs (or compacts) on a verified confidential endpoint; it is never cleared.
    confidential: bool = False
    # Model of the last turn and the strict mode's governance snapshot (phase, plan, scope, citations, verification),
    # for ck-hub's MicroHarness adapter. Absent in older files.
    model: str = ""
    governance: Optional[dict[str, Any]] = None
    # The model this chat uses, chosen in its context bar (OmniLLm's router: `backend/model`); "" = the agent's one.
    chosen_model: str = ""
    # The Plataforma account that opened it; "" = whoever administers this MicroHarness. The others don't see it.
    owner: str = ""
    # Sticky: an account marked NDA wrote in it, so its history only goes to private models, whoever continues it.
    nda_account: bool = False
    # Sticky: a turn of it reached an NDA project (its folder, an extra one, the projects chosen), so what it read may be
    # in the history whatever folder or projects come later. It only asks for private models: it isn't `confidential`.
    nda_history: bool = False
    # The folders of the turns run while nobody could say whether they were NDA (the registry of projects couldn't be
    # read): every turn asks again, until the answer marks the chat or clears them.
    nda_unchecked: list[str] = Field(default_factory=list)


#: The marks that, once saved, no later save takes away.
STICKY_MARKS = ("confidential", "nda_account", "nda_history")


def stamp_message(msg: dict[str, Any], now: Optional[float] = None) -> dict[str, Any]:
    """Give a new session message its creation time (epoch seconds, like the header's dates) if it has none."""
    if "timestamp" not in msg:
        msg["timestamp"] = time.time() if now is None else now
    return msg


class SessionStore:
    """Stores each agent conversation in `<agent_dir>/sessions/<id>.jsonl`."""

    def __init__(self, agent_dir: Path) -> None:
        self.sessions_dir = ensure_private_dir(agent_dir / "sessions")
        self._lock = threading.Lock()
        self._deleted: set[str] = set()

    def _file_for(self, session_id: str) -> Path:
        # Reject, don't clean up: with two ids for one chat, `<id>.` isn't the one whose turn is running.
        if not re.fullmatch(r"[A-Za-z0-9_-]{1,64}", session_id):
            raise ValueError("ID de sesión inválido")
        return self.sessions_dir / f"{session_id}.jsonl"

    def _write_session_locked(self, session: AgentSession) -> None:
        p = self._file_for(session.id)
        header = {
            "type": "session",
            "id": session.id,
            "title": session.title,
            "workspace": session.workspace,
            "created_at": session.created_at,
            "updated_at": session.updated_at,
        }
        if session.confidential:
            header["confidential"] = True
        if session.model:
            header["model"] = session.model
        if session.chosen_model:
            header["chosen_model"] = session.chosen_model
        if session.governance:
            header["governance"] = session.governance
        if session.owner:
            header["owner"] = session.owner
        if session.nda_account:
            header["nda_account"] = True
        if session.nda_history:
            header["nda_history"] = True
        if session.nda_unchecked:
            header["nda_unchecked"] = session.nda_unchecked
        lines = [json.dumps(header, ensure_ascii=False)]
        for msg in session.messages:
            lines.append(json.dumps({"type": "message", "message": msg}, ensure_ascii=False))
        write_private_text(p, "\n".join(lines) + "\n")

    def _read_session_file(self, p: Path) -> Optional[AgentSession]:
        if not p.exists():
            return None
        try:
            lines = p.read_text(encoding="utf-8").splitlines()
        except OSError:
            return None
        if not lines:
            return None

        meta: dict[str, Any] = {}
        messages: list[dict[str, Any]] = []
        for idx, raw in enumerate(lines):
            if not raw.strip():
                continue
            try:
                rec = json.loads(raw)
            except json.JSONDecodeError:
                continue
            if idx == 0 and rec.get("type") == "session":
                meta = rec
            elif rec.get("type") == "message" and isinstance(rec.get("message"), dict):
                messages.append(rec["message"])

        sid = str(meta.get("id") or p.stem)
        now = time.time()
        return AgentSession(
            id=sid,
            title=str(meta.get("title") or "Sesión"),
            workspace=str(meta.get("workspace") or ""),
            created_at=float(meta.get("created_at") or now),
            updated_at=float(meta.get("updated_at") or now),
            messages=messages,
            confidential=meta.get("confidential") is True,
            model=str(meta.get("model") or "") if isinstance(meta.get("model"), str) else "",
            chosen_model=str(meta.get("chosen_model") or "") if isinstance(meta.get("chosen_model"), str) else "",
            governance=meta.get("governance") if isinstance(meta.get("governance"), dict) else None,
            owner=str(meta.get("owner") or ""),
            nda_account=meta.get("nda_account") is True,
            nda_history=meta.get("nda_history") is True,
            nda_unchecked=[str(f) for f in unchecked] if isinstance(unchecked := meta.get("nda_unchecked"), list) else [],
        )

    def create_session(
        self, title: str = "Nueva sesión", workspace: str = "", owner: str = "", nda_account: bool = False
    ) -> AgentSession:
        now = time.time()
        sess = AgentSession(
            id=uuid.uuid4().hex[:12],
            title=title.strip() or "Nueva sesión",
            workspace=workspace,
            created_at=now,
            updated_at=now,
            messages=[],
            owner=owner,
            nda_account=nda_account,
        )
        with self._lock:
            self._write_session_locked(sess)
        return sess

    def get_session(self, session_id: str) -> Optional[AgentSession]:
        try:
            p = self._file_for(session_id)
        except ValueError:
            return None
        with self._lock:
            sess = self._read_session_file(p)
        return sess if sess is not None and sess.id == session_id else None  # a case-insensitive disk opens `ABC` as `abc`

    def list_sessions(self) -> list[AgentSessionSummary]:
        with self._lock:
            items: list[AgentSessionSummary] = []
            for p in self.sessions_dir.glob("*.jsonl"):
                sess = self._read_session_file(p)
                if sess is not None:
                    items.append(
                        AgentSessionSummary(
                            id=sess.id,
                            title=sess.title,
                            workspace=sess.workspace,
                            created_at=sess.created_at,
                            updated_at=sess.updated_at,
                            message_count=len(sess.messages),
                            owner=sess.owner,
                        )
                    )
        items.sort(key=lambda s: s.updated_at, reverse=True)
        return items

    def save_session(self, session: AgentSession) -> AgentSession:
        session.updated_at = time.time()
        with self._lock:
            if session.id not in self._deleted:  # a turn that was running when it was deleted doesn't bring it back
                self._keep_marks_locked(session)
                self._write_session_locked(session)
        return session

    def _keep_marks_locked(self, session: AgentSession) -> None:
        """A mark saved while a turn had the session in memory (`mark_nda_account`) isn't lost when the turn saves it."""
        try:
            with self._file_for(session.id).open(encoding="utf-8") as fh:
                meta = json.loads(fh.readline())
        except (OSError, ValueError):
            return
        for mark in STICKY_MARKS:
            if isinstance(meta, dict) and meta.get(mark) is True:
                setattr(session, mark, True)

    def replace_messages(self, session_id: str, messages: list[dict[str, Any]]) -> Optional[AgentSession]:
        """Replace the stored session's messages and nothing else (its title, model, flags as they are on disk now);
        None, writing nothing, when it no longer exists."""
        with self._lock:
            p = self._file_for(session_id)
            sess = self._read_session_file(p)
            if sess is None:
                return None
            sess.messages = messages
            sess.updated_at = time.time()
            self._write_session_locked(sess)
            return sess

    def rename_session(self, session_id: str, title: str) -> Optional[AgentSession]:
        clean_title = title.strip()
        if not clean_title:
            raise ValueError("El título de la sesión no puede estar vacío")
        with self._lock:
            p = self._file_for(session_id)
            sess = self._read_session_file(p)
            if sess is None:
                return None
            sess.title = clean_title[:120]
            sess.updated_at = time.time()
            self._write_session_locked(sess)
            return sess

    def set_chosen_model(self, session_id: str, model: str) -> Optional[AgentSession]:
        """The model this chat uses ("" = the agent's). A model id is one printable line of at most 200 characters."""
        clean = (model or "").strip()
        if len(clean) > 200 or not clean.isprintable():
            raise ValueError("Modelo no válido")
        with self._lock:
            p = self._file_for(session_id)
            sess = self._read_session_file(p)
            if sess is None:
                return None
            sess.chosen_model = clean
            self._write_session_locked(sess)
            return sess

    def mark_nda_account(self, session_id: str) -> None:
        """An account marked NDA is about to write in this chat."""
        with self._lock:
            p = self._file_for(session_id)
            sess = self._read_session_file(p)
            if sess is not None and not sess.nda_account:
                sess.nda_account = True
                self._write_session_locked(sess)

    def delete_session(self, session_id: str) -> bool:
        try:
            p = self._file_for(session_id)
        except ValueError:
            return False
        with self._lock:
            if p.exists():
                p.unlink()
                self._deleted.add(session_id)
                return True
            return False
