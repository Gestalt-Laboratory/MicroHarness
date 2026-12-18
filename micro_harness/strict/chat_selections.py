"""Per-chat selections kept in small JSON files (`{"version": 1, "sessions": {"<sessionId>": ["…"]}}`).

Port of Context Kernel's `harness/packages/phase-machine/src/chat-selections.ts`: the Context Kernel projects a chat
reads (`chat-projects.json`) and the requirement capabilities that govern it (`chat-specs.json`). Both live next to
the hub's database (`CK_HUB_DB_PATH`) unless their own variable names a file.
"""

from __future__ import annotations

import json
import os
import threading
from collections.abc import Mapping
from pathlib import Path

CHAT_SPECS_FILENAME = "chat-specs.json"
CHAT_SPECS_ENV = "CK_CHAT_SPECS_FILE"
HUB_DB_ENV = "CK_HUB_DB_PATH"

Selections = dict[str, list[str]]

_cache: dict[str, tuple[str, Selections]] = {}
_cache_lock = threading.Lock()


def chat_selection_file(filename: str, env_var: str, env: Mapping[str, str] | None = None) -> str:
    """Where a selection file lives: `env_var` if set, else next to `CK_HUB_DB_PATH`, else `~/.context-kernel/`."""
    environ = os.environ if env is None else env
    own = (environ.get(env_var) or "").strip()
    if own:
        return own
    hub_db = (environ.get(HUB_DB_ENV) or "").strip()
    if hub_db:
        return os.path.join(os.path.dirname(hub_db), filename)
    return os.path.join(str(Path.home()), ".context-kernel", filename)


def chat_specs_file(env: Mapping[str, str] | None = None) -> str:
    return chat_selection_file(CHAT_SPECS_FILENAME, CHAT_SPECS_ENV, env)


def read_chat_selections(file: str | os.PathLike[str]) -> Selections:
    """Every chat's selection in `file`, re-read only when it changed; {} when missing or unreadable."""
    path = os.fspath(file)
    try:
        stat = os.stat(path)
    except OSError:
        return {}
    stamp = f"{stat.st_mtime_ns}:{stat.st_size}"  # size too: two writes can share a coarse mtime
    with _cache_lock:
        hit = _cache.get(path)
    if hit is not None and hit[0] == stamp:
        return hit[1]
    sessions: Selections = {}
    try:
        with open(path, encoding="utf-8") as handle:
            parsed = json.load(handle)
        raw = parsed.get("sessions") if isinstance(parsed, dict) else None
        items = enumerate(raw) if isinstance(raw, list) else raw.items() if isinstance(raw, dict) else ()
        for session_id, value in items:
            if isinstance(value, list):
                sessions[str(session_id)] = [p for p in value if isinstance(p, str) and p.strip() != ""]
    except (OSError, ValueError):
        sessions = {}
    with _cache_lock:
        _cache[path] = (stamp, sessions)
    return sessions


def selection_for_session(file: str | os.PathLike[str], session_id: str | None) -> list[str]:
    """What the user chose for `session_id`, or []."""
    if not session_id:
        return []
    return list(read_chat_selections(file).get(session_id, []))


__all__ = [
    "CHAT_SPECS_ENV",
    "CHAT_SPECS_FILENAME",
    "HUB_DB_ENV",
    "Selections",
    "chat_selection_file",
    "chat_specs_file",
    "read_chat_selections",
    "selection_for_session",
]
