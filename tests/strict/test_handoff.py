"""Ported from context-kernel harness/tests/harness.test.ts (handoff-bridge).

The StrictPhaseService half of the TS test (scope re-filtering on restore) belongs to the phase machine port.
"""

from __future__ import annotations

import json
from dataclasses import dataclass, field
from pathlib import Path

from micro_harness.strict.handoff import (
    DEFAULT_BRIDGE_STATE_FILE,
    HandoffMeta,
    load_handoff_file,
    save_handoff_file,
)


@dataclass
class _State:
    phase: str = 'understand'
    context_loaded: bool = False
    delivered_notes: set[str] = field(default_factory=set)
    citations: list[str] = field(default_factory=list)
    scope_files: list[str] = field(default_factory=list)
    requirements: list[str] = field(default_factory=list)
    plan_summary: str | None = None
    verified_passed: bool = False
    registered_notes: list[str] = field(default_factory=list)


def test_handoff_bridge_loads_and_saves_bridge_state_json_with_strict_phase_constraints(tmp_path: Path):
    (tmp_path / '.context-kernel').mkdir()
    (tmp_path / 'src').mkdir()
    (tmp_path / 'src' / 'a.ts').write_text('export const a = 1\n', encoding='utf-8')
    # markContextLoaded(['note-1']) + approvePlan('Editar a.ts', [...], ['note-1'])
    state = _State(
        phase='execute',
        context_loaded=True,
        delivered_notes={'note-1'},
        citations=['note-1'],
        scope_files=['src/a.ts', 'outside/secret.ts'],
        plan_summary='Editar a.ts',
    )

    path = save_handoff_file(
        str(tmp_path), state, None,
        HandoffMeta(session_id='ses-test-1', agent='claude-code', prompt_briefing='Relevo desde Claude Code'),
    )
    assert Path(path) == tmp_path / DEFAULT_BRIDGE_STATE_FILE
    loaded = load_handoff_file(str(tmp_path))
    assert loaded is not None
    assert loaded.phase == 'execute'
    assert loaded.scope_files == ['src/a.ts', 'outside/secret.ts']
    assert loaded.prompt_briefing == 'Relevo desde Claude Code'
    assert loaded.citations == ['note-1']
    assert loaded.delivered_notes == ['note-1']
    assert loaded.plan_summary == 'Editar a.ts'
    assert loaded.context_loaded is True
    assert loaded.verified_passed is False
    assert loaded.source_session_id == 'ses-test-1'
    assert loaded.source_agent == 'claude-code'


def test_handoff_file_format_matches_the_typescript_bridge(tmp_path: Path):
    state = _State(phase='plan', context_loaded=True, delivered_notes={'b', 'a'}, citations=['a'])
    path = save_handoff_file(str(tmp_path), state)
    raw = Path(path).read_bytes().decode('utf-8')
    assert raw == json.dumps({
        'governance': {
            'phase': 'plan', 'plan_summary': None, 'scope_files': [], 'citations': ['a'], 'requirements': [],
            'verified_passed': False, 'registered_notes': [],
        },
        'dsh_state': {
            'phase': 'plan', 'contextLoaded': True, 'deliveredNotes': ['a', 'b'], 'planSummary': None,
            'scopeFiles': [], 'citations': ['a'], 'requirements': [], 'verifiedPassed': False, 'registeredNotes': [],
        },
    }, indent=2) + '\n'
    assert '\r\n' not in raw
    # JSON.stringify(_, null, 2) renders an empty array as [] and keeps non-ASCII text as is.
    assert '"scope_files": [],' in raw


def test_handoff_loads_governance_only_bundles_and_rejects_invalid_files(tmp_path: Path):
    bridge = tmp_path / DEFAULT_BRIDGE_STATE_FILE
    bridge.parent.mkdir(parents=True)
    assert load_handoff_file(str(tmp_path)) is None
    bridge.write_text(json.dumps({
        'governance': {
            'phase': 'verify', 'plan_summary': '  Plan  ', 'scope_files': ['src/', 3], 'citations': ['n1'],
            'requirements': ['REQ-1'], 'verified_passed': True, 'registered_notes': [], 'session_id': 's', 'agent': 'oc',
        },
        'prompt_briefing': '   ',
    }), encoding='utf-8')
    loaded = load_handoff_file(str(tmp_path))
    assert loaded is not None
    assert loaded.phase == 'verify'
    assert loaded.plan_summary == 'Plan'
    assert loaded.scope_files == ['src/']
    assert loaded.delivered_notes == ['n1']  # falls back to citations
    assert loaded.requirements == ['REQ-1']
    assert loaded.verified_passed is True
    assert loaded.context_loaded is True  # past UNDERSTAND
    assert loaded.prompt_briefing is None
    assert (loaded.source_session_id, loaded.source_agent) == ('s', 'oc')

    bridge.write_text(json.dumps({'dsh_state': {'phase': 'understand', 'deliveredNotes': []}}), encoding='utf-8')
    fresh = load_handoff_file(str(tmp_path))
    assert fresh is not None and fresh.context_loaded is False

    bridge.write_text(json.dumps({'dsh_state': {'phase': 'hack'}}), encoding='utf-8')
    assert load_handoff_file(str(tmp_path)) is None
    bridge.write_text('{not json', encoding='utf-8')
    assert load_handoff_file(str(tmp_path)) is None
    bridge.write_text('[]', encoding='utf-8')
    assert load_handoff_file(str(tmp_path)) is None
