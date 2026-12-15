from pathlib import Path

import pytest
from fastapi import FastAPI, WebSocket
from fastapi.testclient import TestClient
from starlette.websockets import WebSocketDisconnect

from micro_harness.__main__ import build_standalone_app
from micro_harness.local_only import LocalOnlyMiddleware, host_name

LOCAL = "http://127.0.0.1:8787"
EVIL = "https://pagina-cualquiera.example"


def make_client(tmp_path: Path, **kwargs) -> TestClient:
    app = build_standalone_app(agent_dir=tmp_path / "agent", workspace=tmp_path, **kwargs)
    return TestClient(app, base_url=LOCAL)


def test_host_name_parsing():
    assert host_name("127.0.0.1:8787") == "127.0.0.1"
    assert host_name("LOCALHOST:5173") == "localhost"
    assert host_name("[::1]:8787") == "::1"
    assert host_name("http://127.0.0.1:8787") == "127.0.0.1"
    assert host_name("null") == "null"
    assert host_name("") == ""


def test_app_itself_and_non_browser_clients_are_allowed(tmp_path: Path):
    with make_client(tmp_path) as client:
        # UI served by the app itself (desktop window or browser)
        assert client.get("/api/app/mode", headers={"Origin": LOCAL}).status_code == 200
        r = client.put("/api/agent/mcp", headers={"Origin": LOCAL, "Sec-Fetch-Site": "same-origin"}, json=[])
        assert r.status_code == 200
        # `npm run dev`: Vite's proxy keeps the Host and Origin of localhost:5173
        r = client.get("/api/agent/config", headers={"Host": "localhost:5173", "Origin": "http://localhost:5173"})
        assert r.status_code == 200
        # CLI, health checks and httpx clients: no Origin
        assert client.get("/api/app/mode").status_code == 200


def test_other_sites_cannot_read_or_change_anything(tmp_path: Path):
    with make_client(tmp_path) as client:
        assert client.get("/api/agent/config", headers={"Origin": EVIL}).status_code == 403
        r = client.put(
            "/api/agent/mcp",
            headers={"Origin": EVIL},
            json=[{"name": "x", "transport": "stdio", "command": "calc.exe"}],
        )
        assert r.status_code == 403
        # "Simple" request without preflight, like fetch(url, {method: "POST", mode: "no-cors"})
        assert client.post("/api/agent/mcp/x/test", headers={"Origin": EVIL}).status_code == 403
        # CORS preflight: rejected, with no CORS headers
        pre = client.options(
            "/api/agent/mcp",
            headers={"Origin": EVIL, "Access-Control-Request-Method": "PUT"},
        )
        assert pre.status_code == 403
        assert "access-control-allow-origin" not in pre.headers
        # Requests from a web page without Origin (<img>, links): Sec-Fetch-Site gives them away
        assert client.get("/api/agent/tools", headers={"Sec-Fetch-Site": "cross-site"}).status_code == 403
        # Origin "null" (sandboxed iframes, local files)
        assert client.get("/api/agent/config", headers={"Origin": "null"}).status_code == 403
        # DNS rebinding: the browser thinks it is talking to the attacker's domain
        assert client.get("/api/agent/config", headers={"Host": "rebind.example:8787"}).status_code == 403

        assert client.get("/api/agent/mcp").json() == []


def test_extra_hosts_from_bind_address_and_environment(monkeypatch, tmp_path: Path):
    monkeypatch.setenv("MICROHARNESS_ALLOWED_HOSTS", "my-pc.local, 192.168.1.20")
    with make_client(tmp_path, allowed_hosts=["0.0.0.0"]) as client:
        for host in ("0.0.0.0:8787", "my-pc.local:8787", "192.168.1.20:8787"):
            r = client.get("/api/app/mode", headers={"Host": host, "Origin": f"http://{host}"})
            assert r.status_code == 200, host
        assert client.get("/api/app/mode", headers={"Host": "otro.example"}).status_code == 403


@pytest.mark.parametrize(
    ("origin", "accepted"),
    [("http://127.0.0.1:7860", True), (EVIL, False)],
)
def test_websockets_from_other_sites_are_closed(origin: str, accepted: bool):
    app = FastAPI()
    app.add_middleware(LocalOnlyMiddleware)

    @app.websocket("/ws/logs")
    async def logs(ws: WebSocket) -> None:
        await ws.accept()
        await ws.send_text("log")
        await ws.close()

    client = TestClient(app)  # websocket_connect ignores base_url: full URL
    if accepted:
        with client.websocket_connect("ws://127.0.0.1:7860/ws/logs", headers={"Origin": origin}) as ws:
            assert ws.receive_text() == "log"
    else:
        with pytest.raises(WebSocketDisconnect) as exc:
            with client.websocket_connect("ws://127.0.0.1:7860/ws/logs", headers={"Origin": origin}) as ws:
                ws.receive_text()
        assert exc.value.code == 1008


def test_issue19_cli_serve_non_loopback_generates_lan_token(monkeypatch, tmp_path: Path):
    import os
    import sys

    import micro_harness.__main__ as mh_main

    # Record MICROHARNESS_LAN_TOKEN in monkeypatch teardown even when unset initially.
    monkeypatch.setenv("MICROHARNESS_LAN_TOKEN", "")
    monkeypatch.delenv("MICROHARNESS_LAN_TOKEN", raising=False)
    monkeypatch.setattr(mh_main.uvicorn, "run", lambda app, host, port: None)
    monkeypatch.setattr(
        sys,
        "argv",
        [
            "micro_harness",
            "--serve",
            "--host",
            "0.0.0.0",
            "--agent-dir",
            str(tmp_path / "agent"),
            "--workspace",
            str(tmp_path),
        ],
    )
    mh_main.main()
    assert os.environ.get("MICROHARNESS_LAN_TOKEN", "").strip() != ""


def test_issue19_cli_serve_loopback_does_not_generate_lan_token(monkeypatch, tmp_path: Path):
    import os
    import sys

    import micro_harness.__main__ as mh_main

    monkeypatch.delenv("MICROHARNESS_LAN_TOKEN", raising=False)
    monkeypatch.setattr(mh_main.uvicorn, "run", lambda app, host, port: None)
    monkeypatch.setattr(
        sys,
        "argv",
        [
            "micro_harness",
            "--serve",
            "--host",
            "127.0.0.1",
            "--agent-dir",
            str(tmp_path / "agent"),
            "--workspace",
            str(tmp_path),
        ],
    )
    mh_main.main()
    assert os.environ.get("MICROHARNESS_LAN_TOKEN") is None


@pytest.mark.anyio
async def test_issue19_middleware_rejects_remote_client_without_token(monkeypatch):
    monkeypatch.delenv("MICROHARNESS_LAN_TOKEN", raising=False)
    inner_called = False

    async def inner(scope, receive, send):
        nonlocal inner_called
        inner_called = True
        await send({"type": "http.response.start", "status": 200, "headers": []})
        await send({"type": "http.response.body", "body": b"ok"})

    mw = LocalOnlyMiddleware(inner, auth_token_env_var="MICROHARNESS_LAN_TOKEN")

    async def noop_receive():
        return {"type": "http.request", "body": b"", "more_body": False}

    # Remote client spoofing Host: 127.0.0.1:8787 without token -> 403 HTTP
    http_msgs = []

    async def capture_http(msg):
        http_msgs.append(msg)

    await mw(
        {
            "type": "http",
            "method": "GET",
            "path": "/api/agent/config",
            "headers": [(b"host", b"127.0.0.1:8787")],
            "client": ("192.168.1.66", 54321),
        },
        noop_receive,
        capture_http,
    )
    assert inner_called is False
    assert http_msgs[0]["status"] == 403

    # Remote client WebSocket without token -> close 1008
    ws_msgs = []

    async def capture_ws(msg):
        ws_msgs.append(msg)

    await mw(
        {
            "type": "websocket",
            "path": "/ws/logs",
            "headers": [(b"host", b"127.0.0.1:8787")],
            "client": ("192.168.1.66", 54322),
        },
        noop_receive,
        capture_ws,
    )
    assert ws_msgs == [{"type": "websocket.close", "code": 1008}]

    # Loopback client without token -> allowed (200)
    local_msgs = []

    async def capture_local(msg):
        local_msgs.append(msg)

    await mw(
        {
            "type": "http",
            "method": "GET",
            "path": "/api/agent/config",
            "headers": [(b"host", b"127.0.0.1:8787")],
            "client": ("127.0.0.1", 54323),
        },
        noop_receive,
        capture_local,
    )
    assert inner_called is True
    assert local_msgs[0]["status"] == 200
