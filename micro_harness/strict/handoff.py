"""Handoff bridge: ``.context-kernel/bridge-state.json`` (port of ``phase-machine/src/handoff-bridge.ts``).

The file is shared with other agents (Claude Code, OpenCode, dsh): its JSON shape — a ``governance`` block in
snake_case and a ``dsh_state`` block in camelCase — must stay exactly as the TypeScript bridge reads and writes it.
"""

from __future__ import annotations

import json
import math
import os
from collections.abc import Collection, Mapping
from dataclasses import dataclass
from typing import Any, Literal, Protocol

from micro_harness.strict.paths import open_in_workspace

StrictPhase = Literal['understand', 'plan', 'execute', 'verify', 'register', 'done']

DEFAULT_BRIDGE_STATE_FILE = '.context-kernel/bridge-state.json'
MAX_HANDOFF_CHARS = 2_000_000

VALID_PHASES: frozenset[str] = frozenset({'understand', 'plan', 'execute', 'verify', 'register', 'done'})


class HandoffState(Protocol):
    """What :func:`save_handoff_file` reads from the active phase state (``AgentPhaseState``)."""

    phase: str
    context_loaded: bool
    delivered_notes: Collection[str]
    citations: Collection[str]
    scope_files: Collection[str]
    requirements: Collection[str]
    plan_summary: str | None
    verified_passed: bool
    registered_notes: Collection[str]


@dataclass(frozen=True)
class HandoffMeta:
    session_id: str | None = None
    agent: str | None = None
    prompt_briefing: str | None = None


@dataclass
class LoadedHandoff:
    phase: StrictPhase
    context_loaded: bool
    delivered_notes: list[str]
    scope_files: list[str]
    citations: list[str]
    requirements: list[str]
    """Requirement ids the approved plan covers (spec/requirements.md)."""
    verified_passed: bool
    registered_notes: list[str]
    plan_summary: str | None = None
    prompt_briefing: str | None = None
    source_session_id: str | None = None
    source_agent: str | None = None


def _as_record(value: Any) -> dict[str, Any]:
    return value if isinstance(value, dict) else {}


def _string_list(value: Any) -> list[str]:
    return [item for item in value if isinstance(item, str)] if isinstance(value, list) else []


def _js_truthy(value: Any) -> bool:
    """JavaScript ``Boolean(value)``: empty lists and objects are truthy, NaN is not."""
    if value is None or value is False:
        return False
    if isinstance(value, bool):
        return True
    if isinstance(value, (int, float)):
        return value != 0 and not (isinstance(value, float) and math.isnan(value))
    if isinstance(value, str):
        return value != ''
    return True


def _coalesce(*values: Any) -> Any:
    """JavaScript ``a ?? b ?? c`` (a missing key reads as None)."""
    for value in values:
        if value is not None:
            return value
    return None


def _resolve_handoff_path(workspace: str, rel_file: str) -> str:
    return rel_file if os.path.isabs(rel_file) else os.path.abspath(os.path.join(workspace, rel_file))


def load_handoff_file(workspace: str, file: str | None = None) -> LoadedHandoff | None:
    """Loads ``.context-kernel/bridge-state.json`` (HandoffBundle or dsh_state wrapper) if valid."""
    try:
        fd = open_in_workspace(workspace, file or DEFAULT_BRIDGE_STATE_FILE, os.O_RDONLY)  # never through a link
        with os.fdopen(fd, encoding='utf-8', errors='replace') as handle:
            parsed = _as_record(json.loads(handle.read(MAX_HANDOFF_CHARS)))
    except (OSError, ValueError):
        return None
    gov = _as_record(parsed.get('governance'))
    dsh = _as_record(parsed.get('dsh_state'))
    raw_phase = dsh.get('phase') if isinstance(dsh.get('phase'), str) else (
        gov.get('phase') if isinstance(gov.get('phase'), str) else None
    )
    if not raw_phase or raw_phase not in VALID_PHASES:
        return None

    phase: StrictPhase = raw_phase  # type: ignore[assignment]
    citations = _string_list(dsh['citations'] if 'citations' in dsh else gov.get('citations'))
    delivered_notes = _string_list(dsh['deliveredNotes'] if 'deliveredNotes' in dsh else citations)
    requirements = _string_list(dsh['requirements'] if 'requirements' in dsh else gov.get('requirements'))
    scope_files = _string_list(dsh['scopeFiles'] if 'scopeFiles' in dsh else gov.get('scope_files'))
    registered_notes = _string_list(
        dsh['registeredNotes'] if 'registeredNotes' in dsh else gov.get('registered_notes')
    )
    raw_summary = dsh.get('planSummary') if isinstance(dsh.get('planSummary'), str) else (
        gov.get('plan_summary') if isinstance(gov.get('plan_summary'), str) else None
    )
    plan_summary = raw_summary.strip() if raw_summary and raw_summary.strip() else None
    verified_passed = _js_truthy(_coalesce(dsh.get('verifiedPassed'), gov.get('verified_passed'), False))
    context_loaded = _js_truthy(
        _coalesce(dsh.get('contextLoaded'), phase != 'understand' or len(delivered_notes) > 0)
    )
    briefing = parsed.get('prompt_briefing')
    prompt_briefing = briefing if isinstance(briefing, str) and briefing.strip() else None
    source_session_id = parsed.get('source_session_id') if isinstance(parsed.get('source_session_id'), str) else (
        gov.get('session_id') if isinstance(gov.get('session_id'), str) else None
    )
    source_agent = parsed.get('source_agent') if isinstance(parsed.get('source_agent'), str) else (
        gov.get('agent') if isinstance(gov.get('agent'), str) else None
    )

    return LoadedHandoff(
        phase=phase,
        context_loaded=context_loaded,
        delivered_notes=delivered_notes,
        plan_summary=plan_summary,
        scope_files=scope_files,
        citations=citations,
        requirements=requirements,
        verified_passed=verified_passed,
        registered_notes=registered_notes,
        prompt_briefing=prompt_briefing,
        source_session_id=source_session_id,
        source_agent=source_agent,
    )


def _ordered(values: Collection[str]) -> list[str]:
    # A Python set has no insertion order (a JS Set does): sort it so the file is deterministic.
    return sorted(values) if isinstance(values, (set, frozenset)) else list(values)


def _meta_value(meta: HandoffMeta | Mapping[str, Any] | None, key: str) -> Any:
    if meta is None:
        return None
    if isinstance(meta, Mapping):
        return meta.get(key)
    return getattr(meta, key, None)


def save_handoff_file(
    workspace: str,
    state: HandoffState,
    file: str | None = None,
    meta: HandoffMeta | Mapping[str, Any] | None = None,
) -> str:
    """Writes the active phase state back to ``.context-kernel/bridge-state.json``; returns the file path.

    ``meta`` is a :class:`HandoffMeta` or a mapping with ``session_id``, ``agent`` and ``prompt_briefing``.
    """
    path = _resolve_handoff_path(workspace, file or DEFAULT_BRIDGE_STATE_FILE)
    session_id = _meta_value(meta, 'session_id')
    agent = _meta_value(meta, 'agent')
    prompt_briefing = _meta_value(meta, 'prompt_briefing')
    payload: dict[str, Any] = {}
    if session_id:
        payload['source_session_id'] = session_id
    if agent:
        payload['source_agent'] = agent
    payload['governance'] = {
        'phase': state.phase,
        'plan_summary': state.plan_summary,
        'scope_files': _ordered(state.scope_files),
        'citations': _ordered(state.citations),
        'requirements': _ordered(state.requirements),
        'verified_passed': state.verified_passed,
        'registered_notes': _ordered(state.registered_notes),
    }
    payload['dsh_state'] = {
        'phase': state.phase,
        'contextLoaded': state.context_loaded,
        'deliveredNotes': _ordered(state.delivered_notes),
        'planSummary': state.plan_summary,
        'scopeFiles': _ordered(state.scope_files),
        'citations': _ordered(state.citations),
        'requirements': _ordered(state.requirements),
        'verifiedPassed': state.verified_passed,
        'registeredNotes': _ordered(state.registered_notes),
    }
    if prompt_briefing:
        payload['prompt_briefing'] = prompt_briefing
    fd = open_in_workspace(workspace, file or DEFAULT_BRIDGE_STATE_FILE, os.O_WRONLY | os.O_CREAT)
    with os.fdopen(fd, 'w', encoding='utf-8', newline='') as handle:
        handle.write(json.dumps(payload, indent=2, ensure_ascii=False) + '\n')
    return path
