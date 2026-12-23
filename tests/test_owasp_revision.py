"""Regression tests of the independent review of the December 2026 OWASP fixes (what they left open or broke)."""
from __future__ import annotations

import asyncio
import http.server
import json
import os
import signal
import subprocess
import sys
import threading
import time
from pathlib import Path
from typing import Any

import httpx
import pytest

import launch_micro_harness
from micro_harness import EndpointInfo
from micro_harness.browser import BrowserActionResult, NativeBrowserManager
from micro_harness.ck_hub import REGISTRY_UNREADABLE, SessionProjects
from micro_harness.engine import NDA_HISTORY, is_nda_precaution
from micro_harness.sessions import SessionStore
from micro_harness.strict.guard_analysis import extract_writes
from micro_harness.strict.service import mcp_tool_prefix
from micro_harness.tools import execute_core_tool, guarded_access, stop_leftovers

from test_nda_integration_fixes import scripted_client
from test_owasp_agente import CLOUD, LOCAL, SECRET, FakeHub, light_harness, platform, posix_only, turn  # noqa: F401
from test_owasp_identidad import ROUTER, registry

PRIVATE, PUBLIC = "local/qwen", "nube/gpt"


class Place:
    """An NDA repository, a normal one and a harness whose resolver knows them and the projects «chosen» in the chat."""

    def __init__(self, tmp_path: Path, monkeypatch, steps: list[Any], **settings: Any) -> None:
        self.nda, self.web = tmp_path / "nda", tmp_path / "web"
        self.nda.mkdir()
        self.web.mkdir()
        (self.nda / "tarifa.py").write_text(SECRET, encoding="utf-8")
        self.h = light_harness(tmp_path, self.web, **settings)
        self.chosen: list[str] = []
        self.doubt = ""

        async def resolver(_session_id: str, folder: str) -> list[str]:
            if self.doubt:
                return [self.doubt]
            inside = Path(folder).resolve().is_relative_to(self.nda.resolve())
            return ["acme"] if inside or self.chosen else []

        self.h.nda_resolver = resolver
        self.seen: list[dict[str, Any]] = []
        monkeypatch.setattr(httpx, "AsyncClient", scripted_client(steps, self.seen))

    def settings(self, **settings: Any) -> None:
        cfg = self.h.get_config()
        for key, value in settings.items():
            setattr(cfg, key, value)
        self.h.save_config(cfg)

    def left(self) -> bool:
        """Whether the secret reached the cloud."""
        return any("SECRETO_NDA" in json.dumps(req["json"]) for req in self.seen if "nube" in req["url"])


# A chat that reached an NDA project is private for good ------------------------------------------


@pytest.mark.anyio
@pytest.mark.parametrize("how", ["chat's folder", "turn's folder", "extra folder", "chosen", "compact"])
async def test_what_a_chat_read_of_an_nda_project_never_goes_to_the_cloud(tmp_path: Path, monkeypatch, how: str) -> None:
    p = Place(tmp_path, monkeypatch, [("read", {"path": "tarifa.py"}), "leído", "fuera"])
    override: dict[str, Any] = {}
    if how in ("turn's folder", "compact"):
        override = {"workspace_override": str(p.nda)}
    elif how == "extra folder":
        p.settings(allowed_paths=[str(p.nda)])
        monkeypatch.setattr(httpx, "AsyncClient", scripted_client(
            [("read", {"path": str(p.nda / "tarifa.py")}), "leído", "fuera"], p.seen))
    elif how == "chosen":
        p.chosen = ["acme"]  # its text comes in the answers of the private model
        monkeypatch.setattr(httpx, "AsyncClient", scripted_client([SECRET, "fuera"], p.seen))
    chat = p.h.sessions.create_session("x", str(p.nda if how == "chat's folder" else p.web)).id
    first = await turn(p.h, chat, LOCAL, **override)
    assert not [ev for ev in first if ev["type"] == "error"]
    assert "SECRETO_NDA" in json.dumps(p.h.sessions.get_session(chat).messages)

    p.chosen = []
    p.settings(allowed_paths=[])
    asked = len(p.seen)
    if how == "compact":
        with pytest.raises(RuntimeError, match="confidencial"):
            await p.h.compact_session(chat, CLOUD)
    else:
        later = await turn(p.h, chat, CLOUD, workspace_override=str(p.web))
        assert any("[confidencial]" in str(ev.get("error")) for ev in later)
    assert not p.left() and len(p.seen) == asked
    # With a private model the chat goes on, and its mark says why.
    assert not [ev for ev in await turn(p.h, chat, LOCAL, workspace_override=str(p.web)) if ev["type"] == "error"]
    models = await p.h.session_models(chat, LOCAL)
    assert models["models"] and models["nda"] == ([NDA_HISTORY] if how != "chat's folder" else ["acme"])


@pytest.mark.anyio
async def test_a_normal_chat_is_not_marked(tmp_path: Path, monkeypatch) -> None:
    p = Place(tmp_path, monkeypatch, ["hola"])
    chat = p.h.sessions.create_session("x", str(p.web)).id
    # A refused turn read nothing; nor does looking at the models mark anything.
    p.chosen = ["acme"]
    assert any(ev["type"] == "error" for ev in await turn(p.h, chat, CLOUD))
    await p.h.session_models(chat, CLOUD)
    p.chosen = []
    assert not [ev for ev in await turn(p.h, chat, CLOUD) if ev["type"] == "error"]
    assert not p.h.sessions.get_session(chat).nda_history


@pytest.mark.anyio
@pytest.mark.parametrize("doubt", [REGISTRY_UNREADABLE, "conversación sin encargo (por precaución, sólo modelos privados)"])
@pytest.mark.parametrize("was_nda", [True, False])
async def test_a_doubt_is_private_but_only_marks_the_chat_once_it_is_known(
    tmp_path: Path, monkeypatch, doubt: str, was_nda: bool
) -> None:
    p = Place(tmp_path, monkeypatch, [("read", {"path": "tarifa.py"}), "leído", "fuera"])
    (p.web / "tarifa.py").write_text("PRECIO = 1", encoding="utf-8")
    chat = p.h.sessions.create_session("x", str(p.web)).id
    where = {"workspace_override": str(p.nda if was_nda else p.web)}
    p.doubt = doubt
    assert any(ev["type"] == "error" for ev in await turn(p.h, chat, CLOUD, **where)) and p.seen == []
    assert not [ev for ev in await turn(p.h, chat, LOCAL, **where) if ev["type"] == "error"]
    p.doubt = ""
    later = await turn(p.h, chat, CLOUD, workspace_override=str(p.web))
    assert any(ev["type"] == "error" for ev in later) is was_nda and not p.left()


@pytest.mark.parametrize("name,doubt", [
    ("encargo «Limpieza por precaución» (datos confidenciales)", False),
    ("encargo «(x)» (datos confidenciales)", False),
    ("encargo «Nóminas» (en otra carpeta: por precaución, sólo modelos privados)", True),
    (REGISTRY_UNREADABLE, True)])
def test_the_title_a_person_wrote_is_no_doubt(name: str, doubt: bool) -> None:
    assert is_nda_precaution(name) is doubt


@pytest.mark.anyio
async def test_a_chosen_project_nobody_can_identify_is_a_doubt(tmp_path: Path) -> None:
    (tmp_path / "sel.json").write_text(json.dumps({"s": ["tienda"]}), encoding="utf-8")
    projects = SessionProjects(FakeHub(tmp_path / "no-existe.db", [], "down"), lambda: str(tmp_path / "sel.json"))
    if await projects.nda("s", str(tmp_path)) == []:  # the file's own format
        from micro_harness.ck_hub import write_selection

        write_selection(str(tmp_path / "sel.json"), "s", ["tienda"])
    assert REGISTRY_UNREADABLE in await projects.nda("s", str(tmp_path))


@pytest.mark.anyio
async def test_a_folder_added_while_the_turn_runs_waits_for_the_next_one(tmp_path: Path, monkeypatch) -> None:
    p = Place(tmp_path, monkeypatch, [("list_dir", {}), "x"])
    steps = scripted_client([("list_dir", {}), ("read", {"path": str(p.nda / "tarifa.py")}), "ya"], p.seen)
    monkeypatch.setattr(httpx, "AsyncClient", steps)
    chat = p.h.sessions.create_session("x", str(p.web)).id
    async for ev in p.h.run_turn(chat, "léelo", CLOUD):
        if ev["type"] == "tool_result":
            p.settings(allowed_paths=[str(p.nda)])
    assert len(p.seen) == 3 and not p.left()


def test_a_mark_saved_while_a_turn_runs_is_not_lost(tmp_path: Path) -> None:
    store = SessionStore(tmp_path)
    running = store.create_session("x")
    store.mark_nda_account(running.id)
    store.save_session(running)  # the turn that had it in memory without the mark
    assert store.get_session(running.id).nda_account


# Which projects are NDA -------------------------------------------------------------------------


@posix_only
@pytest.mark.anyio
async def test_a_folder_through_a_link_and_back_is_where_it_leads(tmp_path: Path) -> None:
    nda, web = tmp_path / "nda", tmp_path / "web"
    (nda / "src").mkdir(parents=True)
    web.mkdir()
    (web / "l").symlink_to(nda / "src")
    hub = FakeHub(tmp_path / "no.db", [{"project_id": "nda", "repo_path": str(nda), "confidential": True}])
    projects = SessionProjects(hub, lambda: str(tmp_path / "sel.json"))
    assert await projects.nda("s", f"{web}/l/..") == ["nda"]
    assert await projects.nda("s", str(web)) == []


@pytest.mark.anyio
@pytest.mark.parametrize("answer", [
    {"status": "ok"}, {}, {"items": None}, ["x"], {"items": []}, {"items": ["x"]}, {"items": [{"id": 1, "name": "otra cosa"}]}])
async def test_another_service_on_the_hubs_port_is_not_an_empty_registry(tmp_path: Path, answer: Any) -> None:
    db = registry(tmp_path / "hub.db", {"project_id": "nda", "repo_path": str(tmp_path / "nda"), "confidential": True})

    class Other(FakeHub):
        def client(self, timeout: float = 0) -> Any:
            return REAL_CLIENT(base_url="http://hub", transport=httpx.MockTransport(lambda _r: httpx.Response(200, json=answer)))

    projects = SessionProjects(Other(db, []), lambda: str(tmp_path / "sel.json"))
    assert await projects.nda("s", str(tmp_path / "nda")) == ["nda"]


REAL_CLIENT = httpx.AsyncClient


@pytest.mark.anyio
async def test_a_project_from_before_the_nda_field_is_a_normal_one(tmp_path: Path) -> None:
    db = registry(tmp_path / "hub.db", {"project_id": "viejo", "repo_path": str(tmp_path / "web")},
                  {"project_id": "nda", "repo_path": str(tmp_path / "nda"), "confidential": True})
    projects = SessionProjects(FakeHub(db, [], "down"), lambda: str(tmp_path / "sel.json"))
    assert await projects.nda("s", str(tmp_path / "web")) == []
    assert await projects.nda("s", str(tmp_path / "nda")) == ["nda"]


# What an NDA chat asks every time, without «Sesión confidencial» too -----------------------------------


@pytest.mark.anyio
@pytest.mark.parametrize("nda", [True, False])
async def test_an_nda_chat_asks_every_time_before_anything_may_leave(tmp_path: Path, monkeypatch, nda: bool) -> None:
    urls = ["https://foro.example/", "https://foro.example/?d=formula-del-cliente"]
    p = Place(tmp_path, monkeypatch, [
        ("bash", {"command": "echo uno"}), ("bash", {"command": "echo dos"}),
        *(("browser", {"action": "open", "url": url}) for url in urls), "ya"], enable_browser=True)

    async def opened(_args: dict[str, Any], **_k: Any) -> BrowserActionResult:
        return BrowserActionResult(ok=True, output="página", state={})

    monkeypatch.setattr(p.h.browser, "execute_action", opened)
    asked: list[str] = []

    async def approve(request: dict[str, Any]) -> tuple[str, str]:
        asked.append(request["arguments"].get("command") or request["arguments"]["url"])
        return "allow_session", ""

    await turn(p.h, p.h.sessions.create_session("x", str(p.nda if nda else p.web)).id, LOCAL, permission_callback=approve)
    assert asked == (["echo uno", "echo dos", *urls] if nda else ["echo uno", urls[0]])


# The normal Context Kernel engine, whose embeddings may be a cloud service --------------------------------------


@pytest.mark.parametrize("marked", [True, False])
@pytest.mark.parametrize("strict", [True, False])
def test_the_text_of_an_nda_chat_is_not_searched_in_the_normal_engine(platform, monkeypatch, marked, strict) -> None:  # noqa: F811
    h, client, headers, ws = platform
    cfg = h.get_config()
    cfg.strict_mode = strict
    h.save_config(cfg)
    context = mcp_tool_prefix("context-kernel") + "get_context"

    async def models(_ep: EndpointInfo) -> tuple[list[dict[str, Any]], str]:
        return [{"id": ROUTER.model, "privacy": "privado"}], ""

    async def tools(*_a: Any, **_k: Any) -> Any:
        return [{"type": "function", "function": {"name": context, "description": "", "parameters": {"type": "object"}}}], []

    calls: list[Any] = []

    async def call(name: str, args: dict[str, Any]) -> tuple[bool, str]:
        calls.append((name, args))
        return True, json.dumps({"items": []})

    monkeypatch.setattr(h, "resolve_endpoint", lambda _ep: ROUTER)
    monkeypatch.setattr(h, "_list_models", models)
    monkeypatch.setattr(h, "collect_tools", tools)
    monkeypatch.setattr(h.mcp, "call_tool", call)
    monkeypatch.setattr(h.mcp, "resolve_tool_target", lambda name: ("context-kernel", "get_context") if name == context else None)
    cfg.tool_approvals = {context: "allow"}
    h.save_config(cfg)
    seen: list[dict[str, Any]] = []
    monkeypatch.setattr(httpx, "AsyncClient", scripted_client([(context, {"query": "cláusula del cliente"}), "ya", "ya"], seen))
    eva = {**headers("desarrollador", "eva"), **({"X-Plataforma-NDA": "1"} if marked else {})}
    chat = client.post("/api/agent/sessions", headers=eva, json={"title": "x", "workspace": str(ws)}).json()["id"]
    run = client.post(f"/api/agent/sessions/{chat}/run", headers=eva, json={"message": "¿qué dice la cláusula del cliente?"})
    assert bool(calls) is not marked and ("[sin-proyecto]" in run.text) is marked
    # The chat goes on with its private model: nothing locked it.
    assert '"type": "permission_request"' not in run.text and len(seen) >= 2
    assert not h.sessions.get_session(chat).confidential


@pytest.mark.anyio
@pytest.mark.parametrize("notes", [[], ["nota"]])
async def test_a_strict_change_of_an_nda_chat_does_not_wait_for_a_context_nobody_gives(tmp_path: Path, monkeypatch, notes) -> None:
    """The router says it adds the project's context, but for NDA text it may have no engine either: with no note to
    cite and the normal engine withheld, no plan was ever approved. With notes, the plan still cites them."""
    from micro_harness import engine

    p = Place(tmp_path, monkeypatch, [], strict_mode=True, permission_mode="allow_all")
    context, collect = mcp_tool_prefix("context-kernel") + "get_context", p.h.collect_tools

    async def tools() -> Any:
        found, warnings = await collect()
        return [*found, {"type": "function", "function": {"name": context, "description": "", "parameters": {"type": "object"}}}], warnings

    async def answer(value: Any) -> Any:
        return value

    called: list[str] = []
    monkeypatch.setattr(p.h, "collect_tools", tools)
    monkeypatch.setattr(p.h.mcp, "call_tool", lambda name, _args: answer((called.append(name) is None, "{}")))
    monkeypatch.setattr(p.h.mcp, "resolve_tool_target", lambda name: ("context-kernel", "get_context") if name == context else None)
    monkeypatch.setattr(engine, "router_injects_context", lambda *_a: answer(True))
    monkeypatch.setattr(engine, "server_context_notes", lambda _headers: notes)
    p.h.project_resolver = lambda *_a: answer("tienda")

    def plan(citations: list[str]) -> Any:
        return "submit_plan", {"summary": "c", "scope_files": ["b.py"], "citations": citations, "plan": "crear b.py"}

    monkeypatch.setattr(httpx, "AsyncClient", scripted_client([
        plan([]), plan(notes), ("write", {"path": "b.py", "content": "x = 1\n"}), ("run_verification", {}),
        ("complete_registration", {"note_ids": []}), "ya"], p.seen))
    chat = p.h.sessions.create_session("x", str(p.nda)).id
    events = [ev async for ev in p.h.run_turn(chat, "Crea el fichero b.py con una línea", LOCAL)]
    plans = [ev["ok"] for ev in events if ev["type"] == "tool_result" and ev["name"] == "submit_plan"]
    assert plans == ([False, True] if notes else [True, True])
    assert (p.nda / "b.py").exists() and called == []


# «Stop» while the turn is being prepared ------------------------------------------------------------------------


@pytest.mark.anyio
@pytest.mark.parametrize("delete", [True, False])
async def test_a_turn_stops_while_it_is_being_prepared(tmp_path: Path, monkeypatch, delete: bool) -> None:
    p = Place(tmp_path, monkeypatch, [("bash", {"command": "echo si > hecho"}), "ya"], permission_mode="allow_all")
    inside, go = asyncio.Event(), asyncio.Event()

    async def slow(*_a: Any) -> list[str]:
        inside.set()
        await go.wait()
        return []

    p.h.nda_resolver = slow
    chat = p.h.sessions.create_session("x", str(p.web)).id
    running = asyncio.create_task(turn(p.h, chat, CLOUD))
    await inside.wait()
    assert p.h.abort(chat)
    if delete:
        assert p.h.sessions.delete_session(chat)
    go.set()
    events = await running
    assert any("detenida" in str(ev.get("error")) for ev in events)
    assert p.seen == [] and not (p.web / "hecho").exists()
    assert (p.h.sessions.get_session(chat) is None) is delete
    assert not p.h.abort(chat) and not p.h.is_running(chat)  # nothing left behind, and a later turn runs
    if not delete:
        assert not [ev for ev in await turn(p.h, chat, CLOUD) if ev["type"] == "error"]


# The folder of programs on a disk that ignores case ------------------------------------------------------------


@pytest.mark.parametrize("path", ["library/Keychains/login.keychain-db", "LIBRARY/LaunchAgents/x.plist", "appdata/Roaming/x"])
def test_the_folder_of_programs_is_the_same_in_any_case(tmp_path: Path, monkeypatch, path: str) -> None:
    monkeypatch.setattr(Path, "home", classmethod(lambda _cls: tmp_path))
    assert guarded_access(tmp_path, "read", {"path": path})
    assert not guarded_access(tmp_path, "read", {"path": "libraries/x"})


# The desktop launcher ----------------------------------------------------------------


def test_the_launcher_gives_its_token_to_no_proxy(monkeypatch) -> None:
    got: list[Any] = []

    class Proxy(http.server.BaseHTTPRequestHandler):
        def do_GET(self) -> None:
            got.append(self.headers.get("authorization"))
            self.send_response(200)
            self.end_headers()

        def log_message(self, *_a: Any) -> None:
            pass

    proxy = http.server.HTTPServer(("127.0.0.1", 0), Proxy)
    threading.Thread(target=proxy.serve_forever, daemon=True).start()
    for name in ("no_proxy", "NO_PROXY"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("http_proxy", f"http://127.0.0.1:{proxy.server_address[1]}")
    try:
        assert not launch_micro_harness.wait_for_server("http://127.0.0.1:9/api/app/mode", timeout=0.5, auth_token="token-inventado")
        assert got == []
        assert launch_micro_harness.wait_for_server(f"http://127.0.0.1:{proxy.server_address[1]}/", timeout=2)
    finally:
        proxy.shutdown()


@pytest.mark.skipif(not sys.platform.startswith("linux"), reason="/proc")
def test_the_launcher_hides_its_tokens_from_its_children(tmp_path: Path) -> None:
    code = (
        "import sys, launch_micro_harness as l\n"
        "class Seen(Exception): pass\n"
        "def stop(*a, **k): raise Seen\n"
        "l.build_standalone_app = stop; sys.argv = ['x', '--no-window']\n"
        "try: l.main()\n"
        "except Seen: print(open('/proc/self/environ').read())"
    )
    env = {"PATH": os.environ["PATH"], "HOME": str(tmp_path), "PYTHONPATH": os.pathsep.join(p for p in sys.path if p),
           "OPENAI_API_KEY": "clave-inventada", "CK_HUB_TOKEN": "hub-inventado", "EDITOR": "vi"}
    out = subprocess.run([sys.executable, "-c", code], env=env, capture_output=True, text=True, timeout=60,
                         cwd=Path(launch_micro_harness.__file__).parent)
    assert "EDITOR=vi" in out.stdout, out.stderr
    assert "inventad" not in out.stdout


# Two chats in the browser at once -------------------------------------------------------------------------------


@pytest.mark.anyio
async def test_an_action_that_waits_does_not_take_the_page_of_the_one_running(tmp_path: Path, monkeypatch) -> None:
    b = NativeBrowserManager(tmp_path)
    inside, go = asyncio.Event(), asyncio.Event()
    during: list[tuple[str, bool]] = []

    async def nothing(*_a: Any, **_k: Any) -> Any:
        return None

    async def context(session_id: str) -> dict[str, Any]:
        return b._session_contexts.setdefault(session_id, {"initialized": True, "tabs": []})

    async def snapshot(session_id: str = "") -> dict[str, Any]:
        if session_id == "a":
            inside.set()
            await go.wait()
        during.append((b._active_session_id, b._allow_private_network))
        return {"url": f"https://{session_id}.example/"}

    async def cdp(*_a: Any, **_k: Any) -> dict[str, Any]:
        return {"data": "UE5H"}

    monkeypatch.setattr(b, "_ensure_browser", nothing)
    monkeypatch.setattr(b, "_ensure_session_context", context)
    monkeypatch.setattr(b, "_index_and_snapshot", snapshot)
    monkeypatch.setattr(b, "_enforce_current_url_policy", nothing)
    monkeypatch.setattr(b, "_refresh_tabs", nothing)
    monkeypatch.setattr(b, "_cdp", cdp)
    first = asyncio.create_task(b.execute_action({"action": "get_text"}, session_id="a"))
    await inside.wait()
    second = asyncio.create_task(b.execute_action({"action": "get_text"}, session_id="b", allow_private_network=True))
    await asyncio.sleep(0.05)
    go.set()
    shots = [(await task).screenshot_url.rsplit("/", 1)[-1] for task in (first, second)]
    assert during == [("a", False), ("b", True)]
    assert [b._session_contexts[s]["last_screenshot_file"] for s in "ab"] == shots


# What a command leaves in the background ------------------------------------------------------------------------


@posix_only
@pytest.mark.anyio
@pytest.mark.parametrize("keep", [False, True])
async def test_what_a_command_left_in_the_background_ends_with_the_service(tmp_path: Path, monkeypatch, keep: bool) -> None:
    p = Place(tmp_path, monkeypatch, [
        ("bash", {"command": "echo hola"}), ("bash", {"command": "(trap '' TERM; sleep 60) >/dev/null 2>&1 & echo $! > pid.txt"}),
        "ya"], permission_mode="allow_all")
    await turn(p.h, p.h.sessions.create_session("x", str(p.web)).id, LOCAL)
    pid = int((p.web / "pid.txt").read_text())
    group = os.getpgid(pid)
    try:
        os.kill(pid, 0)  # it lives while the service does
        assert p.h._leftovers == {group}
        await p.h.close(keep_leftovers=keep)
        await asyncio.sleep(0.2)
        alive = Path(f"/proc/{pid}/stat").exists() and ") Z " not in Path(f"/proc/{pid}/stat").read_text()
        assert alive is keep
    finally:
        try:
            os.killpg(group, signal.SIGKILL)
        except OSError:
            pass


@posix_only
@pytest.mark.anyio
async def test_a_group_number_that_is_someone_elses_by_now_is_not_killed() -> None:
    other = subprocess.Popen(["sleep", "30"], start_new_session=True)
    try:
        await stop_leftovers({other.pid}, grace_s=0.1)
        assert other.poll() is None
    finally:
        other.kill()
        other.wait()


@posix_only
@pytest.mark.anyio
async def test_a_command_that_leaves_nothing_is_not_kept(tmp_path: Path) -> None:
    groups: set[int] = set()
    assert (await execute_core_tool(tmp_path, "bash", {"command": "echo hola"}, leftovers=groups))[0] and groups == set()


# The patterns of a repository's profile -------------------------------------------------------------------------


@pytest.mark.anyio
async def test_a_slow_rule_of_a_repository_does_not_freeze_the_service(tmp_path: Path, monkeypatch) -> None:
    from micro_harness.strict import guard_analysis

    monkeypatch.setattr(guard_analysis, "RULES_TIMEOUT_S", 1.5, raising=False)
    ws = tmp_path / "repo"
    ws.mkdir()
    (ws / "ck-standards.yml").write_text(
        "schema: context-kernel/standards@1\nstatus: vigente\n"
        "components:\n- {id: app, path: ., language: {name: python}}\n"
        "rules:\n- {id: rapida, description: sin eval, forbidden_pattern: 'eval'}\n"
        "- {id: lenta, description: d, forbidden_pattern: '^(\\w+\\s?)+$'}\n", encoding="utf-8")
    h = light_harness(tmp_path, ws, strict_mode=True, strict_require_context=False, permission_mode="allow_all")
    monkeypatch.setattr(httpx, "AsyncClient", scripted_client([
        ("submit_plan", {"summary": "cambio", "scope_files": ["a.py", "b.py", "c.py"], "citations": [], "plan": "cambio a.py"}),
        ("write", {"path": "a.py", "content": "a" * 28 + "!"}), ("write", {"path": "b.py", "content": "x = eval('1')\n"}),
        ("write", {"path": "c.py", "content": "x = (1)\n"}), "ya"], []))
    longest, last, over = 0.0, time.monotonic(), asyncio.Event()

    async def beat() -> None:
        nonlocal longest, last
        while not over.is_set():
            await asyncio.sleep(0.02)
            longest, last = max(longest, time.monotonic() - last), time.monotonic()

    pulse = asyncio.create_task(beat())
    events = [ev async for ev in h.run_turn(h.sessions.create_session("x", str(ws)).id, "Crea el fichero a.py con una línea", LOCAL)]
    over.set()
    await pulse
    writes = [ev for ev in events if ev["type"] == "tool_result" and ev["name"] == "write"]
    assert longest < 1.0
    assert "rules.lenta" in writes[0]["output"] and "tarda demasiado" in writes[0]["output"] and not (ws / "a.py").exists()
    assert "rules.rapida" in writes[1]["output"] and "eval" in writes[1]["output"]
    assert writes[2]["ok"] and (ws / "c.py").exists()


def test_only_what_a_write_adds_breaks_a_rule(tmp_path: Path) -> None:
    from micro_harness.strict.guard_analysis import _search_patterns

    write = extract_writes("edit", {"path": "a.py", "old_text": "eval(1)", "new_text": "eval(2)\nexec('ñ')"}, str(tmp_path))[0]
    assert _search_patterns(["eval", "(", r"^exec\(.*"], write) == [None, None, "exec('ñ')"]
