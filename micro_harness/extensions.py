"""Extension points for products built on MicroHarness's engine.

A product (another harness with its own persona and workflow, e.g. an assistant for non-technical users) creates
``AgentHarness(..., extensions=[...])`` with objects derived from :class:`HarnessExtension`. Each turn the engine asks
them, per session, which of its tools to offer, which tools of their own to add, what to append to the system prompt,
whether the strict mode governs the turn and which paths it protects; the engine runs their tools itself, without the
permission prompt or the strict gate (they are the product's own, trusted code). Only the strict cycle's own state
stops them: once the agent asked the person (``ask_user``) they are refused until the next turn, like every tool that
writes or moves the cycle on.

In a strict turn the engine also asks them:

- ``turn_mode``: whether the turn is a query, a change or left to the classifier («auto»); the first extension that
  answers decides. Only a product's «auto» offers the model ``start_change`` in a query the classifier decided, to
  turn it into a change when the person asks for one or accepts one proposed (``/consulta``, a «consulta» and the
  agent's own «auto» setting never offer it).
- ``check_command``: the command and environment each verification check runs with (e.g. inside a sandbox), with the
  same working directory and timeout; it receives the environment the check would have had (the service's, or its
  minimal part with ``strict_check_env = "minimal"``). Several extensions wrap in turn, in their order; an exception
  fails that check with its reason.
- ``before_verification``: awaited by ``run_verification`` before the checks run (e.g. to prepare a cache they need
  offline); an exception fails the verification with its reason.
- ``tool_writes``: whether one of its tools may change files in the workspace. Once it ran, the strict turn counts
  as having written, as after the agent's own file tools: it can no longer ask the person (``ask_user``) nor turn a
  query into a change (``start_change``).
- ``strict_handoff``: whether the turn resumes a handoff left in the workspace (``.context-kernel/bridge-state.json``,
  another agent's plan in progress). A product whose workspaces no other agent hands off to says no: the file could
  only have been written by code run in the workspace (a check), and it would start the turn past the plan, skip the
  turn's classification and put its briefing in the model's context.

When a conversation is compacted (``AgentHarness.compact_session``) the engine asks them ``compaction_facts``: what
the summary must keep as the product holds it then (e.g. the versions the person accepted in the product's own panel,
which the conversation doesn't say). The summary's model reads them after the conversation, as the current facts.

The defaults change nothing, so a harness without extensions behaves exactly as before.
"""
from __future__ import annotations

from pathlib import Path
from typing import Any, Callable, Literal, Optional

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

    def compaction_facts(self, session: AgentSession, workspace: Path) -> str:
        """Facts the summary of this conversation must keep, as the product holds them when it is compacted: what the
        conversation doesn't say, or says as it was before ("" for none)."""
        return ""

    def compact_before_turn(
        self, session: AgentSession, workspace: Path
    ) -> Optional[Callable[[list[dict[str, Any]]], Any]]:
        """Whether to compact this conversation before the turn about to start adds its message: None for no, or the
        `before` callback `compact_session` takes (a plain function or a coroutine function, e.g. to keep a copy of
        the whole conversation). A long change can fill the model's context in the middle of a delivery; the product
        knows when its conversations get too long."""
        return None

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

    def turn_mode(
        self, session: AgentSession, workspace: Path, user_text: str
    ) -> Optional[Literal["consulta", "cambio", "auto"]]:
        """The strict turn's mode: «consulta» (read-only), «cambio» (the whole cycle) or «auto» (classified from
        *user_text*, with ``start_change`` offered in a query); None leaves it to the agent's settings."""
        return None

    def check_command(
        self, session: AgentSession, workspace: Path, command: list[str], cwd: str, env: dict[str, str]
    ) -> Optional[tuple[list[str], dict[str, str]]]:
        """The command and whole environment a verification check runs with instead of *command* (``[executable,
        *args]``) and *env*, in *cwd* and with its timeout; None runs it unchanged."""
        return None

    async def before_verification(self, session: AgentSession, workspace: Path) -> None:
        """Awaited by the strict mode's ``run_verification`` before its checks run."""
        return None

    def tool_writes(self, name: str) -> bool:
        """Whether this extension's tool *name* may change files in the workspace (in a strict turn it then counts as
        a write once it ran, whatever it returned)."""
        return False

    def strict_handoff(self, session: AgentSession, workspace: Path) -> Optional[bool]:
        """Whether the strict turn resumes a handoff left in the workspace; None leaves the default (it does)."""
        return None

    async def execute_tool(
        self, session: AgentSession, name: str, args: dict[str, Any], workspace: Path
    ) -> tuple[bool, str]:
        """Run one of this extension's tools: (ok, output for the model)."""
        return False, f"Herramienta no implementada: {name}"


def tool_name(schema: dict[str, Any]) -> str:
    return str(((schema or {}).get("function") or {}).get("name") or "")
