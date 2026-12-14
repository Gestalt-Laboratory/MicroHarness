"""JSONL session persistence for micro_harness."""
from __future__ import annotations

import json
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


class AgentSession(BaseModel):
    id: str
    title: str = "Nueva sesión"
    workspace: str = ""
    created_at: float = 0.0
    updated_at: float = 0.0
    messages: list[dict[str, Any]] = Field(default_factory=list)


class SessionStore:
    """Stores each agent conversation in `<agent_dir>/sessions/<id>.jsonl`."""

    def __init__(self, agent_dir: Path) -> None:
        self.sessions_dir = ensure_private_dir(agent_dir / "sessions")
        self._lock = threading.Lock()

    def _file_for(self, session_id: str) -> Path:
        safe = "".join(c for c in session_id if c.isalnum() or c in ("-", "_"))[:64]
        if not safe:
            raise ValueError("ID de sesión inválido")
        return self.sessions_dir / f"{safe}.jsonl"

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
        )

    def create_session(self, title: str = "Nueva sesión", workspace: str = "") -> AgentSession:
        now = time.time()
        sess = AgentSession(
            id=uuid.uuid4().hex[:12],
            title=title.strip() or "Nueva sesión",
            workspace=workspace,
            created_at=now,
            updated_at=now,
            messages=[],
        )
        with self._lock:
            self._write_session_locked(sess)
        return sess

    def get_session(self, session_id: str) -> Optional[AgentSession]:
        with self._lock:
            return self._read_session_file(self._file_for(session_id))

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
                        )
                    )
        items.sort(key=lambda s: s.updated_at, reverse=True)
        return items

    def save_session(self, session: AgentSession) -> AgentSession:
        session.updated_at = time.time()
        with self._lock:
            self._write_session_locked(session)
        return session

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

    def delete_session(self, session_id: str) -> bool:
        with self._lock:
            p = self._file_for(session_id)
            if p.exists():
                p.unlink()
                return True
            return False
