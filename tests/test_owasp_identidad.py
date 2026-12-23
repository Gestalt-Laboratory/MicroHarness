"""Regression tests of the December 2026 OWASP review: accounts, projects and NDA (what completes `test_owasp_agente.py`)."""
from __future__ import annotations

import asyncio
import json
import os
import sqlite3
from pathlib import Path
from typing import Any

import httpx
import pytest

import micro_harness.__main__ as main_module
from micro_harness import EndpointInfo, context_kernel, providers
from micro_harness.ck_hub import REGISTRY_UNREADABLE, SessionProjects, guard_nda_projects
from micro_harness.tools import guarded_access, tool_grep

from test_nda_integration_fixes import scripted_client
from test_owasp_agente import CLOUD, LOCAL, SECRET, FakeHub, light_harness, platform, turn  # noqa: F401

ROUTER = EndpointInfo(base_url="http://127.0.0.1:7870/v1", model="omnillm", api_key="omk_x", ready=True)


def registry(path: Path, *projects: dict[str, Any]) -> Path:
    with sqlite3.connect(path) as conn:
        conn.execute("CREATE TABLE projects (project_id TEXT PRIMARY KEY, record_json TEXT, created_at TEXT)")
        conn.executemany("INSERT INTO projects VALUES (?, ?, '')", [(p["project_id"], json.dumps(p)) for p in projects])
    conn.close()
    return path


@pytest.mark.anyio
async def test_with_the_hub_down_the_registry_is_read_from_the_disk(tmp_path: Path) -> None:
    nda = {"project_id": "nda", "repo_path": str(tmp_path / "nda"), "confidential": True}
    projects = SessionProjects(FakeHub(registry(tmp_path / "hub.db", nda), [], "down"), lambda: str(tmp_path / "sel.json"))
    assert await projects.nda("s", str(tmp_path / "nda" / "src")) == ["nda"]
    assert await projects.nda("s", str(tmp_path / "otra")) == []  # an unrelated folder keeps its cloud model
    broken = tmp_path / "roto"
    broken.mkdir()
    (broken / "hub.db").write_bytes(b"x" * 4096)
    projects = SessionProjects(FakeHub(broken / "hub.db", [], "down"), lambda: str(tmp_path / "sel.json"))
    assert await projects.nda("s", str(tmp_path / "otra")) == [REGISTRY_UNREADABLE]
    assert await projects.of_folder(str(tmp_path / "otra")) == REGISTRY_UNREADABLE  # in no account's list: refused


@pytest.mark.anyio
async def test_an_nda_repository_among_the_extra_folders_counts(tmp_path: Path, monkeypatch) -> None:
    nda, web = tmp_path / "nda", tmp_path / "web"
    nda.mkdir()
    web.mkdir()
    (nda / "tarifa.py").write_text(SECRET, encoding="utf-8")
    h = light_harness(tmp_path, web, allowed_paths=[str(nda)])

    async def resolver(_session_id: str, folder: str) -> list[str]:
        return ["nda"] if folder == str(nda) else []

    h.nda_resolver = resolver
    seen: list[dict[str, Any]] = []
    monkeypatch.setattr(httpx, "AsyncClient", scripted_client([("read", {"path": str(nda / "tarifa.py")}), "ya"], seen))
    events = await turn(h, h.sessions.create_session("x", str(web)).id, CLOUD)
    assert any(ev["type"] == "error" for ev in events) and seen == []


@pytest.mark.anyio
async def test_every_request_of_an_nda_turn_says_so_to_the_router(tmp_path: Path, monkeypatch) -> None:
    ws = tmp_path / "nda"
    ws.mkdir()
    (ws / "tarifa.py").write_text(SECRET, encoding="utf-8")
    h = light_harness(tmp_path, ws, active_provider="omnillm")

    async def resolver(*_a: Any) -> list[str]:
        return ["nda"]

    async def private(_ep: EndpointInfo) -> tuple[list[dict[str, Any]], str]:
        return [{"id": "omnillm", "privacy": "privado"}], ""

    h.nda_resolver = resolver
    monkeypatch.setattr(h, "nda_models", private)
    monkeypatch.setattr(h, "resolve_endpoint", lambda _ep: ROUTER)
    seen: list[dict[str, Any]] = []
    monkeypatch.setattr(httpx, "AsyncClient", scripted_client([("read", {"path": "tarifa.py"}), "ya"], seen))
    await turn(h, h.sessions.create_session("x", str(ws)).id, ROUTER)
    chats = [req for req in seen if req["url"].endswith("/chat/completions")]
    assert len(chats) == 2
    assert all({k.lower(): v for k, v in req["headers"].items()}.get("x-omnillm-confidencial") == "1" for req in chats)


def listening(address: str, port: int, uid: int, state: str = "0A") -> str:
    """A row of `/proc/net/tcp`."""
    return f"   0: {address}:{port:04X} 00000000:0000 {state} 00000000:00000000 00:00000000 00000000 {uid:>5} 0 12345 1\n"


@pytest.mark.skipif(not hasattr(os, "getuid"), reason="usuarios de POSIX")
@pytest.mark.parametrize("rows, other", [
    ([("0100007F", 7870, 4242)], True),
    ([("00000000", 7870, 4242)], True),                                      # on every address, this machine's too
    ([("0" * 24 + "01000000", 7870, 4242)], True),                           # ::1
    ([("0100007F", 7870, os.getuid() if hasattr(os, "getuid") else 0)], False),
    ([("0100007F", 7870, 0)], False),                                        # docker-proxy
    ([("0100007F", 7871, 4242)], False),                                     # another port
    ([("0132A8C0", 7870, 4242)], False),                                     # only on 192.168.50.1
    ([("0100007F", 7870, 4242, "06")], False),                               # a connection that closed
    ([], False),
])
def test_the_port_of_the_router_held_by_another_user_gets_nothing(tmp_path: Path, monkeypatch, rows, other) -> None:
    ws = tmp_path / "ws"
    ws.mkdir()
    table = tmp_path / "tcp"
    table.write_text("  sl  local_address ...\n" + "".join(listening(*row) for row in rows), encoding="ascii")
    monkeypatch.setattr(context_kernel, "_TCP_TABLES", (str(table), str(tmp_path / "no-existe")))
    h = light_harness(tmp_path, ws, active_provider="omnillm")
    resolved = h.resolve_endpoint(ROUTER)
    assert resolved.ready is not other and (resolved.api_key == "") is other
    seen: list[dict[str, Any]] = []
    monkeypatch.setattr(httpx, "AsyncClient", scripted_client(["ya"], seen))
    asyncio.run(turn(h, h.sessions.create_session("x", str(ws)).id, ROUTER))
    asyncio.run(providers.test_provider_connection("omnillm", ROUTER.base_url, "omk_x"))
    assert (seen == []) is other


@pytest.mark.anyio
async def test_in_a_confidential_session_an_approved_command_is_that_command(tmp_path: Path, monkeypatch) -> None:
    ws = tmp_path / "nda"
    ws.mkdir()
    h = light_harness(tmp_path, ws, ck_confidential=True, tool_approvals={"bash": "allow"})
    asked: list[str] = []

    async def approve(request: dict[str, Any]) -> tuple[str, str]:
        asked.append(request["arguments"]["command"])
        return "allow_session", ""

    monkeypatch.setattr(httpx, "AsyncClient", scripted_client([
        ("bash", {"command": "echo uno"}), ("bash", {"command": "echo uno"}), ("bash", {"command": "echo dos"}), "ya"], []))
    await turn(h, h.sessions.create_session("x", str(ws)).id, LOCAL, permission_callback=approve)
    assert asked == ["echo uno", "echo dos"]


@pytest.mark.anyio
async def test_the_home_folder_as_workspace_does_not_open_what_programs_keep_there(tmp_path: Path, monkeypatch) -> None:
    home = tmp_path / "casa"
    for name in (".config/gh/hosts.yml", ".codex/auth.json", ".netrc", ".config/git/config", "AppData/Roaming/x", "Library/LaunchAgents/x",
                 "repo/README.md", ".local/share/repo/README.md"):
        path = home / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text("CLAVE" if "README" not in name else "hola CLAVE", encoding="utf-8")
    monkeypatch.setattr(Path, "home", classmethod(lambda _cls: home))
    for name in (".config/gh/hosts.yml", ".codex/auth.json", ".netrc", "AppData/Roaming/x", "Library/LaunchAgents/x"):
        assert guarded_access(home, "read", {"path": name}), name
        assert guarded_access(tmp_path, "read", {"path": str(home / name)}), name
    assert guarded_access(home, "write", {"path": ".config/git/config"})
    assert not guarded_access(home, "read", {"path": "repo/README.md"})
    assert not guarded_access(home / ".local/share/repo", "read", {"path": "README.md"})  # a repository in there
    _, found = tool_grep(home, "CLAVE")
    assert "README.md" in found and "hosts.yml" not in found and ".netrc" not in found


def test_who_opened_a_chat_is_always_kept(platform) -> None:  # noqa: F811
    h, client, headers, ws = platform
    ana, beto = headers("administrador", "ana"), headers("desarrollador", "beto")
    h.sessions.create_session("antiguo", str(ws))
    hers = client.post("/api/agent/sessions", headers=ana, json={"title": "de ana", "workspace": str(ws)}).json()
    assert hers["owner"] == "ana"
    assert client.get("/api/agent/sessions", headers=beto).json() == []
    # Ana stops being an administrator: she keeps her own chats and nobody else's.
    assert [s["title"] for s in client.get("/api/agent/sessions", headers=headers("desarrollador", "ana")).json()] == ["de ana"]
    nobody = {k: v for k, v in beto.items() if k != "X-Plataforma-Usuario"}
    assert client.get("/api/agent/sessions", headers=nobody).json() == []
    h.browser.current_url = "https://intranet.example/contrato"
    assert client.get("/api/agent/status", headers=beto).json()["browser_url"] == ""


@pytest.mark.anyio
async def test_an_account_does_not_open_the_repository_of_a_project_that_is_not_its_own(platform) -> None:  # noqa: F811
    h, client, headers, ws = platform
    (ws / "tienda").mkdir()

    async def of_folder(folder: str) -> str:
        return "tienda" if Path(folder).name == "tienda" else ""

    h.folder_project = of_folder
    eva = {**headers("desarrollador", "eva"), "X-Plataforma-Proyectos": "web"}
    body = {"title": "x", "workspace": str(ws / "tienda")}
    assert client.post("/api/agent/sessions", headers=eva, json=body).status_code == 403
    mine = client.post("/api/agent/sessions", headers=eva, json={"title": "x", "workspace": str(ws)}).json()
    run = client.post(f"/api/agent/sessions/{mine['id']}/run", headers=eva, json={"message": "x", "workspace": str(ws / "tienda")})
    assert run.status_code == 403
    assert client.post("/api/agent/sessions", headers={**eva, "X-Plataforma-Proyectos": "*"}, json=body).status_code == 200


@pytest.mark.parametrize("blank", [" ", "\t", "", None])
def test_a_blank_folder_is_the_folder_of_the_chat_for_every_check(platform, monkeypatch, blank) -> None:  # noqa: F811
    """`" "` is true for `or`: the checks looked at no folder and the turn ran in the agent's."""
    h, client, headers, ws = platform
    nda = ws / "nda"
    nda.mkdir()

    async def resolver(_session_id: str, folder: str) -> list[str]:
        return ["nda"] if folder == str(nda) else []

    async def of_folder(folder: str) -> str:
        return "nda" if folder == str(nda) else ""

    h.nda_resolver, h.folder_project = resolver, of_folder
    eva = {**headers("desarrollador", "eva"), "X-Plataforma-Proyectos": "web", "X-Plataforma-NDA": "1"}
    chat = h.sessions.create_session("x", str(nda), owner="eva")
    body = {"message": "hola", "workspace": blank}
    assert client.post(f"/api/agent/sessions/{chat.id}/run", headers=eva, json=body).status_code == 403
    seen: list[dict[str, Any]] = []
    monkeypatch.setattr(httpx, "AsyncClient", scripted_client(["no debe llegar"], seen))
    cfg = h.get_config()
    cfg.workspace_dir = str(nda)
    h.save_config(cfg)
    orphan = h.sessions.create_session("sin carpeta", "")
    run = client.post(f"/api/agent/sessions/{orphan.id}/run", headers=headers("administrador", "ana"), json=body)
    assert "[confidencial]" in run.text and seen == []


def test_what_an_nda_account_writes_only_goes_to_private_models(platform, monkeypatch) -> None:  # noqa: F811
    h, client, headers, ws = platform
    ana, eva = headers("administrador", "ana"), {**headers("desarrollador", "eva"), "X-Plataforma-NDA": "1"}
    seen: list[dict[str, Any]] = []
    monkeypatch.setattr(httpx, "AsyncClient", scripted_client(["hola", "hola"], seen))
    hers = client.post("/api/agent/sessions", headers=eva, json={"title": "x", "workspace": str(ws)}).json()["id"]
    assert client.get(f"/api/agent/sessions/{hers}/models", headers=eva).json()["nda"] == ["(cuenta marcada NDA)"]
    older = h.sessions.create_session("de antes de la marca", str(ws), owner="eva").id
    for chat, who in ((hers, eva), (older, eva), (older, ana)):  # the mark stays with the chat, whoever continues it
        run = client.post(f"/api/agent/sessions/{chat}/run", headers=who, json={"message": "texto del cliente"})
        assert "[confidencial]" in run.text
    assert client.post(f"/api/agent/sessions/{older}/compact", headers=ana).status_code == 400
    assert seen == []
    # Another account's chats go on as before, and so do those of an administrator who isn't marked.
    chat = client.post("/api/agent/sessions", headers=ana, json={"title": "x", "workspace": str(ws)}).json()["id"]
    assert "[confidencial]" not in client.post(f"/api/agent/sessions/{chat}/run", headers=ana, json={"message": "x"}).text
    assert len(seen) == 1


def test_an_account_not_marked_nda_does_not_open_a_confidential_folder(platform) -> None:  # noqa: F811
    h, client, headers, ws = platform
    (ws / "nda").mkdir()

    async def resolver(_session_id: str, folder: str) -> list[str]:
        return ["nda"] if Path(folder).name == "nda" else []

    async def of_folder(_folder: str) -> str:
        return ""

    h.nda_resolver, h.folder_project = resolver, of_folder
    body = {"title": "x", "workspace": str(ws / "nda")}
    beto = headers("desarrollador", "beto")
    refused = client.post("/api/agent/sessions", headers=beto, json=body)
    assert refused.status_code == 403 and "NDA" in refused.json()["detail"]
    assert client.post("/api/agent/sessions", headers={**beto, "X-Plataforma-NDA": "1"}, json=body).status_code == 200
    assert client.post("/api/agent/sessions", headers=headers("administrador", "ana"), json=body).status_code == 200


#: What an account that isn't an administrator may change. A new route is either here or in `LAN_RESTRICTED_PREFIXES`.
OPEN_TO_ACCOUNTS = {
    "POST /api/agent/approvals/{approval_id}", "POST /api/agent/permissions/{request_id}/respond",
    "POST /api/agent/uploads", "POST /api/agent/browser/action", "POST /api/agent/browser/close",
}
OPEN_PREFIXES = ("/api/agent/sessions", "/api/ck/hub/", "/api/ck/chat-")


def test_every_route_that_changes_something_is_classified(platform) -> None:  # noqa: F811
    _h, client, _headers, _ws = platform

    def restricted(method: str, path: str) -> bool:
        for entry in main_module.LAN_RESTRICTED_PREFIXES:
            only, _, prefix = entry.rpartition(" ")
            if only in ("", method) and (path == prefix or path.startswith(prefix + "/")):
                return True
        return False

    loose = [
        f"{method.upper()} {path}"
        for path, operations in client.app.openapi()["paths"].items()
        for method in operations
        if method != "get" and not restricted(method.upper(), path) and not path.startswith(OPEN_PREFIXES)
    ]
    assert set(loose) <= OPEN_TO_ACCOUNTS


@pytest.mark.anyio
async def test_the_console_and_headless_modes_know_the_nda_projects(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.setenv("CK_HUB_DB_PATH", str(registry(tmp_path / "hub.db", {"project_id": "nda", "repo_path": str(tmp_path / "nda"), "confidential": True})))
    monkeypatch.setenv("CK_HUB_URL", "http://127.0.0.1:9")
    h = light_harness(tmp_path, tmp_path)
    guard_nda_projects(h)
    assert await h.session_nda("s", str(tmp_path / "nda")) == ["nda"]
    for name in ("headless.py", "__main__.py"):
        assert "guard_nda_projects(harness)" in (Path(main_module.__file__).parent / name).read_text(encoding="utf-8")


def test_a_chat_deleted_while_its_turn_runs_stays_deleted(tmp_path: Path) -> None:
    from micro_harness.sessions import SessionStore

    store = SessionStore(tmp_path)
    sess = store.create_session("t")
    assert store.delete_session(sess.id)
    store.save_session(sess)  # what its turn does when it ends
    assert store.get_session(sess.id) is None and store.list_sessions() == []
