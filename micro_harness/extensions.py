"""Extension points for products built on MicroHarness's engine.

A product (another harness with its own persona and workflow, e.g. an assistant for non-technical users) creates
``AgentHarness(..., extensions=[...])`` with objects derived from :class:`HarnessExtension`. Each turn the engine asks
them, per session, which of its tools to offer, which tools of their own to add, what to append to the system prompt,
whether the strict mode governs the turn and which paths it protects; the engine runs their tools itself, without the
permission prompt or the strict gate (they are the product's own, trusted code).

The defaults change nothing, so a harness without extensions behaves exactly as before.
"""
from __future__ import annotations

from pathlib import Path
from typing import Any, Optional

from micro_harness.sessions import AgentSession


class HarnessExtension:
    """Base class: override what the product needs."""

    def owns_tool(self, name: str) -> bool:
        """Whether *name* is one of this extension's tools."""
        return False

    def tool_schemas(self, session: AgentSession, workspace: Path) -> list[dict[str, Any]]:
        """This extension's tools for this turn (OpenAI function schemas)."""
        return []

    def filter_tools(self, session: AgentSession, workspace: Path, schemas: list[dict[str, Any]]) -> list[dict[str, Any]]:
        """The engine's tools this turn may use (e.g. none that writes while interviewing the user)."""
        return schemas

    def system_prompt(self, session: AgentSession, workspace: Path) -> str:
        """Text appended to the system prompt for this turn ("" for none)."""
        return ""

    def strict_mode(self, session: AgentSession, workspace: Path) -> Optional[bool]:
        """Whether the strict mode governs this turn; None leaves it to the agent's settings."""
        return None

    def strict_protected_paths(self, session: AgentSession, workspace: Path) -> list[str]:
        """Workspace-relative paths the strict mode protects this turn, besides the profile and the requirements.

        No file tool of the agent writes them (reading stays allowed: the agent may need to read what it must not
        change) and no plan may put them in its scope; a change to them fails the verification. A folder ends in
        ``/`` (an existing folder written without it is taken as one too).
        """
        return []

    async def execute_tool(
        self, session: AgentSession, name: str, args: dict[str, Any], workspace: Path
    ) -> tuple[bool, str]:
        """Run one of this extension's tools: (ok, output for the model)."""
        return False, f"Herramienta no implementada: {name}"


def tool_name(schema: dict[str, Any]) -> str:
    return str(((schema or {}).get("function") or {}).get("name") or "")
