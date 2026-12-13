from __future__ import annotations

from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from micro_harness.__main__ import build_standalone_app
from micro_harness.version import APP_VERSION as MICROHARNESS_VERSION
from micro_harness.updater import (
    UpdateManager,
    is_newer_version,
    parse_semver,
    safe_download_target,
    select_release_asset,
    validate_release_asset_url,
)


def test_semver_comparison():
    assert parse_semver("v1.0.1") == (1, 0, 1)
    assert is_newer_version("v1.0.2", "1.0.1") is True
    assert is_newer_version("v1.0.1", "1.0.1") is False


def test_select_release_asset():
    assets = [
        {"name": "MicroHarness-Setup-1.0.2.exe", "browser_download_url": "https://github.com/cobraneeo/MicroHarness/releases/download/v1.0.2/MicroHarness-Setup-1.0.2.exe", "size": 50},
        {"name": "MicroHarness-1.0.2-macos-arm64.dmg", "browser_download_url": "https://github.com/cobraneeo/MicroHarness/releases/download/v1.0.2/MicroHarness-1.0.2-macos-arm64.dmg", "size": 70},
        {"name": "MicroHarness-1.0.2-linux-x86_64.AppImage", "browser_download_url": "https://github.com/cobraneeo/MicroHarness/releases/download/v1.0.2/MicroHarness-1.0.2-linux-x86_64.AppImage", "size": 80},
    ]
    assert select_release_asset(assets, "MicroHarness", plat="win32")["name"] == "MicroHarness-Setup-1.0.2.exe"
    assert select_release_asset(assets, "MicroHarness", plat="darwin", arch="arm64")["name"] == "MicroHarness-1.0.2-macos-arm64.dmg"
    assert select_release_asset(assets, "MicroHarness", plat="linux")["name"] == "MicroHarness-1.0.2-linux-x86_64.AppImage"


def test_url_and_path_validation(tmp_path: Path):
    ok = "https://github.com/cobraneeo/MicroHarness/releases/download/v1.0.2/MicroHarness-Setup-1.0.2.exe"
    assert validate_release_asset_url(ok, "cobraneeo/MicroHarness") == ok
    with pytest.raises(ValueError):
        validate_release_asset_url("https://evil.example/evil.exe", "cobraneeo/MicroHarness")
    with pytest.raises(ValueError):
        safe_download_target(tmp_path / "updates", "..")


def test_microharness_updates_endpoints_and_local_only(tmp_path: Path, monkeypatch):
    app = build_standalone_app(agent_dir=tmp_path / "agent", workspace=tmp_path)
    updater: UpdateManager = app.state.updater

    async def fake_fetch():
        return {
            "tag_name": "v1.5.0",
            "name": "MicroHarness v1.5.0",
            "html_url": "https://github.com/cobraneeo/MicroHarness/releases/tag/v1.5.0",
            "body": "Mejoras",
            "assets": [
                {
                    "name": "MicroHarness-Setup-1.5.0.exe",
                    "browser_download_url": "https://github.com/cobraneeo/MicroHarness/releases/download/v1.5.0/MicroHarness-Setup-1.5.0.exe",
                    "size": 12345,
                }
            ],
        }

    monkeypatch.setattr(updater, "_fetch_latest_release", fake_fetch)

    with TestClient(app, base_url="http://127.0.0.1:8787") as client:
        assert client.get("/api/app/mode").json()["version"] == MICROHARNESS_VERSION
        res = client.post("/api/updates/check").json()
        assert res["update_available"] is True
        assert res["latest_version"] == "1.5.0"
        assert client.post("/api/updates/dismiss").json()["dismissed"] is True
        assert client.put("/api/updates/preferences", json={"auto_install_updates": True}).json()["auto_install_updates"] is True
        assert client.post("/api/updates/apply", headers={"Origin": "https://attacker.example"}).status_code == 403
