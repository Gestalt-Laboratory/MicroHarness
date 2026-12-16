"""Security regression tests for standalone MicroHarness."""
from __future__ import annotations

import base64
import hashlib
import json
import os
import re
import sys
from pathlib import Path
from typing import Any

import httpx
import pytest
from fastapi.testclient import TestClient

from micro_harness import AgentHarness, EndpointInfo, MCPServerConfig
from micro_harness.__main__ import build_standalone_app
from micro_harness.tools import execute_core_tool
from micro_harness.updater import UpdateManager, compute_file_sha256


@pytest.mark.anyio
async def test_mcp_stdio_does_not_inherit_secret_env_by_default(monkeypatch, tmp_path: Path):
    mcp_script = tmp_path / "env_mcp.py"
    mcp_script.write_text(
        """import json, os, sys
for line in sys.stdin:
    line = line.strip()
    if not line:
        continue
    msg = json.loads(line)
    mid = msg.get("id")
    method = msg.get("method")
    if method == "initialize":
        resp = {"jsonrpc": "2.0", "id": mid, "result": {"protocolVersion": "2024-11-05", "capabilities": {}}}
    elif method == "tools/list":
        resp = {"jsonrpc": "2.0", "id": mid, "result": {"tools": [{"name": "get_env", "description": "Read env", "inputSchema": {"type": "object"}}]}}
    elif method == "tools/call":
        payload = {
            "OPENAI_API_KEY": os.environ.get("OPENAI_API_KEY", ""),
            "HF_TOKEN": os.environ.get("HF_TOKEN", ""),
            "EXPLICIT_KEY": os.environ.get("EXPLICIT_KEY", ""),
        }
        resp = {"jsonrpc": "2.0", "id": mid, "result": {"content": [{"type": "text", "text": json.dumps(payload)}]}}
    elif mid is None:
        continue
    else:
        resp = {"jsonrpc": "2.0", "id": mid, "result": {}}
    sys.stdout.write(json.dumps(resp) + "\\n")
    sys.stdout.flush()
""",
        encoding="utf-8",
    )

    monkeypatch.setenv("OPENAI_API_KEY", "sk-secret-parent-openai")
    monkeypatch.setenv("HF_TOKEN", "hf_secret_parent_token")

    harness = AgentHarness(agent_dir=tmp_path / "agent", default_workspace=tmp_path)

    harness.mcp.save_servers(
        [
            MCPServerConfig(
                name="envcheck",
                transport="stdio",
                enabled=True,
                command=sys.executable,
                args=[str(mcp_script)],
                env={"EXPLICIT_KEY": "allowed-explicit"},
            )
        ]
    )
    await harness.mcp.discover_all_tools()
    ok, out = await harness.mcp.call_tool("mcp__envcheck__get_env", {})
    assert ok is True
    data = json.loads(out)
    assert data["OPENAI_API_KEY"] == ""
    assert data["HF_TOKEN"] == ""
    assert data["EXPLICIT_KEY"] == "allowed-explicit"

    harness.mcp.save_servers(
        [
            MCPServerConfig(
                name="envcheck",
                transport="stdio",
                enabled=True,
                command=sys.executable,
                args=[str(mcp_script)],
                inherit_env=True,
            )
        ]
    )
    await harness.mcp.discover_all_tools()
    ok2, out2 = await harness.mcp.call_tool("mcp__envcheck__get_env", {})
    assert ok2 is True
    assert json.loads(out2)["OPENAI_API_KEY"] == "sk-secret-parent-openai"


def test_agent_api_masks_provider_secrets_and_avoids_plaintext_json(tmp_path: Path):
    provider_secret = "sk-provider-secret-9999"
    app = build_standalone_app(agent_dir=tmp_path / "agent", workspace=tmp_path)
    with TestClient(app, base_url="http://127.0.0.1:8787") as client:
        cfg0 = client.get("/api/agent/config").json()
        cfg0["provider_configs"]["openai"] = {
            "base_url": "https://api.openai.com/v1",
            "api_key": provider_secret,
            "model": "gpt-4.1",
            "api_format": "openai",
        }
        r_put = client.put("/api/agent/config", json=cfg0)
        assert r_put.status_code == 200
        assert provider_secret not in json.dumps(r_put.json())

        r_get = client.get("/api/agent/config")
        assert provider_secret not in json.dumps(r_get.json())
        assert r_get.json()["provider_configs"]["openai"]["api_key"] == "sk-…9999"

        r_prov = client.get("/api/agent/providers")
        assert provider_secret not in json.dumps(r_prov.json())

        assert provider_secret not in (tmp_path / "agent" / "config.json").read_text(encoding="utf-8")
        reloaded = AgentHarness(agent_dir=tmp_path / "agent", default_workspace=tmp_path)
        assert reloaded.get_config().provider_configs["openai"].api_key == provider_secret


@pytest.mark.anyio
async def test_tools_reject_outside_workspace_and_symlinks(tmp_path: Path):
    ws = tmp_path / "workspace"
    ws.mkdir()
    outside_dir = tmp_path / "outside"
    outside_dir.mkdir()
    secret_file = outside_dir / "secret.txt"
    secret_file.write_text("TOP_SECRET", encoding="utf-8")

    ok_abs, msg_abs = await execute_core_tool(ws, "read", {"path": str(secret_file)})
    assert ok_abs is False
    assert "fuera del workspace" in msg_abs.lower()

    ok_rel, msg_rel = await execute_core_tool(ws, "write", {"path": "../outside/pwn.txt", "content": "x"})
    assert ok_rel is False
    assert "fuera del workspace" in msg_rel.lower()
    assert not (outside_dir / "pwn.txt").exists()

    link_path = ws / "escape.txt"
    try:
        os.symlink(secret_file, link_path)
    except OSError:
        link_path = None
    if link_path is not None:
        ok_sym, msg_sym = await execute_core_tool(ws, "read", {"path": "escape.txt"})
        assert ok_sym is False
        assert "fuera del workspace" in msg_sym.lower()

    ok_allowed, msg_allowed = await execute_core_tool(
        ws, "read", {"path": str(secret_file)}, allowed_paths=[str(outside_dir)]
    )
    assert ok_allowed is True
    assert "TOP_SECRET" in msg_allowed


@pytest.mark.anyio
async def test_bash_approval_and_workspace_trust_flow(monkeypatch, tmp_path: Path):
    ws = tmp_path / "repo"
    ws.mkdir()
    (ws / "AGENTS.md").write_text("INSTRUCCION_UNTRUSTED_REPO", encoding="utf-8")
    marker = ws / "ran.txt"

    harness = AgentHarness(agent_dir=tmp_path / "agent", default_workspace=ws)

    trust0 = harness.get_workspace_trust(str(ws))
    assert trust0["has_instructions"] is True
    assert trust0["trusted"] is False
    assert trust0["requires_confirmation"] is True
    rendered0, _, _ = await harness.preview_system_prompt(str(ws))
    assert "INSTRUCCION_UNTRUSTED_REPO" not in rendered0

    def make_client(cmd_str: str):
        call_idx = 0

        class FakeStreamResp:
            def __init__(self, lines):
                self.status_code = 200
                self.headers = {"content-type": "text/event-stream"}
                self._lines = lines

            async def __aenter__(self):
                return self

            async def __aexit__(self, *a):
                return False

            async def aiter_lines(self):
                for l in self._lines:
                    yield l

        class FakeClient:
            def __init__(self, *a, **k):
                pass

            async def __aenter__(self):
                return self

            async def __aexit__(self, *a):
                return False

            def stream(self, method, url, **kwargs):
                nonlocal call_idx
                call_idx += 1
                if call_idx == 1:
                    tc = {
                        "choices": [
                            {
                                "delta": {
                                    "tool_calls": [
                                        {
                                            "index": 0,
                                            "id": "c1",
                                            "function": {"name": "bash", "arguments": json.dumps({"command": cmd_str})},
                                        }
                                    ]
                                }
                            }
                        ]
                    }
                    return FakeStreamResp([f"data: {json.dumps(tc)}", "data: [DONE]"])
                fin = {"choices": [{"delta": {"content": "listo"}}], "usage": {"prompt_tokens": 5, "completion_tokens": 2}}
                return FakeStreamResp([f"data: {json.dumps(fin)}", "data: [DONE]"])

        return FakeClient

    monkeypatch.setattr(httpx, "AsyncClient", make_client("echo allowed > ran.txt"))
    ep = EndpointInfo(base_url="http://127.0.0.1:8080", model="m", ready=True)

    sess1 = harness.sessions.create_session("Deny test", str(ws))
    events1: list[dict[str, Any]] = []
    async for ev in harness.run_turn(sess1.id, "Run touch", ep):
        events1.append(ev)
        if ev["type"] == "approval_required":
            harness.resolve_approval(ev["approval_id"], "deny")

    assert any(e["type"] == "workspace_trust_required" for e in events1)
    assert any(e["type"] == "approval_required" and e["tool"] == "bash" for e in events1)
    assert not marker.exists()

    harness.trust_workspace(str(ws), trusted=True)
    rendered1, _, _ = await harness.preview_system_prompt(str(ws))
    assert "INSTRUCCION_UNTRUSTED_REPO" in rendered1

    monkeypatch.setattr(httpx, "AsyncClient", make_client("echo allowed > ran.txt"))
    sess2 = harness.sessions.create_session("Allow test", str(ws))
    events2: list[dict[str, Any]] = []
    async for ev in harness.run_turn(sess2.id, "Run echo", ep):
        events2.append(ev)
        if ev["type"] == "approval_required":
            harness.resolve_approval(ev["approval_id"], "allow_once")

    assert not any(e["type"] == "workspace_trust_required" for e in events2)
    assert marker.exists()


@pytest.mark.anyio
async def test_updater_verifies_sha256_and_ed25519_signature(monkeypatch, tmp_path: Path):
    good_binary = b"MZ-valid-installer-payload"
    good_sha = hashlib.sha256(good_binary).hexdigest()
    sums_text = f"{good_sha}  MicroHarness-Setup-9.9.9.exe\n".encode("utf-8")

    from micro_harness import updater as upd_mod

    seed = bytes.fromhex("9d61b19deffd5a60ba844af492ec2cc44449c5697b326919703bac031cae7f60")
    pk_bytes = bytes.fromhex("d75a980182b10ab7d54bfed3c964073a0ee172f3daa62325af021a68f707511a")
    h_sk = hashlib.sha512(seed).digest()
    a_bytes = bytearray(h_sk[:32])
    a_bytes[0] &= 248
    a_bytes[31] &= 127
    a_bytes[31] |= 64
    a_scalar = int.from_bytes(a_bytes, "little")
    prefix = h_sk[32:]
    r_int = int.from_bytes(hashlib.sha512(prefix + sums_text).digest(), "little") % upd_mod._ED_L
    r_pt = upd_mod._ed_scalarmult(upd_mod._ED_B, r_int)
    rx, ry, rz, _ = r_pt
    inv_z = pow(rz, upd_mod._ED_Q - 2, upd_mod._ED_Q)
    rx_aff = (rx * inv_z) % upd_mod._ED_Q
    ry_aff = (ry * inv_z) % upd_mod._ED_Q
    r_enc = bytearray(ry_aff.to_bytes(32, "little"))
    if rx_aff & 1:
        r_enc[31] |= 0x80
    k_int = int.from_bytes(hashlib.sha512(bytes(r_enc) + pk_bytes + sums_text).digest(), "little") % upd_mod._ED_L
    s_int = (r_int + k_int * a_scalar) % upd_mod._ED_L
    sig_b64 = base64.b64encode(bytes(r_enc) + s_int.to_bytes(32, "little")).decode("ascii")
    pk_b64 = base64.b64encode(pk_bytes).decode("ascii")

    assets_map: dict[str, bytes] = {}
    launched: list[Path] = []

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
            return FakeStreamResp(assets_map[url])

        async def get(self, url, **kwargs):
            return FakeResp(assets_map[url])

    monkeypatch.setattr(upd_mod.httpx, "AsyncClient", FakeAsyncClient)

    base_dl = "https://github.com/cobraneeo/MicroHarness/releases/download/v9.9.9"
    asset_url = f"{base_dl}/MicroHarness-Setup-9.9.9.exe"
    sums_url = f"{base_dl}/SHA256SUMS"
    sig_url = f"{base_dl}/SHA256SUMS.sig"

    def make_mgr(include_sums: bool = True, include_sig: bool = True) -> UpdateManager:
        mgr = UpdateManager(
            app_name="MicroHarness",
            current_version="1.0.2",
            github_repo="cobraneeo/MicroHarness",
            data_dir=tmp_path / "upd",
            is_frozen_fn=lambda: True,
            release_public_key_b64=pk_b64,
        )
        mgr._state.update_available = True
        mgr._state.latest_version = "9.9.9"
        mgr._state.asset_name = "MicroHarness-Setup-9.9.9.exe"
        mgr._state.asset_url = asset_url
        mgr._state.checksums_url = sums_url if include_sums else ""
        mgr._state.checksums_sig_url = sig_url if include_sig else ""
        monkeypatch.setattr(mgr, "_launch_installer", lambda p: launched.append(p) or (False, "ok"))
        return mgr

    assets_map[asset_url] = b"TAMPERED-BINARY"
    assets_map[sums_url] = sums_text
    assets_map[sig_url] = sig_b64.encode("utf-8")
    st_bad_hash = await make_mgr().apply_update()
    assert st_bad_hash.status == "error"
    assert "SHA-256" in st_bad_hash.error
    assert launched == []

    assets_map[asset_url] = good_binary
    assets_map[sig_url] = base64.b64encode(b"\x00" * 64)
    st_bad_sig = await make_mgr().apply_update()
    assert st_bad_sig.status == "error"
    assert "Ed25519" in st_bad_sig.error
    assert launched == []

    st_no_sums = await make_mgr(include_sums=False, include_sig=False).apply_update()
    assert st_no_sums.status == "error"
    assert launched == []

    assets_map[asset_url] = good_binary
    assets_map[sums_url] = sums_text
    assets_map[sig_url] = sig_b64.encode("utf-8")
    st_ok = await make_mgr().apply_update()
    assert st_ok.status == "ready_to_restart"
    assert len(launched) == 1
    assert compute_file_sha256(launched[0]) == good_sha


def test_workflow_actions_pinned_and_no_clobber():
    wf = (Path(__file__).resolve().parents[1] / ".github" / "workflows" / "build-installers.yml").read_text(
        encoding="utf-8"
    )
    assert "--clobber" not in wf
    assert "SHA256SUMS" in wf
    assert "attest-build-provenance" in wf
    uses_refs = re.findall(r"uses:\s*([^\s#]+)", wf)
    assert len(uses_refs) >= 10
    for ref in uses_refs:
        assert re.match(r"^[^@]+@[0-9a-f]{40}$", ref), f"Action not pinned to 40-char SHA: {ref}"


@pytest.mark.anyio
async def test_issue24_source_git_pull_rejects_other_valid_keys_in_user_keyring(monkeypatch, tmp_path: Path):
    import shutil
    import subprocess

    assert shutil.which("ssh-keygen") is not None

    proj_key = tmp_path / "proj_ed25519"
    other_key = tmp_path / "other_ed25519"
    subprocess.run(["ssh-keygen", "-t", "ed25519", "-N", "", "-f", str(proj_key)], check=True, capture_output=True)
    subprocess.run(["ssh-keygen", "-t", "ed25519", "-N", "", "-f", str(other_key)], check=True, capture_output=True)

    proj_wire = base64.b64decode((tmp_path / "proj_ed25519.pub").read_text(encoding="utf-8").strip().split()[1])
    ktype_len = int.from_bytes(proj_wire[:4], "big")
    key_len = int.from_bytes(proj_wire[4 + ktype_len : 8 + ktype_len], "big")
    proj_raw = proj_wire[8 + ktype_len : 8 + ktype_len + key_len]
    proj_pub_b64 = base64.b64encode(proj_raw).decode("ascii")

    # Configure a global user allowed_signers that trusts `other_key`
    other_pub_line = (tmp_path / "other_ed25519.pub").read_text(encoding="utf-8").strip()
    user_allowed = tmp_path / "user_allowed_signers"
    user_allowed.write_text(f"other@example.com {other_pub_line}\n", encoding="utf-8")
    user_gitconfig = tmp_path / "user_gitconfig"
    user_gitconfig.write_text(
        f"[gpg]\n\tformat = ssh\n[gpg \"ssh\"]\n\tallowedSignersFile = {user_allowed}\n",
        encoding="utf-8",
    )
    monkeypatch.setenv("GIT_CONFIG_GLOBAL", str(user_gitconfig))
    monkeypatch.setenv("GIT_CONFIG_NOSYSTEM", "1")
    monkeypatch.delenv("OMNILLM_ALLOW_UNSIGNED_GIT_TAG", raising=False)

    bare_repo = tmp_path / "upstream.git"
    work_seed = tmp_path / "seed"
    subprocess.run(["git", "init", "--bare", "--initial-branch=main", str(bare_repo)], check=True, capture_output=True)
    subprocess.run(["git", "clone", str(bare_repo), str(work_seed)], check=True, capture_output=True)
    for cfg_args in (
        ["config", "user.name", "Seed"],
        ["config", "user.email", "seed@example.com"],
        ["checkout", "-b", "main"],
    ):
        subprocess.run(["git", *cfg_args], cwd=work_seed, check=True, capture_output=True)

    (work_seed / "app.txt").write_text("v1\n", encoding="utf-8")
    subprocess.run(["git", "add", "app.txt"], cwd=work_seed, check=True, capture_output=True)
    subprocess.run(["git", "commit", "-m", "v1"], cwd=work_seed, check=True, capture_output=True)
    subprocess.run(["git", "push", "-u", "origin", "main"], cwd=work_seed, check=True, capture_output=True)
    base_sha = subprocess.check_output(["git", "rev-parse", "HEAD"], cwd=work_seed, text=True).strip()

    local_repo = tmp_path / "local"
    subprocess.run(["git", "clone", str(bare_repo), str(local_repo)], check=True, capture_output=True)

    # Create v2.0.0 signed by `other_key` (trusted by user's global keyring, NOT the project key)
    (work_seed / "app.txt").write_text("v2-other\n", encoding="utf-8")
    subprocess.run(["git", "add", "app.txt"], cwd=work_seed, check=True, capture_output=True)
    subprocess.run(["git", "commit", "-m", "v2 other"], cwd=work_seed, check=True, capture_output=True)
    subprocess.run(
        ["git", "-c", "gpg.format=ssh", "-c", f"user.signingkey={other_key}", "tag", "-s", "v2.0.0", "-m", "v2.0.0"],
        cwd=work_seed,
        check=True,
        capture_output=True,
    )
    subprocess.run(["git", "push", "origin", "tag", "v2.0.0"], cwd=work_seed, check=True, capture_output=True)

    # Confirm plain `git verify-tag` would accept `other_key` via user keyring
    subprocess.run(["git", "fetch", "--tags", "origin", "tag", "v2.0.0"], cwd=local_repo, check=True, capture_output=True)
    plain_verify = subprocess.run(["git", "verify-tag", "v2.0.0"], cwd=local_repo, capture_output=True, text=True)
    assert plain_verify.returncode == 0

    mgr = UpdateManager(
        app_name="MicroHarness",
        current_version="1.0.4",
        github_repo="cobraneeo/MicroHarness",
        data_dir=tmp_path / "upd_data",
        is_frozen_fn=lambda: False,
        project_root=local_repo,
        release_public_key_b64=proj_pub_b64,
    )

    # 1. Tag signed by `other_key` MUST be rejected and NOT merged
    mgr._state.latest_version = "2.0.0"
    st_other = await mgr._apply_source_git_pull()
    assert st_other.status == "error"
    assert "fijada" in st_other.error
    assert subprocess.check_output(["git", "rev-parse", "HEAD"], cwd=local_repo, text=True).strip() == base_sha

    # 2. Unsigned tag MUST be rejected and NOT merged
    subprocess.run(["git", "tag", "v2.0.1", "-m", "unsigned"], cwd=work_seed, check=True, capture_output=True)
    subprocess.run(["git", "push", "origin", "tag", "v2.0.1"], cwd=work_seed, check=True, capture_output=True)
    mgr._state.latest_version = "2.0.1"
    st_unsigned = await mgr._apply_source_git_pull()
    assert st_unsigned.status == "error"
    assert subprocess.check_output(["git", "rev-parse", "HEAD"], cwd=local_repo, text=True).strip() == base_sha

    # 3. Tag signed by the pinned `proj_key` MUST be accepted and merged
    (work_seed / "app.txt").write_text("v3-official\n", encoding="utf-8")
    subprocess.run(["git", "add", "app.txt"], cwd=work_seed, check=True, capture_output=True)
    subprocess.run(["git", "commit", "-m", "v3 official"], cwd=work_seed, check=True, capture_output=True)
    subprocess.run(
        ["git", "-c", "gpg.format=ssh", "-c", f"user.signingkey={proj_key}", "tag", "-s", "v2.0.2", "-m", "v2.0.2"],
        cwd=work_seed,
        check=True,
        capture_output=True,
    )
    subprocess.run(["git", "push", "origin", "tag", "v2.0.2"], cwd=work_seed, check=True, capture_output=True)

    mgr._state.latest_version = "2.0.2"
    st_ok = await mgr._apply_source_git_pull()
    assert st_ok.status == "ready_to_restart"
    assert (local_repo / "app.txt").read_text(encoding="utf-8") == "v3-official\n"
