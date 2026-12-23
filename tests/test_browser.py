from __future__ import annotations

import base64
import socket
from pathlib import Path
from typing import Any

import pytest
from fastapi.testclient import TestClient

from micro_harness.__main__ import build_standalone_app
from micro_harness.browser import NativeBrowserManager, find_chromium_binary

FAKE_PNG = b"\x89PNG\r\n\x1a\n\x00\x00\x00\rIHDR\x00\x00\x00\x01\x00\x00\x00\x01\x08\x06\x00\x00\x00\x1f\x15c4"


def test_find_chromium_binary_custom_path(tmp_path: Path):
    fake_bin = tmp_path / "chrome.exe"
    fake_bin.write_text("bin", encoding="utf-8")
    assert find_chromium_binary(str(fake_bin)) == str(fake_bin)


def test_screenshot_path_traversal_protection(tmp_path: Path):
    mgr = NativeBrowserManager(tmp_path / "agent")
    shot = mgr.shots_dir / "shot_123.png"
    shot.write_bytes(FAKE_PNG)
    outside = tmp_path / "secret.png"
    outside.write_bytes(FAKE_PNG)

    assert mgr.resolve_screenshot_path("shot_123.png") == shot.resolve()
    assert mgr.resolve_screenshot_path("../secret.png") is None
    assert mgr.resolve_screenshot_path("..\\secret.png") is None
    assert mgr.resolve_screenshot_path("not_png.txt") is None


@pytest.mark.anyio
async def test_browser_actions_with_mocked_cdp(monkeypatch, tmp_path: Path):
    mgr = NativeBrowserManager(tmp_path / "agent")
    calls: list[tuple[str, dict[str, Any]]] = []
    fake_tabs = [
        {"index": 0, "id": "t1", "title": "Example", "url": "https://example.com", "ws_url": "ws://fake/1", "active": True}
    ]

    async def fake_ensure(headless: bool, custom_binary: str = "") -> None:
        mgr.headless = headless
        mgr._port = 9222
        mgr._target_id = "t1"
        mgr._ws = object()

    async def fake_refresh_tabs():
        mgr.tabs = list(fake_tabs)
        return mgr.tabs

    async def fake_cdp(method: str, params: dict[str, Any] | None = None, timeout: float = 20.0):
        p = params or {}
        calls.append((method, p))
        if method == "Target.createBrowserContext":
            return {"browserContextId": "ctx-1"}
        if method == "Target.createTarget":
            return {"targetId": "t1"}
        if method == "Runtime.evaluate":
            expr = p.get("expression", "")
            if "MAX_ITEMS" in expr:
                return {
                    "result": {
                        "value": {
                            "url": "https://example.com",
                            "title": "Example Domain",
                            "scrollY": 0,
                            "scrollHeight": 900,
                            "viewportWidth": 1280,
                            "viewportHeight": 800,
                            "visibleText": "Example Domain content",
                            "elements": [
                                {"ref": 1, "tag": "input", "role": "", "type": "text", "text": "", "placeholder": "Search", "href": "", "value": "", "x": 10, "y": 20, "width": 100, "height": 30},
                                {"ref": 2, "tag": "a", "role": "", "type": "", "text": "More info", "placeholder": "", "href": "https://iana.org", "value": "", "x": 50, "y": 90, "width": 80, "height": 20},
                            ],
                        }
                    }
                }
            if "data-mh-ref" in expr:
                return {"result": {"value": {"x": 90, "y": 100}}}
            if "1 + 1" in expr:
                return {"result": {"value": 2}}
            return {"result": {"value": "complete"}}
        if method == "Page.captureScreenshot":
            return {"data": base64.b64encode(FAKE_PNG).decode("ascii")}
        if method == "Page.getNavigationHistory":
            return {"currentIndex": 1, "entries": [{"id": 1}, {"id": 2}]}
        return {}

    async def fake_close_internal():
        mgr._ws = None
        mgr._port = 0

    monkeypatch.setattr(mgr, "_ensure_browser", fake_ensure)
    monkeypatch.setattr(mgr, "_refresh_tabs", fake_refresh_tabs)
    monkeypatch.setattr(mgr, "_cdp", fake_cdp)
    monkeypatch.setattr(mgr, "_browser_cdp", fake_cdp)
    monkeypatch.setattr(mgr, "_close_internal", fake_close_internal)
    monkeypatch.setattr(
        "micro_harness.browser.socket.getaddrinfo",
        lambda host, *a, **k: [(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("93.184.216.34", 0))],
    )

    r_open = await mgr.execute_action({"action": "open", "url": "example.com"})
    assert r_open.ok is True
    assert "Example Domain" in r_open.output
    assert "[2] <a>" in r_open.output
    assert r_open.screenshot_url.startswith("/api/agent/browser/screenshots/shot_")

    r_shot = await mgr.execute_action({"action": "screenshot", "annotate": True})
    assert r_shot.ok is True
    assert r_shot.attach_image is True
    assert any(m == "Runtime.evaluate" and "mh-som-overlay" in p.get("expression", "") for m, p in calls)

    r_click = await mgr.execute_action({"action": "click", "ref": 2})
    assert r_click.ok is True
    assert any(m == "Input.dispatchMouseEvent" and p.get("type") == "mousePressed" for m, p in calls)

    r_type = await mgr.execute_action({"action": "type", "ref": 1, "text": "hola", "submit": True})
    assert r_type.ok is True
    assert any(m == "Input.insertText" and p.get("text") == "hola" for m, p in calls)

    r_press = await mgr.execute_action({"action": "press", "key": "Escape"})
    assert r_press.ok is True

    r_scroll = await mgr.execute_action({"action": "scroll", "direction": "down", "amount": 400})
    assert r_scroll.ok is True

    r_eval = await mgr.execute_action({"action": "eval", "script": "1 + 1"})
    assert r_eval.ok is True and "2" in r_eval.output

    r_back = await mgr.execute_action({"action": "back"})
    assert r_back.ok is True

    r_tabs = await mgr.execute_action({"action": "tabs", "subaction": "list"})
    assert r_tabs.ok is True and "Example" in r_tabs.output

    r_close = await mgr.execute_action({"action": "close"})
    assert r_close.ok is True


def test_browser_rest_endpoints(tmp_path: Path):
    app = build_standalone_app(agent_dir=tmp_path / "agent", workspace=tmp_path)
    mgr: NativeBrowserManager = app.state.harness.browser
    shot = mgr.shots_dir / "shot_test.png"
    shot.write_bytes(FAKE_PNG)
    mgr.last_screenshot_file = "shot_test.png"

    with TestClient(app, base_url="http://127.0.0.1:8787") as client:
        st = client.get("/api/agent/browser/state")
        assert st.status_code == 200
        assert st.json()["last_screenshot_url"] == "/api/agent/browser/screenshots/shot_test.png"

        img = client.get("/api/agent/browser/screenshots/shot_test.png")
        assert img.status_code == 200 and img.content == FAKE_PNG

        bad = client.get("/api/agent/browser/screenshots/..%2fsecret.png")
        assert bad.status_code == 404

        close_res = client.post("/api/agent/browser/action", json={"action": "close"})
        assert close_res.status_code == 200 and close_res.json()["ok"] is True
