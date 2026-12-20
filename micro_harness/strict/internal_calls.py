"""Calls a plugin re-dispatches on behalf of a model call (port of ``phase-machine/src/internal-calls.ts``).

The inner call is part of the outer one: post-processing, auditing and exploration counting skip it, and the
outer call is processed once.

- ``blank-path-``: ``context-gate`` repeats a search with a blank ``path`` without it.
- ``ck-ws-``: ``kag-context`` repeats a Context Kernel call with the agent's ``workspace`` (multi-project engine).
"""

from __future__ import annotations

BLANK_PATH_CALL_PREFIX = 'blank-path-'
WORKSPACE_CALL_PREFIX = 'ck-ws-'

_PREFIXES = (BLANK_PATH_CALL_PREFIX, WORKSPACE_CALL_PREFIX)


def is_internal_call(call_id: object) -> bool:
    return str(call_id).startswith(_PREFIXES)
