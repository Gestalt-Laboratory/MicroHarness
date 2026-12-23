"""The strict governed mode as a service of MicroHarness's agent loop.

Port of the dsh adapters of Context Kernel's strict harness (``phase-machine``, ``context-gate``, ``kag-context``,
``standards-guard``, ``token-budget`` and ``audit-recorder``), keeping their rules and texts. The agent loop
(``engine.AgentHarness.run_turn``) calls it at fixed points of a turn:

- ``begin_turn`` before the first step: resets the cycle, resumes a handoff, classifies the request (query or change),
  runs the initial ``get_context`` with the user's words and returns the messages to inject before the request. A
  product may set the turn's mode and wrap the checks (``HarnessExtension.turn_mode``, ``check_command`` and
  ``before_verification``).
- ``system_prompt`` for the static protocol, profile and requirements sections.
- ``turn_tool_schemas`` / ``is_phase_tool`` / ``execute_phase_tool`` for ``submit_plan``, ``read_requirements``,
  ``run_verification``, ``complete_registration``, ``decline_change``, only in a query turn a product left to the
  classifier, ``start_change`` and, only with ``allow_ask_user`` in a change turn, ``ask_user`` (ask the person and
  end the turn; listed for the whole change turn, refused once it can't ask: it has written, asked, stopped or
  closed).
- ``prepare_call`` before every model tool call: fills the engine's ``workspace``/``projects`` and returns the
  denial of the gate (repeated reads, phases, scope, protected files, NDA lock, a cycle stopped after repeated
  identical failures, a turn waiting for the person's answer after ``ask_user``) or of the technical profile.
- ``after_call`` after it: marks the context loaded, locks the turn on a ``[confidencial]`` refusal, invalidates a
  verification (or reopens a closed cycle), deduplicates packages, adds exploration notes, truncates the output and
  writes the audit.
- ``extension_call_denial`` / ``extension_ran`` around a product's own tool (``HarnessExtension``), which skips the
  gate: refused once the agent asked the person (``ask_user``), and one that writes (``tool_writes``) counts as a
  write.
- ``before_step`` (budget) and ``on_stop`` (the stop gate that keeps an unfinished change open, unless the agent
  asked the person with ``ask_user``: then it checks, once, that the answer puts the question; with ``allow_ask_user``
  an answer that ends asking the person, in a change that could still ask, counts as ``ask_user``) and
  ``unasked_question`` (the question to add to the turn's last answer if it still leaves it out).
"""
from __future__ import annotations

import asyncio
import copy
import json
import os
import re
from collections.abc import Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Awaitable, Callable, Literal, Optional

from micro_harness.strict import audit as audit_mod
from micro_harness.strict import budget as budget_mod
from micro_harness.strict import gate as gate_mod
from micro_harness.strict import kag
from micro_harness.strict.chat_selections import chat_specs_file, selection_for_session
from micro_harness.strict.evidence import (
    changed_paths,
    evidence_summary,
    inspect_changes,
    snapshot_workspace,
)
from micro_harness.strict.governance import GovernanceDecision, governance_fingerprint
from micro_harness.strict.guard_analysis import check_shell, check_write, extract_writes, format_violations
from micro_harness.strict.handoff import DEFAULT_BRIDGE_STATE_FILE, load_handoff_file, save_handoff_file
from micro_harness.strict.paths import is_in_scope
from micro_harness.strict.phases import (
    ASK_USER_RULE,
    AWAITING_DENIAL,
    AWAITING_PHASE_TOOLS,
    AWAITING_RULE,
    FINAL_ANSWER_RULE,
    IMPLICIT_ASK_PHASES,
    MUTATING_TOOLS,
    REOPENED_AFTER_CLOSE,
    STOPPED_DENIAL,
    STOPPED_PHASE_TOOLS,
    STOPPED_RULE,
    UNCHECKED_REPORT,
    PhaseState,
    approve_plan,
    ask_user,
    ask_user_refusal,
    ask_user_reminder,
    complete_registration,
    decline_change,
    implicit_question,
    requested_reply,
    invalidate_verification,
    lock_confidential,
    mark_context_loaded,
    normalize_citation_id,
    normalize_scope_path,
    question_in_answer,
    record_verification_result,
    reopen_after_close,
    repeated_failure_notice,
    stop_cycle,
    stop_steer_message,
)
from micro_harness.strict.request_kind import RequestClassification, classify_request, has_question_prefix
from micro_harness.strict.requirements import (
    DEFAULT_REQUIREMENTS_DIR,
    PlanRequirementsError,
    format_coverage,
    load_requirements,
    protected_requirement_paths,
    read_requirements_text,
    requirement_coverage,
    select_capabilities,
    selection_record,
    summarize_requirements,
    turn_requirements_text,
    validate_plan_requirements,
)
from micro_harness.strict.standards import (
    DEFAULT_STANDARDS_FILE,
    load_standards,
    standards_checks,
    summarize_standards,
)
from micro_harness.strict.verification import (
    CheckCommandHook,
    VerificationCheck,
    VerificationReport,
    failure_key_lines,
    failure_signature,
    format_report,
    minimal_check_env,
    run_verification,
    signature_digest,
)

# A Context Kernel engine call: (qualified tool name, arguments) -> (ok, text).
EngineCaller = Callable[[str, dict[str, Any]], Awaitable[tuple[bool, str]]]

TurnMode = Literal["auto", "consulta", "cambio"]
TURN_MODES: tuple[str, ...] = ("auto", "consulta", "cambio")
CheckEnv = Literal["inherit", "minimal"]
SHELL_TOOLS: frozenset[str] = frozenset({"bash"})
# A product's step before the checks run (`HarnessExtension.before_verification`, bound to the turn's session).
BeforeVerification = Callable[[], Awaitable[None]]
START_CHANGE_RULE = "strict:start-change"
# How long a product's step before the checks gets to clean up once the turn is stopped.
BEFORE_CHECKS_STOP_GRACE_S = 5.0


def mcp_tool_prefix(server_name: str) -> str:
    """``mcp__<server>__`` as MicroHarness's MCP manager names a server's tools."""
    slug = re.sub(r"[^a-zA-Z0-9_-]+", "_", server_name.strip()).strip("_") or "tool"
    return f"mcp__{slug}__"


@dataclass
class StrictConfig:
    # «auto» classifies each turn (read-only query or full-cycle change; `/consulta` and `/cambio` prefixes),
    # «consulta» makes every turn a query, «cambio» every turn a change.
    turn_mode: TurnMode = "auto"
    require_context: bool = True
    # Trusted maximum scope supplied by the user, independent of the model's plan.
    allowed_scope_files: list[str] = field(default_factory=list)
    require_registration_before_stop: bool = True
    max_stop_steers: int = 5
    # Commands the harness runs in VERIFY; the model cannot choose or skip them. The profile adds its own.
    checks: list[VerificationCheck] = field(default_factory=list)
    # After this many failed verifications in a row with the same signature (`verification.failure_signature`) in a
    # turn, the cycle stops: no more writes, verifications or closing; the agent explains instead. 0 disables it.
    repeat_failure_limit: int = 0
    # Offer `ask_user` in a change turn that hasn't written yet: the agent asks the person something it can't do the
    # change without and the turn ends (the stop gate lets it), waiting for the answer, which the next turn brings (in
    # the configured «auto», as a change). False: as before it existed.
    allow_ask_user: bool = False
    # The checks' environment: the service's own («inherit») or only its allowlisted part («minimal»,
    # `verification.minimal_check_env`: no keys or tokens of the service reach the code under test).
    check_env: CheckEnv = "inherit"
    standards_file: str = DEFAULT_STANDARDS_FILE
    requirements_dir: str = DEFAULT_REQUIREMENTS_DIR
    chat_specs_file: str = ""
    chat_projects_file: str = ""
    handoff_file: str = DEFAULT_BRIDGE_STATE_FILE
    persist_handoff: bool = False
    # Name of the Context Kernel MCP server in MicroHarness's MCP configuration.
    context_server: str = "context-kernel"
    inject_initial_context: bool = True
    initial_context_budget: int = 3000
    default_context_budget: int = 1800
    dedupe_context: bool = True
    # Fill `workspace` in engine calls (an engine serving several projects, `--project multi`).
    workspace_argument: bool = True
    protected_files: list[str] = field(default_factory=lambda: list(gate_mod.DEFAULT_PROTECTED_FILES))
    read_roots: list[str] = field(default_factory=lambda: ["./"])
    exploration_nudge_every: int = 10
    max_identical_reads: int = 2
    # Enforce a profile still in `borrador` (not yet reviewed by a person).
    enforce_draft: bool = True
    max_session_tokens: int = 128_000
    max_steps_per_turn: int = 80
    max_turn_tokens: int = 4_000_000
    warn_ratio: float = 0.8
    max_tool_output_chars: int = 12_000
    # Relative to the workspace.
    audit_log: str = audit_mod.DEFAULT_AUDIT_LOG

    @property
    def tool_prefix(self) -> str:
        return mcp_tool_prefix(self.context_server)

    @property
    def context_tool(self) -> str:
        return f"{self.tool_prefix}get_context"


@dataclass
class TurnStart:
    """What ``begin_turn`` decided: messages to inject before the user's request and events for the UI."""

    injected: list[str] = field(default_factory=list)
    events: list[dict[str, Any]] = field(default_factory=list)


UNTRUSTED_CHECKS = (
    "Verificación imposible: las comprobaciones de `ck-standards.yml` son órdenes que trae el repositorio y nadie ha "
    "confiado en esta carpeta. Dile a la persona que, si confía en ella, lo marque en el aviso del espacio de trabajo y "
    "repita la petición; no hay otra forma de verificar."
)


@dataclass
class _Session:
    workspace: str = ""
    state: PhaseState = field(default_factory=PhaseState)
    standards: Any = None
    requirements: Any = None
    selection: Any = None
    request_kind: Any = None
    plan_specs: Optional[dict[str, Any]] = None
    plan_governance: Optional[dict[str, Any]] = None
    verified_coverage: list[Any] = field(default_factory=list)
    baseline: Any = None
    verified_snapshot: Any = None
    verified_report: Optional[str] = None
    decisions: dict[str, GovernanceDecision] = field(default_factory=dict)
    stop_steers: int = 0
    # The stop gate already told the agent, after `ask_user`, to put the question in its answer (`ask_user_reminder`).
    question_reminded: bool = False
    # Paths the product protects this turn (`HarnessExtension.strict_protected_paths`): never written by the agent's
    # file tools, never in a plan's scope, and a change to them fails the verification.
    product_protected: list[str] = field(default_factory=list)
    # A query turn the product left to the classifier («auto»): `start_change` may turn it into a change while it
    # hasn't written (`wrote`).
    change_offer: bool = False
    wrote: bool = False
    # The workspace is no Context Kernel project (the initial context's reason and whether the engine answered): a
    # query that `start_change` turns into a change goes through the reduced cycle, as a change turn would.
    outside_project: Optional[tuple[str, bool]] = None
    # The product's wrapping of the checks this turn (`HarnessExtension.check_command`/`before_verification`).
    check_command: Optional[CheckCommandHook] = None
    before_verification: Optional[BeforeVerification] = None
    # Whether the commands of the repository's `ck-standards.yml` may run (`begin_turn(run_profile_checks=…)`).
    run_profile_checks: bool = True
    # The last failed verification's signature and how many failed in a row with it (`repeat_failure_limit`).
    failure_signature: Optional[str] = None
    failure_count: int = 0
    # What a phase tool adds to its audit record, by call id.
    audit_extra: dict[str, dict[str, Any]] = field(default_factory=dict)
    handoff_active: bool = False
    # The product turned the handoff off this turn (`begin_turn(handoff=False)`): the file is neither read nor written.
    handoff_off: bool = False
    handoff_briefing: Optional[str] = None
    handoff_meta: dict[str, Optional[str]] = field(default_factory=dict)
    exploration: gate_mod.ExplorationState = field(default_factory=gate_mod.ExplorationState)
    delivered_items: set[str] = field(default_factory=set)
    usage: budget_mod.TurnUsage = field(default_factory=budget_mod.TurnUsage)
    grace_used: bool = False
    warned: bool = False
    call_seq: int = 0


def _protected_entries(paths: Optional[Sequence[str]], workspace: str) -> list[str]:
    """A product's protected paths as scope entries: `/` separators, and an existing folder ending in `/`."""
    out: list[str] = []
    for raw in paths or []:
        if not isinstance(raw, str):
            continue
        entry = raw.strip().replace("\\", "/")
        if not entry:
            continue
        if not entry.endswith("/") and workspace:
            try:
                if (Path(workspace) / entry).is_dir():
                    entry += "/"
            except OSError:
                pass
        if entry not in out:
            out.append(entry)
    return out


def _jsonable(value: Any) -> Any:
    if hasattr(value, "__dataclass_fields__"):
        from dataclasses import asdict

        return asdict(value)
    if isinstance(value, list):
        return [_jsonable(v) for v in value]
    return value


def _function_schema(name: str, description: str, properties: dict[str, Any], required: list[str]) -> dict[str, Any]:
    return {
        "type": "function",
        "function": {
            "name": name,
            "description": description,
            "parameters": {"type": "object", "properties": properties, "required": required},
        },
    }


_START_CHANGE_SCHEMA = _function_schema(
    "start_change",
    "Pasa este turno de CONSULTA a CAMBIO cuando la persona pide un cambio o acepta uno que le propusiste. Después "
    "sigue el ciclo obligatorio: plan, cambios, verificación y cierre.",
    {"reason": {"type": "string", "description": "Qué cambio pide o acepta la persona."}},
    ["reason"],
)

_ASK_USER_SCHEMA = _function_schema(
    "ask_user",
    "Pregunta a la persona algo que necesitas saber para hacer el cambio y que no puedes averiguar tú (leyendo el "
    "repositorio o el contexto). Sólo antes de cambiar ningún fichero. Después escríbele la pregunta en tu respuesta, "
    "en lenguaje llano, y termina el turno: su respuesta llega en el turno siguiente.",
    {"question": {"type": "string", "description": "La pregunta para la persona, en lenguaje llano."}},
    ["question"],
)


class StrictHarness:
    """Strict-mode state of every MicroHarness session and the rules applied at each point of a turn."""

    def __init__(self, config: Optional[StrictConfig] = None, *, confidential: bool = False) -> None:
        self.cfg = config or StrictConfig()
        # This session is the verified confidential one (local model, `CK_CONFIDENTIAL` engine): an engine refusal is
        # then a normal project whose embeddings aren't local, not an NDA project to lock.
        self.confidential = confidential
        self._sessions: dict[str, _Session] = {}
        self._specs_file = self.cfg.chat_specs_file or chat_specs_file()
        self._projects_file = self.cfg.chat_projects_file or kag.chat_projects_file()

    # ------------------------------------------------------------------ per-session state

    def _turn_mode(self, turn_mode: Optional[str]) -> str:
        """The turn's mode: the product's (`HarnessExtension.turn_mode`) when it chose one, else the configured."""
        return turn_mode if turn_mode in TURN_MODES else self.cfg.turn_mode

    def _initial_state(self, turn_mode: Optional[str] = None) -> PhaseState:
        mode = self._turn_mode(turn_mode)
        st = PhaseState(require_context=self.cfg.require_context, read_only=mode == "consulta")
        if not st.require_context:
            st.context_loaded = True
            st.phase = "plan"
        return st

    def _session(self, session_id: str, workspace: str = "") -> _Session:
        sess = self._sessions.get(session_id)
        if sess is None:
            sess = _Session(workspace=workspace, state=self._initial_state())
            self._sessions[session_id] = sess
        if workspace:
            sess.workspace = workspace
        return sess

    def state_for(self, session_id: str) -> Optional[PhaseState]:
        sess = self._sessions.get(session_id)
        return sess.state if sess else None

    def _standards(self, sess: _Session) -> Any:
        if sess.standards is None:
            sess.standards = load_standards(sess.workspace, self.cfg.standards_file)
        return sess.standards

    def _requirements(self, sess: _Session) -> Any:
        if sess.requirements is None:
            sess.requirements = load_requirements(sess.workspace, self.cfg.requirements_dir)
        return sess.requirements

    def _selection(self, sess: _Session, session_id: str, request_text: str = "") -> Any:
        if sess.selection is None:
            sess.selection = select_capabilities(
                self._requirements(sess), selection_for_session(self._specs_file, session_id), request_text
            )
        return sess.selection

    def _protected_paths(self, sess: _Session) -> list[str]:
        return [
            *self.cfg.protected_files,
            self._standards(sess).path,
            *protected_requirement_paths(self._requirements(sess), sess.workspace),
        ]

    def _note_decision(self, sess: _Session, call_id: str, rule: str, outcome: str, reason: str) -> None:
        sess.decisions[str(call_id)] = GovernanceDecision(rule=rule, outcome=outcome, reason=reason[:1000])  # type: ignore[arg-type]
        while len(sess.decisions) > 500:
            sess.decisions.pop(next(iter(sess.decisions)))

    # ------------------------------------------------------------------ handoff

    def _hydrate_from_handoff(self, sess: _Session) -> None:
        loaded = load_handoff_file(sess.workspace, self.cfg.handoff_file)
        if loaded is None or loaded.phase == "done":
            return
        st = sess.state
        scope = [p for p in (normalize_scope_path(s) for s in loaded.scope_files) if p]
        phase = loaded.phase
        if self.cfg.allowed_scope_files:
            scope = [p for p in scope if is_in_scope(p, self.cfg.allowed_scope_files, sess.workspace)]
            if not scope and phase in ("execute", "verify", "register"):
                phase = "plan"
        st.delivered_notes = {n for n in (normalize_citation_id(i) for i in loaded.delivered_notes) if n}
        st.citations = [c for c in (normalize_citation_id(i, st.delivered_notes) for i in loaded.citations) if c]
        st.scope_files = scope
        st.requirements = list(loaded.requirements)
        st.plan_summary = loaded.plan_summary
        st.verified_passed = loaded.verified_passed
        st.registered_notes = list(loaded.registered_notes)
        st.context_loaded = loaded.context_loaded
        if st.context_loaded:
            st.context_calls = max(1, st.context_calls)
        st.phase = phase
        sess.handoff_active = True
        sess.handoff_briefing = loaded.prompt_briefing or None
        sess.handoff_meta = {"session_id": loaded.source_session_id, "agent": loaded.source_agent}
        if not st.read_only and st.phase in ("execute", "verify", "register") and sess.baseline is None:
            try:
                sess.baseline = snapshot_workspace(sess.workspace)
            except (OSError, ValueError):
                pass  # submit_plan/run_verification handle it

    def _persist_handoff(self, sess: _Session) -> None:
        if sess.handoff_off or (not sess.handoff_active and not self.cfg.persist_handoff):
            return
        try:
            save_handoff_file(
                sess.workspace,
                sess.state,
                self.cfg.handoff_file,
                {
                    "session_id": sess.handoff_meta.get("session_id"),
                    "agent": sess.handoff_meta.get("agent") or "micro-harness",
                    "prompt_briefing": sess.handoff_briefing,
                },
            )
        except OSError:
            pass  # handoff persistence must not block verification or registration

    # ------------------------------------------------------------------ prompt

    def system_prompt(self, session_id: str, workspace: str, turn_mode: Optional[str] = None) -> str:
        """The static strict sections of the system prompt (no current phase: the provider's prefix cache survives).

        ``turn_mode``: the mode a product chose for this turn (as passed to ``begin_turn``); None, the configured."""
        sess = self._session(session_id, workspace)
        mode = self._turn_mode(turn_mode)
        parts = [self._policy_text(mode, start_change=turn_mode == "auto"), summarize_standards(self._standards(sess))]
        if mode != "consulta":
            parts.append(summarize_requirements(self._requirements(sess)))
        return "\n\n".join(p for p in parts if p)

    def _policy_text(self, turn_mode: Optional[str] = None, start_change: bool = False) -> str:
        """The protocol for the turn's mode; ``start_change``: a query may become a change (``start_change``)."""
        ctx_tool = self.cfg.context_tool
        prefix = self.cfg.tool_prefix
        mode = self._turn_mode(turn_mode)
        if mode == "consulta":
            return (
                "Consulta de solo lectura. Usa el contexto del motor; si te falta algo puedes leer y buscar en el "
                "repositorio (read, grep, glob) sin presentar un plan. No se permite editar. Responde directamente al "
                "terminar."
                if self.cfg.require_context
                else "Consulta de solo lectura. Puedes leer y buscar en el repositorio (read, grep, glob) sin presentar "
                "un plan. No se permite editar. Responde directamente al terminar."
            )
        lines = ["## Protocolo Estricto de Contexto (Context Kernel)"]
        if mode == "auto":
            where = "(`modo=` en «[KAG/CAG Snapshot]»)" if self.cfg.require_context else "(«[Modo del turno]»)"
            query = (
                "CONSULTA (solo lectura): usa el contexto del motor; si te falta algo lee y busca (read, grep, glob) sin "
                "plan; no se permite editar; responde directamente. "
            )
            lines += [
                f"Cada turno es una CONSULTA o un CAMBIO; el harness lo indica al comienzo del turno {where}.",
                query
                + (
                    "Si la persona pide un cambio, o acepta uno que le propusiste, llama a `start_change` con el motivo: "
                    "el turno pasa a CAMBIO y sigues el ciclo obligatorio. Si `start_change` no está entre tus "
                    "herramientas, no cambies nada y explícale que en este turno no se puede."
                    if start_change
                    else "Si el usuario pide modificar algo, explícale que el turno es de consulta y que repita la "
                    "petición empezando por `/cambio`."
                ),
                "CAMBIO: sigue el ciclo obligatorio.",
            ]
        lines.append("Ciclo obligatorio:")
        lines.append(
            "1. Modo sin motor de contexto (empiezas en PLANIFICAR). Planifica con citations: []."
            if not self.cfg.require_context
            else f"1. ENTENDER: si recibes «[Contexto inicial del motor]», el harness ya consultó el motor con la "
            f"petición y estás en PLANIFICAR; si no, usa `{ctx_tool}` / `{prefix}search` / `{prefix}read_note` / "
            f"`{prefix}neighbors`. Hasta cargar el contexto la exploración de archivos está bloqueada; después puedes "
            "leer y buscar (read, grep, glob) en todo el repositorio en cualquier fase."
        )
        lines.append(
            f"Alcance máximo autorizado: {', '.join(self.cfg.allowed_scope_files) or 'definido por el plan'}."
        )
        lines += [
            "2. PLANIFICAR: llama a `submit_plan` indicando `scope_files`, `citations` y, si el proyecto tiene requisitos, "
            "los que cubre el cambio en `requirements`. Si cambias un símbolo usado en otros archivos (renombrar, "
            "cambiar su firma), búscalo antes con grep en todo el repositorio, tests incluidos, y pon en `scope_files` "
            "todos los archivos que lo usan.",
            "3. EJECUTAR: solo puedes editar archivos dentro de `scope_files` (leer y buscar, en todo el repositorio).",
            "4. VERIFICAR: llama a `run_verification`; el harness ejecuta las comprobaciones del proyecto y decide. "
            "Cualquier edición posterior anula la verificación.",
            "5. REGISTRAR: cierra con complete_registration y note_ids: []."
            if not self.cfg.require_context
            else f"5. REGISTRAR: guarda decisiones/cambios en el vault con `{prefix}remember`/`{prefix}mark_stale` y "
            "cierra con `complete_registration`.",
            f"6. RESPONDER: {FINAL_ANSWER_RULE}",
            "Si un requisito del proyecto (o una regla del perfil técnico) impide lo que pide el usuario, no lo cambies "
            "ni hagas otro cambio en su lugar: llama a `decline_change` con el requisito y el motivo, y explícaselo al "
            "usuario (puedes proponer un cambio de requisito en `openspec/changes/`).",
        ]
        if self.cfg.allow_ask_user:
            lines.append(
                "Si para hacer el cambio necesitas algo que sólo sabe la persona (no lo que puedes averiguar leyendo el "
                "repositorio o el contexto) y aún no has cambiado ningún fichero, llama a `ask_user` con la pregunta, "
                "escríbesela en tu respuesta en lenguaje llano y termina el turno: su respuesta llega en el turno "
                "siguiente. Si ya has cambiado ficheros, termina el ciclo y pregunta al final, en tu respuesta."
            )
        return "\n".join(lines)

    # ------------------------------------------------------------------ turn start

    async def begin_turn(
        self,
        session_id: str,
        workspace: str,
        user_text: str,
        call_engine: Optional[EngineCaller],
        server_context: str = "",
        protected_paths: Optional[Sequence[str]] = None,
        turn_mode: Optional[str] = None,
        check_command: Optional[CheckCommandHook] = None,
        before_verification: Optional[BeforeVerification] = None,
        handoff: bool = True,
        run_profile_checks: bool = True,
    ) -> TurnStart:
        """Start a turn: a fresh cycle, the handoff, the request kind and the initial context.

        ``server_context``: the project whose context OmniLLm's router adds to this turn itself (the team's single
        context, spec/ecosistema.md §2). The harness then doesn't fetch it too: the context counts as loaded and the
        model is told where it is.

        ``protected_paths``: workspace-relative paths a product protects this turn besides the profile and the
        requirements (``HarnessExtension.strict_protected_paths``).

        ``turn_mode``: the mode a product chose for this turn (``HarnessExtension.turn_mode``); None keeps the
        configured one. Only a product's «auto» offers ``start_change`` in a query the classifier decided (not one
        marked ``/consulta``): the configured «auto» keeps today's answer, repeating the request with ``/cambio`` —
        except the turn right after one that asked the person (``ask_user``): it brings the answer for the change
        («20», «la columna B»), so it is a change unless marked ``/consulta``.

        ``check_command`` / ``before_verification``: the product's wrapping of this turn's checks
        (``HarnessExtension.check_command`` and ``before_verification``, bound to the session).

        ``handoff``: whether to resume a handoff left in the workspace (``HarnessExtension.strict_handoff``); without
        it the file is neither read nor written this turn.

        ``run_profile_checks``: whether ``run_verification`` may run the commands of ``ck-standards.yml``. They come
        with the repository, so not from a folder nobody has trusted: there the verification fails saying so."""
        sess = self._session(session_id, workspace)
        # The question the previous turn asked the person (`ask_user`): this turn's request is its answer.
        answering = sess.state.awaiting_user
        fresh = _Session(workspace=workspace, state=sess.state)
        sess.__dict__.update({k: v for k, v in fresh.__dict__.items() if k not in ("state", "call_seq")})
        mode = self._turn_mode(turn_mode)
        sess.state.reset(self._initial_state(mode))
        sess.product_protected = _protected_entries(protected_paths, workspace)
        sess.check_command = check_command
        sess.before_verification = before_verification
        sess.run_profile_checks = run_profile_checks
        st = sess.state
        out = TurnStart()

        sess.handoff_off = not handoff
        if handoff:
            self._hydrate_from_handoff(sess)
        if mode == "auto" and not sess.handoff_active:
            sess.request_kind = classify_request(user_text)
            if (
                answering is not None
                and turn_mode is None
                and sess.request_kind.kind == "question"
                and not has_question_prefix(user_text)
            ):
                # The configured «auto» can't turn a query into a change (`start_change` is a product's): the answer
                # to the agent's question goes on with the change it asked about instead of being read as a query.
                sess.request_kind = RequestClassification(
                    kind="change", reason=f"responde a lo que preguntaste con `ask_user` («{answering[:200]}»)"
                )
            st.read_only = sess.request_kind.kind == "question"
            sess.change_offer = turn_mode == "auto" and st.read_only and not has_question_prefix(user_text)
        self._selection(sess, session_id, user_text)

        injected: list[str] = []

        def lock(reason: str) -> None:
            sess.change_offer = False  # a query the engine imposed: no change may follow in this turn
            if self.confidential:
                # The confidential session's engine refused a normal project whose embeddings aren't local: its model
                # is local, so there is nothing to lock: a query without context, as outside every project.
                self._force_query(sess, f"el motor no abre este proyecto. {reason}", context_unavailable=True)
                injected.append(kag.engine_refused_notice(reason))
                return
            self._force_query(sess, f"proyecto confidencial (NDA) fuera del modo confidencial. {reason}")
            lock_confidential(st, reason)
            injected.append(kag.confidential_notice(reason))

        query = user_text.strip()
        if call_engine is not None and not self.confidential and self.cfg.workspace_argument and st.require_context and st.context_loaded:
            # Loaded before any engine call (a resumed handoff): the engine still decides whether the workspace is NDA.
            refused = await self._confidential_probe(sess, query, call_engine)
            if refused is not None:
                lock(refused)
        if server_context and st.phase == "understand" and query and st.confidential_lock is None:
            mark_context_loaded(st, [])
            injected.append(kag.server_context_notice(server_context))
        elif (
            call_engine is not None
            and self.cfg.inject_initial_context
            and st.phase == "understand"
            and query
            and st.confidential_lock is None
        ):
            initial = await self._initial_context(sess, session_id, query, call_engine)
            if initial.get("confidential") is not None:
                lock(initial["confidential"])
            if initial.get("confidential_omitted") is not None:
                injected.append(f"[Proyectos confidenciales omitidos] {initial['confidential_omitted']}")
            if initial.get("no_project") is not None:
                reason = initial["no_project"]
                sess.outside_project = (reason, bool(initial.get("unavailable")))
                became = self._outside_project(
                    sess, f"el workspace no es un proyecto de Context Kernel. {reason}", bool(initial.get("unavailable"))
                )
                injected.append(
                    kag.no_project_change_notice(reason)
                    if became == "change"
                    else kag.no_project_notice(reason, bool(initial.get("unavailable")))
                )
            if initial.get("text"):
                injected.append(initial["text"])
        # The handoff's briefing is the other agent's chat: only once the engine said whether the workspace is NDA.
        if sess.handoff_briefing and st.confidential_lock is None:
            injected.insert(0, sess.handoff_briefing)
        if st.confidential_lock is None and not st.read_only:
            turn_reqs = turn_requirements_text(self._requirements(sess), sess.selection)
            if turn_reqs:
                injected.append(turn_reqs)
        kind = sess.request_kind
        if self.cfg.require_context:
            snapshot: Optional[str] = kag.snapshot_text(
                st.phase,
                st.scope_files,
                st.citations,
                self.cfg.default_context_budget,
                kind.kind if kind else None,
                kind.reason if kind else "",
            )
        else:
            # Without the engine there is no KAG/CAG state to show: only the turn's kind, when it was classified.
            snapshot = kag.turn_mode_text(kind.kind, kind.reason) if kind else None
        out.injected = [snapshot, *injected] if snapshot else injected
        out.events.append(self.state_event(session_id))
        return out

    def _force_query(self, sess: _Session, reason: str, context_unavailable: bool = False) -> None:
        st = sess.state
        st.read_only = True
        from micro_harness.strict.request_kind import RequestClassification

        sess.request_kind = RequestClassification(kind="question", reason=reason)
        if context_unavailable and not st.context_loaded and st.confidential_lock is None:
            mark_context_loaded(st, [])

    def _outside_project(self, sess: _Session, reason: str, context_unavailable: bool) -> str:
        st = sess.state
        if st.read_only or st.confidential_lock is not None:
            self._force_query(sess, reason, context_unavailable)
            return "query"
        st.no_project = reason
        st.require_context = False
        if not st.context_loaded:
            mark_context_loaded(st, [])
        return "change"

    def _engine_args(self, sess: _Session, session_id: str, tool: str, args: dict[str, Any]) -> dict[str, Any]:
        if not self.cfg.workspace_argument:
            return args
        name = tool[len(self.cfg.tool_prefix) :]
        if name not in kag.PROJECT_TOOLS:
            return args
        filled = kag.with_project_args(
            args,
            sess.workspace,
            kag.projects_for_session(self._projects_file, session_id),
            name in kag.FANOUT_TOOLS,
        )
        return filled if filled is not None else args

    async def _confidential_probe(self, sess: _Session, query: str, call_engine: EngineCaller) -> Optional[str]:
        try:
            ok, text = await call_engine(
                f"{self.cfg.tool_prefix}search",
                {"query": query or "contexto", "k": 1, "workspace": sess.workspace},
            )
        except Exception:  # noqa: BLE001 - no engine: nothing to ask
            return None
        return kag.unmarked(text, kag.CONFIDENTIAL_MARK) if not ok and kag.CONFIDENTIAL_MARK in text else None

    async def _initial_context(
        self, sess: _Session, session_id: str, query: str, call_engine: EngineCaller
    ) -> dict[str, Any]:
        st = sess.state
        args = self._engine_args(
            sess,
            session_id,
            self.cfg.context_tool,
            {"query": query, "token_budget": self.cfg.initial_context_budget, "phase": "understand"},
        )
        sess.call_seq += 1
        call_id = f"kag-initial-{sess.call_seq}"
        try:
            ok, raw = await call_engine(self.cfg.context_tool, args)
        except Exception:  # noqa: BLE001 - no engine: the model loads the context itself
            return {}
        # The harness's own call goes through the same bookkeeping as a model call: the context counts as loaded
        # (UNDERSTAND -> PLAN), the package is recorded for deduplication, and the audit records it.
        self._track_engine_result(sess, self.cfg.context_tool, ok, raw)
        if ok and self.cfg.dedupe_context:
            kag.dedupe_package(raw, sess.delivered_items)
        self._audit(sess, self.cfg.context_tool, call_id, ok, raw)
        if not ok:
            if kag.CONFIDENTIAL_MARK in raw:
                return {"confidential": kag.unmarked(raw, kag.CONFIDENTIAL_MARK)}
            if kag.NO_PROJECT_MARK in raw:
                return {"no_project": kag.no_project_reason(raw), "unavailable": True}
            return {}
        return {
            "text": kag.format_initial_context(query, raw, st.read_only),
            "no_project": kag.no_project_of(raw),
            "confidential_omitted": kag.confidential_omitted_of(raw),
        }

    def add_server_notes(self, session_id: str, note_ids: list[str]) -> None:
        """The notes OmniLLm's router injected in this turn's request: delivered, so the plan may cite them."""
        sess = self._sessions.get(session_id)
        if sess is None:
            return
        ids = [n for n in (normalize_citation_id(i) for i in note_ids) if n]
        if ids:
            mark_context_loaded(sess.state, ids)

    def server_context_missing(self, session_id: str, refusal: str) -> None:
        """OmniLLm's router was to add the project's context and gave no note, and the engine can't be asked either
        (*refusal*): the turn goes on as without a project, or its plan could never cite anything."""
        sess = self._sessions.get(session_id)
        if sess is None or sess.outside_project is not None or sess.state.delivered_notes:
            return
        reason = kag.no_project_reason(refusal)
        sess.outside_project = (reason, True)
        self._outside_project(sess, f"no hay contexto de Context Kernel para este turno. {reason}", True)

    # ------------------------------------------------------------------ per step

    def before_step(self, session_id: str, step: int, context_tokens: int) -> tuple[Literal["ok", "last", "stop"], str]:
        """Admit a step against the budget; ``last`` comes with the notice to answer now, ``ok`` maybe with a warning."""
        sess = self._session(session_id)
        if step == 1:
            sess.usage = budget_mod.TurnUsage()
            sess.grace_used = False
        sess.usage.steps += 1
        sess.usage.tokens += max(0, int(context_tokens))
        cap = self.cfg.max_session_tokens
        exceeded = (
            f"contexto {context_tokens}/{cap}"
            if context_tokens >= cap
            else budget_mod.turn_budget_exceeded(sess.usage, self.cfg.max_steps_per_turn, self.cfg.max_turn_tokens)
        )
        action = budget_mod.budget_action(exceeded, sess.grace_used)
        if action == "stop":
            return "stop", ""
        if action == "last":
            sess.grace_used = True
            return "last", budget_mod.LAST_STEP_NOTICE.replace("{reason}", exceeded or "")
        if not sess.warned and context_tokens >= cap * self.cfg.warn_ratio:
            sess.warned = True
            return "ok", budget_mod.warn_notice(context_tokens, cap)
        return "ok", ""

    def on_stop(self, session_id: str, answer: Optional[str] = None) -> Optional[str]:
        """The stop gate: a message that keeps an unfinished change open, or None to let the turn end.

        ``answer``: the text the model would end the turn with. Once the agent asked the person (``ask_user``) the
        turn may end, but if that answer leaves the question out (empty, or about something else) the gate says once
        to write it (``ask_user_reminder``): the person only reads the answer. If it still leaves it out,
        ``unasked_question`` gives the question for the host to add.

        With ``allow_ask_user``, an answer that ends asking the person something, in a change turn that could still
        call ``ask_user``, asked it (``_implicit_ask``): the turn may end and waits for the answer, as with
        ``ask_user``."""
        sess = self._sessions.get(session_id)
        if sess is not None and sess.state.awaiting_user is not None:
            if answer is None or sess.question_reminded or question_in_answer(sess.state.awaiting_user, answer):
                return None
            asked = implicit_question(answer, audit_mod.MAX_REASON_CHARS) or requested_reply(
                answer, audit_mod.MAX_REASON_CHARS)
            if asked is not None:
                # It put the question in its own words (eval4: the reminder made the person read it three times, the
                # last one with the English word the model left in the tool argument): what waits is what she read.
                sess.state.awaiting_user = asked
                return None
            sess.question_reminded = True
            return ask_user_reminder(sess.state.awaiting_user)
        if sess is not None and answer is not None and self._implicit_ask(sess, answer):
            return None
        if not self.cfg.require_registration_before_stop:
            return None
        if sess is None or sess.state.read_only:
            return None
        text = stop_steer_message(
            sess.state,
            sess.stop_steers,
            self.cfg.max_stop_steers,
            self.cfg.context_tool,
            ask_user=self._ask_available(sess),
        )
        if text:
            sess.stop_steers += 1
        return text

    def _implicit_ask(self, sess: _Session, answer: str) -> bool:
        """Whether *answer* asked the person something the way ``ask_user`` does, and record it if so.

        Weak models ask in their answer («¿Qué prefieres?») instead of calling ``ask_user``, and the stop gate kept the
        turn open, so they went on and answered themselves. A turn that could call ``ask_user`` now
        (``_ask_available``: ``allow_ask_user``, a change that hasn't asked, written, stopped or closed) in UNDERSTAND,
        PLAN or EXECUTE (``IMPLICIT_ASK_PHASES``) and whose answer ends asking (``implicit_question``) asked it: the
        question waits for the next turn (``awaiting_user``) and the audit records it as an ``ask_user`` with
        ``implicit: true``. The question is taken from the answer, so the host never adds it again."""
        if not self._ask_available(sess) or sess.state.phase not in IMPLICIT_ASK_PHASES:
            return False
        question = implicit_question(answer, audit_mod.MAX_REASON_CHARS)
        if question is None:
            return False
        ask_user(sess.state, question)
        sess.call_seq += 1
        call_id = f"ask-user-implicit-{sess.call_seq}"
        sess.audit_extra[call_id] = {"ask_user": {"question": question, "implicit": True}}
        self._audit(sess, "ask_user", call_id, True, "")
        return True

    def unasked_question(self, session_id: str, answer: str) -> Optional[str]:
        """The question the agent asked the person with ``ask_user``, when the answer ending the turn still leaves it
        out (after ``on_stop``'s reminder): the host adds it to that answer, so the person sees what the next turn
        waits for. None when the turn asked nothing or the answer already puts the question."""
        sess = self._sessions.get(session_id)
        question = sess.state.awaiting_user if sess is not None else None
        if (question is None or question_in_answer(question, answer) or implicit_question(answer) is not None
                or requested_reply(answer) is not None):
            return None
        return question

    # ------------------------------------------------------------------ tool calls

    def prepare_call(
        self, session_id: str, tool_name: str, args: dict[str, Any], call_id: str
    ) -> tuple[dict[str, Any], Optional[str]]:
        """The call's arguments as they must run and the denial of the gate or the profile, if any."""
        sess = self._session(session_id)
        st = sess.state
        if tool_name.startswith(self.cfg.tool_prefix):
            args = self._engine_args(sess, session_id, tool_name, args)
        refused = self._phase_refusal(sess, tool_name)
        if refused is not None:
            rule, message = refused
            self._note_decision(sess, call_id, rule, "denegado", message)
            return args, message
        if tool_name in self._phase_tool_names():
            return args, None
        repeated = gate_mod.repeat_denial(
            sess.exploration, st.phase, tool_name, args, self.cfg.max_identical_reads
        )
        if repeated:
            self._note_decision(sess, call_id, "gate:repeated-read", "denegado", repeated)
            return args, repeated
        opts = gate_mod.GateOptions(
            context_tool_prefix=self.cfg.tool_prefix,
            always_allowed_tools=frozenset(self._phase_tool_names()),
            protected_files=tuple(self._protected_paths(sess)),
            read_roots=tuple(self.cfg.read_roots),
            write_protected=tuple(sess.product_protected),
        )
        decision = gate_mod.evaluate_gate_decision(tool_name, args, st, opts, sess.workspace)
        if decision is not None:
            self._note_decision(sess, call_id, decision.rule, "denegado", decision.message)
            return args, decision.message
        guard = self._standards_guard(sess, tool_name, args)
        if guard is not None:
            rule, message = guard
            self._note_decision(sess, call_id, rule, "denegado", message)
            return args, message
        return args, None

    def _phase_refusal(self, sess: _Session, tool_name: str) -> Optional[tuple[str, str]]:
        """(rule, message) when the cycle's own state refuses the call: a write, a verification or a closing in a
        cycle stopped after repeated identical failures, a write or a step of the cycle once the agent asked the person
        (``ask_user``), ``ask_user`` where it isn't offered, or ``start_change`` where it isn't offered."""
        if sess.state.stopped is not None and (tool_name in MUTATING_TOOLS or tool_name in STOPPED_PHASE_TOOLS):
            return STOPPED_RULE, STOPPED_DENIAL
        if sess.state.awaiting_user is not None and (tool_name in MUTATING_TOOLS or tool_name in AWAITING_PHASE_TOOLS):
            return AWAITING_RULE, AWAITING_DENIAL
        if tool_name == "ask_user" and self.cfg.allow_ask_user:
            refused = ask_user_refusal(sess.state, sess.wrote)
            if refused is not None:
                return refused
        if tool_name == "start_change" and not self._change_available(sess):
            return START_CHANGE_RULE, (
                "El turno ya es un cambio: sigue el ciclo."
                if not sess.state.read_only
                else "`start_change` no está disponible en este turno: no cambies nada y explícale a la persona que en "
                "este turno no se puede."
            )
        return None

    def _change_available(self, sess: _Session) -> bool:
        st = sess.state
        return sess.change_offer and st.read_only and st.confidential_lock is None and not sess.wrote

    def _ask_available(self, sess: _Session) -> bool:
        """Whether the turn may ask the person with ``ask_user`` now: with ``allow_ask_user``, a change turn that
        hasn't asked yet nor written anything (the same ``wrote`` as ``start_change``), whose cycle is neither stopped
        nor closed."""
        return self.cfg.allow_ask_user and ask_user_refusal(sess.state, sess.wrote) is None

    def _ask_listed(self, sess: _Session) -> bool:
        """Whether the turn's tool list carries ``ask_user``: with ``allow_ask_user``, every change turn, also once it
        can no longer ask (then ``ask_user_refusal`` refuses the call and says why). The list doesn't change when the
        first file is written: the tools head every request, and a change mid-turn would void the provider's prompt
        cache."""
        return self.cfg.allow_ask_user and not sess.state.read_only

    def extension_call_denial(self, session_id: str, tool_name: str, call_id: str) -> Optional[str]:
        """The denial of a product's own tool (``HarnessExtension``, which skips the gate) by the cycle's state, or
        None to run it: once the agent asked the person (``ask_user``) nothing more runs in the turn, a product's tool
        included (it could deliver or change what the question is about). Audited like the gate's denials."""
        sess = self._sessions.get(session_id)
        if sess is None or sess.state.awaiting_user is None:
            return None
        self._note_decision(sess, call_id, AWAITING_RULE, "denegado", AWAITING_DENIAL)
        self._audit(sess, tool_name, call_id, False, AWAITING_DENIAL)
        return AWAITING_DENIAL

    def extension_ran(self, session_id: str, writes: bool) -> None:
        """A product's own tool ran (whatever it returned). ``writes``: the product says it may change files in the
        workspace (``HarnessExtension.tool_writes``), so it counts as a write of the turn, as the file tools do: the
        turn can no longer ask the person (``ask_user``) nor become a change (``start_change``)."""
        sess = self._sessions.get(session_id)
        if sess is not None and writes:
            sess.wrote = True

    def _standards_guard(self, sess: _Session, tool_name: str, args: dict[str, Any]) -> Optional[tuple[str, str]]:
        st = sess.state
        if st.phase in ("understand", "plan"):
            return None  # the gate denies writes there
        loaded = self._standards(sess)
        if loaded.kind != "ok":
            return None  # absent: nothing to enforce; invalid: VERIFY fails instead
        if (loaded.profile or {}).get("status") == "borrador" and not self.cfg.enforce_draft:
            return None
        violations: list[Any] = []
        if tool_name in SHELL_TOOLS:
            command = args.get("command")
            if isinstance(command, str):
                violations += check_shell(command, loaded)
        else:
            for write in extract_writes(tool_name, args, sess.workspace):
                violations += check_write(write, loaded)
        if not violations:
            return None
        message = format_violations(violations, loaded.path)
        rules = list(dict.fromkeys(f"standards:{v.rule}" for v in violations))
        return ",".join(rules), message

    def _track_engine_result(self, sess: _Session, tool_name: str, ok: bool, text: str) -> None:
        st = sess.state
        if not ok:
            # A confidential project this session may not open: close the workspace's files for the rest of the
            # turn. Not in the confidential session, whose engine only refuses normal projects.
            if not self.confidential and gate_mod.CONFIDENTIAL_MARK in text and st.confidential_lock is None:
                lock_confidential(st, text.strip())
            return
        name = tool_name[len(self.cfg.tool_prefix) :]
        if name in gate_mod.CONTEXT_LOADING_TOOLS:
            ids = gate_mod.loaded_note_ids(text)
            if ids is not None:
                mark_context_loaded(st, ids)

    def after_call(self, session_id: str, tool_name: str, args: dict[str, Any], call_id: str, ok: bool, output: str) -> str:
        """Bookkeeping after a model tool call ran (or was denied); returns the output the model sees."""
        sess = self._session(session_id)
        st = sess.state
        sess.stop_steers = 0  # any tool call is progress: it refills the stop gate's allowance
        reopened = False
        if tool_name.startswith(self.cfg.tool_prefix):
            self._track_engine_result(sess, tool_name, ok, output)
        elif ok:
            if tool_name in MUTATING_TOOLS:
                sess.wrote = True
            reopened = reopen_after_close(st, tool_name)
            if reopened:
                sess.verified_snapshot = None
                self._persist_handoff(sess)
            else:
                invalidate_verification(st, tool_name)
        text = output
        if ok and self.cfg.dedupe_context and tool_name == self.cfg.context_tool:
            deduped = kag.dedupe_package(text, sess.delivered_items)
            if deduped is not None:
                text = deduped
        if self.cfg.exploration_nudge_every > 0 and tool_name not in self._phase_tool_names():
            note = gate_mod.exploration_note(
                sess.exploration, st.phase, st.read_only, tool_name, args, self.cfg.exploration_nudge_every
            )
            if note:
                text = f"{text}\n[Harness] {note}"
        if tool_name != self.cfg.context_tool:
            text, _ = budget_mod.truncate_text(text, self.cfg.max_tool_output_chars)
        if reopened:
            # After the truncation, so the model always reads it.
            text = f"{text}\n{REOPENED_AFTER_CLOSE}"
        self._audit(sess, tool_name, call_id, ok, output)
        return text

    def _audit(self, sess: _Session, tool_name: str, call_id: str, ok: bool, output: str) -> None:
        if not sess.workspace:
            return
        decision = sess.decisions.pop(str(call_id), None)
        record = audit_mod.build_audit_record(tool_name, call_id, ok, output, sess.state.phase, decision)
        record.update(sess.audit_extra.pop(str(call_id), {}))
        if tool_name == "submit_plan" and "decision" not in record:
            plan = self._plan_record(sess)
            if plan is not None:
                record["plan"] = plan
        if tool_name == "complete_registration":
            evidence = self._completion_evidence(sess)
            if evidence is not None:
                record["evidence"] = evidence
        if tool_name == "decline_change" and sess.state.declined is not None:
            record["declined"] = {"reason": sess.state.declined.reason, "requirements": sess.state.declined.requirements}
        audit_mod.append_audit_record(sess.workspace, self.cfg.audit_log, record)

    def _plan_record(self, sess: _Session) -> Optional[dict[str, Any]]:
        st = sess.state
        if st.plan_summary is None:
            return None
        record: dict[str, Any] = {
            "summary": st.plan_summary,
            "scope_files": list(st.scope_files),
            "citations": list(st.citations),
            "requirements": list(st.requirements),
        }
        if st.requirements_justification:
            record["requirements_justification"] = st.requirements_justification
        if sess.plan_specs is not None:
            record["specs"] = sess.plan_specs
        record["governance"] = sess.plan_governance
        return record

    def _completion_evidence(self, sess: _Session) -> Optional[dict[str, Any]]:
        if sess.state.phase != "done" or not (sess.baseline and sess.verified_snapshot and sess.verified_report):
            return None
        return {
            "files": changed_paths(sess.baseline, sess.verified_snapshot),
            "report": sess.verified_report,
            "requirements": _jsonable(sess.verified_coverage),
            "governance": sess.plan_governance,
        }

    def state_event(self, session_id: str) -> dict[str, Any]:
        """The turn's strict state for the UI."""
        sess = self._session(session_id)
        st = sess.state
        event: dict[str, Any] = {
            "type": "strict_state",
            "phase": st.phase,
            "read_only": st.read_only,
            "context_loaded": st.context_loaded,
            "scope_files": list(st.scope_files),
            "citations": list(st.citations),
            "requirements": list(st.requirements),
            "confidential_lock": st.confidential_lock,
            "no_project": st.no_project,
            "request_kind": sess.request_kind.kind if sess.request_kind else None,
        }
        if self.cfg.repeat_failure_limit > 0:
            event["stopped"] = st.stopped is not None
        if self.cfg.allow_ask_user:
            event["awaiting_user"] = st.awaiting_user
        return event

    # ------------------------------------------------------------------ phase tools

    def _phase_tool_names(self) -> tuple[str, ...]:
        names = (
            "submit_plan",
            "read_requirements",
            "run_verification",
            "complete_registration",
            "decline_change",
            "start_change",
        )
        # Without `allow_ask_user`, `ask_user` is no tool of the strict mode, as before it existed.
        return (*names, "ask_user") if self.cfg.allow_ask_user else names

    def is_phase_tool(self, name: str) -> bool:
        return name in self._phase_tool_names()

    def turn_tool_schemas(self, session_id: str) -> list[dict[str, Any]]:
        """The phase tools this session's turn offers now: ``tool_schemas`` plus ``start_change`` while a query may
        become a change (a product's «auto» turn the classifier made a query, that hasn't written) and, with
        ``allow_ask_user``, ``ask_user`` in a change turn (refused once it can't ask: ``_ask_listed``)."""
        sess = self._sessions.get(session_id)
        schemas = self.tool_schemas()
        if sess is not None and self._change_available(sess):
            schemas.append(copy.deepcopy(_START_CHANGE_SCHEMA))
        if sess is not None and self._ask_listed(sess):
            schemas.append(copy.deepcopy(_ASK_USER_SCHEMA))
        return schemas

    @staticmethod
    def tool_schemas() -> list[dict[str, Any]]:
        """The phase tools every strict turn offers (``turn_tool_schemas`` adds the ones that depend on the turn)."""
        fn = _function_schema

        strings = {"type": "array", "items": {"type": "string"}}
        return [
            fn(
                "submit_plan",
                "Aprueba el plan de ejecución declarando archivos en alcance y citas del motor de conocimiento.",
                {
                    "summary": {"type": "string", "description": "Resumen conciso del plan de cambios."},
                    "scope_files": {
                        **strings,
                        "description": "Rutas relativas de archivos permitidos durante EJECUTAR (sin comodines; un "
                        "directorio termina en `/`).",
                    },
                    "citations": {**strings, "description": "IDs de notas de Context Kernel que fundamentan el plan."},
                    "requirements": {
                        **strings,
                        "description": "IDs de los requisitos del proyecto (`openspec/specs`, ver `read_requirements`) "
                        'que cubre el cambio, o ["ninguno"] con `requirements_justification`. Obligatorio si el '
                        "repositorio tiene requisitos.",
                    },
                    "requirements_justification": {
                        "type": "string",
                        "description": 'Por qué el cambio no afecta a ningún requisito (sólo con requirements: ["ninguno"]).',
                    },
                },
                ["summary", "scope_files", "citations"],
            ),
            fn(
                "read_requirements",
                "Lee los requisitos vigentes del proyecto (`openspec/specs`): su texto y sus escenarios (criterios de "
                "aceptación). Sin argumentos, los de las capacidades que rigen este turno; sin efectos.",
                {
                    "ids": {**strings, "description": "IDs de requisito (`capacidad/nombre`)."},
                    "capability": {"type": "string", "description": "Sólo los requisitos de esta capacidad."},
                },
                [],
            ),
            fn(
                "run_verification",
                "Ejecuta las comprobaciones obligatorias del proyecto (formato, lint, tipos, tests) configuradas en el "
                "harness. Si todas pasan, la fase avanza a REGISTRAR; si alguna falla, vuelve a EJECUTAR con su salida. "
                "No admite elegir ni omitir comprobaciones.",
                {},
                [],
            ),
            fn(
                "complete_registration",
                "Cierra la fase REGISTRAR tras guardar decisiones o marcar notas obsoletas en el vault.",
                {
                    "note_ids": {
                        **strings,
                        "description": 'IDs de notas creadas o actualizadas en el vault (o ["none"] si no hubo cambios).',
                    }
                },
                ["note_ids"],
            ),
            fn(
                "decline_change",
                "Cierra un turno de CAMBIO sin cambiar código porque un requisito del proyecto (openspec) o una regla "
                "del perfil técnico lo impide. Cita los requisitos y explica el motivo; después díselo al usuario.",
                {
                    "reason": {"type": "string", "description": "Qué requisito o regla impide el cambio pedido y por qué."},
                    "requirements": {
                        **strings,
                        "description": "IDs de los requisitos que lo impiden (`read_requirements`); [] sólo si el "
                        "proyecto no tiene requisitos.",
                    },
                },
                ["reason", "requirements"],
            ),
        ]

    async def execute_phase_tool(
        self,
        session_id: str,
        name: str,
        args: dict[str, Any],
        call_id: str,
        abort_event: Optional[asyncio.Event] = None,
    ) -> tuple[bool, str]:
        sess = self._session(session_id)
        refused = self._phase_refusal(sess, name)
        if refused is not None:
            return False, refused[1]
        if name == "submit_plan":
            return self._submit_plan(sess, session_id, args, call_id)
        if name == "read_requirements":
            ids = args.get("ids") if isinstance(args.get("ids"), list) else []
            capability = args.get("capability") if isinstance(args.get("capability"), str) else None
            text = read_requirements_text(
                self._requirements(sess), [str(i) for i in ids], capability, self._selection(sess, session_id)
            )
            return True, text
        if name == "run_verification":
            return await self._run_verification(sess, abort_event, call_id)
        if name == "complete_registration":
            return self._complete_registration(sess, args)
        if name == "decline_change":
            return self._decline(sess, args)
        if name == "start_change":
            return self._start_change(sess, args, call_id)
        if name == "ask_user" and self.cfg.allow_ask_user:
            return self._ask_user(sess, args, call_id)
        return False, f"Herramienta de fase desconocida: {name}"

    def _ask_user(self, sess: _Session, args: dict[str, Any], call_id: str) -> tuple[bool, str]:
        """Ask the person ``question``: the turn may end, and nothing that writes or moves the cycle on runs until the
        next turn brings the answer."""
        question = str(args.get("question") or "").strip()
        if not question:
            message = "Escribe en `question` la pregunta para la persona, en lenguaje llano."
            self._note_decision(sess, call_id, ASK_USER_RULE, "rechazado", message)
            return False, message
        ask_user(sess.state, question[: audit_mod.MAX_REASON_CHARS])
        sess.audit_extra[str(call_id)] = {"ask_user": {"question": question[: audit_mod.MAX_REASON_CHARS]}}
        return True, (
            "Pregunta anotada. Escribe ahora a la persona, en tu respuesta y en lenguaje llano, esta pregunta: "
            f"«{question}». Después termina el turno sin hacer nada más: no cambies ficheros ni llames a más "
            "herramientas. Su respuesta llegará en el turno siguiente."
        )

    def _start_change(self, sess: _Session, args: dict[str, Any], call_id: str) -> tuple[bool, str]:
        """Turn this query into a change, from the phase a change starts in with the current settings."""
        reason = str(args.get("reason") or "").strip()
        if not reason:
            message = "Indica en `reason` qué cambio pide o acepta la persona."
            self._note_decision(sess, call_id, START_CHANGE_RULE, "rechazado", message)
            return False, message
        st = sess.state
        fresh = self._initial_state("cambio")
        # The context this query already loaded counts for the change: the plan may cite its notes.
        fresh.delivered_notes = set(st.delivered_notes)
        fresh.context_calls = st.context_calls
        if st.context_loaded and not fresh.context_loaded:
            fresh.context_loaded = True
            fresh.phase = "plan"
        st.reset(fresh)
        sess.request_kind = RequestClassification(kind="change", reason=f"start_change: {reason[:200]}")
        sess.baseline = None
        sess.verified_snapshot = None
        sess.plan_specs = None
        sess.plan_governance = None
        sess.stop_steers = 0
        notice: Optional[str] = None
        if sess.outside_project is not None:
            # A change in a workspace that is no project: the reduced cycle, as a change turn there.
            outside_reason, unavailable = sess.outside_project
            self._outside_project(sess, f"el workspace no es un proyecto de Context Kernel. {outside_reason}", unavailable)
            notice = kag.no_project_change_notice(outside_reason)
        sess.audit_extra[str(call_id)] = {"start_change": {"reason": reason[: audit_mod.MAX_REASON_CHARS]}}
        close = (
            "verifica con `run_verification` y cierra con `complete_registration` (note_ids: [])"
            if not st.require_context
            else f"verifica con `run_verification`, registra en el vault (`{self.cfg.tool_prefix}remember`/"
            f"`{self.cfg.tool_prefix}mark_stale`) y cierra con `complete_registration`"
        )
        if notice is not None:
            steps = notice
        elif st.phase == "understand":
            steps = (
                f"Llama a `{self.cfg.context_tool}` con la petición de la persona como consulta, aprueba el alcance con "
                f"`submit_plan`, edita sólo esos ficheros, {close}."
            )
        else:
            cite = "citando las notas del motor que lo fundamentan" if st.require_context else "con citations: []"
            steps = (
                f"Aprueba el alcance con `submit_plan` ({cite}; si el proyecto tiene requisitos, los que cubre en "
                f"`requirements`), edita sólo esos ficheros, {close}."
            )
        parts = [f"Turno pasado a CAMBIO. Fase -> {st.phase.upper()}. {steps}"]
        if st.confidential_lock is None:
            turn_reqs = turn_requirements_text(self._requirements(sess), sess.selection)
            if turn_reqs:
                parts.append(turn_reqs)
        return True, "\n\n".join(parts)

    def _submit_plan(self, sess: _Session, session_id: str, args: dict[str, Any], call_id: str) -> tuple[bool, str]:
        st = sess.state
        summary = str(args.get("summary") or "")
        scope_files = [str(f) for f in args.get("scope_files") or [] if isinstance(f, str)]
        citations = [str(c) for c in args.get("citations") or [] if isinstance(c, str)]
        requirements = [str(r) for r in args.get("requirements") or [] if isinstance(r, str)]
        justification = args.get("requirements_justification")
        justification = justification if isinstance(justification, str) else None

        def reject(rule: str, message: str) -> tuple[bool, str]:
            self._note_decision(sess, call_id, rule, "rechazado", message)
            return False, message

        if self.cfg.allowed_scope_files:
            outside = [p for p in scope_files if not is_in_scope(p, self.cfg.allowed_scope_files, sess.workspace)]
            if outside:
                return reject(
                    "plan:scope",
                    f"El plan supera el alcance autorizado por el usuario: {', '.join(outside)}. Permitido: "
                    f"{', '.join(self.cfg.allowed_scope_files)}",
                )
        if st.read_only:
            # eval6: a plan «approved» in a query turn, then every edit denied as read-only.
            return reject(
                "plan:read-only",
                "Este turno es de consulta: no se planifica ni se cambia nada. "
                + (
                    "Si la persona te pide el cambio o acepta el que le propusiste, llama antes a `start_change`."
                    if sess.change_offer
                    else "Responde sin cambiar nada."
                ),
            )
        if st.phase in ("verify", "register"):
            return reject(
                "plan:phase",
                "No se puede reemplazar el plan durante la verificación o el cierre: termina el ciclo (verifica y "
                "cierra) y, si después hay que cambiar algo más, presenta entonces el plan nuevo.",
            )
        if sess.product_protected:
            protected = [p for p in scope_files if is_in_scope(p, sess.product_protected, sess.workspace)]
            if protected:
                return reject(
                    "plan:protected",
                    f"El plan incluye rutas protegidas, que el agente no puede modificar: {', '.join(protected)}. "
                    f"Quítalas de `scope_files` (protegidas en este turno: {', '.join(sess.product_protected)}).",
                )
        selection = self._selection(sess, session_id)
        checked = validate_plan_requirements(
            self._requirements(sess), requirements, justification, selection=selection, scope_files=scope_files
        )
        if isinstance(checked, PlanRequirementsError):
            return reject(checked.rule or "plan:requirements", checked.error)
        record = selection_record(selection, checked.required, checked.added)
        specs_record = _jsonable(record) if record is not None else None
        added_notice = (
            f" Se añadieron las capacidades {', '.join(checked.added)}, no elegidas en el chat, porque el plan toca su "
            "código."
            if checked.added
            else ""
        )
        if not st.read_only and sess.baseline is None:
            try:
                sess.baseline = snapshot_workspace(sess.workspace)
            except (OSError, ValueError) as exc:
                return False, f"No se pudo registrar el estado inicial: {exc}"
        err = approve_plan(st, summary, scope_files, citations)
        if err:
            if "scope_files" in err:
                rule = "plan:scope"
            elif re.search(r"contexto|motor", err) and not st.context_loaded:
                rule = "plan:context"
            else:
                rule = "plan:citations"
            return reject(rule, err)
        st.requirements = list(checked.ids)
        sess.plan_specs = specs_record
        st.requirements_justification = (justification or "").strip() or None if not st.requirements else None
        sess.plan_governance = governance_fingerprint(sess.workspace, self._standards(sess), self._requirements(sess))
        self._persist_handoff(sess)
        covered = f" Requisitos que cubre: {', '.join(st.requirements)}." if st.requirements else ""
        return True, (
            f"Plan aprobado. Fase -> EXECUTE. Archivos en alcance: {', '.join(st.scope_files)}.{covered}{added_notice}"
        )

    async def _run_verification(
        self, sess: _Session, abort_event: Optional[asyncio.Event], call_id: str = ""
    ) -> tuple[bool, str]:
        st = sess.state
        if st.read_only:
            return False, "La consulta de solo lectura no requiere verificación."
        if st.phase != "execute":
            return False, f'No se puede verificar desde la fase "{st.phase}".'
        standards = self._standards(sess)
        if standards.kind == "invalid":
            record_verification_result(st, False)
            return False, self._failed(
                sess,
                call_id,
                f"Verificación imposible: el perfil técnico `{standards.path}` no es válido ({standards.error}). Debe "
                "corregirlo una persona.",
            )
        baseline = sess.baseline
        try:
            before = snapshot_workspace(sess.workspace)
            problem = (
                inspect_changes(
                    baseline,
                    before,
                    st.scope_files,
                    ["ck-standards.yml", *self._protected_paths(sess), *sess.product_protected],
                )
                if baseline is not None
                else "Falta el estado inicial del plan."
            )
            if problem:
                record_verification_result(st, False)
                return False, self._failed(sess, call_id, f"Verificación fallida. {problem}")
        except (OSError, ValueError) as exc:
            record_verification_result(st, False)
            return False, self._failed(sess, call_id, f"No se pudo inspeccionar el cambio: {exc}")
        from_profile = standards_checks(standards)
        if from_profile and not sess.run_profile_checks:
            record_verification_result(st, False)
            return False, self._failed(sess, call_id, UNTRUSTED_CHECKS)
        sess.verified_snapshot = None
        st.phase = "verify"
        prepared = await self._before_checks(sess, abort_event)
        if prepared:
            record_verification_result(st, False)
            return False, self._failed(sess, call_id, f"Verificación fallida: {prepared}")
        checks = [*self.cfg.checks, *from_profile]
        env = minimal_check_env(os.environ) if self.cfg.check_env == "minimal" else None
        report = await run_verification(checks, sess.workspace, abort_event, env, sess.check_command)
        # Outside every project there is nothing to verify with: the change passes, pending human review.
        unchecked = not checks and st.no_project is not None
        if unchecked:
            report.passed = True
        coverage = requirement_coverage(self._requirements(sess), st.requirements, report.results)
        coverage_text = format_coverage(coverage, st.requirements_justification)
        evidence = ""
        written: list[str] = []
        head = UNCHECKED_REPORT if unchecked else format_report(report, len(checks))
        try:
            after = snapshot_workspace(sess.workspace)
            written = changed_paths(before, after)
            if written:
                report.passed = False
                shown = ", ".join(written[:10]) + (f" y {len(written) - 10} más" if len(written) > 10 else "")
                evidence = (
                    f"Las comprobaciones modificaron el espacio de trabajo: {shown}. Lo que escriban las pruebas "
                    "(o el código que ejecutan) debe ir a una carpeta temporal, no a la del proyecto. Revisa los cambios "
                    "y vuelve a verificar."
                )
            elif report.passed and baseline is not None:
                evidence = evidence_summary(baseline, after)
                sess.verified_snapshot = after
                sess.verified_coverage = list(coverage)
                sess.verified_report = "\n".join(p for p in (head, coverage_text, evidence) if p)
        except (OSError, ValueError) as exc:
            report.passed = False
            evidence = f"No se pudo certificar el estado final: {exc}"
        record_verification_result(st, report.passed)
        self._persist_handoff(sess)
        body = "\n".join(p for p in (head, coverage_text, evidence) if p)
        if not report.passed:
            nxt = "Fase -> EXECUTE. Corrige los fallos y vuelve a llamar a `run_verification`."
            stop = self._count_failure(
                sess, call_id, *self._report_signature(report, sess.workspace, written, head, evidence)
            )
            return False, f"{body}\n\n{stop or nxt}"
        sess.failure_signature, sess.failure_count = None, 0
        if st.no_project is not None:
            nxt = (
                "Fase -> REGISTER. Sin proyecto no hay vault: cierra con `complete_registration` (note_ids: []) y dile "
                "al usuario qué cambiaste y que lo revise."
            )
        else:
            nxt = (
                f"Fase -> REGISTER. Registra el cambio en el vault (`{self.cfg.tool_prefix}remember`/"
                f"`{self.cfg.tool_prefix}mark_stale`) y llama a `complete_registration`."
            )
        return report.passed, f"{body}\n\n{nxt}"

    async def _before_checks(self, sess: _Session, abort_event: Optional[asyncio.Event]) -> str:
        """Await the product's step before the checks (``before_verification``); why it failed, or ``""``."""
        hook = sess.before_verification
        if hook is None:
            return ""
        try:
            task = asyncio.ensure_future(hook())
        except Exception as exc:  # noqa: BLE001 - a product's hook: its failure is the verification's, never the turn's
            return f"no se pudo preparar la verificación ({type(exc).__name__}: {exc})."
        stop = asyncio.ensure_future(abort_event.wait()) if abort_event is not None else None
        try:
            await asyncio.wait({task} if stop is None else {task, stop}, return_when=asyncio.FIRST_COMPLETED)
        except asyncio.CancelledError:
            task.cancel()
            raise
        finally:
            if stop is not None:
                stop.cancel()
        if not task.done():
            task.cancel()
            await asyncio.wait({task}, timeout=BEFORE_CHECKS_STOP_GRACE_S)
            task.add_done_callback(lambda t: t.cancelled() or t.exception())  # its outcome is never left unread
            return "se canceló mientras se preparaba."
        if task.cancelled():
            return "se canceló mientras se preparaba."
        exc = task.exception()
        if exc is None:
            return ""
        if not isinstance(exc, Exception):
            raise exc
        return f"no se pudo preparar la verificación ({type(exc).__name__}: {exc})."

    @staticmethod
    def _report_signature(
        report: VerificationReport, workspace: str, written: list[str], head: str, evidence: str
    ) -> tuple[str, str]:
        """(signature, summary) of a failed verification whose checks ran."""
        signature = failure_signature(report, workspace)
        failing = [r for r in report.results if not r.passed]
        summary = "; ".join(f"`{r.name}`{', tiempo agotado' if r.timed_out else ''}" for r in failing)
        if written:
            signature += f"\n## escrituras: {', '.join(written)}"
            summary = "; ".join(p for p in (summary, "las comprobaciones escriben en la carpeta del proyecto") if p)
        if not signature.strip():
            signature = "\n".join(failure_key_lines(f"{head}\n{evidence}", workspace))
        return signature, summary

    def _failed(self, sess: _Session, call_id: str, text: str) -> str:
        """A verification that failed before its checks ran: ``text``, plus the stop when it repeats."""
        summary = text.splitlines()[0][:160] if text else ""
        stop = self._count_failure(sess, call_id, "\n".join(failure_key_lines(text, sess.workspace)), summary)
        return f"{text}\n\n{stop}" if stop else text

    def _count_failure(self, sess: _Session, call_id: str, signature: str, summary: str) -> Optional[str]:
        """Count a failed verification against ``repeat_failure_limit``; the stop notice when it is reached."""
        limit = self.cfg.repeat_failure_limit
        if limit <= 0:
            return None
        if signature == sess.failure_signature:
            sess.failure_count += 1
        else:
            sess.failure_signature, sess.failure_count = signature, 1
        record: dict[str, Any] = {"signature": signature_digest(signature), "count": sess.failure_count, "limit": limit}
        notice: Optional[str] = None
        if sess.failure_count >= limit:
            notice = repeated_failure_notice(sess.failure_count, summary)
            stop_cycle(sess.state, notice)
            record["stopped"] = True
        sess.audit_extra[str(call_id)] = {"repeat_failure": record}
        return notice

    def _complete_registration(self, sess: _Session, args: dict[str, Any]) -> tuple[bool, str]:
        st = sess.state
        note_ids = [str(n) for n in args.get("note_ids") or [] if isinstance(n, str)]
        if st.verified_passed:
            try:
                current = snapshot_workspace(sess.workspace)
                if sess.verified_snapshot is None or changed_paths(sess.verified_snapshot, current):
                    st.verified_passed = False
                    st.phase = "execute"
                    return False, "El estado actual no coincide con la verificación. Ejecuta run_verification otra vez."
            except (OSError, ValueError) as exc:
                st.verified_passed = False
                st.phase = "execute"
                return False, f"No se pudo comprobar el cierre: {exc}"
        err = complete_registration(st, note_ids)
        if err:
            return False, err
        self._persist_handoff(sess)
        return True, (
            f"Registro completado ({', '.join(note_ids)}). Fase -> DONE.\n{sess.verified_report or ''}\n"
            f"{FINAL_ANSWER_RULE}"
        )

    def _decline(self, sess: _Session, args: dict[str, Any]) -> tuple[bool, str]:
        st = sess.state
        loaded = self._requirements(sess)
        known = [r.id for r in loaded.requirements] if loaded.kind == "ok" else []
        try:
            changed = changed_paths(sess.baseline, snapshot_workspace(sess.workspace)) if sess.baseline is not None else []
        except (OSError, ValueError) as exc:
            return False, f"No se pudo comprobar que no has cambiado nada: {exc}"
        reqs = [str(r) for r in args.get("requirements") or [] if isinstance(r, str)]
        err = decline_change(st, str(args.get("reason") or ""), reqs, known, changed)
        if err:
            return False, err
        cited = f" Requisitos: {', '.join(st.declined.requirements)}." if st.declined and st.declined.requirements else ""
        return True, (
            f"Cambio rechazado sin modificar código.{cited} Fase -> DONE.\n{FINAL_ANSWER_RULE} Explica al usuario el "
            "requisito y, si quiere, cómo proponer cambiarlo."
        )

    # ------------------------------------------------------------------ helpers for the host

    @staticmethod
    def render_injected(texts: list[str]) -> list[dict[str, Any]]:
        """Session records for injected context (user role, hidden from the chat by ``injected``)."""
        return [{"role": "user", "content": t, "injected": "strict"} for t in texts if t]

    @staticmethod
    def dumps_state(state: PhaseState) -> str:
        return json.dumps(
            {"phase": state.phase, "scope_files": state.scope_files, "citations": state.citations}, ensure_ascii=False
        )
