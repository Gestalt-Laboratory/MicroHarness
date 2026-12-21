"""What a product built on the engine adds to the strict mode: paths it protects per turn, the checks' minimal
environment, no KAG/CAG snapshot without the engine and the import names of common PyPI packages."""
from __future__ import annotations

import json
import sys
from pathlib import Path
from typing import Any

import pytest

from micro_harness import AgentConfig, AgentHarness, EndpointInfo, minimal_check_env
from micro_harness.strict import verification
from micro_harness.strict.guard_analysis import PY_IMPORT_ALIASES, check_write, extract_writes
from micro_harness.strict.service import StrictConfig, StrictHarness
from micro_harness.strict.standards import load_standards
from micro_harness.strict.verification import VerificationCheck

SID = "s1"
PASSING = VerificationCheck(name="ok", command=sys.executable, args=["-c", "pass"])
PROTECTED = ["FICHA.md", "muestras", "src/pkg/asesor_kit.py", "ejecutar.sh"]


def workspace(tmp_path: Path) -> Path:
    ws = tmp_path / "ws"
    (ws / "src" / "pkg").mkdir(parents=True)
    (ws / "muestras").mkdir()
    (ws / "src" / "pkg" / "core.py").write_text("def run():\n    return 1\n", encoding="utf-8")
    (ws / "src" / "pkg" / "asesor_kit.py").write_text("def argumentos():\n    return None\n", encoding="utf-8")
    (ws / "muestras" / "datos.csv").write_text("nombre;importe\nAna;3\n", encoding="utf-8")
    (ws / "FICHA.md").write_text("# Ficha\n", encoding="utf-8")
    (ws / "ejecutar.sh").write_text("#!/bin/sh\n", encoding="utf-8")
    return ws


def no_engine(tmp_path: Path, **kw: Any) -> StrictHarness:
    """The strict mode as the engine builds it with `strict_require_context = False`."""
    cfg = StrictConfig(
        chat_specs_file=str(tmp_path / "chat-specs.json"),
        chat_projects_file=str(tmp_path / "chat-projects.json"),
        require_context=False,
        inject_initial_context=False,
        workspace_argument=False,
        **kw,
    )
    return StrictHarness(cfg)


def gate(h: StrictHarness, name: str, args: dict[str, Any], call_id: str = "c") -> str | None:
    return h.prepare_call(SID, name, args, call_id)[1]


async def plan(h: StrictHarness, scope: list[str]) -> tuple[bool, str]:
    args = {"summary": "cambio", "scope_files": scope, "citations": []}
    return await h.execute_phase_tool(SID, "submit_plan", args, "plan-1")


# --------------------------------------------------------------------------- protected paths


@pytest.mark.anyio
async def test_protected_paths_are_read_but_never_written_nor_planned(tmp_path: Path) -> None:
    ws = workspace(tmp_path)
    h = no_engine(tmp_path, turn_mode="cambio", checks=[PASSING])
    await h.begin_turn(SID, str(ws), "añade el total", None, protected_paths=PROTECTED)

    # Reading is allowed: the agent uses the kit and reads the ficha it must not change.
    for path in ("FICHA.md", "muestras/datos.csv", "src/pkg/asesor_kit.py"):
        assert gate(h, "read", {"path": path}) is None
    assert gate(h, "list_dir", {"path": "muestras"}) is None

    # No plan may put them in its scope: a protected file, a file inside a protected folder or the folder itself.
    for scope in (["src/pkg/core.py", "FICHA.md"], ["muestras/datos.csv"], ["muestras/"], ["./src/pkg/asesor_kit.py"]):
        ok, msg = await plan(h, scope)
        assert not ok and "rutas protegidas" in msg, (scope, msg)
    assert h.state_for(SID).phase == "plan"
    # A folder that only contains a protected file may be planned: the gate still protects that file.
    ok, msg = await plan(h, ["src/"])
    assert ok and "Fase -> EXECUTE" in msg

    for path in ("FICHA.md", "./FICHA.md", "src/../FICHA.md", "muestras/nuevo.csv", "src/pkg/asesor_kit.py", "ejecutar.sh"):
        denial = gate(h, "write", {"path": path, "content": "x"}) or ""
        assert "protegido en este turno" in denial, path
    assert "protegido" in (gate(h, "edit", {"path": "src/pkg/asesor_kit.py", "old_text": "None", "new_text": "1"}) or "")
    assert gate(h, "write", {"path": "src/pkg/core.py", "content": "x"}) is None

    # The denial reaches the audit with its rule.
    h.after_call(SID, "write", {"path": "FICHA.md"}, "w1", False, "denegado")
    h.prepare_call(SID, "write", {"path": "FICHA.md", "content": "x"}, "w2")
    h.after_call(SID, "write", {"path": "FICHA.md"}, "w2", False, "denegado")
    records = [json.loads(line) for line in (ws / ".context-kernel" / "audit.jsonl").read_text("utf-8").splitlines()]
    assert any((r.get("decision") or {}).get("rule") == "gate:protected" for r in records)


@pytest.mark.anyio
async def test_a_change_to_a_protected_path_fails_the_verification(tmp_path: Path) -> None:
    ws = workspace(tmp_path)
    h = no_engine(tmp_path, turn_mode="cambio", checks=[PASSING])
    await h.begin_turn(SID, str(ws), "añade el total", None, protected_paths=PROTECTED)
    assert (await plan(h, ["src/pkg/core.py"]))[0]
    (ws / "src" / "pkg" / "core.py").write_text("def run():\n    return 2\n", encoding="utf-8")
    (ws / "muestras" / "datos.csv").write_text("cambiado\n", encoding="utf-8")  # not through the agent's tools
    ok, msg = await h.execute_phase_tool(SID, "run_verification", {}, "v1")
    assert not ok and "muestras/datos.csv" in msg and h.state_for(SID).phase == "execute"

    # Without it, the same change verifies.
    h2 = no_engine(tmp_path, turn_mode="cambio", checks=[PASSING])
    await h2.begin_turn(SID, str(ws), "añade el total", None, protected_paths=PROTECTED)
    assert (await plan(h2, ["src/pkg/core.py"]))[0]
    (ws / "src" / "pkg" / "core.py").write_text("def run():\n    return 3\n", encoding="utf-8")
    ok, msg = await h2.execute_phase_tool(SID, "run_verification", {}, "v1")
    assert ok and "Fase -> REGISTER" in msg


@pytest.mark.anyio
async def test_the_protection_is_per_turn(tmp_path: Path) -> None:
    ws = workspace(tmp_path)
    h = no_engine(tmp_path, turn_mode="cambio")
    await h.begin_turn(SID, str(ws), "uno", None, protected_paths=PROTECTED)
    assert (await plan(h, ["src/"]))[0]
    assert gate(h, "write", {"path": "FICHA.md", "content": "x"}) is not None
    # The next turn without protected paths: the ficha is an ordinary file again.
    await h.begin_turn(SID, str(ws), "dos", None)
    assert (await plan(h, ["FICHA.md"]))[0]
    assert gate(h, "write", {"path": "FICHA.md", "content": "x"}) is None


@pytest.mark.anyio
async def test_the_profile_and_the_requirements_are_read_but_never_written(tmp_path: Path) -> None:
    ws = workspace(tmp_path)
    (ws / "ck-standards.yml").write_text("schema: x\n", encoding="utf-8")
    (ws / "openspec" / "specs" / "c").mkdir(parents=True)
    (ws / "openspec" / "specs" / "c" / "spec.md").write_text("# c\n", encoding="utf-8")
    h = no_engine(tmp_path, turn_mode="cambio", checks=[PASSING])
    await h.begin_turn(SID, str(ws), "añade el total", None, protected_paths=PROTECTED)
    for name, path in (("read", "ck-standards.yml"), ("read", "openspec/specs/c/spec.md"),
                       ("list_dir", "openspec/specs"), ("grep", "openspec/")):
        assert gate(h, name, {"path": path, "pattern": "x"}) is None, (name, path)
    assert (await plan(h, ["src/"]))[0]
    for path in ("ck-standards.yml", "openspec/specs/c/spec.md", "openspec/changes/archive/x/spec.md"):
        assert "sólo los modifica una persona" in (gate(h, "write", {"path": path, "content": "x"}) or ""), path


@pytest.mark.anyio
async def test_checks_that_write_in_the_workspace_are_named(tmp_path: Path) -> None:
    """A test that leaves a file behind (an error log, a results folder) fails the verification naming it."""
    ws = workspace(tmp_path)
    writer = VerificationCheck(
        name="pruebas", command=sys.executable,
        args=["-c", "import pathlib; pathlib.Path('errores.log').write_text('x'); pathlib.Path('res').mkdir(); "
                    "pathlib.Path('res/a.csv').write_text('y')"],
    )
    h = no_engine(tmp_path, turn_mode="cambio", checks=[writer])
    await h.begin_turn(SID, str(ws), "añade el total", None)
    assert (await plan(h, ["src/pkg/core.py"]))[0]
    (ws / "src" / "pkg" / "core.py").write_text("def run():\n    return 2\n", encoding="utf-8")
    ok, msg = await h.execute_phase_tool(SID, "run_verification", {}, "v1")
    assert not ok and "modificaron el espacio de trabajo: errores.log, res/a.csv." in msg
    assert "carpeta temporal" in msg


# --------------------------------------------------------------------------- snapshot without the engine


@pytest.mark.anyio
async def test_without_the_engine_there_is_no_kag_snapshot(tmp_path: Path) -> None:
    ws = workspace(tmp_path)
    h = no_engine(tmp_path, turn_mode="cambio")
    start = await h.begin_turn(SID, str(ws), "añade el total", None)
    assert not any("KAG/CAG" in t for t in start.injected)
    # In «auto» the turn's kind is still told, without the engine's state.
    auto = no_engine(tmp_path, turn_mode="auto")
    start = await auto.begin_turn(SID, str(ws), "/cambio añade el total", None)
    assert not any("KAG/CAG" in t for t in start.injected)
    assert start.injected[0].startswith("[Modo del turno]") and "modo=cambio" in start.injected[0]
    prompt = auto.system_prompt(SID, str(ws))
    assert "«[Modo del turno]»" in prompt and "KAG/CAG" not in prompt


# --------------------------------------------------------------------------- the checks' environment


def test_minimal_check_env_keeps_only_the_allowlist(monkeypatch) -> None:
    environ = {
        "PATH": "/usr/bin",
        "HOME": "/home/ana",
        "LANG": "es_ES.UTF-8",
        "LC_ALL": "es_ES.UTF-8",
        "LC_NUMERIC": "C",
        "TMPDIR": "/tmp",
        "UV_CACHE_DIR": "/c/uv",
        "UV_PYTHON_INSTALL_DIR": "/c/py",
        "XDG_CACHE_HOME": "/c",
        "OPENAI_API_KEY": "sk-x",
        "CK_HUB_TOKEN": "t",
        "MICROHARNESS_INTERNAL_TOKEN": "t2",
        "UV_INDEX_URL": "https://user:pass@example.org/simple",
        "LCX": "no",
    }
    monkeypatch.setattr(verification, "_IS_WINDOWS", False)
    out = minimal_check_env(environ)
    assert set(out) == {
        "PATH", "HOME", "LANG", "LC_ALL", "LC_NUMERIC", "TMPDIR", "UV_CACHE_DIR", "UV_PYTHON_INSTALL_DIR", "XDG_CACHE_HOME",
    }
    assert minimal_check_env({"Path": "x"}) == {}  # POSIX: another variable
    monkeypatch.setattr(verification, "_IS_WINDOWS", True)
    windows = {"Path": "C:\\Windows", "SystemRoot": "C:\\Windows", "ComSpec": "cmd.exe", "APPDATA": "a", "GITHUB_TOKEN": "x"}
    assert set(minimal_check_env(windows)) == {"Path", "SystemRoot", "ComSpec", "APPDATA"}


def test_the_network_settings_reach_the_checks_without_credentials(monkeypatch) -> None:
    """A proxy, TLS inspection or an internal index: what uv needs to download the locked wheels in a check."""
    monkeypatch.setattr(verification, "_IS_WINDOWS", False)
    environ = {
        "HTTPS_PROXY": "http://proxy.empresa:3128",
        "http_proxy": "http://proxy.empresa:3128",
        "NO_PROXY": "localhost,127.0.0.1,.empresa",
        "SSL_CERT_FILE": "/etc/ssl/empresa.pem",
        "UV_NATIVE_TLS": "1",
        "UV_DEFAULT_INDEX": "https://pypi.empresa/simple",
        "UV_OFFLINE": "1",
        "XDG_CONFIG_HOME": "/home/ana/.config",
        # A user and password in a URL never reach them.
        "ALL_PROXY": "socks5://ana:secreto@proxy.empresa:1080",
        "UV_INDEX_URL": "https://user:pass@example.org/simple",
        "UV_INDEX": "interno=https://ana:secreto@pypi.empresa/simple",
        "UV_INDEX_INTERNO_PASSWORD": "secreto",
        "GITHUB_TOKEN": "x",
    }
    assert minimal_check_env(environ) == {
        k: environ[k] for k in (
            "HTTPS_PROXY", "http_proxy", "NO_PROXY", "SSL_CERT_FILE", "UV_NATIVE_TLS", "UV_DEFAULT_INDEX", "UV_OFFLINE",
            "XDG_CONFIG_HOME",
        )
    }
    monkeypatch.setattr(verification, "_IS_WINDOWS", True)
    assert minimal_check_env({"https_proxy": "http://p:3128", "Uv_Native_Tls": "1"}) == {
        "https_proxy": "http://p:3128", "Uv_Native_Tls": "1",
    }


LEAK_CHECK = VerificationCheck(
    name="sin-secretos",
    command=sys.executable,
    args=["-c", "import os, sys; sys.exit(3 if 'MH_PRUEBA_VARIABLE' in os.environ else 0)"],
)


@pytest.mark.anyio
@pytest.mark.parametrize(("check_env", "passes"), [("minimal", True), ("inherit", False)])
async def test_the_checks_run_with_the_configured_environment(tmp_path: Path, monkeypatch, check_env: str, passes: bool) -> None:
    monkeypatch.setenv("MH_PRUEBA_VARIABLE", "sin-lista-blanca")
    ws = workspace(tmp_path)
    h = no_engine(tmp_path, turn_mode="cambio", checks=[LEAK_CHECK], check_env=check_env)
    await h.begin_turn(SID, str(ws), "añade el total", None)
    assert (await plan(h, ["src/pkg/core.py"]))[0]
    (ws / "src" / "pkg" / "core.py").write_text("def run():\n    return 2\n", encoding="utf-8")
    ok, msg = await h.execute_phase_tool(SID, "run_verification", {}, "v1")
    assert ok is passes, msg


def test_the_agent_setting_reaches_the_strict_mode(tmp_path: Path) -> None:
    assert AgentConfig().strict_check_env == "inherit"
    h = AgentHarness(agent_dir=tmp_path / "agent", default_workspace=tmp_path)
    ep = EndpointInfo(base_url="http://127.0.0.1:9/v1", model="m")
    assert h.strict_for(h.get_config(), ep).cfg.check_env == "inherit"
    cfg = h.get_config()
    cfg.strict_check_env = "minimal"
    h.save_config(cfg)
    assert h.strict_for(h.get_config(), ep).cfg.check_env == "minimal"
    assert json.loads((tmp_path / "agent" / "config.json").read_text("utf-8"))["strict_check_env"] == "minimal"
    with pytest.raises(ValueError):
        AgentConfig(strict_check_env="todo")


# --------------------------------------------------------------------------- import names of PyPI packages


PACKAGES = {
    "docx": "python-docx",
    "fitz": "pymupdf",
    "pymupdf": "pymupdf",
    "multipart": "python-multipart",
    "python_multipart": "python-multipart",
    "pptx": "python-pptx",
    "Crypto": "pycryptodome",
    "OpenSSL": "pyopenssl",
    "serial": "pyserial",
    "usb": "pyusb",
    "magic": "python-magic",
    "slugify": "python-slugify",
    "jose": "python-jose",
    "ldap": "python-ldap",
    "win32api": "pywin32",
    "win32com": "pywin32",
}


def _profile(root: Path, deps: list[str]) -> Any:
    runtime = ", ".join(f'"{d}": ">=0"' for d in deps)
    (root / "ck-standards.yml").write_text(
        "\n".join(
            [
                "schema: context-kernel/standards@1",
                "status: vigente",
                "components:",
                "  - id: herramienta",
                "    path: .",
                '    language: { name: python, version: ">=3.12" }',
                "    manifest: pyproject.toml",
                f"    dependencies: {{ runtime: {{ {runtime} }} }}",
                "",
            ]
        ),
        encoding="utf-8",
    )
    loaded = load_standards(str(root))
    assert loaded.kind == "ok", loaded.error
    return loaded


def test_common_pypi_packages_are_recognised_by_their_import_name(tmp_path: Path) -> None:
    for mod, dist in PACKAGES.items():
        assert PY_IMPORT_ALIASES[mod] == dist
    code = "\n".join(
        [
            "import docx",
            "import fitz",
            "import pymupdf",
            "import multipart",
            "import python_multipart",
            "from pptx import Presentation",
            "from Crypto.Cipher import AES",
            "from OpenSSL import crypto",
            "import serial",
            "import usb.core",
            "import magic",
            "from slugify import slugify",
            "from jose import jwt",
            "import ldap",
            "import win32api",
            "import win32com.client",
            "",
        ]
    )
    declared = tmp_path / "declarado"
    declared.mkdir()
    loaded = _profile(declared, sorted(set(PACKAGES.values())))
    writes = extract_writes("write", {"path": "herramienta.py", "content": code}, str(declared))
    assert [v.message for w in writes for v in check_write(w, loaded)] == []

    # Undeclared, each import is still judged by its distribution's name.
    bare = tmp_path / "sin-declarar"
    bare.mkdir()
    loaded = _profile(bare, ["httpx"])
    writes = extract_writes("write", {"path": "herramienta.py", "content": code}, str(bare))
    flagged = {v.message.split("`")[1] for w in writes for v in check_write(w, loaded)}
    assert flagged == set(PACKAGES)
