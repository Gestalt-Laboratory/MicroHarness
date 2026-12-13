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
