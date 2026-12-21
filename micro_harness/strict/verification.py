"""Harness-run verification (port of ``phase-machine/src/verification.ts``).

The harness, not the model, executes the configured checks (formatter, linter, type checker, tests) and decides
whether VERIFY passes. Commands come only from configuration, run without a shell (except Windows ``.cmd``/``.bat``
shims), each with a timeout that kills the whole process tree.
"""

from __future__ import annotations

import asyncio
import codecs
import contextlib
import hashlib
import os
import re
import signal
import subprocess
import sys
import tempfile
import time
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field
from typing import Optional

from micro_harness.command_env import command_environ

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

# A product's wrapper of each check (`HarnessExtension.check_command`): (command, cwd, environment) -> the command and
# the whole environment to run instead, or None to run the check as configured.
CheckCommandHook = Callable[[list[str], str, dict[str, str]], Optional[tuple[list[str], dict[str, str]]]]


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


def _wrapped_command(
    wrap: CheckCommandHook, command: list[str], cwd: str, env: dict[str, str]
) -> tuple[Optional[tuple[list[str], dict[str, str]]], str]:
    """``wrap``'s command and environment for a check, and why it can't run (``""`` when it can)."""
    try:
        result = wrap(list(command), cwd, dict(env))
    except Exception as exc:  # noqa: BLE001 - a product's hook: its failure is this check's, never the turn's
        return None, f'no se pudo preparar la comprobación: {type(exc).__name__}: {exc}'
    if result is None:
        return None, ''
    wrapped, wrapped_env = result if isinstance(result, tuple) and len(result) == 2 else (None, None)
    if (
        not isinstance(wrapped, list)
        or not wrapped
        or not all(isinstance(part, str) and part for part in wrapped)
        or not isinstance(wrapped_env, dict)
        or not all(isinstance(k, str) and isinstance(v, str) for k, v in wrapped_env.items())
    ):
        return None, 'no se pudo preparar la comprobación: la orden preparada no es válida'
    return (wrapped, wrapped_env), ''


async def run_check(
    check: VerificationCheck,
    workspace: str,
    abort_event: asyncio.Event | None = None,
    env: Mapping[str, str] | None = None,
    wrap: CheckCommandHook | None = None,
) -> CheckResult:
    """Run one check to completion (or timeout). Never raises: spawn errors are failed checks.

    ``env``: the check's whole environment (e.g. ``minimal_check_env``); None inherits the service's.
    ``wrap``: a product's wrapper (``CheckCommandHook``): the check runs the command and the whole environment it
    returns, with the same working directory and timeout; the report keeps showing the configured command. If it
    raises, the check fails with the reason.
    """
    started = time.monotonic()
    if check.cwd:
        cwd = check.cwd if os.path.isabs(check.cwd) else os.path.abspath(os.path.join(workspace, check.cwd))
    else:
        cwd = workspace
    timeout_ms = check.timeout_ms if check.timeout_ms is not None else DEFAULT_CHECK_TIMEOUT_MS
    command, args = check.command, list(check.args)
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

    if wrap is not None:
        wrapped, problem = _wrapped_command(
            wrap, [command, *args], cwd, dict(env) if env is not None else dict(os.environ)
        )
        if problem:
            return finish(None, f'\n[{problem}]')
        if wrapped is not None:
            (command, *args), env = wrapped

    # Windows needs a shell only to run .cmd/.bat shims (npm, npx, uv wrappers); arguments come
    # from trusted configuration, never from the model, and are quoted into one command line.
    use_shell = (
        _IS_WINDOWS
        and not command.lower().endswith('.exe')
        and not _NATIVE_WINDOWS_COMMANDS.match(command)
    )
    common: dict = {
        'cwd': cwd,
        'stdin': subprocess.DEVNULL,
        'stdout': subprocess.PIPE,
        'stderr': subprocess.PIPE,
    }
    # An explicit environment (``minimal_check_env``, a product's wrapper) as given; the inherited one without
    # MicroHarness's keys and tokens (PLAT-002).
    common['env'] = dict(env) if env is not None else command_environ()
    if _IS_WINDOWS:
        common['creationflags'] = subprocess.CREATE_NO_WINDOW | subprocess.CREATE_NEW_PROCESS_GROUP
    else:
        common['start_new_session'] = True  # own process group, so killpg reaches every descendant
    try:
        if use_shell:
            proc = await asyncio.create_subprocess_shell(
                ' '.join(_quote_for_cmd(part) for part in [command, *args]), **common
            )
        else:
            proc = await asyncio.create_subprocess_exec(command, *args, **common)
    except OSError as err:
        reason = err.strerror or str(err)
        return finish(None, f'\n[no se pudo ejecutar: {command}: {reason}]')
    except ValueError as err:
        return finish(None, f'\n[no se pudo ejecutar: {command}: {err}]')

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
    wrap: CheckCommandHook | None = None,
) -> VerificationReport:
    """Run every check in order (all of them, so the model sees every failure at once).

    An empty check list fails: a strict harness never accepts an unverifiable change. ``env`` and ``wrap`` as in
    ``run_check``.
    """
    results: list[CheckResult] = []
    for check in checks:
        if abort_event is not None and abort_event.is_set():
            break
        results.append(await run_check(check, workspace, abort_event, env, wrap))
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


# --------------------------------------------------------------------------- failure signature

# pytest's lines that say what failed: the short summary (`FAILED`, `ERROR`) and the assertion's detail (`E`).
_PYTEST_KEY = re.compile(r'^(?:FAILED|ERROR)\s|^E(?:\s|$)')
# A short-summary line's test id (`FAILED tests/test_x.py::test_y[a - b] - AssertionError: …` → `FAILED
# tests/test_x.py::test_y[a - b]`): what failed, without the message, which carries the values the test compared.
_PYTEST_ID = re.compile(r'^(?P<kind>FAILED|ERROR)\s+(?P<id>[^\s\[]+(?:\[[^\]]*\])?)')
# A linter's code: ruff's (or flake8's) concise `path:line:col: CODE …`, or ruff's full `CODE …` with `--> path:…`.
_LINT_CONCISE = re.compile(r'^(?P<path>\S(?:.*?\S)?):\d+:\d+: (?P<code>[A-Z]{1,4}\d{2,4})\b')
_LINT_FULL = re.compile(r'^(?P<code>[A-Z]{1,4}\d{2,4})\b')
_LINT_ARROW = re.compile(r'^\s*-->\s*(?P<path>\S+?):\d+:\d+')
_HEX_ADDRESS = re.compile(r'\b0x[0-9a-fA-F]{4,}\b')
_HOST_PORT = re.compile(r'\b((?:\d{1,3}\.){3}\d{1,3}|localhost|\[[0-9a-fA-F:]+\]):\d{2,5}\b')
# Durations as test runners print them (`in 0.53s`, `(0:01:03)`, `1.27s`, `300000 ms`, `2 segundos`); a bare `10s`
# may be the test's own data, so only after «in».
_DURATION = re.compile(
    r'\b\d+[.,]\d+\s?(?:ms|s|secs?|seconds?|segundos?)\b|\b\d+\s?(?:ms|seconds?|segundos?)\b|\bin \d+s\b'
    r'|\(\d+:\d{2}:\d{2}\)',
    re.IGNORECASE,
)
_PYTEST_BASETEMP = re.compile(r'pytest-of-[^/\\\s]+[/\\]pytest-\d+')
_TEMP_PATH_END = r'[^\s\'"`),\]}>]*'


def _temp_roots() -> list[str]:
    roots = {tempfile.gettempdir(), '/tmp', '/var/tmp', '/private/var/folders', '/var/folders'}
    roots |= {os.path.realpath(r) for r in list(roots)}
    return sorted((r.rstrip('/\\') for r in roots if r and len(r) > 1), key=len, reverse=True)


def _normalize_signature_line(line: str, workspace: str = '') -> str:
    """A key line without what changes between two runs of the same failure: durations, memory and network
    addresses and temporary paths (the workspace's own paths become relative first: it may live in a temporary
    folder)."""
    text = line.strip()
    for root in sorted({workspace, os.path.realpath(workspace)} if workspace else (), key=len, reverse=True):
        text = text.replace(root.rstrip('/\\') + os.sep, '').replace(root.rstrip('/\\') + '/', '')
    for root in _temp_roots():
        # Only a whole absolute path: `src/tmp/x.py` or `/tmpl` are no temporary folders.
        text = re.sub(
            r'(?<![\w.~/\\-])' + re.escape(root) + r'(?:[/\\]' + _TEMP_PATH_END + r'|(?![\w.-]))', '<tmp>', text
        )
    text = re.sub(r'[A-Za-z]:\\[^\s\'"`]*?\\(?:Temp|tmp)\\' + _TEMP_PATH_END, '<tmp>', text, flags=re.IGNORECASE)
    text = _PYTEST_BASETEMP.sub('<tmp>', text)  # pytest's own folders under another root (`--basetemp`, TMPDIR)
    text = _HEX_ADDRESS.sub('0x…', text)
    text = _HOST_PORT.sub(r'\1:<puerto>', text)
    text = _DURATION.sub('<t>', text)
    return re.sub(r'\s+', ' ', text).strip()


def failure_key_lines(output: str, workspace: str = '') -> list[str]:
    """The lines that say what failed in a check's output, normalized: the tests that fail (pytest's ``FAILED …``/
    ``ERROR …`` without their message; its ``E …`` lines only when there is no such summary), the linter codes (with
    their file), else the last non-empty line.

    The same tests failing again are the same failure even if their assertion compares other values: a model that
    keeps changing the test data back and forth (adding and removing a row) must not dodge the repeat limit."""
    lines = output.splitlines()
    if lines and lines[0].startswith('…'):
        lines = lines[1:]  # cut by `_tail`: where it was cut depends on how long the rest is
    tests = [m for m in (_PYTEST_ID.match(line) for line in lines) if m]
    keys: list[str] = []
    for index, line in enumerate(lines):
        if _PYTEST_KEY.match(line):
            if not tests:
                keys.append(line)  # `E …` lines (or a summary without a test id): all there is
            continue
        concise = _LINT_CONCISE.match(line)
        if concise:
            keys.append(f"{concise.group('path')} {concise.group('code')}")
            continue
        full = _LINT_FULL.match(line)
        arrow = _LINT_ARROW.match(lines[index + 1]) if full and index + 1 < len(lines) else None
        if full and arrow:
            keys.append(f"{arrow.group('path')} {full.group('code')}")
    keys = [f"{m.group('kind')} {m.group('id')}" for m in tests] + keys
    if not keys:
        last = next((line for line in reversed(lines) if line.strip()), '')
        keys = [last] if last else []
    return [_normalize_signature_line(k, workspace) for k in keys]


def failure_signature(report: VerificationReport, workspace: str = '') -> str:
    """What makes two failed verifications the same failure: the checks that fail, whether they ran out of time and
    their key lines (``failure_key_lines``: the failing tests, not their messages), without durations, addresses or
    temporary paths. ``""`` when no check failed."""
    parts: list[str] = []
    for result in report.results:
        if result.passed:
            continue
        parts.append(f'## {result.name}{" (tiempo agotado)" if result.timed_out else ""}')
        parts.extend(failure_key_lines(result.output_tail, workspace))
    return '\n'.join(parts)


def signature_digest(signature: str) -> str:
    """A short, stable id of a failure signature (for the audit)."""
    return hashlib.sha256(signature.encode('utf-8')).hexdigest()[:16]
