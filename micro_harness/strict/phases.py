"""Strict workflow phase machine: understand -> plan -> execute -> verify -> register -> done.

Port of ``phase-machine/src/index.ts`` (Context Kernel's strict harness): the state of one agent's turn and its
pure transitions. The host-facing service that wires them into MicroHarness lives in ``service.py``.
"""
from __future__ import annotations

import os
import re
from dataclasses import dataclass, field
from typing import Literal, Optional

StrictPhase = Literal["understand", "plan", "execute", "verify", "register", "done"]


@dataclass
class DeclinedChange:
    reason: str
    requirements: list[str]


@dataclass
class PhaseState:
    phase: StrictPhase = "understand"
    context_loaded: bool = False
    context_calls: int = 0
    delivered_notes: set[str] = field(default_factory=set)
    require_context: bool = True
    read_only: bool = False
    plan_summary: Optional[str] = None
    scope_files: list[str] = field(default_factory=list)
    citations: list[str] = field(default_factory=list)
    # Requirement ids (`openspec/specs`) the approved plan covers; empty with a justification or without specs.
    requirements: list[str] = field(default_factory=list)
    requirements_justification: Optional[str] = None
    verified_passed: bool = False
    registered_notes: list[str] = field(default_factory=list)
    # Set (with the engine's reason) when the engine refused this turn's workspace as a confidential (NDA) project
    # this process may not open: no file tool runs for the rest of the turn.
    confidential_lock: Optional[str] = None
    # Set (with the reason) when this turn changes a workspace that is no Context Kernel project (reduced cycle).
    no_project: Optional[str] = None
    # Set when the agent declined the requested change because the project's requirements forbid it.
    declined: Optional[DeclinedChange] = None
    # Set (with the notice) when the verification failed the same way `repeat_failure_limit` times in a row: no
    # write, verification or closing runs for the rest of the turn, which may end without the stop gate's notice.
    stopped: Optional[str] = None

    def reset(self, fresh: "PhaseState") -> None:
        """Replace every field with ``fresh``'s (the TS ``Object.assign`` of a new turn)."""
        for name in self.__dataclass_fields__:
            setattr(self, name, getattr(fresh, name))


def create_initial_phase_state() -> PhaseState:
    return PhaseState()


def normalize_scope_path(raw_path: str) -> str:
    path = raw_path.replace("\\", "/")
    return path[2:] if path.startswith("./") else path


def mark_context_loaded(state: PhaseState, note_ids: list[str] | tuple[str, ...]) -> None:
    for nid in note_ids:
        state.delivered_notes.add(nid)
    state.context_loaded = True
    state.context_calls += 1
    if state.phase == "understand":
        state.phase = "plan"


def lock_confidential(state: PhaseState, reason: str) -> None:
    """Close the workspace's files for the rest of the turn: a confidential (NDA) project this process may not open."""
    state.confidential_lock = reason
    state.read_only = True


# Values of `CK_CONFIDENTIAL` that leave confidential mode off; any other one turns it on (fails closed), the same
# rule as the engine, the hub and the launcher.
CONFIDENTIAL_OFF_VALUES: tuple[str, ...] = ("", "0", "false", "no", "off")


def confidential_env(env: Optional[dict[str, str]] = None) -> bool:
    """Whether ``CK_CONFIDENTIAL`` turns confidential mode on in this environment."""
    source = os.environ if env is None else env
    return str(source.get("CK_CONFIDENTIAL", "") or "").strip().lower() not in CONFIDENTIAL_OFF_VALUES


def normalize_citation_id(raw_id: str, delivered: Optional[set[str]] = None) -> str:
    trimmed = re.sub(r"^vault://(?:note/)?", "", raw_id.strip())
    if delivered is not None and trimmed not in delivered:
        colon = trimmed.find(":")
        if colon > 0:
            target = trimmed[colon + 1 :]
            if target in delivered:
                return target
        # Several projects per query deliver `@proyecto/nota`: a citation without the prefix matching exactly one
        # delivered note is that note (two projects with the same note id stay ambiguous, and are rejected).
        if not trimmed.startswith("@"):
            qualified = [nid for nid in delivered if nid.startswith("@") and nid.endswith(f"/{trimmed}")]
            if len(qualified) == 1:
                return qualified[0]
    return trimmed


_WILDCARD = re.compile(r"[*?\[\]{}]")


def _first(ids: set[str], n: int = 12) -> str:
    # Insertion order is lost in a set: sort for a stable, reproducible message.
    return ", ".join(sorted(ids)[:n])


def approve_plan(state: PhaseState, summary: str, scope_files: list[str], citations: list[str]) -> Optional[str]:
    if not state.context_loaded:
        return "No puedes presentar un plan antes de consultar el motor de conocimiento (`get_context`)."
    normalized = [normalize_citation_id(c, state.delivered_notes) for c in citations]
    if state.require_context and not normalized:
        available = _first(state.delivered_notes)
        tail = f" Notas entregadas en este turno: {available}." if available else " Consulta antes el motor con `get_context`."
        return f"Plan rechazado: debe citar al menos un `note_id` en `citations`.{tail}"
    unknown = [c for c in normalized if c not in state.delivered_notes]
    if unknown:
        available = _first(state.delivered_notes)
        tail = f" Notas entregadas en este turno: {available}." if available else ""
        return f"Citas no entregadas por el motor: {', '.join(unknown)}.{tail}"
    if not scope_files:
        return "El plan debe declarar al menos un archivo en `scope_files`."
    # A wildcard would defeat a narrow scope (the gate matches paths literally): reject it with the valid forms.
    wildcards = [f for f in scope_files if _WILDCARD.search(f)]
    if wildcards:
        return (
            f"`scope_files` no admite comodines ({', '.join(wildcards)}): indica rutas de archivo concretas "
            "(salen de las notas citadas) o un directorio terminado en `/`."
        )
    state.plan_summary = summary
    state.scope_files = [normalize_scope_path(f) for f in scope_files]
    state.citations = normalized
    state.phase = "execute"
    state.verified_passed = False
    return None


# Tools that can change the workspace: using one after a passed verification invalidates it.
MUTATING_TOOLS: frozenset[str] = frozenset(
    {"edit", "write", "apply_patch", "str_replace_editor", "bash", "pwsh", "terminal_send"}
)


def invalidate_verification(state: PhaseState, tool_name: str) -> bool:
    """A successful workspace mutation after VERIFY passed (or while verifying) sends the agent back to EXECUTE."""
    if tool_name not in MUTATING_TOOLS:
        return False
    if state.phase not in ("register", "verify"):
        return False
    state.verified_passed = False
    state.phase = "execute"
    return True


# What a change made after closing adds to the tool's output (`reopen_after_close`).
REOPENED_AFTER_CLOSE = (
    "[Harness] Has cambiado ficheros después de cerrar: vuelve a verificar (`run_verification`) y a cerrar "
    "(`complete_registration`)."
)


def reopen_after_close(state: PhaseState, tool_name: str) -> bool:
    """A successful workspace mutation once the cycle reached DONE reopens it in EXECUTE.

    The change must be verified and closed again: the passed verification, the registered notes and a declined
    change no longer describe the workspace. The plan's scope still bounds the writes, as in EXECUTE.
    """
    if tool_name not in MUTATING_TOOLS or state.phase != "done" or state.read_only:
        return False
    state.phase = "execute"
    state.verified_passed = False
    state.registered_notes = []
    state.declined = None
    return True


# The tools a stopped cycle denies (rule `strict:parado`), besides every tool that writes (`MUTATING_TOOLS`).
STOPPED_PHASE_TOOLS: frozenset[str] = frozenset({"run_verification", "complete_registration"})
STOPPED_RULE = "strict:parado"


def repeated_failure_notice(times: int, summary: str) -> str:
    """What the failing verification that stops the cycle adds to its output."""
    what = f" ({summary})" if summary else ""
    return (
        f"Es la {times}.ª vez seguida que la verificación falla igual{what}. Para aquí: no cambies nada más en este "
        "turno. Explícale a la persona, en llano, qué falla, qué has probado y qué propones."
    )


# The denial of a write, a verification or a closing in a stopped cycle.
STOPPED_DENIAL = (
    "[Harness] El ciclo está parado en este turno: la verificación ha fallado varias veces seguidas igual. No cambies "
    "nada más ni vuelvas a verificar: explícale a la persona, en llano, qué falla, qué has probado y qué propones, y "
    "termina el turno."
)


def stop_cycle(state: PhaseState, notice: str) -> None:
    """Stop the cycle for the rest of the turn: ``STOPPED_DENIAL`` for every write, verification or closing."""
    state.stopped = notice


def record_verification_result(state: PhaseState, passed: bool) -> Optional[str]:
    if state.phase not in ("execute", "verify"):
        return f'No se puede registrar verificación desde la fase "{state.phase}".'
    state.verified_passed = passed
    state.phase = "register" if passed else "execute"
    return None


def reset_if_done(state: PhaseState) -> bool:
    """Start a new task cycle once the previous one reached DONE."""
    if state.phase != "done":
        return False
    state.reset(create_initial_phase_state())
    return True


def stop_steer_message(state: PhaseState, used: int, max_steers: int, context_tool: str) -> Optional[str]:
    """Message that keeps a turn open while the cycle is unfinished, or None to let it stop.

    Every phase before DONE counts: weak models closed change tasks in UNDERSTAND/PLAN without touching a file.
    After ``max_steers`` fruitless attempts the turn may stop, so a model that cannot comply does not loop forever;
    a cycle stopped after repeated identical failures (``state.stopped``) may stop at once, to explain them.
    """
    if state.read_only or state.phase == "done" or state.stopped is not None or used >= max_steers:
        return None
    head = f"No puedes cerrar el turno todavía (fase actual: {state.phase}; aviso {used + 1}/{max_steers})."
    close = (
        "VERIFICAR (`run_verification`) y cerrar con `complete_registration` (note_ids: [])"
        if not state.require_context
        else "VERIFICAR (`run_verification`) y REGISTRAR (`remember`/`mark_stale` + `complete_registration`)"
    )
    if state.phase in ("understand", "plan"):
        nxt = (
            f"Llama a `{context_tool}` con la petición del usuario como consulta (sus palabras, no las de este aviso) "
            "y después aprueba el alcance con `submit_plan`"
            if state.phase == "understand"
            else "Aprueba el alcance con `submit_plan` (ficheros y notas citadas)"
        )
        return (
            f"{head} {nxt}. Después ejecuta el plan y completa: {close}. No afirmes cambios que no hayas hecho con una "
            "herramienta. Si de verdad falta información, pregúntaselo al usuario. Si un requisito del proyecto impide "
            "el cambio pedido, ciérralo con `decline_change` citándolo, sin cambiar código."
        )
    return (
        f"{head} Debes completar {close}. Si un requisito del proyecto impide el cambio pedido, deshaz lo editado y "
        "ciérralo con `decline_change`."
    )


# Where a declined change may still write: a proposal to change the requirements themselves.
DECLINE_ALLOWED_PREFIX = "openspec/changes/"


def decline_change(
    state: PhaseState,
    reason: str,
    requirement_ids: list[str],
    known: list[str],
    changed: list[str],
) -> Optional[str]:
    """Close a change turn without changing code because the project's requirements forbid what was asked."""
    if state.read_only:
        return "Una consulta no tiene cambio que rechazar: responde directamente."
    if state.phase == "done":
        return "El turno ya está cerrado."
    text = reason.strip()
    if len(text) < 20:
        return "Explica en `reason` qué requisito impide el cambio y por qué (al menos una frase)."
    ids = list(dict.fromkeys(i.strip() for i in requirement_ids if i and i.strip()))
    if known:
        if not ids:
            return (
                "Cita en `requirements` el requisito (o requisitos) que impiden el cambio; usa `read_requirements` "
                "para ver sus IDs."
            )
        unknown = [i for i in ids if i not in known]
        if unknown:
            return f"Requisitos desconocidos: {', '.join(unknown)}. Usa los IDs de `read_requirements`."
    touched = [p for p in changed if not normalize_scope_path(p).startswith(DECLINE_ALLOWED_PREFIX)]
    if touched:
        return (
            f"Has cambiado ficheros desde el plan: {', '.join(touched)}. Deshaz esos cambios antes de rechazar "
            f"(sólo se permite una propuesta en {DECLINE_ALLOWED_PREFIX})."
        )
    state.declined = DeclinedChange(reason=text, requirements=ids)
    state.phase = "done"
    return None


# Close-of-cycle reminder: the user reads the last message, so it must carry the whole answer.
FINAL_ANSWER_RULE = (
    "Tu último mensaje del turno es lo que lee el usuario: debe contener la respuesta completa (ficheros, símbolos, "
    "valores o cambios hechos), no remitir a mensajes anteriores ni resumir las fases."
)

# What verification says of a change outside every project, where there are no checks to run.
UNCHECKED_REPORT = (
    "Sin comprobaciones: el workspace no es un proyecto de Context Kernel y no tiene perfil técnico con checks. "
    "El cambio queda pendiente de revisión humana."
)


def complete_registration(state: PhaseState, note_ids: list[str]) -> Optional[str]:
    if state.phase != "register" or not state.verified_passed:
        return "Completa la fase `verify` con éxito antes de cerrar el registro."
    state.registered_notes = list(note_ids)
    state.phase = "done"
    return None
