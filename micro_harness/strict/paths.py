"""Workspace path confinement for the strict harness (port of ``context-gate/src/paths.ts``).

A path is in scope only when its *physical* location (symlinks and Windows junctions resolved, through the
nearest existing ancestor for files that don't exist yet) is the same as its lexical location inside the
workspace: aliases that point elsewhere are rejected.
"""

from __future__ import annotations

import os
import re
import stat
import sys
from collections.abc import Sequence

EVIDENCE_EXCLUDED_DIRS: frozenset[str] = frozenset(
    {'.git', '.context-kernel', 'node_modules', '.venv', 'venv', '__pycache__', '.pytest_cache'}
)

_IS_WINDOWS = sys.platform == 'win32'
_IO_REPARSE_TAG_MOUNT_POINT = getattr(stat, 'IO_REPARSE_TAG_MOUNT_POINT', 0xA0000003)
_FILE_ATTRIBUTE_REPARSE_POINT = getattr(stat, 'FILE_ATTRIBUTE_REPARSE_POINT', 0x400)


def is_link_stat(st: os.stat_result) -> bool:
    """True for a symlink, and on Windows also for a junction (Node's ``lstat().isSymbolicLink()``)."""
    if stat.S_ISLNK(st.st_mode):
        return True
    if _IS_WINDOWS:
        attributes = getattr(st, 'st_file_attributes', 0)
        tag = getattr(st, 'st_reparse_tag', 0)
        return bool(attributes & _FILE_ATTRIBUTE_REPARSE_POINT) and tag == _IO_REPARSE_TAG_MOUNT_POINT
    return False


def _canonical_path(path: str) -> str | None:
    """Resolve the nearest existing ancestor so new files cannot escape through a junction."""
    try:
        return os.path.realpath(path, strict=True)
    except FileNotFoundError:
        pass
    except (OSError, ValueError, RuntimeError):
        return None
    try:
        if is_link_stat(os.lstat(path)):
            return None
    except FileNotFoundError:
        pass
    except (OSError, ValueError):
        return None
    parent = os.path.dirname(path)
    if parent == path:
        return None
    resolved_parent = _canonical_path(parent)
    if not resolved_parent:
        return None
    return os.path.normpath(os.path.join(resolved_parent, os.path.basename(path)))


def _relative(start: str, path: str) -> str | None:
    """``path.relative`` semantics: '' for the same path; None when there is no relative path (other drive)."""
    try:
        rel = os.path.relpath(path, start)
    except ValueError:
        return None
    return '' if rel == '.' else rel


def _within(root: str, path: str) -> bool:
    rel = _relative(root, path)
    return rel is not None and rel != '..' and not rel.startswith('..' + os.sep) and not os.path.isabs(rel)


def _resolve(*parts: str) -> str:
    return os.path.abspath(os.path.join(*parts))


def _scoped_path(workspace: str, raw: str) -> str | None:
    name = raw.replace('\\', '/')
    if _IS_WINDOWS and any(re.search(r'[. ]$', part) and part not in ('.', '..') for part in name.split('/')):
        return None
    if not name or any(part.lower() in ('.git', '.context-kernel') for part in name.split('/')):
        return None
    if ':' in re.sub(r'^[a-z]:/', '', name, count=1, flags=re.IGNORECASE) or re.match(r'^[a-z]:[^/]', name, re.IGNORECASE):
        return None
    if not _IS_WINDOWS and re.match(r'^[a-z]:', name, re.IGNORECASE):
        return None
    workspace_abs = _resolve(workspace)
    root = _canonical_path(workspace_abs)
    lexical = _resolve(workspace, name)
    if not root or not _within(workspace_abs, lexical):
        return None
    physical = _canonical_path(lexical)
    if not physical or not _within(root, physical):
        return None
    # Scope and standards checks must see the same path. Reject symlink/junction aliases.
    physical_rel = _relative(root, physical)
    lexical_rel = _relative(workspace_abs, lexical)
    if physical_rel != lexical_rel and (
        not _IS_WINDOWS or (physical_rel or '').lower() != (lexical_rel or '').lower()
    ):
        return None
    return physical


def is_in_scope(target_path: str, scope_files: Sequence[str], workspace: str | None = None) -> bool:
    """True when ``target_path`` is one of ``scope_files`` or inside one of its ``dir/`` entries."""
    ws = os.getcwd() if workspace is None else workspace
    target = _scoped_path(ws, target_path)
    if not target:
        return False
    for entry in scope_files:
        allowed = _scoped_path(ws, entry)
        if not allowed:
            continue
        if entry.endswith('/'):
            if _within(allowed, target):
                return True
        elif _relative(allowed, target) == '':
            return True
    return False


def open_in_workspace(workspace: str, file: str, flags: int) -> int:
    """A descriptor of the harness's own *file* (audit log, handoff) under *workspace*, following no link.

    The repository may be someone else's: with ``.context-kernel/audit.jsonl`` (or ``.context-kernel`` itself) a
    symlink to ``~/.bash_profile``, appending a record would write there. Missing folders are created (0700) and a new
    file is private (0600). A link anywhere below the workspace, a hard link or anything but a regular file is an
    ``OSError``. An absolute *file* (only the headless runner sets one) is opened as given, its last part not followed.
    """
    nofollow = getattr(os, 'O_NOFOLLOW', 0)
    flags |= nofollow | getattr(os, 'O_CLOEXEC', 0) | getattr(os, 'O_NONBLOCK', 0)  # a FIFO never blocks the turn
    create = bool(flags & os.O_CREAT)
    if os.path.isabs(file):
        if create:
            os.makedirs(os.path.dirname(file), exist_ok=True)
        fd = os.open(file, flags, 0o600)
    elif nofollow and os.open in os.supports_dir_fd:
        *folders, name = [part for part in file.replace('\\', '/').split('/') if part not in ('', '.')]
        if '..' in (*folders, name):
            raise PermissionError(f'Ruta fuera del workspace: {file}')
        folder = os.open(workspace, os.O_RDONLY | os.O_DIRECTORY | os.O_CLOEXEC)
        try:
            for part in folders:
                if create:
                    try:
                        os.mkdir(part, 0o700, dir_fd=folder)
                    except FileExistsError:
                        pass
                inner = os.open(part, os.O_RDONLY | os.O_DIRECTORY | os.O_CLOEXEC | nofollow, dir_fd=folder)
                os.close(folder)
                folder = inner
            fd = os.open(name, flags, 0o600, dir_fd=folder)
        finally:
            os.close(folder)
    else:  # Windows: no O_NOFOLLOW; the physical location (symlinks, junctions) must be the written one
        target = os.path.join(workspace, file)
        if _scoped_path(workspace, file) is None:
            raise PermissionError(f'Ruta enlazada fuera del workspace: {file}')
        if create:
            os.makedirs(os.path.dirname(target), exist_ok=True)
        fd = os.open(target, flags, 0o600)
    try:
        st = os.fstat(fd)
        if not stat.S_ISREG(st.st_mode) or st.st_nlink > 1:
            raise PermissionError(f'No es un archivo propio del workspace: {file}')
        if flags & os.O_WRONLY and not flags & os.O_APPEND:
            os.ftruncate(fd, 0)  # truncated only now: O_TRUNC would empty a hard-linked file before this check
    except BaseException:
        os.close(fd)
        raise
    return fd
