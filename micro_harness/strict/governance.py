"""Which version of the rules governed a turn, for the audit, and the decisions of guards and phase tools.

Port of ``phase-machine/src/governance.ts``: the technical profile's hash and status, the requirements' fingerprint
and the repository's HEAD (spec/requirements.md «Auditoría»).
"""
from __future__ import annotations

import hashlib
import subprocess
import sys
from dataclasses import asdict, dataclass
from typing import Any, Literal, Optional

from micro_harness.strict.requirements import LoadedRequirements
from micro_harness.strict.standards import LoadedStandards


@dataclass
class GovernanceDecision:
    """A decision of a guard or a phase tool: which rule, what happened and what the agent was told."""

    rule: str
    outcome: Literal["denegado", "rechazado"]
    reason: str

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


def _git_head(workspace: str) -> Optional[str]:
    kwargs: dict[str, Any] = {}
    if sys.platform == "win32":
        kwargs["creationflags"] = getattr(subprocess, "CREATE_NO_WINDOW", 0)
    try:
        out = subprocess.run(
            ["git", "rev-parse", "HEAD"],
            cwd=workspace,
            capture_output=True,
            text=True,
            timeout=3,
            stdin=subprocess.DEVNULL,
            **kwargs,
        )
    except (OSError, subprocess.SubprocessError):
        return None
    head = out.stdout.strip() if out.returncode == 0 else ""
    return head or None


def governance_fingerprint(
    workspace: str, standards: LoadedStandards, requirements: LoadedRequirements
) -> dict[str, Any]:
    """``{standards, requirements, commit}`` as the TS audit records it."""
    if standards.kind == "ok":
        sha256 = ""
        try:
            with open(standards.path, "rb") as fh:
                sha256 = hashlib.sha256(fh.read()).hexdigest()
        except OSError:
            pass  # read a moment ago; a vanished file keeps an empty hash rather than failing the plan
        std: dict[str, Any] = {
            "path": standards.path,
            "status": (standards.profile or {}).get("status", ""),
            "sha256": sha256,
        }
    else:
        std = {"path": standards.path, "status": "ausente" if standards.kind == "absent" else "no-valido"}
    if requirements.kind == "absent":
        req: dict[str, Any] = {"dir": requirements.dir, "status": "ausente"}
    else:
        req = {
            "dir": requirements.dir,
            "status": "vigente" if requirements.kind == "ok" else "no-valido",
            "digest": requirements.digest,
            "count": len(requirements.requirements) if requirements.kind == "ok" else 0,
        }
    return {"standards": std, "requirements": req, "commit": _git_head(workspace)}
