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


def test_issue19_cli_serve_non_loopback_generates_lan_token(monkeypatch, tmp_path: Path, capsys):
    import os
    import sys

    import micro_harness.__main__ as mh_main

    # Record env vars in monkeypatch teardown so they don't leak to subsequent tests.
    monkeypatch.setenv("MICROHARNESS_LAN_TOKEN", "")
    monkeypatch.delenv("MICROHARNESS_LAN_TOKEN", raising=False)
    monkeypatch.delenv("MICROHARNESS_ALLOWED_ORIGINS", raising=False)
    monkeypatch.delenv("MICROHARNESS_ALLOWED_HOSTS", raising=False)
    captured: dict = {}

    def fake_run(app, host, port, **kwargs):
        captured["host"] = host
        captured["port"] = port
        captured["kwargs"] = kwargs

    monkeypatch.setattr(mh_main.uvicorn, "run", fake_run)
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
    tok = os.environ.get("MICROHARNESS_LAN_TOKEN", "").strip()
    assert tok != ""
    out = capsys.readouterr().out
    assert "?token=" not in out
    assert f"/?token={tok}" not in out


def test_issue19_cli_serve_loopback_does_not_generate_lan_token(monkeypatch, tmp_path: Path):
    import os
    import sys

    import micro_harness.__main__ as mh_main

    monkeypatch.delenv("MICROHARNESS_LAN_TOKEN", raising=False)
    monkeypatch.setattr(mh_main.uvicorn, "run", lambda app, host, port, timeout_graceful_shutdown: None)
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


def test_issue21_distinct_cookie_names_for_omnillm_and_microharness(monkeypatch, tmp_path: Path):
    from micro_harness.local_only import LAN_TOKEN_COOKIE, MICROHARNESS_LAN_TOKEN_COOKIE

    assert LAN_TOKEN_COOKIE != MICROHARNESS_LAN_TOKEN_COOKIE

    monkeypatch.setenv("MICROHARNESS_LAN_TOKEN", "mh-secret-token")
    mh_app = build_standalone_app(agent_dir=tmp_path / "agent", workspace=tmp_path)

    omni_app = FastAPI()

    @omni_app.get("/api/ping")
    def omni_ping():
        return {"ok": True}

    omni_app.add_middleware(LocalOnlyMiddleware, auth_token="omni-secret-token")

    with TestClient(mh_app, base_url=LOCAL) as mh_client, TestClient(omni_app, base_url=LOCAL) as omni_client:
        r_mh = mh_client.post("/_lan_auth", json={"token": "mh-secret-token"})
        assert r_mh.status_code == 200
        assert MICROHARNESS_LAN_TOKEN_COOKIE in r_mh.cookies
        assert LAN_TOKEN_COOKIE not in r_mh.cookies

        r_omni = omni_client.post("/_lan_auth", json={"token": "omni-secret-token"})
        assert r_omni.status_code == 200
        assert LAN_TOKEN_COOKIE in r_omni.cookies
        assert MICROHARNESS_LAN_TOKEN_COOKIE not in r_omni.cookies

        # Cross-cookie from OmniLLm must not authenticate MicroHarness and vice versa
        mh_client.cookies.clear()
        omni_client.cookies.clear()
        mh_client.cookies.set(LAN_TOKEN_COOKIE, "mh-secret-token")
        assert mh_client.get("/api/app/mode").status_code == 401
        mh_client.cookies.clear()
        mh_client.cookies.set(MICROHARNESS_LAN_TOKEN_COOKIE, "mh-secret-token")
        assert mh_client.get("/api/app/mode").status_code == 200

        omni_client.cookies.set(MICROHARNESS_LAN_TOKEN_COOKIE, "omni-secret-token")
        assert omni_client.get("/api/ping").status_code == 401
        omni_client.cookies.clear()
        omni_client.cookies.set(LAN_TOKEN_COOKIE, "omni-secret-token")
        assert omni_client.get("/api/ping").status_code == 200


def test_issue21_post_token_exchange_and_cleartext_warning(monkeypatch, tmp_path: Path):
    from micro_harness.local_only import MICROHARNESS_LAN_TOKEN_COOKIE

    monkeypatch.setenv("MICROHARNESS_LAN_TOKEN", "lan-post-secret")
    app = build_standalone_app(agent_dir=tmp_path / "agent", workspace=tmp_path)

    with TestClient(app, base_url=LOCAL) as client:
        # Query-string token must NOT authenticate or set cookies (CWE-598)
        r_qs = client.get("/?token=lan-post-secret", headers={"Accept": "text/html"}, follow_redirects=False)
        assert r_qs.status_code == 401
        assert "set-cookie" not in {k.lower() for k in r_qs.headers}
        assert 'method="post"' in r_qs.text.lower()
        assert 'action="/_lan_auth"' in r_qs.text
        assert "sin cifrar" in r_qs.text.lower() or "sin tls" in r_qs.text.lower()
        assert "lan-post-secret" not in r_qs.text

        # Wrong token on POST is rejected
        r_bad = client.post(
            "/_lan_auth",
            data={"token": "wrong", "next": "/"},
            headers={"Origin": LOCAL},
            follow_redirects=False,
        )
        assert r_bad.status_code == 401
        assert "set-cookie" not in {k.lower() for k in r_bad.headers}

        # Valid token on POST sets HttpOnly; SameSite=Strict cookie and safely sanitizes next
        r_ok = client.post(
            "/_lan_auth",
            data={"token": "lan-post-secret", "next": "//evil.example/steal"},
            headers={"Origin": LOCAL},
            follow_redirects=False,
        )
        assert r_ok.status_code == 303
        assert r_ok.headers["location"] == "/"
        set_cookie = r_ok.headers["set-cookie"]
        assert f"{MICROHARNESS_LAN_TOKEN_COOKIE}=lan-post-secret" in set_cookie
        assert "HttpOnly" in set_cookie
        assert "SameSite=Strict" in set_cookie
        assert "Secure" not in set_cookie

        client.cookies.clear()
        client.cookies.set(MICROHARNESS_LAN_TOKEN_COOKIE, "lan-post-secret")
        r_mode = client.get("/api/app/mode")
        assert r_mode.status_code == 200
        assert r_mode.json()["lan_token_enabled"] is True

    # Over HTTPS: Secure flag must be set and cleartext HTTP warning absent on login page
    with TestClient(app, base_url="https://127.0.0.1:8787") as https_client:
        r_login = https_client.get("/", headers={"Accept": "text/html"})
        assert r_login.status_code == 401
        assert "HTTP sin cifrar" not in r_login.text
        r_https = https_client.post(
            "/_lan_auth",
            data={"token": "lan-post-secret", "next": "/chat?tab=1"},
            headers={"Origin": "https://127.0.0.1:8787"},
            follow_redirects=False,
        )
        assert r_https.status_code == 303
        assert r_https.headers["location"] == "/chat?tab=1"
        assert "Secure" in r_https.headers["set-cookie"]


def test_issue21_uvicorn_access_log_redacts_tokens(monkeypatch):
    import logging

    import uvicorn.logging

    from micro_harness.local_only import install_uvicorn_token_log_filter

    secret = "super-secret-lan-token-xyz"
    monkeypatch.setenv("MICROHARNESS_LAN_TOKEN", secret)
    flt = install_uvicorn_token_log_filter()
    access_logger = logging.getLogger("uvicorn.access")
    assert flt in access_logger.filters

    formatter = uvicorn.logging.AccessFormatter("%(client_addr)s - \"%(request_line)s\" %(status_code)s", use_colors=False)
    rec = access_logger.makeRecord(
        "uvicorn.access",
        logging.INFO,
        __file__,
        1,
        '%s - "%s %s HTTP/%s" %d',
        ("192.168.1.50:54321", "GET", f"/?token={secret}&foo=1", "1.1", 401),
        None,
    )
    assert bool(access_logger.filter(rec)) is True
    rendered = formatter.format(rec)
    assert secret not in rendered
    assert "token=REDACTED" in rendered

    # Also redacts literal token and websocket subprotocol token if logged
    rec2 = access_logger.makeRecord(
        "uvicorn.access",
        logging.INFO,
        __file__,
        1,
        "subprotocol=bearer.%s token=%s",
        (secret, secret),
        None,
    )
    assert bool(access_logger.filter(rec2)) is True
    rendered2 = rec2.getMessage()
    assert secret not in rendered2


def test_issue21_tls_self_signed_cert_and_no_tls_banner(monkeypatch, tmp_path: Path, capsys):
    import os
    import re
    import ssl
    import sys

    import micro_harness.__main__ as mh_main
    from micro_harness.local_only import _find_openssl_bin, ensure_lan_tls_cert

    if _find_openssl_bin():
        tls_res = ensure_lan_tls_cert(tmp_path / "tls", extra_hosts=["0.0.0.0", "192.168.1.44"])
        assert tls_res is not None
        cert_path, key_path, fingerprint = tls_res
        assert cert_path.is_file()
        assert key_path.is_file()
        assert re.fullmatch(r"([0-9A-F]{2}:){31}[0-9A-F]{2}", fingerprint)
        if os.name != "nt":
            assert (key_path.stat().st_mode & 0o777) == 0o600
        ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
        ctx.load_cert_chain(certfile=str(cert_path), keyfile=str(key_path))

    # --serve with --no-tls prints cleartext warning and omits ?token= from URLs
    monkeypatch.setenv("MICROHARNESS_LAN_TOKEN", "fixed-lan-tok")
    monkeypatch.delenv("MICROHARNESS_ALLOWED_ORIGINS", raising=False)
    monkeypatch.delenv("MICROHARNESS_ALLOWED_HOSTS", raising=False)
    captured: dict = {}

    def fake_run(app, host, port, **kwargs):
        captured["kwargs"] = kwargs

    monkeypatch.setattr(mh_main.uvicorn, "run", fake_run)
    monkeypatch.setattr(
        sys,
        "argv",
        [
            "micro_harness",
            "--serve",
            "--host",
            "0.0.0.0",
            "--no-tls",
            "--agent-dir",
            str(tmp_path / "agent2"),
            "--workspace",
            str(tmp_path),
        ],
    )
    mh_main.main()
    assert "ssl_certfile" not in captured["kwargs"]
    out = capsys.readouterr().out
    assert "SIN TLS" in out or "en claro" in out.lower()
    assert "?token=" not in out
    assert "fixed-lan-tok" in out


def test_issue21_launch_micro_harness_has_no_query_token_in_url():
    import launch_micro_harness

    src = Path(launch_micro_harness.__file__).read_text(encoding="utf-8")
    assert "?token=" not in src
