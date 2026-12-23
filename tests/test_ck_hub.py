"""The Context Kernel hub API inside MicroHarness (`/api/ck`): allowlist, local-only routes, chat selections and
spec drafts, against a fake `ck-hub serve`."""
from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import httpx
import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from micro_harness.ck_hub import (
    HubService,
    write_selection,
    create_ck_hub_router,
    hub_service_command,
    is_allowed,
    is_local_only,
    parse_spec_draft,
    shape_spec_draft,
    build_spec_prompt,
)

PROJECTS = [
    {"project_id": "pagos", "name": "Pagos", "confidential": False, "repo_path": "C:/src/pagos"},
    {"project_id": "nda", "name": "NDA", "confidential": True, "repo_path": "C:/src/nda"},
]
REQ_CONTEXT = {
    "capabilities": [
        {"id": "pagos", "description": "Cobros", "requirements": [{"id": "pagos/importes", "name": "Importes", "text": "### Requisito: Importes\nEl sistema DEBE…"}]}
    ],
    "checks": ["pytest"],
    "folders": ["src/"],
}


def fake_hub(seen: list[httpx.Request]) -> httpx.MockTransport:
    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        if request.url.path == "/api/projects" and request.method == "GET":
            return httpx.Response(200, json={"items": PROJECTS})
        if request.url.path.endswith("/requirements/context"):
            return httpx.Response(200, json=REQ_CONTEXT)
        return httpx.Response(200, json={"path": request.url.path, "query": str(request.url.query, "ascii"), "body": request.content.decode() or None})

    return httpx.MockTransport(handler)


def make_client(tmp_path: Path, *, confidential: bool = False, base_url: str = "http://127.0.0.1", answer: str = "") -> tuple[TestClient, list[httpx.Request], dict[str, Any]]:
    seen: list[httpx.Request] = []
    hub = HubService("http://127.0.0.1:8765", autostart=False, transport=fake_hub(seen))
    calls: dict[str, Any] = {}

    async def complete(system: str, user: str, max_tokens: int, private: bool) -> tuple[str, str]:
        calls["system"], calls["user"], calls["private"] = system, user, private
        return answer, "local/qwen"

    env = {"CK_HUB_DB_PATH": str(tmp_path / "hub.db")}
    app = FastAPI()
    app.include_router(
        create_ck_hub_router(hub, is_confidential=lambda: confidential, complete=complete, session_workspace=lambda s: "C:/src/pagos" if s == "s1" else None, env=env),
        prefix="/api/ck",
    )
    return TestClient(app, base_url=base_url), seen, calls


def test_the_allowlist_and_the_local_only_routes_match_the_dsh_panel():
    assert is_allowed("GET", "/api/projects")
    assert is_allowed("GET", "/api/projects/pagos/vault/note/l0-x")
    assert is_allowed("POST", "/api/projects/pagos/sessions/sync")
    assert not is_allowed("POST", "/api/projects")
    assert is_allowed("POST", "/api/projects", local=True)
    assert is_local_only("POST", "/api/projects/pagos/requirements/changes/nuevo/approve")
    assert is_local_only("DELETE", "/api/projects/pagos/threads/0123456789ab")
    assert not is_allowed("GET", "/api/projects/pagos/../../etc", local=True)
    assert not is_allowed("GET", "/api/admin", local=True)


def test_the_proxy_forwards_allowed_routes_with_their_query(tmp_path: Path):
    client, seen, _ = make_client(tmp_path)
    res = client.get("/api/ck/hub/api/sessions", params={"limit": "500", "q": "pago"})
    assert res.status_code == 200
    assert res.json()["query"] == "limit=500&q=pago"
    res = client.post("/api/ck/hub/api/projects/pagos/sessions/sync")
    assert res.status_code == 200 and res.json()["body"] == "{}"


def test_remote_pages_cannot_use_local_only_routes(tmp_path: Path):
    client, seen, _ = make_client(tmp_path, base_url="http://my-pc.local")
    res = client.post("/api/ck/hub/api/projects", json={"repo_path": "C:/x"})
    assert res.status_code == 403 and "este equipo" in res.json()["error"]
    assert not seen
    res = client.get("/api/ck/hub/api/unknown")
    assert res.status_code == 403 and "no permitida" in res.json()["error"]
    local, seen2, _ = make_client(tmp_path)
    assert local.post("/api/ck/hub/api/projects", json={"repo_path": "C:/x"}).status_code == 200


def test_info_reports_the_hub_and_the_session(tmp_path: Path):
    client, _, _ = make_client(tmp_path, confidential=True)
    info = client.get("/api/ck/info").json()
    assert info == {"hubUrl": "http://127.0.0.1:8765", "local": True, "confidential": True, "running": True, "error": ""}


def test_chat_projects_keep_known_ids_and_refuse_confidential_ones(tmp_path: Path):
    client, _, _ = make_client(tmp_path)
    res = client.put("/api/ck/chat-projects/s1", json={"projects": ["pagos", "nda", "ghost", "pagos", "Bad Id"]})
    assert res.json() == {"session_id": "s1", "projects": ["pagos"], "refused_confidential": ["nda"]}
    assert client.get("/api/ck/chat-projects/s1").json()["projects"] == ["pagos"]
    saved = json.loads((tmp_path / "chat-projects.json").read_text(encoding="utf-8"))
    assert saved == {"version": 1, "sessions": {"s1": ["pagos"]}}
    client.put("/api/ck/chat-projects/s1", json={"projects": []})
    assert json.loads((tmp_path / "chat-projects.json").read_text(encoding="utf-8"))["sessions"] == {}


def test_a_confidential_session_may_choose_a_confidential_project(tmp_path: Path):
    client, _, _ = make_client(tmp_path, confidential=True)
    res = client.put("/api/ck/chat-projects/s1", json={"projects": ["nda"]})
    assert res.json()["projects"] == ["nda"]


def test_chat_specs_and_workspace(tmp_path: Path):
    client, _, _ = make_client(tmp_path)
    res = client.put("/api/ck/chat-specs/s1", json={"capabilities": ["pagos", "UPPER", "pagos"]})
    assert res.json() == {"session_id": "s1", "capabilities": ["pagos"]}
    assert json.loads((tmp_path / "chat-specs.json").read_text(encoding="utf-8"))["sessions"] == {"s1": ["pagos"]}
    assert client.put("/api/ck/chat-specs/s1", json={}).status_code == 400
    assert client.get("/api/ck/chat-workspace/s1").json()["workspace"] == {"path": "C:/src/pagos"}
    assert client.get("/api/ck/chat-workspace/zz").json()["workspace"] is None


def test_a_spec_draft_uses_the_model_and_keeps_only_known_checks(tmp_path: Path):
    answer = "Aquí va:\n```json\n" + json.dumps(
        {
            "change_id": "Redondeo Céntimos",
            "why": "Evitar errores.",
            "capability": "pagos",
            "capability_meta": {"description": "x"},
            "requirements": [
                {"op": "added", "name": "Redondeo", "text": "El sistema DEBE redondear.", "scenarios": [{"name": "a", "when": "x", "then": ["y"], "checks": ["pytest", "inventado"]}]}
            ],
        }
    ) + "\n```"
    client, _, calls = make_client(tmp_path, answer=answer)
    res = client.post("/api/ck/specs-draft", json={"project_id": "pagos", "description": "redondear importes", "capability": "pagos"})
    assert res.status_code == 200, res.text
    body = res.json()
    assert body["model"] == "local/qwen"
    draft = body["draft"]
    assert draft["change_id"] == "redondeo-centimos"
    assert draft["capability_meta"] is None  # the capability already exists
    assert draft["requirements"][0]["scenarios"][0] == {"name": "a", "when": ["x"], "then": ["y"], "checks": ["pytest"]}
    assert "redondear importes" in calls["user"] and "pytest" in calls["user"]


def test_spec_drafts_are_local_only_and_never_for_nda_projects_outside_a_confidential_session(tmp_path: Path):
    remote, _, _ = make_client(tmp_path, base_url="http://my-pc.local")
    assert remote.post("/api/ck/specs-draft", json={"project_id": "pagos", "description": "x"}).status_code == 403
    client, _, calls = make_client(tmp_path, answer="{}")
    res = client.post("/api/ck/specs-draft", json={"project_id": "nda", "description": "x"})
    assert res.status_code == 403 and res.json()["error"].startswith("[confidencial]")
    assert not calls
    assert client.post("/api/ck/specs-draft", json={"project_id": "pagos", "description": " "}).status_code == 400


def test_modifying_a_requirement_keeps_its_exact_name():
    prompt = build_spec_prompt(REQ_CONTEXT, {"mode": "modify", "requirement_id": "pagos/importes", "description": "y"})
    draft = shape_spec_draft({"requirements": [{"name": "Otro", "text": "t"}, {"name": "B"}]}, REQ_CONTEXT, prompt)
    assert draft["capability"] == "pagos"
    assert [r["name"] for r in draft["requirements"]] == ["Importes"]
    assert draft["requirements"][0]["op"] == "modified"


def test_parse_spec_draft_errors():
    with pytest.raises(ValueError, match="objeto JSON"):
        parse_spec_draft("nada")
    with pytest.raises(ValueError, match="incompleto"):
        parse_spec_draft('{"a": "}')
    assert parse_spec_draft('x {"a": "}{"} y') == {"a": "}{"}


def test_hub_service_command_and_autostart(tmp_path: Path):
    cmd = hub_service_command("http://127.0.0.1:9000", "C:/ck", {"CK_HUB_DB_PATH": "D:/hub.db"})
    assert cmd[:5] == ["uv", "--directory", str(Path("C:/ck") / "hub"), "run", "ck-hub"]
    assert cmd[5:] == ["--db", "D:/hub.db", "serve", "--host", "127.0.0.1", "--port", "9000", "--workspace", "C:/ck"]
    assert not HubService("http://example.com:8765").autostart


@pytest.mark.anyio
async def test_the_hub_is_started_when_nothing_answers(tmp_path: Path):
    (tmp_path / "hub").mkdir()
    state = {"up": False}
    launched: list[list[str]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        if not state["up"]:
            raise httpx.ConnectError("down")
        return httpx.Response(200, json={"items": []})

    class Child:
        pid = 1

        def poll(self):
            return None

    def popen(cmd, **kwargs):
        launched.append(cmd)
        state["up"] = True
        return Child()

    hub = HubService("http://127.0.0.1:8765", str(tmp_path), transport=httpx.MockTransport(handler), popen=popen, timeout_s=5)
    assert await hub.ensure()
    assert launched and launched[0][-1] == str(tmp_path)

    missing = HubService("http://127.0.0.1:8765", "", transport=httpx.MockTransport(handler))
    state["up"] = False
    assert not await missing.ensure()
    assert "CK_REPO_DIR" in missing.last_error


@pytest.mark.anyio
async def test_the_hub_it_starts_gets_a_token(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    """CK-006: the hub always wants a token; the one MicroHarness starts gets one it makes up and sends."""
    monkeypatch.delenv("CK_HUB_TOKEN", raising=False)
    (tmp_path / "hub").mkdir()
    state: dict[str, Any] = {"token": None}
    seen: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        if state["token"] is None:
            raise httpx.ConnectError("down")
        seen.append(request.headers.get("authorization", ""))
        if request.headers.get("authorization") != f"Bearer {state['token']}":
            return httpx.Response(401, json={"error": "token"})
        return httpx.Response(200, json={"items": []})

    class Child:
        pid = 1

        def poll(self):
            return None

    def popen(cmd, **kwargs):
        state["token"] = kwargs["env"]["CK_HUB_TOKEN"]
        return Child()

    hub = HubService("http://127.0.0.1:8765", str(tmp_path), transport=httpx.MockTransport(handler), popen=popen,
                     timeout_s=5)
    assert await hub.ensure()
    assert state["token"] and len(state["token"]) >= 40 and seen[-1] == f"Bearer {state['token']}"


@pytest.mark.anyio
async def test_a_running_hub_without_our_token_is_read_from_its_file(tmp_path: Path,
                                                                       monkeypatch: pytest.MonkeyPatch):
    monkeypatch.delenv("CK_HUB_TOKEN", raising=False)
    monkeypatch.delenv("CK_HUB_DB_PATH", raising=False)
    fichero = tmp_path / "hub" / ".context-kernel" / "hub.token"
    fichero.parent.mkdir(parents=True)
    fichero.write_text("del-fichero\n", encoding="utf-8")

    def handler(request: httpx.Request) -> httpx.Response:
        ok = request.headers.get("authorization") == "Bearer del-fichero"
        return httpx.Response(200 if ok else 401, json={"items": []})

    hub = HubService("http://127.0.0.1:8765", str(tmp_path), autostart=False, transport=httpx.MockTransport(handler))
    assert await hub.ensure() and hub.token == "del-fichero"
    remote = HubService("http://10.0.0.5:8765", str(tmp_path), autostart=False, transport=httpx.MockTransport(handler))
    assert not await remote.healthy()  # a remote hub's token is never taken from this machine's files


def _as_platform_user(app: Any, role: str, projects: str, nda: bool = True) -> Any:
    """What `local_only`'s middleware leaves in the request for a request through the Plataforma's gateway."""
    from micro_harness.local_only import PLATFORM_NDA_SCOPE_KEY, PLATFORM_PROJECTS_SCOPE_KEY, PLATFORM_ROLE_SCOPE_KEY

    async def wrapped(scope, receive, send):
        if scope["type"] == "http":
            scope[PLATFORM_ROLE_SCOPE_KEY] = role
            scope[PLATFORM_PROJECTS_SCOPE_KEY] = projects
            scope[PLATFORM_NDA_SCOPE_KEY] = nda
        await app(scope, receive, send)

    return wrapped


@pytest.mark.parametrize("projects, visible", [("pagos", {"pagos"}), ("", set()), ("*", None)])
def test_a_platform_user_sees_only_the_projects_of_their_router_key(tmp_path: Path, projects: str, visible):
    client, seen, _ = make_client(tmp_path)
    every = {p["project_id"] for p in PROJECTS}
    restricted = TestClient(_as_platform_user(client.app, "desarrollador", projects), base_url="http://127.0.0.1")
    listed = {p["project_id"] for p in restricted.get("/api/ck/hub/api/projects").json()["items"]}
    assert listed == (every if visible is None else visible)
    other = next(iter(every - {"pagos"}), None)
    if other and visible is not None:
        before = len(seen)
        r = restricted.get(f"/api/ck/hub/api/projects/{other}/status")
        assert r.status_code == 403 and "tuyos" in r.json()["error"] and len(seen) == before  # never reaches the hub
        assert restricted.put("/api/ck/chat-projects/s1", json={"projects": [other]}).status_code == 403
    if visible is not None:
        assert restricted.get("/api/ck/hub/api/sessions").status_code == 403
    # An administrator (or no gateway) sees them all.
    admin = TestClient(_as_platform_user(client.app, "administrador", ""), base_url="http://127.0.0.1")
    assert {p["project_id"] for p in admin.get("/api/ck/hub/api/projects").json()["items"]} == every


@pytest.mark.parametrize("projects", ["*", "pagos,nda"])
def test_an_account_not_marked_nda_does_not_see_the_confidential_projects(tmp_path: Path, projects: str):
    client, seen, calls = make_client(tmp_path, answer="{}")
    write_selection(str(tmp_path / "chat-projects.json"), "s1", ["pagos", "nda"])

    def as_account(role: str, nda: bool) -> TestClient:
        return TestClient(_as_platform_user(client.app, role, projects, nda), base_url="http://127.0.0.1")

    dev = as_account("desarrollador", False)
    assert [p["project_id"] for p in dev.get("/api/ck/hub/api/projects").json()["items"]] == ["pagos"]
    assert dev.get("/api/ck/hub/api/projects/pagos/vault").status_code == 200
    for path in ("nda/vault", "nda/vault/note/contrato", "%6Eda/vault", "otro-que-el-hub-no-conoce/vault"):
        assert dev.get(f"/api/ck/hub/api/projects/{path}").status_code == 403, path
    assert not any("/nda" in req.url.path for req in seen)
    assert dev.get("/api/ck/chat-projects/s1").json()["projects"] == ["pagos"]
    assert dev.put("/api/ck/chat-projects/s1", json={"projects": ["nda"]}).status_code == 403
    for sees in (as_account("desarrollador", True), as_account("administrador", False)):
        assert [p["project_id"] for p in sees.get("/api/ck/hub/api/projects").json()["items"]] == ["pagos", "nda"]
        assert sees.get("/api/ck/hub/api/projects/nda/vault").status_code == 200
    draft = {"project_id": "pagos", "description": "Los importes, en céntimos"}
    for nda in (False, True):
        as_account("administrador", nda).post("/api/ck/specs-draft", json=draft)
        assert calls["private"] is nda
