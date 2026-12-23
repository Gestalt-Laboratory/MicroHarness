"""A chat has one id: another spelling of it (`<id>.`) isn't the same chat, or it would skip what is kept by id: the turn
that is running, the projects chosen in it (and with them which models an NDA chat may use)."""
from __future__ import annotations

from pathlib import Path

import pytest

from micro_harness.sessions import SessionStore


def test_only_its_exact_id_opens_a_chat(tmp_path: Path) -> None:
    store = SessionStore(tmp_path)
    sess = store.create_session("t")
    for other in (sess.id + ".", " " + sess.id, sess.id + "/", sess.id + "\n", "á" + sess.id, "", "x" * 65):
        assert store.get_session(other) is None, other
        assert store.delete_session(other) is False, other
        with pytest.raises(ValueError):
            store.rename_session(other, "otro")
    assert store.get_session(sess.id) is not None
    # A case-insensitive disk (Windows, macOS) would open the same file.
    (store.sessions_dir / "OTRO.jsonl").write_bytes((store.sessions_dir / f"{sess.id}.jsonl").read_bytes())
    assert store.get_session("OTRO") is None
