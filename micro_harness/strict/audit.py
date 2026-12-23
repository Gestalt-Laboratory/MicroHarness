"""Append-only JSONL audit of the strict mode.

Port of ``audit-recorder/src/index.ts``: every tool call the model makes, with its phase and outcome, the rule behind
each denial or rejection, the approved plan with the rules that governed it, and the closing receipt
(spec/requirements.md «Auditoría»).
"""
from __future__ import annotations

import json
import logging
import os
import re
from datetime import datetime, timezone
from typing import Any, Optional

from micro_harness.strict.governance import GovernanceDecision
from micro_harness.strict.paths import open_in_workspace

logger = logging.getLogger(__name__)

DEFAULT_AUDIT_LOG = ".context-kernel/audit.jsonl"
MAX_REASON_CHARS = 1000


def _timestamp() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="milliseconds").replace("+00:00", "Z")


def build_audit_record(
    tool_name: str,
    call_id: str,
    ok: bool,
    output: str,
    phase: str,
    decision: Optional[GovernanceDecision] = None,
) -> dict[str, Any]:
    record: dict[str, Any] = {
        "timestamp": _timestamp(),
        "toolName": tool_name,
        "phase": phase,
        "ok": ok,
        "callId": str(call_id),
    }
    if decision is not None:
        record["decision"] = decision.to_dict()
    elif not ok:
        # A denial nobody attributed (the user refused it, a tool error): keep what the agent was told.
        reason = re.sub(r"^Error: ", "", output or "")[:MAX_REASON_CHARS]
        if reason:
            record["decision"] = {"rule": "error", "outcome": "denegado", "reason": reason}
    return record


def append_audit_record(workspace: str, audit_log: str, record: dict[str, Any]) -> None:
    """Append one record, never through a link of the repository; a write error must never break tool execution."""
    try:
        fd = open_in_workspace(workspace, audit_log, os.O_WRONLY | os.O_APPEND | os.O_CREAT)
        with os.fdopen(fd, "a", encoding="utf-8") as fh:
            fh.write(json.dumps(record, ensure_ascii=False) + "\n")
    except OSError as exc:
        logger.warning("No se pudo escribir la auditoría en %s (%s): %s", audit_log, workspace, exc)
