"""OmniLLm's router on another company machine: declared, private, and verified as an NDA key."""
from __future__ import annotations

import asyncio
from pathlib import Path

import httpx
import pytest

from micro_harness import context_kernel as ck
from micro_harness.context_kernel import (
    is_verified_confidential_endpoint,
    remote_router_error,
    set_remote_routers,
    verify_remote_router,
    with_confidential_header,
)
from micro_harness.engine import AgentHarness, EndpointInfo

ROUTER = "http://192.168.1.10:7870"


@pytest.fixture(autouse=True)
def clean_routers():
    set_remote_routers([])
    ck._remote_verified.clear()
    yield
    set_remote_routers([])
    ck._remote_verified.clear()


def _router(nda: bool, seen: list[httpx.Request] | None = None, status: int = 200) -> httpx.MockTransport:
    def handler(request: httpx.Request) -> httpx.Response:
        if seen is not None:
            seen.append(request)
        if request.url.path != "/v1/omnillm/client" or request.headers.get("authorization") != "Bearer omk_x":
            return httpx.Response(401, json={"error": {"code": "invalid_api_key"}})
        return httpx.Response(status, json={"object": "omnillm.client", "id": "portatil", "nda": nda})

    return httpx.MockTransport(handler)


def _ep(url: str = ROUTER + "/v1", key: str = "omk_x") -> EndpointInfo:
    return EndpointInfo(base_url=url, api_key=key, model="omnillm")


def test_only_private_machines_can_be_declared():
    assert remote_router_error(ROUTER) == ""
    assert remote_router_error("http://servidor.lan:7870") == ""  # its addresses are checked when verified
    assert "pública" in remote_router_error("http://8.8.8.8:7870")
    assert "este equipo" in remote_router_error("http://127.0.0.1:7870")
    assert remote_router_error("ftp://192.168.1.10")


def test_an_nda_key_on_a_declared_router_is_verified():
    set_remote_routers([ROUTER])
    seen: list[httpx.Request] = []
    ep = _ep()
    assert not is_verified_confidential_endpoint(ep)
    assert asyncio.run(verify_remote_router(ep, transport=_router(True, seen)))
    assert is_verified_confidential_endpoint(ep)
    assert str(seen[0].url) == ROUTER + "/v1/omnillm/client"
    # Cached: the next turn doesn't ask again.
    assert asyncio.run(verify_remote_router(ep, transport=_router(True, seen))) and len(seen) == 1
    # Another key isn't covered by that answer.
    assert not is_verified_confidential_endpoint(_ep(key="omk_otra"))
    # The confidential header goes to it too.
    assert with_confidential_header(ep).extra_headers[ck.CONFIDENTIAL_HEADER] == "1"


def test_a_key_that_is_not_nda_is_never_verified():
    set_remote_routers([ROUTER])
    assert not asyncio.run(verify_remote_router(_ep(), transport=_router(False)))
    assert not asyncio.run(verify_remote_router(_ep(key="omk_mala"), transport=_router(True)))
    assert not asyncio.run(verify_remote_router(_ep(), transport=_router(True, status=500)))
    assert not is_verified_confidential_endpoint(_ep())


def test_an_undeclared_router_is_never_asked():
    seen: list[httpx.Request] = []
    assert not asyncio.run(verify_remote_router(_ep(), transport=_router(True, seen)))
    assert seen == [] and not is_verified_confidential_endpoint(_ep())
    set_remote_routers([ROUTER])
    assert not asyncio.run(verify_remote_router(_ep("http://192.168.1.11:7870/v1"), transport=_router(True, seen)))
    assert seen == []


def test_a_name_resolving_to_a_public_address_is_refused(monkeypatch: pytest.MonkeyPatch):
    set_remote_routers(["http://servidor.lan:7870"])
    monkeypatch.setattr(ck.socket, "getaddrinfo", lambda *a, **k: [(2, 1, 6, "", ("8.8.8.8", 7870))])
    seen: list[httpx.Request] = []
    assert not asyncio.run(verify_remote_router(_ep("http://servidor.lan:7870/v1"), transport=_router(True, seen)))
    assert seen == []
    monkeypatch.setattr(ck.socket, "getaddrinfo", lambda *a, **k: [(2, 1, 6, "", ("192.168.1.10", 7870))])
    assert asyncio.run(verify_remote_router(_ep("http://servidor.lan:7870/v1"), transport=_router(True, seen)))


def test_changing_the_declared_routers_forgets_past_answers():
    set_remote_routers([ROUTER])
    assert asyncio.run(verify_remote_router(_ep(), transport=_router(True)))
    set_remote_routers([ROUTER, "http://192.168.1.11:7870"])
    assert not is_verified_confidential_endpoint(_ep())


def test_the_settings_declare_the_routers(tmp_path: Path):
    harness = AgentHarness(agent_dir=tmp_path / "agent", default_workspace=tmp_path)
    cfg = harness.get_config()
    cfg.omnillm_remote_routers = [ROUTER, "http://8.8.8.8:7870"]
    harness.save_config(cfg)
    assert ck.is_remote_router_endpoint(ROUTER + "/v1")
    assert not ck.is_remote_router_endpoint("http://8.8.8.8:7870/v1")  # never a public one


def test_the_api_refuses_a_public_router(tmp_path: Path):
    from fastapi import FastAPI
    from fastapi.testclient import TestClient

    from micro_harness.router import create_agent_router

    harness = AgentHarness(agent_dir=tmp_path / "agent", default_workspace=tmp_path)
    app = FastAPI()
    app.include_router(create_agent_router(harness, lambda: EndpointInfo(base_url="")), prefix="/api/agent")
    c = TestClient(app, base_url="http://127.0.0.1:8787")
    body = c.get("/api/agent/config").json()
    body["omnillm_remote_routers"] = ["http://8.8.8.8:7870"]
    r = c.put("/api/agent/config", json=body)
    assert r.status_code == 400 and "pública" in r.json()["detail"]
    body["omnillm_remote_routers"] = [ROUTER]
    assert c.put("/api/agent/config", json=body).status_code == 200
