"""Core workspace tools: read, write, edit, bash, list_dir, glob, grep."""
from __future__ import annotations

import asyncio
import contextlib
import difflib
import fnmatch
import json
import os
import re
import shutil
import signal
import stat
import subprocess
import sys
import tempfile
import time
from collections.abc import Callable
from pathlib import Path, PurePosixPath
from typing import Any, Optional

from micro_harness.command_env import command_environ

MAX_READ_CHARS = 36000
MAX_BASH_CHARS = 24000
MAX_GREP_FILE_BYTES = 2 * 1024 * 1024
GREP_TIMEOUT_S = 20.0
IGNORED_DIRS = {
    ".git",
    "node_modules",
    ".venv",
    "venv",
    "__pycache__",
    ".mypy_cache",
    ".pytest_cache",
    "dist",
    "build",
}

#: Folders no file tool touches, whoever allows it: this program's own data (settings, skills, MCP servers, keys and
#: chats). `AgentHarness` adds its `agent_dir`; the Plataforma, all its data (`MICROHARNESS_PRIVATE_DIRS`).
PRIVATE_DIRS: set[Path] = {
    Path(p).expanduser().resolve() for p in os.environ.get("MICROHARNESS_PRIVATE_DIRS", "").split(os.pathsep) if p.strip()
}
#: Where the keys of a person are: a tool that walks folders skips them and one that names them is asked every time.
CREDENTIAL_NAMES = {
    ".ssh", ".gnupg", ".aws", ".azure", ".kube", ".docker", "gcloud", ".password-store", "keyrings", ".netrc",
    ".git-credentials", ".pgpass", ".npmrc", ".pypirc", ".credentials.json",
}
#: What git, the shell, the editor or the session run without anyone asking: written there, a text is a command.
SELF_RUNNING_NAMES = {
    ".git", ".husky", ".envrc", ".vscode", ".idea", "autostart", "systemd", ".profile", ".bashrc", ".bash_profile",
    ".bash_login", ".bash_logout", ".zshrc", ".zshenv", ".zprofile", ".zlogin", ".gitconfig", "config.fish", "conf.d",
}

CORE_TOOL_NAMES = {"read", "write", "edit", "bash", "list_dir", "glob", "grep"}

CORE_TOOL_SCHEMAS: list[dict[str, Any]] = [
    {
        "type": "function",
        "function": {
            "name": "read",
            "description": "Lee líneas de un archivo de texto numeradas. Usa offset y limit para archivos grandes.",
            "parameters": {
                "type": "object",
                "properties": {
                    "path": {"type": "string", "description": "Ruta relativa al workspace (o dentro de carpetas permitidas)."},
                    "offset": {"type": "integer", "description": "Línea inicial (1-indexed). Por defecto 1."},
                    "limit": {"type": "integer", "description": "Máximo de líneas a leer. Por defecto 250."},
                },
                "required": ["path"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "list_dir",
            "description": "Lista archivos y subcarpetas de un directorio de forma multiplataforma omitiendo carpetas ruidosas (.git, node_modules, .venv, etc.).",
            "parameters": {
                "type": "object",
                "properties": {
                    "path": {"type": "string", "description": "Ruta relativa al workspace o absoluta (por defecto '.')."},
                    "max_depth": {"type": "integer", "description": "Profundidad máxima (1-5, por defecto 2)."},
                    "max_entries": {"type": "integer", "description": "Máximo de entradas a mostrar (1-500, por defecto 200)."},
                },
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "glob",
            "description": "Busca archivos que coincidan con un patrón glob (ej. '**/*.py', 'src/**/*.ts').",
            "parameters": {
                "type": "object",
                "properties": {
                    "pattern": {"type": "string", "description": "Patrón glob a buscar."},
                    "path": {"type": "string", "description": "Directorio base de búsqueda (por defecto '.')."},
                    "max_results": {"type": "integer", "description": "Máximo de archivos devueltos (1-500, por defecto 200)."},
                },
                "required": ["pattern"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "grep",
            "description": "Busca texto o expresiones regulares dentro de archivos del workspace mostrando ruta, línea y contenido.",
            "parameters": {
                "type": "object",
                "properties": {
                    "pattern": {"type": "string", "description": "Texto o expresión regular a buscar."},
                    "path": {"type": "string", "description": "Archivo o directorio donde buscar (por defecto '.')."},
                    "glob_filter": {"type": "string", "description": "Filtro opcional de archivos (ej. '*.py', 'src/**/*.ts')."},
                    "case_sensitive": {"type": "boolean", "description": "Distinguir mayúsculas/minúsculas (por defecto false)."},
                    "max_matches": {"type": "integer", "description": "Máximo de coincidencias (1-300, por defecto 100)."},
                },
                "required": ["pattern"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "write",
            "description": "Crea o sobrescribe un archivo con contenido UTF-8 (crea carpetas padre si no existen).",
            "parameters": {
                "type": "object",
                "properties": {
                    "path": {"type": "string", "description": "Ruta del archivo a escribir."},
                    "content": {"type": "string", "description": "Contenido completo a guardar."},
                },
                "required": ["path", "content"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "edit",
            "description": "Reemplaza un bloque exacto y único de texto (`old_text` -> `new_text`) dentro de un archivo.",
            "parameters": {
                "type": "object",
                "properties": {
                    "path": {"type": "string", "description": "Ruta del archivo a modificar."},
                    "old_text": {"type": "string", "description": "Texto exacto existente a sustituir."},
                    "new_text": {"type": "string", "description": "Nuevo texto de reemplazo."},
                },
                "required": ["path", "old_text", "new_text"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "bash",
            "description": "Ejecuta un comando de terminal dentro del directorio de trabajo (PowerShell en Windows, bash/sh en macOS/Linux).",
            "parameters": {
                "type": "object",
                "properties": {
                    "command": {"type": "string", "description": "Comando a ejecutar."},
                    "timeout": {"type": "integer", "description": "Timeout en segundos (por defecto 60)."},
                },
                "required": ["command"],
            },
        },
    },
]


def _safe_read_bytes(
    target: Path,
    allowed_roots: list[Path],
    *,
    max_bytes: Optional[int] = None,
) -> bytes:
    """Read *target* blocking symlinks and hard-linked files pointing elsewhere."""
    if os.name != "nt" and hasattr(os, "O_NOFOLLOW"):
        fd = os.open(target, os.O_RDONLY | os.O_NOFOLLOW)
        fh = None
        try:
            st = os.fstat(fd)
            if not stat.S_ISREG(st.st_mode):
                raise PermissionError(f"No es un archivo regular: {target}")
            if st.st_nlink > 1:
                raise PermissionError(f"Acceso rechazado a enlace duro (st_nlink={st.st_nlink}): {target}")
            if max_bytes is not None and st.st_size > max_bytes:
                raise ValueError(f"Archivo demasiado grande para leer: {target}")
            fh = os.fdopen(fd, "rb", closefd=True)
            with fh:
                return fh.read()
        except BaseException:
            if fh is None:
                try:
                    os.close(fd)
                except OSError:
                    pass
            raise
    st = target.lstat()
    if stat.S_ISLNK(st.st_mode) or not stat.S_ISREG(st.st_mode):
        raise PermissionError(f"No es un archivo regular: {target}")
    if st.st_nlink > 1:
        raise PermissionError(f"Acceso rechazado a enlace duro (st_nlink={st.st_nlink}): {target}")
    if max_bytes is not None and st.st_size > max_bytes:
        raise ValueError(f"Archivo demasiado grande para leer: {target}")
    return target.read_bytes()


def _safe_write_text(target: Path, content: str) -> None:
    """Write *content* atomically, refusing existing symlinks or hard links."""
    target.parent.mkdir(parents=True, exist_ok=True)
    # Verify no parent component inside target is a symlink race and existing target is safe
    try:
        st = target.lstat()
        if stat.S_ISLNK(st.st_mode):
            raise PermissionError(f"No se permite escribir sobre un symlink: {target}")
        if st.st_nlink > 1:
            raise PermissionError(f"No se permite escribir sobre un enlace duro (st_nlink={st.st_nlink}): {target}")
    except FileNotFoundError:
        pass

    fd, tmp_name = tempfile.mkstemp(prefix=f".{target.name}.", suffix=".tmp", dir=str(target.parent))
    tmp_path = Path(tmp_name)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            fh.write(content)
        # Re-check just before atomic swap
        try:
            st_after = target.lstat()
            if stat.S_ISLNK(st_after.st_mode) or st_after.st_nlink > 1:
                raise PermissionError(f"Destino reemplazado por symlink o enlace duro: {target}")
        except FileNotFoundError:
            pass
        os.replace(tmp_path, target)
    except BaseException:
        try:
            tmp_path.unlink(missing_ok=True)
        except OSError:
            pass
        raise


def _resolve_path(
    workspace: Path,
    raw_path: str,
    allowed_paths: Optional[list[str]] = None,
) -> Path:
    ws_root = workspace.expanduser().resolve()
    p = Path(raw_path).expanduser()
    target = p.resolve() if p.is_absolute() else (ws_root / p).resolve()

    permitted_roots = [ws_root]
    for extra in allowed_paths or []:
        clean = str(extra or "").strip()
        if clean:
            permitted_roots.append(Path(clean).expanduser().resolve())

    if not any(target.is_relative_to(root) for root in permitted_roots):
        raise PermissionError(
            f"Ruta fuera del workspace permitido: {raw_path!r} ({target})"
        )
    if any(target.is_relative_to(private) for private in PRIVATE_DIRS):
        raise PermissionError(f"Ruta reservada: son los datos del propio agente o de la plataforma ({target})")
    return target


def _programs_folder(name: str) -> bool:
    """Whether *name*, right under the home folder, is where programs keep their settings and keys."""
    return name.startswith(".") or name.lower() in ("appdata", "library")  # the disk of a Mac ignores case


def guarded_access(
    workspace: Path, tool: str, arguments: dict[str, Any], allowed_paths: Optional[list[str]] = None
) -> str:
    """Why this call of a file tool is asked every time, or "": it reads credentials, or writes something that runs by
    itself. The path is the resolved one, so neither `..` nor a symlink hides it."""
    try:
        target = _resolve_path(workspace, str(arguments.get("path") or "."), allowed_paths=allowed_paths)
    except (OSError, ValueError, RuntimeError):
        return ""  # refused later, with its reason
    home, root = Path.home().resolve(), Path(workspace).expanduser().resolve()
    # With the home folder (or one above it) as the workspace, everything programs keep in it (keys, settings that run
    # by themselves) is asked, without having to know each name; not a folder of those the person chose by itself.
    if target != home and target.is_relative_to(home):
        top = home / target.relative_to(home).parts[0]
        chosen = [root, *(Path(p).expanduser().resolve() for p in allowed_paths or [] if str(p or "").strip())]
        if _programs_folder(top.name) and not any(folder.is_relative_to(top) for folder in chosen):
            return "es la configuración de tus programas"
    parts = {part.lower() for part in (target.relative_to(root) if target.is_relative_to(root) else target).parts}
    if parts & CREDENTIAL_NAMES:
        return "son credenciales"
    if tool in ("write", "edit") and parts & SELF_RUNNING_NAMES:
        return "ese archivo ejecuta órdenes por sí solo"
    return ""


def tool_read(
    workspace: Path,
    path: str,
    offset: int = 1,
    limit: int = 250,
    allowed_paths: Optional[list[str]] = None,
) -> tuple[bool, str]:
    target = _resolve_path(workspace, path, allowed_paths=allowed_paths)
    if not target.exists():
        return False, f"Archivo no encontrado: {target}"
    if not target.is_file():
        return False, f"No es un archivo regular: {target}"

    raw = _safe_read_bytes(target, [])
    if b"\x00" in raw[:4096]:
        return False, f"Archivo binario no legible como texto ({len(raw)} bytes): {target}"

    text = raw.decode("utf-8", errors="replace")
    lines = text.splitlines()
    total_lines = len(lines)
    start = max(1, int(offset or 1))
    count = max(1, min(1000, int(limit or 250)))
    slice_lines = lines[start - 1 : start - 1 + count]

    formatted = [f"{start + idx}: {line}" for idx, line in enumerate(slice_lines)]
    body = "\n".join(formatted)
    if len(body) > MAX_READ_CHARS:
        body = body[:MAX_READ_CHARS] + "\n... [salida truncada por tamaño]"

    end_line = start + len(slice_lines) - 1 if slice_lines else start - 1
    header = f"[{target} · líneas {start}-{end_line} de {total_lines}]"
    return True, f"{header}\n{body}"


def tool_write(
    workspace: Path,
    path: str,
    content: str,
    allowed_paths: Optional[list[str]] = None,
) -> tuple[bool, str]:
    target = _resolve_path(workspace, path, allowed_paths=allowed_paths)
    _safe_write_text(target, content)
    line_count = len(content.splitlines())
    byte_count = len(content.encode("utf-8"))
    return True, f"Escrito {target} ({line_count} líneas, {byte_count} bytes)."


def tool_edit(
    workspace: Path,
    path: str,
    old_text: str,
    new_text: str,
    allowed_paths: Optional[list[str]] = None,
) -> tuple[bool, str]:
    target = _resolve_path(workspace, path, allowed_paths=allowed_paths)
    if not target.exists() or not target.is_file():
        return False, f"Archivo no encontrado: {target}"

    content = _safe_read_bytes(target, []).decode("utf-8", errors="replace")
    occurrences = content.count(old_text)
    if occurrences == 0:
        return False, f"No se encontró `old_text` exacto en {target}."
    if occurrences > 1:
        return False, (
            f"`old_text` aparece {occurrences} veces en {target}. "
            "Incluye más líneas alrededor para hacerlo único."
        )

    updated = content.replace(old_text, new_text, 1)
    _safe_write_text(target, updated)
    diff = "\n".join(
        difflib.unified_diff(
            content.splitlines(),
            updated.splitlines(),
            fromfile=f"a/{target.name}",
            tofile=f"b/{target.name}",
            lineterm="",
        )
    )
    return True, diff or f"Actualizado {target}."


def _kill_command(proc: subprocess.Popen[str]) -> None:
    """Kill the command and everything it started: its process group, or on Windows its process tree."""
    if os.name == "nt":
        subprocess.run(["taskkill", "/T", "/F", "/PID", str(proc.pid)], capture_output=True, check=False,
                       creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
    else:
        with contextlib.suppress(OSError):
            os.killpg(proc.pid, signal.SIGKILL)
    with contextlib.suppress(OSError):
        proc.kill()


def _left_running(group: int) -> bool:
    """Whether the process group of a command that ended still has processes. Its leader is gone, and no new process gets
    that number while the group lives: if there is one with it, the group is someone else's by now."""
    try:
        os.killpg(group, 0)
    except OSError:
        return False
    try:
        os.kill(group, 0)
    except ProcessLookupError:
        return True
    except OSError:
        pass
    return False


async def stop_leftovers(groups: set[int], grace_s: float = 1.0) -> None:
    """End what the commands of *groups* left in the background: SIGTERM and, after *grace_s*, SIGKILL."""
    pending = {group for group in groups if _left_running(group)}
    groups.clear()
    for group in pending:
        with contextlib.suppress(OSError):
            os.killpg(group, signal.SIGTERM)
    deadline = time.monotonic() + grace_s
    while (pending := {group for group in pending if _left_running(group)}) and time.monotonic() < deadline:
        await asyncio.sleep(0.05)
    for group in pending:
        with contextlib.suppress(OSError):
            os.killpg(group, signal.SIGKILL)


def _run_bash_sync(
    workspace: Path, command: str, timeout: int, stopped: Optional[Callable[[], bool]] = None,
    running: Optional[list[subprocess.Popen[str]]] = None, leftovers: Optional[set[int]] = None,
) -> tuple[bool, str]:
    """Run *command*; past *timeout*, or once *stopped* says so («Detener»), it and its children are killed. *running*
    gets the process, for whoever stops waiting for it; *leftovers*, its process group if it ends well and leaves
    something in the background, for `stop_leftovers`."""
    ws = workspace if workspace.exists() else Path.cwd()
    if sys.platform == "win32":
        shell = shutil.which("powershell") or "powershell"
        argv = [shell, "-NoProfile", "-Command", command]
    else:
        bash_bin = shutil.which("bash") or shutil.which("sh") or "/bin/sh"
        flag = "-lc" if bash_bin.endswith("bash") else "-c"
        argv = [bash_bin, flag, command]

    kwargs: dict[str, Any] = {
        "cwd": str(ws),
        "stdin": subprocess.DEVNULL,
        "stdout": subprocess.PIPE,
        "stderr": subprocess.STDOUT,
        "text": True,
        "encoding": "utf-8",
        "errors": "replace",
        "env": command_environ(),  # without MicroHarness's keys and tokens (PLAT-002)
    }
    if os.name == "nt":
        kwargs["creationflags"] = getattr(subprocess, "CREATE_NO_WINDOW", 0)
    else:
        kwargs["start_new_session"] = True  # its own process group: the kill reaches what it leaves in the background

    limit = max(1, min(300, int(timeout or 60)))
    try:
        proc = subprocess.Popen(argv, **kwargs)
    except (OSError, ValueError) as exc:
        return False, f"Error ejecutando comando: {exc}"
    if running is not None:
        running.append(proc)
    deadline = time.monotonic() + limit
    ended = ""
    while True:
        try:
            out = (proc.communicate(timeout=0.2)[0] or "").strip()
            break
        except subprocess.TimeoutExpired:
            if stopped is not None and stopped():
                ended = "Comando detenido por el usuario."
            elif time.monotonic() >= deadline:
                ended = f"Timeout tras {limit}s."
            if ended:
                _kill_command(proc)
                try:
                    out = (proc.communicate(timeout=5)[0] or "").strip()
                except subprocess.TimeoutExpired:  # a child in another session keeps the pipe
                    out = ""
                return False, f"{ended}\n{out[:4000]}"
    if leftovers is not None and os.name != "nt" and _left_running(proc.pid):
        for group in list(leftovers):  # those that ended meanwhile: their number may be another group's some day
            if not _left_running(group):
                leftovers.discard(group)
        leftovers.add(proc.pid)
    if len(out) > MAX_BASH_CHARS:
        out = out[:MAX_BASH_CHARS] + "\n... [salida truncada]"
    ok = proc.returncode == 0
    return ok, f"[exit={proc.returncode}]\n{out}" if out else f"[exit={proc.returncode}] (sin salida)"


def _format_size(num_bytes: int) -> str:
    if num_bytes < 1024:
        return f"{num_bytes} B"
    if num_bytes < 1024 * 1024:
        return f"{num_bytes / 1024:.1f} KiB"
    return f"{num_bytes / (1024 * 1024):.1f} MiB"


def _match_glob(rel_posix: str, pattern: str) -> bool:
    pat = (pattern or "").strip().replace("\\", "/").lstrip("./")
    if not pat:
        return True
    p = PurePosixPath(rel_posix)
    candidates = [pat]
    if pat.startswith("**/"):
        candidates.append(pat[3:])
    if "/**/" in pat:
        candidates.append(pat.replace("/**/", "/"))
    for cand in candidates:
        if fnmatch.fnmatch(rel_posix, cand):
            return True
        try:
            if p.match(cand):
                return True
        except ValueError:
            pass
    return False


def _is_skipped(entry: os.DirEntry[str]) -> bool:
    """Whether a walk leaves this entry out: noisy folders, credentials (files too), this program's own data and what
    programs keep in the home folder."""
    if entry.name.lower() in CREDENTIAL_NAMES or Path(entry.path) in PRIVATE_DIRS:
        return True
    if _programs_folder(entry.name) and Path(entry.path).parent == Path.home().resolve():
        return True
    return entry.name in IGNORED_DIRS and entry.is_dir(follow_symlinks=False)


def _iter_workspace_files(root: Path):
    """Yield `(abs_path, rel_posix)` pruning noisy IGNORED_DIRS."""
    stack: list[Path] = [root]
    while stack:
        current = stack.pop(0)
        try:
            entries = sorted(os.scandir(current), key=lambda e: e.name.lower())
        except OSError:
            continue
        subdirs: list[Path] = []
        for entry in entries:
            try:
                if entry.is_dir(follow_symlinks=False):
                    if _is_skipped(entry):
                        continue
                    subdirs.append(Path(entry.path))
                elif entry.is_file(follow_symlinks=False) and not _is_skipped(entry):
                    p = Path(entry.path)
                    rel = p.relative_to(root).as_posix()
                    yield p, rel
            except OSError:
                continue
        if subdirs:
            stack = subdirs + stack


def tool_list_dir(
    workspace: Path,
    path: str = ".",
    max_depth: int = 2,
    max_entries: int = 200,
    allowed_paths: Optional[list[str]] = None,
) -> tuple[bool, str]:
    target = _resolve_path(workspace, path or ".", allowed_paths=allowed_paths)
    if not target.exists():
        return False, f"Directorio no encontrado: {target}"
    if not target.is_dir():
        return False, f"No es un directorio: {target}"

    depth_limit = max(1, min(5, int(max_depth or 2)))
    entry_limit = max(1, min(500, int(max_entries or 200)))
    lines: list[str] = []
    truncated = False

    def _walk(cur: Path, depth: int, prefix: str) -> None:
        nonlocal truncated
        if len(lines) >= entry_limit:
            truncated = True
            return
        try:
            entries = list(os.scandir(cur))
        except OSError:
            return
        entries.sort(key=lambda e: (not e.is_dir(follow_symlinks=False), e.name.lower()))
        for entry in entries:
            if len(lines) >= entry_limit:
                truncated = True
                return
            try:
                is_dir = entry.is_dir(follow_symlinks=False)
            except OSError:
                continue
            if is_dir:
                if _is_skipped(entry):
                    continue
                lines.append(f"{prefix}{entry.name}/ [dir]")
                if depth < depth_limit:
                    _walk(Path(entry.path), depth + 1, prefix + "  ")
            else:
                try:
                    sz = entry.stat(follow_symlinks=False).st_size
                except OSError:
                    sz = 0
                lines.append(f"{prefix}{entry.name} ({_format_size(sz)})")

    _walk(target, 1, "")
    header = f"[{target} · {len(lines)} entradas]"
    if not lines:
        return True, f"{header}\n(directorio vacío)"
    body = "\n".join(lines)
    if truncated:
        body += f"\n... [limitado a {entry_limit} entradas]"
    return True, f"{header}\n{body}"


def tool_glob(
    workspace: Path,
    pattern: str,
    path: str = ".",
    max_results: int = 200,
    allowed_paths: Optional[list[str]] = None,
) -> tuple[bool, str]:
    pat = (pattern or "").strip()
    if not pat:
        return False, "El parámetro `pattern` es obligatorio."
    target = _resolve_path(workspace, path or ".", allowed_paths=allowed_paths)
    if not target.exists():
        return False, f"Directorio no encontrado: {target}"
    if not target.is_dir():
        return False, f"No es un directorio: {target}"

    limit = max(1, min(500, int(max_results or 200)))
    matches: list[str] = []
    truncated = False
    for _, rel in _iter_workspace_files(target):
        if _match_glob(rel, pat):
            matches.append(rel)
            if len(matches) >= limit:
                truncated = True
                break

    header = f"[{target} · patrón `{pat}` · {len(matches)} archivo(s)]"
    if not matches:
        return True, f"{header}\n(sin coincidencias)"
    body = "\n".join(matches)
    if truncated:
        body += f"\n... [limitado a {limit} resultados]"
    return True, f"{header}\n{body}"


def tool_grep(
    workspace: Path,
    pattern: str,
    path: str = ".",
    glob_filter: str = "",
    case_sensitive: bool = False,
    max_matches: int = 100,
    allowed_paths: Optional[list[str]] = None,
) -> tuple[bool, str]:
    raw_pat = pattern or ""
    if not raw_pat:
        return False, "El parámetro `pattern` es obligatorio."
    flags = 0 if case_sensitive else re.IGNORECASE
    try:
        regex = re.compile(raw_pat, flags)
    except re.error as exc:
        return False, f"Expresión regular inválida `{raw_pat}`: {exc}"

    target = _resolve_path(workspace, path or ".", allowed_paths=allowed_paths)
    if not target.exists():
        return False, f"Ruta no encontrada: {target}"

    limit = max(1, min(300, int(max_matches or 100)))
    matches: list[str] = []
    truncated = False

    def _search_file(file_path: Path, display_rel: str, *, raise_on_permission: bool = False) -> None:
        nonlocal truncated
        try:
            raw = _safe_read_bytes(file_path, [], max_bytes=MAX_GREP_FILE_BYTES)
        except PermissionError:
            if raise_on_permission:
                raise
            return
        except (OSError, ValueError):
            return
        if b"\x00" in raw[:4096]:
            return
        text = raw.decode("utf-8", errors="replace")
        for line_no, line in enumerate(text.splitlines(), start=1):
            if regex.search(line):
                snippet = line if len(line) <= 300 else line[:300] + "..."
                matches.append(f"{display_rel}:{line_no}: {snippet}")
                if len(matches) >= limit:
                    truncated = True
                    return

    if target.is_file():
        _search_file(target, target.name, raise_on_permission=True)
    else:
        gfilter = (glob_filter or "").strip()
        for fpath, rel in _iter_workspace_files(target):
            if gfilter and not (_match_glob(rel, gfilter) or fnmatch.fnmatch(fpath.name, gfilter)):
                continue
            _search_file(fpath, rel)
            if truncated:
                break

    header = f"[{target} · grep `{raw_pat}` · {len(matches)} coincidencia(s)]"
    if not matches:
        return True, f"{header}\n(sin coincidencias)"
    body = "\n".join(matches)
    if len(body) > MAX_READ_CHARS:
        body = body[:MAX_READ_CHARS] + "\n... [salida truncada por tamaño]"
    elif truncated:
        body += f"\n... [limitado a {limit} coincidencias]"
    return True, f"{header}\n{body}"


_WORKER = "import json, sys; from micro_harness import tools; tools._worker_main(json.load(sys.stdin))"


def _worker_main(call: dict[str, Any]) -> None:
    PRIVATE_DIRS.update(map(Path, call["private"]))
    try:
        ok, output = tool_grep(Path(call["workspace"]), **call["arguments"])
    except Exception as exc:  # noqa: BLE001 - its text goes to the model, as from `execute_core_tool`
        ok, output = False, f"Error en `grep`: {exc}"
    json.dump([ok, output], sys.stdout)


async def _grep_in_process(workspace: Path, **arguments: Any) -> tuple[bool, str]:
    """`tool_grep` in a process of its own, killed after `GREP_TIMEOUT_S`: `re` keeps the GIL while it backtracks, so a
    pattern such as ``(a+)+$`` froze every session, and a thread can't be stopped."""
    if getattr(sys, "frozen", False):  # the packaged app is no Python to run `-c` with: there it stays in a thread
        return await asyncio.to_thread(tool_grep, workspace, **arguments)
    proc = await asyncio.create_subprocess_exec(
        sys.executable, "-c", _WORKER,
        stdin=asyncio.subprocess.PIPE, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.DEVNULL,
        cwd=str(Path(__file__).resolve().parents[1]), env=command_environ(),
        creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0) if os.name == "nt" else 0,
    )
    call = json.dumps({"workspace": str(workspace), "arguments": arguments, "private": [str(p) for p in PRIVATE_DIRS]}).encode("utf-8")
    try:
        out, _ = await asyncio.wait_for(proc.communicate(call), GREP_TIMEOUT_S)
    except TimeoutError:
        return False, (
            f"La búsqueda superó los {GREP_TIMEOUT_S:.0f} s: simplifica la expresión regular (cuantificadores anidados "
            "como `(a+)+`) o limita la ruta."
        )
    finally:
        if proc.returncode is None:
            proc.kill()
            await proc.wait()
    if proc.returncode != 0:
        return False, "Error en `grep`: la búsqueda terminó de forma inesperada."
    ok, output = json.loads(out)
    return bool(ok), str(output)


async def execute_core_tool(
    workspace: Path,
    name: str,
    arguments: dict[str, Any],
    allowed_paths: Optional[list[str]] = None,
    stopped: Optional[Callable[[], bool]] = None,
    leftovers: Optional[set[int]] = None,
) -> tuple[bool, str]:
    try:
        if name == "read":
            return await asyncio.to_thread(
                tool_read,
                workspace,
                str(arguments.get("path") or ""),
                int(arguments.get("offset") or 1),
                int(arguments.get("limit") or 250),
                allowed_paths,
            )
        if name == "list_dir":
            return await asyncio.to_thread(
                tool_list_dir,
                workspace,
                str(arguments.get("path") or "."),
                int(arguments.get("max_depth") or 2),
                int(arguments.get("max_entries") or 200),
                allowed_paths,
            )
        if name == "glob":
            return await asyncio.to_thread(
                tool_glob,
                workspace,
                str(arguments.get("pattern") or ""),
                str(arguments.get("path") or "."),
                int(arguments.get("max_results") or 200),
                allowed_paths,
            )
        if name == "grep":
            return await _grep_in_process(
                workspace,
                pattern=str(arguments.get("pattern") or ""),
                path=str(arguments.get("path") or "."),
                glob_filter=str(arguments.get("glob_filter") or ""),
                case_sensitive=bool(arguments.get("case_sensitive", False)),
                max_matches=int(arguments.get("max_matches") or 100),
                allowed_paths=allowed_paths,
            )
        if name == "write":
            return await asyncio.to_thread(
                tool_write,
                workspace,
                str(arguments.get("path") or ""),
                str(arguments.get("content") or ""),
                allowed_paths,
            )
        if name == "edit":
            return await asyncio.to_thread(
                tool_edit,
                workspace,
                str(arguments.get("path") or ""),
                str(arguments.get("old_text") or ""),
                str(arguments.get("new_text") or ""),
                allowed_paths,
            )
        if name == "bash":
            running: list[subprocess.Popen[str]] = []
            try:
                return await asyncio.to_thread(
                    _run_bash_sync,
                    workspace,
                    str(arguments.get("command") or ""),
                    int(arguments.get("timeout") or 60),
                    stopped,
                    running,
                    leftovers,
                )
            except asyncio.CancelledError:
                # Ctrl+C in the CLI, or the server stopping: in a process group of its own, neither reaches the command.
                for proc in running:
                    _kill_command(proc)
                raise
        return False, f"Herramienta desconocida: {name}"
    except Exception as exc:
        return False, f"Error en `{name}`: {exc}"


def describe_tools(tool_schemas: list[dict[str, Any]]) -> str:
    lines: list[str] = []
    for item in tool_schemas:
        fn = item.get("function") or {}
        name = fn.get("name") or ""
        desc = fn.get("description") or ""
        if name:
            lines.append(f"- `{name}`: {desc}")
    return "\n".join(lines)
