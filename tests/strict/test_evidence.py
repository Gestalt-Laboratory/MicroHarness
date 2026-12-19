"""Ported from context-kernel harness/tests/evidence.test.ts."""

from __future__ import annotations

import os
import re
import shutil
import tempfile

from micro_harness.strict.evidence import changed_paths, evidence_summary, inspect_changes, snapshot_workspace


def test_evidence_detects_effective_changes_preserves_dirty_baselines_and_catches_extra_edits():
    root = tempfile.mkdtemp(prefix='ck-evidence-')
    try:
        os.mkdir(os.path.join(root, 'src'))
        a = os.path.join(root, 'src', 'a.ts')

        def write(path: str, text: str) -> None:
            with open(path, 'w', encoding='utf-8') as handle:
                handle.write(text)

        write(a, 'preexisting user change')
        baseline = snapshot_workspace(root)
        assert re.search('No hay cambios', inspect_changes(baseline, snapshot_workspace(root), ['src/']) or '')
        write(a, 'verified code')
        verified = snapshot_workspace(root)
        assert inspect_changes(baseline, verified, ['src/a.ts']) is None
        write(os.path.join(root, 'README.md'), 'out of scope')
        assert re.search('README.md', inspect_changes(baseline, snapshot_workspace(root), ['src/a.ts']) or '')
        assert changed_paths(verified, snapshot_workspace(root)) == ['README.md']
        os.remove(os.path.join(root, 'README.md'))
        write(a, 'preexisting user change')
        assert changed_paths(baseline, snapshot_workspace(root)) == []
        os.rename(a, os.path.join(root, 'src', 'renamed.ts'))
        assert changed_paths(baseline, snapshot_workspace(root)) == ['src/a.ts', 'src/renamed.ts']
        assert evidence_summary(baseline, snapshot_workspace(root)) == (
            'Cambios efectivos (2 archivos):\n- src/a.ts\n- src/renamed.ts'
        )
    finally:
        shutil.rmtree(root, ignore_errors=True)


def test_evidence_protects_a_custom_standards_file_even_when_it_is_inside_the_plan_scope():
    root = tempfile.mkdtemp(prefix='ck-profile-evidence-')
    try:
        os.mkdir(os.path.join(root, 'config'))
        profile = os.path.join(root, 'config', 'rules.yml')
        with open(profile, 'w', encoding='utf-8') as handle:
            handle.write('original profile')
        baseline = snapshot_workspace(root)
        with open(profile, 'w', encoding='utf-8') as handle:
            handle.write('weakened profile')
        assert re.search('protegidos', inspect_changes(baseline, snapshot_workspace(root), ['config/'], [profile]) or '')
    finally:
        shutil.rmtree(root, ignore_errors=True)


def test_evidence_skips_excluded_dirs():
    root = tempfile.mkdtemp(prefix='ck-evidence-excluded-')
    try:
        os.makedirs(os.path.join(root, '.git'))
        os.makedirs(os.path.join(root, 'node_modules', 'x'))
        baseline = snapshot_workspace(root)
        with open(os.path.join(root, '.git', 'HEAD'), 'w', encoding='utf-8') as handle:
            handle.write('ref')
        with open(os.path.join(root, 'node_modules', 'x', 'i.js'), 'w', encoding='utf-8') as handle:
            handle.write('x')
        assert changed_paths(baseline, snapshot_workspace(root)) == []
    finally:
        shutil.rmtree(root, ignore_errors=True)


def test_a_fifo_left_in_the_workspace_counts_without_being_opened(tmp_path):
    """A check can leave a FIFO (`mkfifo`): opening it to hash it would wait forever, and refusing it would leave the
    turn unable to present a plan. It counts by its type, without being opened."""
    import threading

    import pytest

    if not hasattr(os, 'mkfifo'):
        pytest.skip('sin FIFO en este sistema')
    (tmp_path / 'src').mkdir()
    (tmp_path / 'src' / 'a.py').write_text('x = 1\n', encoding='utf-8')
    before = snapshot_workspace(str(tmp_path))
    os.mkfifo(tmp_path / 'src' / 'tubo')
    result = {}
    worker = threading.Thread(target=lambda: result.setdefault('after', snapshot_workspace(str(tmp_path))), daemon=True)
    worker.start()
    worker.join(5)
    assert not worker.is_alive(), 'snapshot_workspace se quedó leyendo la FIFO'
    after = result['after']
    assert after.files['src/tubo'].startswith('special:')
    assert changed_paths(before, after) == ['src/tubo']
    assert 'src/tubo' in (inspect_changes(before, after, ['src/a.py']) or '')
