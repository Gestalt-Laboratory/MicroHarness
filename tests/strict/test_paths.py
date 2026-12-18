"""Ported from context-kernel harness/tests/harness.test.ts (scope / physical paths)."""

from __future__ import annotations

import os
import subprocess
import sys
import tempfile
import shutil

from micro_harness.strict.internal_calls import is_internal_call
from micro_harness.strict.paths import is_in_scope


def _link_dir(target: str, link: str) -> None:
    if sys.platform == 'win32':
        # Node's symlinkSync(..., 'junction'): no privileges needed.
        subprocess.run(['cmd', '/c', 'mklink', '/J', link, target], check=True, capture_output=True)
    else:
        os.symlink(target, link, target_is_directory=True)


def test_scope_rejects_an_in_scope_junction_that_points_to_a_sibling_directory():
    workspace = tempfile.mkdtemp(prefix='ck-physical-scope-')
    try:
        os.mkdir(os.path.join(workspace, 'src'))
        os.mkdir(os.path.join(workspace, 'private'))
        _link_dir(os.path.join(workspace, 'private'), os.path.join(workspace, 'src', 'alias'))
        assert is_in_scope('src/new.ts', ['src/'], workspace) is True
        assert is_in_scope('src/alias/new.ts', ['src/'], workspace) is False
    finally:
        alias = os.path.join(workspace, 'src', 'alias')
        if os.path.lexists(alias):
            os.unlink(alias) if sys.platform != 'win32' else os.rmdir(alias)
        shutil.rmtree(workspace, ignore_errors=True)


def test_scope_exact_files_escapes_and_protected_dirs():
    workspace = tempfile.mkdtemp(prefix='ck-scope-')
    try:
        os.mkdir(os.path.join(workspace, 'src'))
        assert is_in_scope('src/a.ts', ['src/a.ts'], workspace) is True
        assert is_in_scope('src\\a.ts', ['src/a.ts'], workspace) is True
        assert is_in_scope('src/b.ts', ['src/a.ts'], workspace) is False
        assert is_in_scope('src/a.ts', ['src'], workspace) is False  # a directory needs the trailing slash
        assert is_in_scope('../outside.ts', ['src/'], workspace) is False
        assert is_in_scope('src/../../outside.ts', ['src/'], workspace) is False
        assert is_in_scope('.git/config', ['./'], workspace) is False
        assert is_in_scope('.context-kernel/x.json', ['./'], workspace) is False
        assert is_in_scope('src/a.ts:stream', ['src/'], workspace) is False
        assert is_in_scope('', ['src/'], workspace) is False
        assert is_in_scope('src/a.ts', [], workspace) is False
    finally:
        shutil.rmtree(workspace, ignore_errors=True)


def test_internal_calls_are_recognised_by_prefix():
    assert is_internal_call('blank-path-123') is True
    assert is_internal_call('ck-ws-abc') is True
    assert is_internal_call('call_1') is False
    assert is_internal_call(None) is False
