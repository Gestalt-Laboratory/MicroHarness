"""Ported from context-kernel harness/tests/harness.test.ts (verification)."""

from __future__ import annotations

import asyncio
import os
import re
import shutil
import sys
import time
from pathlib import Path

import pytest

from micro_harness.strict.verification import VerificationCheck, format_report, run_check, run_verification

PY = sys.executable


@pytest.mark.anyio
async def test_verification_is_run_by_the_harness_pass_failure_output_timeout_missing_tool_empty_list():
    ok = VerificationCheck(name='ok', command=PY, args=['-c', 'print("all good")'])
    failing = VerificationCheck(
        name='lint', command=PY, args=['-c', 'import sys; sys.stderr.write("E501 line too long\\n"); sys.exit(3)']
    )
    slow = VerificationCheck(name='slow', command=PY, args=['-c', 'import time; time.sleep(10)'], timeout_ms=300)
    missing = VerificationCheck(name='missing', command='definitely-not-a-real-binary-ck')

    passed = await run_verification([ok], os.getcwd())
    assert passed.passed is True
    assert re.search('all good', passed.results[0].output_tail)

    report = await run_verification([ok, failing, slow, missing], os.getcwd())
    assert report.passed is False
    assert len(report.results) == 4  # every check runs, so all failures are reported at once
    _, lint, timeout, absent = report.results
    assert lint.exit_code == 3
    assert re.search('E501', lint.output_tail)
    assert timeout.timed_out is True
    assert timeout.duration_ms < 5000
    assert absent.passed is False
    text = format_report(report, 4)
    assert re.search('FALLO lint', text)
    assert re.search('E501', text)

    # A strict harness never accepts an unverifiable change.
    empty = await run_verification([], os.getcwd())
    assert empty.passed is False
    assert re.search('no hay comprobaciones configuradas', format_report(empty, 0))


@pytest.mark.anyio
async def test_missing_executable_without_shell_is_a_failed_check_with_a_clear_message(tmp_path: Path):
    missing = tmp_path / 'no-such-tool.exe'
    result = await run_check(VerificationCheck(name='missing', command=str(missing)), str(tmp_path))
    assert result.passed is False
    assert result.exit_code is None
    assert '[no se pudo ejecutar: ' in result.output_tail
    assert str(missing) in result.output_tail


@pytest.mark.anyio
async def test_abort_event_cancels_the_running_check_and_skips_the_rest():
    abort = asyncio.Event()
    slow = VerificationCheck(name='slow', command=PY, args=['-c', 'import time; time.sleep(10)'])
    never = VerificationCheck(name='never', command=PY, args=['-c', 'pass'])
    asyncio.get_running_loop().call_later(0.3, abort.set)
    report = await run_verification([slow, never], os.getcwd(), abort)
    assert report.passed is False
    assert len(report.results) == 1
    assert report.results[0].output_tail.endswith('[cancelado]')


@pytest.mark.anyio
@pytest.mark.skipif(sys.platform != 'win32' or shutil.which('npm') is None, reason='Windows .cmd shims (npm)')
async def test_verification_runs_cmd_shims_on_windows():
    report = await run_verification([VerificationCheck(name='npm', command='npm', args=['--version'])], os.getcwd())
    assert report.passed is True, report.results[0].output_tail
    assert re.search(r'\d+\.\d+\.\d+', report.results[0].output_tail)


@pytest.mark.anyio
async def test_a_timed_out_check_launched_through_a_shell_is_killed_with_its_whole_process_tree(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    started = tmp_path / 'ck-orphan-started.txt'
    marker = tmp_path / 'ck-orphan-alive.txt'
    monkeypatch.setenv('PRUEBA_STARTED', str(started))
    monkeypatch.setenv('PRUEBA_MARKER', str(marker))
    # The grandchild proves it started, then would write the marker 4 s later if it survived. The timeout leaves
    # time for the cmd.exe -> python -> python chain to start (venv launchers and antivirus scans are slow).
    grandchild = (
        "import os,time;open(os.environ['PRUEBA_STARTED'],'w').write('1');time.sleep(4);"
        "open(os.environ['PRUEBA_MARKER'],'w').write('alive')"
    )
    child = tmp_path / 'child.py'
    child.write_text(
        'import subprocess, sys, time\n'
        f'subprocess.Popen([sys.executable, "-c", {grandchild!r}])\n'
        'time.sleep(10)\n',
        encoding='utf-8',
    )
    if sys.platform == 'win32':
        # A .cmd shim goes through cmd.exe: cmd.exe -> python -> python.
        shim = tmp_path / 'hang.cmd'
        shim.write_text(f'@"{PY}" "{child}"\r\n', encoding='utf-8')
        check = VerificationCheck(name='hang', command=str(shim), timeout_ms=3000)
    else:
        check = VerificationCheck(name='hang', command=PY, args=[str(child)], timeout_ms=3000)
    report = await run_verification([check], str(tmp_path))
    assert report.results[0].timed_out is True
    assert started.exists(), f'the grandchild had not started before the timeout: {report.results[0].output_tail}'
    await asyncio.sleep(max(0.0, started.stat().st_mtime + 4.5 - time.time()))
    assert not marker.exists(), 'the grandchild survived the timeout'
