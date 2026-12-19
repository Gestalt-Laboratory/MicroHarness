"""Workspace evidence: what actually changed on disk (port of ``phase-machine/src/evidence.ts``)."""

from __future__ import annotations

import hashlib
import os
import stat
import sys
from collections.abc import Mapping, Sequence
from dataclasses import dataclass

from .paths import EVIDENCE_EXCLUDED_DIRS, is_in_scope, is_link_stat


@dataclass(frozen=True)
class WorkspaceSnapshot:
    root: str
    files: Mapping[str, str]


def snapshot_workspace(workspace: str) -> WorkspaceSnapshot:
    """Hash del contenido y permisos. No sigue symlinks ni almacena texto de los archivos.

    Un fichero especial (una tubería FIFO, un socket o un dispositivo, que puede dejar el código que ejecuta una
    comprobación) cuenta por su tipo y permisos, sin abrirlo: leer una FIFO se queda esperando para siempre."""
    files: dict[str, str] = {}

    def visit(directory: str, prefix: str) -> None:
        with os.scandir(directory) as entries:
            names = [entry.name for entry in entries]
        for name in names:
            if (name.lower() if sys.platform == 'win32' else name) in EVIDENCE_EXCLUDED_DIRS:
                continue
            path = os.path.join(directory, name)
            relative = prefix + name
            st = os.lstat(path)
            if is_link_stat(st):
                files[relative] = f'link:{os.readlink(path)}'
            elif stat.S_ISDIR(st.st_mode):
                visit(path, relative + '/')
            elif stat.S_ISREG(st.st_mode):
                digest = hashlib.sha256()
                with open(path, 'rb') as handle:
                    for block in iter(lambda: handle.read(1 << 20), b''):
                        digest.update(block)
                files[relative] = f'{st.st_mode}:{digest.hexdigest()}'
            else:
                # Sin abrirlo: su contenido no es un dato del espacio de trabajo, pero que aparezca o cambie sí.
                files[relative] = f'special:{st.st_mode}'

    root = os.path.abspath(workspace)
    visit(root, '')
    return WorkspaceSnapshot(root=root, files=files)


def changed_paths(before: WorkspaceSnapshot, after: WorkspaceSnapshot) -> list[str]:
    if before.root != after.root:
        raise ValueError('El directorio de trabajo cambió durante la tarea.')
    keys = set(before.files) | set(after.files)
    return sorted(path for path in keys if before.files.get(path) != after.files.get(path))


def inspect_changes(
    before: WorkspaceSnapshot,
    after: WorkspaceSnapshot,
    scope: Sequence[str],
    protected_files: Sequence[str] = ('ck-standards.yml',),
) -> str | None:
    """None when every effective change is in scope and none touches a protected file; else the reason."""
    changed = changed_paths(before, after)
    if not changed:
        return 'No hay cambios efectivos respecto al inicio del plan.'
    outside = [
        path for path in changed
        if not is_in_scope(path, scope, after.root) or is_in_scope(path, protected_files, after.root)
    ]
    if outside:
        return f'Cambios fuera del alcance o protegidos: {", ".join(outside)}'
    return None


def evidence_summary(before: WorkspaceSnapshot, after: WorkspaceSnapshot) -> str:
    paths = changed_paths(before, after)
    shown = '\n'.join(f'- {path}' for path in paths[:30])
    return f'Cambios efectivos ({len(paths)} archivos):\n{shown}{chr(10) + "…" if len(paths) > 30 else ""}'
