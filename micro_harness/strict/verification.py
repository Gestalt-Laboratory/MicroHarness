"""Harness-run verification (port of ``phase-machine/src/verification.ts``).

The harness, not the model, executes the configured checks (formatter, linter, type checker, tests) and decides
whether VERIFY passes. Commands come only from configuration, run without a shell (except Windows ``.cmd``/``.bat``
shims), each with a timeout that kills the whole process tree.
"""

from __future__ import annotations

import asyncio
import codecs
import contextlib
import os
import re
import signal
import subprocess
import sys
import time
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field

DEFAULT_CHECK_TIMEOUT_MS = 300_000
OUTPUT_TAIL_CHARS = 4_000

_IS_WINDOWS = sys.platform == 'win32'
_NATIVE_WINDOWS_COMMANDS = re.compile(r'^(?:node|python|uv|git|bun)(?:\.exe)?$', re.IGNORECASE)
_SAFE_CMD_PART = re.compile(r'^[\w@%+=:,./\\-]+$', re.ASCII)
# Grace period to reap a killed process and drain its pipes before giving up on them.
_KILL_GRACE_S = 5.0

# What a check keeps of the service's environment with `strict_check_env = "minimal"`: enough to find the tools, run
# them on POSIX and Windows and reuse uv's caches, and nothing else (no keys or tokens of the service).
MINIMAL_ENV_NAMES: frozenset[str] = frozenset({
    'PATH', 'HOME', 'USER', 'LOGNAME', 'LANG', 'TZ', 'TMPDIR', 'TEMP', 'TMP',
    'SYSTEMROOT', 'WINDIR', 'COMSPEC', 'PATHEXT', 'APPDATA', 'LOCALAPPDATA', 'USERPROFILE', 'PROGRAMDATA',
    'XDG_CACHE_HOME', 'XDG_DATA_HOME', 'UV_CACHE_DIR', 'UV_PYTHON_INSTALL_DIR',
})
MINIMAL_ENV_PREFIXES: tuple[str, ...] = ('LC_',)
# How the service reaches the packages a check installs (`uv run --locked` downloads the locked wheels the first time):
# a proxy, TLS inspection's certificates, an internal index, uv's own settings. Network settings, not secrets of the
# service, so they are kept too, unless the value carries a user and password in a URL
# (`http://user:pass@proxy:3128`): such a value is dropped, and those credentials go where uv reads them by itself
# (`~/.netrc`).
MINIMAL_ENV_NETWORK_NAMES: frozenset[str] = frozenset({
    'HTTP_PROXY', 'HTTPS_PROXY', 'ALL_PROXY', 'NO_PROXY', 'http_proxy', 'https_proxy', 'all_proxy', 'no_proxy',
    'SSL_CERT_FILE', 'SSL_CERT_DIR',
    'UV_NATIVE_TLS', 'UV_INDEX_URL', 'UV_DEFAULT_INDEX', 'UV_INDEX', 'UV_EXTRA_INDEX_URL', 'UV_INDEX_STRATEGY',
    'UV_OFFLINE', 'UV_PYTHON_INSTALL_MIRROR', 'UV_CONFIG_FILE', 'XDG_CONFIG_HOME',
})
_URL_CREDENTIALS = re.compile(r'://[^/\s@]+@')


def minimal_check_env(environ: Mapping[str, str]) -> dict[str, str]:
    """The allowlisted part of ``environ`` (``MINIMAL_ENV_NAMES`` plus ``LC_*``, and the network settings of
    ``MINIMAL_ENV_NETWORK_NAMES`` whose value carries no credentials) for running checks.

    Names are compared as written on POSIX and case-insensitively on Windows, where ``Path`` and ``PATH`` are the
    same variable.
    """
    network = {n.upper() for n in MINIMAL_ENV_NETWORK_NAMES} if _IS_WINDOWS else MINIMAL_ENV_NETWORK_NAMES
    out: dict[str, str] = {}
    for name, value in environ.items():
        if not isinstance(name, str) or not isinstance(value, str):
            continue
        key = name.upper() if _IS_WINDOWS else name
        if key in MINIMAL_ENV_NAMES or key.startswith(MINIMAL_ENV_PREFIXES):
            out[name] = value
        elif key in network and not _URL_CREDENTIALS.search(value):
            out[name] = value
    return out


@dataclass
class VerificationCheck:
    #: Stable identifier shown to the model and in the audit trail (e.g. ``lint``, ``tests``).
    name: str
    #: Executable (resolved through PATH; on Windows ``.cmd``/``.bat`` shims are supported).
    command: str
    args: list[str] = field(default_factory=list)
    #: Working directory, relative to the agent's workspace. Defaults to the workspace.
    cwd: str | None = None
    timeout_ms: int | None = None


@dataclass
class CheckResult:
    name: str
    command: str
    passed: bool
    exit_code: int | None
    timed_out: bool
    duration_ms: int
    #: Last part of stdout+stderr, for the model to fix what failed.
    output_tail: str


@dataclass
class VerificationReport:
    passed: bool
    results: list[CheckResult]


def _tail(text: str, limit: int = OUTPUT_TAIL_CHARS) -> str:
    return text if len(text) <= limit else f'…{text[len(text) - limit:]}'


def _quote_for_cmd(part: str) -> str:
    return part if _SAFE_CMD_PART.match(part) else '"' + part.replace('"', '\\"') + '"'


async def _kill_tree(proc: asyncio.subprocess.Process) -> None:
    """Kill the whole process tree: on Windows a shell-launched check is cmd.exe -> the real tool."""
    if proc.returncode is not None:
        return
    if _IS_WINDOWS:
        try:
            killer = await asyncio.create_subprocess_exec(
                'taskkill', '/T', '/F', '/PID', str(proc.pid),
                stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                creationflags=subprocess.CREATE_NO_WINDOW,
            )
            await killer.wait()
        except OSError:
            pass
        if proc.returncode is None:
            with contextlib.suppress(ProcessLookupError, OSError):
                proc.kill()
    else:
        try:
            os.killpg(proc.pid, signal.SIGKILL)
        except (ProcessLookupError, PermissionError, OSError):
            with contextlib.suppress(ProcessLookupError, OSError):
                proc.kill()


async def run_check(
    check: VerificationCheck,
    workspace: str,
    abort_event: asyncio.Event | None = None,
    env: Mapping[str, str] | None = None,
) -> CheckResult:
    """Run one check to completion (or timeout). Never raises: spawn errors are failed checks.

    ``env``: the check's whole environment (e.g. ``minimal_check_env``); None inherits the service's.
    """
    started = time.monotonic()
    if check.cwd:
        cwd = check.cwd if os.path.isabs(check.cwd) else os.path.abspath(os.path.join(workspace, check.cwd))
    else:
        cwd = workspace
    timeout_ms = check.timeout_ms if check.timeout_ms is not None else DEFAULT_CHECK_TIMEOUT_MS
    args = list(check.args)
    command_line = ' '.join([check.command, *args])
    output = ''
    timed_out = False

    def finish(exit_code: int | None, extra: str = '') -> CheckResult:
        return CheckResult(
            name=check.name,
            command=command_line,
            passed=exit_code == 0 and not timed_out,
            exit_code=exit_code,
            timed_out=timed_out,
            duration_ms=round((time.monotonic() - started) * 1000),
            output_tail=_tail(output + extra),
        )

    # Windows needs a shell only to run .cmd/.bat shims (npm, npx, uv wrappers); arguments come
    # from trusted configuration, never from the model, and are quoted into one command line.
    use_shell = (
        _IS_WINDOWS
        and not check.command.lower().endswith('.exe')
        and not _NATIVE_WINDOWS_COMMANDS.match(check.command)
    )
    common: dict = {
        'cwd': cwd,
        'stdin': subprocess.DEVNULL,
        'stdout': subprocess.PIPE,
        'stderr': subprocess.PIPE,
    }
    if env is not None:
        common['env'] = dict(env)
    if _IS_WINDOWS:
        common['creationflags'] = subprocess.CREATE_NO_WINDOW | subprocess.CREATE_NEW_PROCESS_GROUP
    else:
        common['start_new_session'] = True  # own process group, so killpg reaches every descendant
    try:
        if use_shell:
            proc = await asyncio.create_subprocess_shell(
                ' '.join(_quote_for_cmd(part) for part in [check.command, *args]), **common
            )
        else:
            proc = await asyncio.create_subprocess_exec(check.command, *args, **common)
    except OSError as err:
        reason = err.strerror or str(err)
        return finish(None, f'\n[no se pudo ejecutar: {check.command}: {reason}]')
    except ValueError as err:
        return finish(None, f'\n[no se pudo ejecutar: {check.command}: {err}]')

    async def collect(stream: asyncio.StreamReader | None) -> None:
        nonlocal output
        if stream is None:
            return
        decoder = codecs.getincrementaldecoder('utf-8')(errors='replace')
        while True:
            chunk = await stream.read(65536)
            if not chunk:
                output += decoder.decode(b'', final=True)
                return
            output += decoder.decode(chunk)
            if len(output) > OUTPUT_TAIL_CHARS * 4:
                output = output[-OUTPUT_TAIL_CHARS * 2:]

    readers = [asyncio.ensure_future(collect(proc.stdout)), asyncio.ensure_future(collect(proc.stderr))]

    async def complete() -> int | None:
        await asyncio.gather(*readers)
        return await proc.wait()

    completion = asyncio.ensure_future(complete())
    aborter = asyncio.ensure_future(abort_event.wait()) if abort_event is not None else None
    waiting = {completion} if aborter is None else {completion, aborter}
    try:
        done, _ = await asyncio.wait(waiting, timeout=timeout_ms / 1000, return_when=asyncio.FIRST_COMPLETED)
        if completion in done:
            code = completion.result()
            # A process killed by a signal has no exit code (Node's `close` gives null).
            return finish(code if code is not None and code >= 0 else None)
        await _kill_tree(proc)
        if aborter is not None and aborter in done:
            return finish(None, '\n[cancelado]')
        timed_out = True
        return finish(None, f'\n[tiempo agotado tras {timeout_ms} ms]')
    except asyncio.CancelledError:
        await _kill_tree(proc)
        raise
    finally:
        if aborter is not None:
            aborter.cancel()
        if not completion.done():
            # Reap the killed process and drain what is left; never hang on pipes held open by a survivor.
            with contextlib.suppress(Exception):
                await asyncio.wait_for(asyncio.shield(completion), _KILL_GRACE_S)
            if not completion.done():
                completion.cancel()
                for reader in readers:
                    reader.cancel()
                await asyncio.gather(completion, *readers, return_exceptions=True)


async def run_verification(
    checks: Sequence[VerificationCheck],
    workspace: str,
    abort_event: asyncio.Event | None = None,
    env: Mapping[str, str] | None = None,
) -> VerificationReport:
    """Run every check in order (all of them, so the model sees every failure at once).

    An empty check list fails: a strict harness never accepts an unverifiable change. ``env`` as in ``run_check``.
    """
    results: list[CheckResult] = []
    for check in checks:
        if abort_event is not None and abort_event.is_set():
            break
        results.append(await run_check(check, workspace, abort_event, env))
    passed = len(checks) > 0 and len(results) == len(checks) and all(r.passed for r in results)
    return VerificationReport(passed=passed, results=results)


def format_report(report: VerificationReport, checks_configured: int) -> str:
    if checks_configured == 0:
        return (
            'Verificación imposible: no hay comprobaciones configuradas (`checks` del plugin strict-phase-machine). '
            'Un cambio no verificable no puede pasar a REGISTRAR.'
        )
    lines = [
        f'- {"OK" if r.passed else "FALLO"} {r.name} (`{r.command}`, código '
        f'{r.exit_code if r.exit_code is not None else "—"}{", tiempo agotado" if r.timed_out else ""}, '
        f'{r.duration_ms} ms)'
        for r in report.results
    ]
    failures = [
        f'### {r.name}\n```\n{r.output_tail.strip() or "(sin salida)"}\n```'
        for r in report.results
        if not r.passed
    ]
    return '\n'.join([
        'Verificación superada.' if report.passed else 'Verificación fallida.',
        *lines,
        *(['', 'Salida de las comprobaciones fallidas:', *failures] if failures else []),
    ])
