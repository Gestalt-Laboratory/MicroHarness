"""Core workspace tools: read, write, edit, bash."""
from __future__ import annotations

import asyncio
import difflib
import os
import shutil
import subprocess
import sys
from pathlib import Path
from typing import Any, Optional

MAX_READ_CHARS = 36000
MAX_BASH_CHARS = 24000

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
    return target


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

    raw = target.read_bytes()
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
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(content, encoding="utf-8")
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

    content = target.read_text(encoding="utf-8", errors="replace")
    occurrences = content.count(old_text)
    if occurrences == 0:
        return False, f"No se encontró `old_text` exacto en {target}."
    if occurrences > 1:
        return False, (
            f"`old_text` aparece {occurrences} veces en {target}. "
            "Incluye más líneas alrededor para hacerlo único."
        )

    updated = content.replace(old_text, new_text, 1)
    target.write_text(updated, encoding="utf-8")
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


def _run_bash_sync(workspace: Path, command: str, timeout: int) -> tuple[bool, str]:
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
        "stdout": subprocess.PIPE,
        "stderr": subprocess.STDOUT,
        "text": True,
        "encoding": "utf-8",
        "errors": "replace",
    }
    if os.name == "nt":
        kwargs["creationflags"] = getattr(subprocess, "CREATE_NO_WINDOW", 0)

    try:
        res = subprocess.run(argv, timeout=max(1, min(300, int(timeout or 60))), **kwargs)
        out = (res.stdout or "").strip()
        if len(out) > MAX_BASH_CHARS:
            out = out[:MAX_BASH_CHARS] + "\n... [salida truncada]"
        ok = res.returncode == 0
        return ok, f"[exit={res.returncode}]\n{out}" if out else f"[exit={res.returncode}] (sin salida)"
    except subprocess.TimeoutExpired as exc:
        partial = (exc.stdout or "") if isinstance(exc.stdout, str) else ""
        return False, f"Timeout tras {timeout}s.\n{partial[:4000]}"
    except Exception as exc:
        return False, f"Error ejecutando comando: {exc}"


async def execute_core_tool(
    workspace: Path,
    name: str,
    arguments: dict[str, Any],
    allowed_paths: Optional[list[str]] = None,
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
            return await asyncio.to_thread(
                _run_bash_sync,
                workspace,
                str(arguments.get("command") or ""),
                int(arguments.get("timeout") or 60),
            )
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
