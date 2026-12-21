"""PLAT-002: what the model runs doesn't inherit MicroHarness's keys and tokens."""

from __future__ import annotations

import asyncio
import sys
from pathlib import Path

from micro_harness import tools
from micro_harness.command_env import command_environ, is_withheld


def test_withheld_names():
    for name in ("OPENAI_API_KEY", "GITHUB_TOKEN", "GH_TOKEN", "HF_TOKEN", "CK_HUB_TOKEN", "AWS_SECRET_ACCESS_KEY",
                 "MICROHARNESS_INTERNAL_TOKEN", "OMNILLM_LAN_TOKEN", "CK_CONFIDENTIAL", "DB_PASSWORD",
                 "GOOGLE_APPLICATION_CREDENTIALS", "anthropic_api_key"):
        assert is_withheld(name), name
    for name in ("PATH", "HOME", "LANG", "VIRTUAL_ENV", "UV_CACHE_DIR", "JAVA_HOME", "TERM"):
        assert not is_withheld(name), name
    assert command_environ({"PATH": "/bin", "OPENAI_API_KEY": "sk-x"}) == {"PATH": "/bin"}


def test_bash_does_not_see_the_keys(tmp_path: Path, monkeypatch):
    if sys.platform == "win32":
        return
    monkeypatch.setenv("OPENAI_API_KEY", "sk-secreta")
    monkeypatch.setenv("CK_HUB_TOKEN", "del-hub")
    monkeypatch.setenv("MICROHARNESS_PRUEBA_VISIBLE", "no")
    monkeypatch.setenv("VARIABLE_NORMAL", "si")
    ok, out = tools._run_bash_sync(tmp_path, "env", 30)
    assert ok
    assert "VARIABLE_NORMAL=si" in out
    assert "sk-secreta" not in out and "del-hub" not in out and "MICROHARNESS_PRUEBA_VISIBLE" not in out


def test_strict_checks_do_not_see_the_keys(tmp_path: Path, monkeypatch):
    from micro_harness.strict.verification import VerificationCheck, run_check

    monkeypatch.setenv("ANTHROPIC_API_KEY", "sk-ant-secreta")
    monkeypatch.setenv("VARIABLE_NORMAL", "si")
    script = "import os; print(sorted(k for k in os.environ if k in ('ANTHROPIC_API_KEY', 'VARIABLE_NORMAL')))"
    check = VerificationCheck(name="env", command=sys.executable, args=["-c", script])
    result = asyncio.run(run_check(check, str(tmp_path)))  # inherited: without the key
    assert result.passed, result.output_tail
    assert "['VARIABLE_NORMAL']" in result.output_tail
