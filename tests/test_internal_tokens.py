"""Internal tokens for a supervised MicroHarness (the Plataforma): `MICROHARNESS_INTERNAL_TOKEN` makes every request
carry `X-Internal-Token`, loopback included, and `CK_HUB_TOKEN` is sent to the hub as a bearer token."""
from __future__ import annotations

import asyncio

import httpx
import pytest
from fastapi import FastAPI, Request, WebSocket
from fastapi.testclient import TestClient
from starlette.websockets import WebSocketDisconnect

from micro_harness.ck_hub import HubService, is_local_request
from micro_harness.local_only import INTERNAL_TOKEN_HEADER, LocalOnlyMiddleware, is_remote_scope

LOCAL = "http://127.0.0.1:8787"


def _app() -> FastAPI:
    app = FastAPI()

    @app.get("/api/ping")
    async def ping() -> dict[str, bool]:
        return {"ok": True}

    @app.websocket("/ws")
    async def ws(socket: WebSocket) -> None:
        await socket.accept()
        await socket.send_text("hola")
        await socket.close()

    # The WebSocket test client always says `Host: testserver`.
    app.add_middleware(LocalOnlyMiddleware, extra_hosts=["testserver"], internal_token_env_var="MICROHARNESS_INTERNAL_TOKEN")
    return app


def test_with_the_variable_every_request_needs_the_internal_token(monkeypatch):
    monkeypatch.setenv("MICROHARNESS_INTERNAL_TOKEN", "secreto-interno")
    client = TestClient(_app(), base_url=LOCAL)
    assert client.get("/api/ping").status_code == 401
    assert client.get("/api/ping", headers={INTERNAL_TOKEN_HEADER: "otro"}).status_code == 401
    assert client.get("/api/ping", headers={"Authorization": "Bearer secreto-interno"}).status_code == 401
    assert client.get("/api/ping", headers={INTERNAL_TOKEN_HEADER: "secreto-interno"}).json() == {"ok": True}
    with pytest.raises(WebSocketDisconnect):
        with client.websocket_connect("/ws") as ws:
            ws.receive_text()
    with client.websocket_connect("/ws", headers={INTERNAL_TOKEN_HEADER: "secreto-interno"}) as ws:
        assert ws.receive_text() == "hola"


def test_without_the_variable_nothing_changes(monkeypatch):
    monkeypatch.delenv("MICROHARNESS_INTERNAL_TOKEN", raising=False)
    assert TestClient(_app(), base_url=LOCAL).get("/api/ping").json() == {"ok": True}
    monkeypatch.setenv("MICROHARNESS_INTERNAL_TOKEN", "  ")
    assert TestClient(_app(), base_url=LOCAL).get("/api/ping").json() == {"ok": True}


def test_the_hub_client_sends_ck_hub_token(monkeypatch):
    seen: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        return httpx.Response(200, json={"items": []})

    async def call(hub: HubService) -> None:
        async with hub.client() as c:
            await c.get("/api/projects")

    monkeypatch.setenv("CK_HUB_TOKEN", "token-del-hub")
    asyncio.run(call(HubService("http://127.0.0.1:8765", autostart=False, transport=httpx.MockTransport(handler))))
    assert seen[-1].headers["authorization"] == "Bearer token-del-hub"
    monkeypatch.delenv("CK_HUB_TOKEN")
    asyncio.run(call(HubService("http://127.0.0.1:8765", autostart=False, transport=httpx.MockTransport(handler))))
    assert "authorization" not in seen[-1].headers


def _role_app() -> FastAPI:
    app = FastAPI()

    @app.get("/api/who")
    async def who(request: Request) -> dict[str, bool]:
        return {"remote": is_remote_scope(request.scope), "local": is_local_request(request)}

    @app.put("/api/agent/config")
    async def config() -> dict[str, bool]:
        return {"ok": True}

    app.add_middleware(LocalOnlyMiddleware, extra_hosts=["testserver"], lan_restricted_prefixes=("PUT /api/agent/config",),
                       internal_token_env_var="MICROHARNESS_INTERNAL_TOKEN")
    return app


def test_the_gateway_role_only_takes_rights_away(monkeypatch):
    monkeypatch.setenv("MICROHARNESS_INTERNAL_TOKEN", "secreto-interno")
    client = TestClient(_role_app(), base_url=LOCAL)
    base = {INTERNAL_TOKEN_HEADER: "secreto-interno"}
    assert client.get("/api/who", headers=base).json() == {"remote": False, "local": True}
    assert client.put("/api/agent/config", headers=base).json() == {"ok": True}
    admin = {**base, "X-Plataforma-Rol": "administrador"}
    assert client.get("/api/who", headers=admin).json() == {"remote": False, "local": True}
    assert client.put("/api/agent/config", headers=admin).status_code == 200
    for role in ("desarrollador", "lector", "Otro"):
        headers = {**base, "X-Plataforma-Rol": role}
        # Counts as remote (workspaces, the hub's local-only actions) and the administration routes are refused,
        # though there is no LAN token: the header can only downgrade.
        assert client.get("/api/who", headers=headers).json() == {"remote": True, "local": False}
        assert client.put("/api/agent/config", headers=headers).status_code == 403
