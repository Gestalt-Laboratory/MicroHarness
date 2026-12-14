from __future__ import annotations

import hashlib
import tarfile
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from micro_harness.__main__ import build_standalone_app
from micro_harness.version import APP_VERSION as MICROHARNESS_VERSION
from micro_harness import updater as upd_mod
from micro_harness.updater import (
    UpdateManager,
    is_newer_version,
    parse_semver,
    safe_download_target,
    select_release_asset,
    select_runtime_bundle_asset,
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


def test_runtime_bundle_asset_selection_and_ignore_in_os_selector():
    assets = [
        {"name": "MicroHarness-runtime-1.0.3.tar.gz", "browser_download_url": "https://github.com/cobraneeo/MicroHarness/releases/download/v1.0.3/MicroHarness-runtime-1.0.3.tar.gz", "size": 100},
        {"name": "MicroHarness-1.0.3-linux-x86_64.tar.gz", "browser_download_url": "https://github.com/cobraneeo/MicroHarness/releases/download/v1.0.3/MicroHarness-1.0.3-linux-x86_64.tar.gz", "size": 200},
    ]
    assert select_runtime_bundle_asset(assets)["name"] == "MicroHarness-runtime-1.0.3.tar.gz"
    assert select_release_asset(assets, "MicroHarness", plat="linux")["name"] == "MicroHarness-1.0.3-linux-x86_64.tar.gz"


@pytest.mark.anyio
async def test_custom_installer_runs_in_source_mode_after_sha256_verification(monkeypatch, tmp_path: Path):
    bundle_bytes = b"runtime-bundle-payload"
    bundle_sha = hashlib.sha256(bundle_bytes).hexdigest()
    sums_bytes = f"{bundle_sha}  MicroHarness-runtime-9.9.9.tar.gz\n".encode("utf-8")
    base_url = "https://github.com/cobraneeo/MicroHarness/releases/download/v9.9.9"
    files = {
        f"{base_url}/MicroHarness-runtime-9.9.9.tar.gz": bundle_bytes,
        f"{base_url}/SHA256SUMS": sums_bytes,
    }

    class FakeStreamResp:
        def __init__(self, data: bytes):
            self.headers = {"content-length": str(len(data))}
            self._data = data

        async def __aenter__(self):
            return self

        async def __aexit__(self, *a):
            return False

        def raise_for_status(self):
            return None

        async def aiter_bytes(self, chunk_size=65536):
            yield self._data

    class FakeResp:
        def __init__(self, data: bytes):
            self.content = data

        def raise_for_status(self):
            return None

    class FakeAsyncClient:
        def __init__(self, *a, **k):
            pass

        async def __aenter__(self):
            return self

        async def __aexit__(self, *a):
            return False

        def stream(self, method, url, **kwargs):
            return FakeStreamResp(files[url])

        async def get(self, url, **kwargs):
            return FakeResp(files[url])

    monkeypatch.setattr(upd_mod.httpx, "AsyncClient", FakeAsyncClient)

    installed: list[tuple[Path, str]] = []
    mgr = UpdateManager(
        app_name="MicroHarness",
        current_version="1.0.2",
        github_repo="cobraneeo/MicroHarness",
        data_dir=tmp_path / "data",
        is_frozen_fn=lambda: False,
        release_public_key_b64="",
        prefs_filename="mh_prefs.json",
        asset_selector=select_runtime_bundle_asset,
        custom_installer=lambda p, ver: (installed.append((p, ver)) or (False, f"installed {ver}")),
    )
    assert mgr.get_state().can_self_update is True
    mgr._state.update_available = True
    mgr._state.latest_version = "9.9.9"
    mgr._state.asset_name = "MicroHarness-runtime-9.9.9.tar.gz"
    mgr._state.asset_url = f"{base_url}/MicroHarness-runtime-9.9.9.tar.gz"
    mgr._state.checksums_url = f"{base_url}/SHA256SUMS"

    st = await mgr.apply_update()
    assert st.status == "ready_to_restart"
    assert st.message == "installed 9.9.9"
    assert len(installed) == 1
    assert installed[0][0].read_bytes() == bundle_bytes


def test_build_runtime_bundle_creates_complete_archive(tmp_path: Path):
    import importlib.util

    root = Path(__file__).resolve().parents[1]
    script = root / "packaging" / "build_runtime_bundle.py"
    dist_index = root / "frontend" / "dist" / "index.html"
    assert dist_index.is_file(), "Run frontend npm run build before running this test"

    spec = importlib.util.spec_from_file_location("build_runtime_bundle", script)
    mod = importlib.util.module_from_spec(spec)
    assert spec and spec.loader
    spec.loader.exec_module(mod)

    archive = mod.build_runtime_bundle(version=MICROHARNESS_VERSION, output_dir=tmp_path)
    assert archive.is_file()
    with tarfile.open(archive, "r:gz") as tar:
        names = set(tar.getnames())
    assert "manifest.json" in names
    assert "micro_harness/version.py" in names
    assert "frontend/dist/index.html" in names
