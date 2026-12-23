"""Monotonic context gate of the strict mode.

Port of ``context-gate/src/index.ts``. Before EXECUTE the gate is an allowlist: only Context Kernel tools, the
phase tools and side-effect-free tools run, so tools added later are denied by default. Once the context is
loaded, reading is free in every phase (inside the workspace or the caller's read roots). From EXECUTE on, every
file tool that writes is confined to the plan's approved ``scope_files``. Shell and other unscoped tools are denied:
tests run through the configured checks (``run_verification``).

Tool names and arguments are MicroHarness's own (``micro_harness/tools.py``): ``read``/``list_dir``/``glob``/``grep``
read, ``write``/``edit`` write, every one of them with ``path``.
"""
from __future__ import annotations

import json
import os
import re
import sys
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Optional

from micro_harness.strict.paths import EVIDENCE_EXCLUDED_DIRS, is_in_scope
from micro_harness.strict.phases import PhaseState

# The engine's marker for a confidential (NDA) project this process may not open.
CONFIDENTIAL_MARK = "[confidencial]"

DEFAULT_CONTEXT_TOOL_PREFIX = "mcp__context-kernel__"
CONTEXT_LOADING_TOOLS: tuple[str, ...] = ("get_context", "search", "read_note", "neighbors")
ENGINE_READ_TOOLS: tuple[str, ...] = (
    "get_context",
    "search",
    "read_note",
    "neighbors",
    "explain",
    "hub_search_sessions",
    "hub_get_handoff",
    "read_requirements",
    "read_standards",
)
ENGINE_WRITE_TOOLS: tuple[str, ...] = ("remember", "mark_stale", "hub_sync_session", "hub_record_turn")
PHASE_TOOLS: frozenset[str] = frozenset(
    {"submit_plan", "read_requirements", "run_verification", "complete_registration", "decline_change"}
)
DEFAULT_PROTECTED_FILES: tuple[str, ...] = ("ck-standards.yml", "openspec/specs/", "openspec/changes/archive/")

# How each MicroHarness file tool carries its target path.
PATH_ARGS: dict[str, tuple[str, ...]] = {
    "read": ("path",),
    "list_dir": ("path",),
    "glob": ("path",),
    "grep": ("path",),
    "write": ("path",),
    "edit": ("path",),
}
READ_TOOLS: frozenset[str] = frozenset({"read", "list_dir", "glob", "grep"})
# Searches whose missing or blank `path` means "the whole workspace".
SEARCH_TOOLS: frozenset[str] = frozenset({"list_dir", "glob", "grep"})
EDIT_TOOLS: frozenset[str] = frozenset({"edit", "write"})

_MANIFEST = re.compile(
    r"(?:^|[\\/])(?:package\.json|package-lock\.json|npm-shrinkwrap\.json|pnpm-lock\.yaml|pnpm-workspace\.yaml|"
    r"yarn\.lock|bun\.lockb?|pyproject\.toml|uv\.lock|poetry\.lock|Pipfile(?:\.lock)?|requirements[^\\/]*\.(?:txt|in)|"
    r"uv\.toml|\.python-versions?|\.node-version|\.nvmrc)$",
    re.IGNORECASE,
)


@dataclass
class GateOptions:
    context_tool_prefix: str = DEFAULT_CONTEXT_TOOL_PREFIX
    always_allowed_tools: frozenset[str] = PHASE_TOOLS
    # The profile and the requirements in force: no file tool writes them, in any phase (reading them is allowed).
    protected_files: tuple[str, ...] = DEFAULT_PROTECTED_FILES
    # Where the agent may read once the context is loaded, in any phase (default: the whole workspace).
    read_roots: tuple[str, ...] = ("./",)
    # Paths a product built on the engine protects this turn (`HarnessExtension.strict_protected_paths`): no file
    # tool writes them, in any phase; reading them stays allowed, as for `protected_files`.
    write_protected: tuple[str, ...] = ()


@dataclass
class GateDecision:
    rule: str
    message: str


def _deny(rule: str, message: str) -> GateDecision:
    return GateDecision(rule=rule, message=message)


def _record(args: Any) -> dict[str, Any]:
    return args if isinstance(args, dict) else {}


def extract_target_paths(tool_name: str, args: Any) -> Optional[list[str]]:
    """Target paths of a file-tool call, or None when the tool is not a known file tool.

    An empty list means "a file tool without an explicit target" (e.g. grep over the workspace).
    """
    keys = PATH_ARGS.get(tool_name)
    if keys is None:
        return None
    rec = _record(args)
    return [rec[k] for k in keys if isinstance(rec.get(k), str) and rec[k].strip()]


def _is_mutating(tool_name: str) -> bool:
    return tool_name in EDIT_TOOLS


def _in_tool_dirs(target: str, workspace: str) -> bool:
    rel = os.path.relpath(os.path.join(workspace, target), workspace).replace("\\", "/")
    for part in rel.split("/"):
        key = part.lower() if sys.platform == "win32" else part
        if key in EVIDENCE_EXCLUDED_DIRS:
            return True
    return False


def evaluate_gate_decision(
    tool_name: str,
    args: Any,
    state: Optional[PhaseState],
    opts: Optional[GateOptions] = None,
    workspace: Optional[str] = None,
) -> Optional[GateDecision]:
    """The gate's denial of a model's tool call (with the rule behind it), or None to let it run."""
    if state is None:
        return None
    opts = opts or GateOptions()
    workspace = workspace or os.getcwd()
    if tool_name in opts.always_allowed_tools:
        return None
    if tool_name.startswith(opts.context_tool_prefix):
        if not state.require_context:
            return _deny("gate:engine-off", "El motor está desactivado en este modo.")
        name = tool_name[len(opts.context_tool_prefix) :]
        if name in ENGINE_READ_TOOLS:
            return None
        if not state.read_only and state.phase == "register" and name in ENGINE_WRITE_TOOLS:
            return None
        return _deny("gate:vault-phase", f'Operación del vault no autorizada en fase "{state.phase}": {name}.')

    # The engine refused this turn's workspace as a confidential (NDA) project: its files stay closed, even if
    # something else marked the context as loaded (a resumed handoff, a note of another project chosen in the chat).
    if state.confidential_lock is not None:
        return _deny(
            "gate:confidential",
            f'{CONFIDENTIAL_MARK} Acceso denegado a "{tool_name}": el workspace es de un proyecto confidencial (NDA) y '
            "esta sesión no está en modo confidencial; no se lee ni se cambia ningún archivo suyo. Responde sin leer "
            "archivos: el proyecto se abre en una sesión confidencial de MicroHarness con un modelo local.",
        )

    # The rules the harness enforces are never editable by the agent it constrains, in any phase.
    targets = extract_target_paths(tool_name, args)
    mutating = _is_mutating(tool_name)
    if mutating and targets and any(_in_tool_dirs(t, workspace) for t in targets):
        return _deny("gate:tool-dirs", "Escritura denegada en un directorio de herramientas excluido de la evidencia.")
    if state.read_only and mutating:
        return _deny("gate:read-only", "La consulta es de solo lectura.")
    # Installing or changing dependencies and toolchains requires a human change of the profile.
    if mutating and targets and any(_MANIFEST.search(t) for t in targets):
        return _deny("gate:manifest", "Manifiesto, lockfile o versión de herramienta protegido: requiere revisión humana.")
    # Reading them stays allowed: the agent may need to see the rules it must follow.
    protected_hit = (
        next((t for t in targets or [] if is_in_scope(t, list(opts.protected_files), workspace)), None)
        if mutating
        else None
    )
    if protected_hit:
        return _deny(
            "gate:protected",
            f'"{protected_hit}" está protegido: el perfil técnico y los requisitos vigentes sólo los modifica una persona '
            "(los cambios de requisitos se proponen en `openspec/changes/`).",
        )
    if mutating and opts.write_protected:
        product_hit = next((t for t in targets or [] if is_in_scope(t, list(opts.write_protected), workspace)), None)
        if product_hit:
            return _deny(
                "gate:protected",
                f'"{product_hit}" está protegido en este turno: ninguna herramienta del agente puede modificarlo '
                "(puedes leerlo).",
            )

    # Once the context is loaded, reading is free in every phase: the plan's scope bounds what the change touches,
    # not what the agent may look at. Reads stay inside `read_roots` (the workspace by default).
    if not mutating and tool_name in READ_TOOLS and state.context_loaded:
        rec = _record(args)
        blank = next(
            (k for k in PATH_ARGS[tool_name] if isinstance(rec.get(k), str) and not rec[k].strip()),
            None,
        )
        if blank and tool_name not in SEARCH_TOOLS:
            return _deny("gate:path", f'"{blank}" vacío no es válido: indica la ruta del archivo.')
        roots = list(opts.read_roots)
        assert targets is not None
        if not targets:
            if roots == ["./"]:
                return None
            return _deny(
                "gate:read-roots",
                f'"{tool_name}" sin ruta explícita recorrería todo el espacio de trabajo. Indica una ruta dentro de: '
                f"{', '.join(roots)}",
            )
        outside = [t for t in targets if not is_in_scope(t, roots, workspace)]
        if outside:
            return _deny(
                "gate:read-roots",
                f"Lectura fuera del alcance autorizado ({', '.join(outside)}). Permitido: {', '.join(roots)}",
            )
        return None
    if not state.context_loaded:
        return _deny(
            "gate:context",
            f'Acceso denegado a "{tool_name}": primero debes consultar el motor de conocimiento '
            f"(`{opts.context_tool_prefix}get_context`).",
        )
    if state.phase in ("understand", "plan"):
        return _deny(
            "gate:phase",
            f'Acceso denegado a "{tool_name}" en fase "{state.phase}": primero aprueba el alcance llamando a '
            "`submit_plan`.",
        )
    if state.phase == "verify" and mutating:
        return _deny("gate:verify", "Espera a que terminen las comprobaciones antes de editar.")
    # File tools stay inside the approved scope.
    if targets is None:
        return _deny(
            "gate:tool",
            f'Herramienta fuera de alcance: "{tool_name}". Usa las herramientas de archivos o run_verification.',
        )
    if not targets:
        return _deny(
            "gate:scope",
            f'"{tool_name}" sin ruta explícita recorrería todo el espacio de trabajo. Indica una ruta dentro del '
            f"alcance: {', '.join(state.scope_files)}",
        )
    outside = [t for t in targets if not is_in_scope(t, state.scope_files, workspace)]
    if mutating and not outside:
        for target in targets:
            try:
                info = os.lstat(os.path.join(workspace, target))
            except FileNotFoundError:
                continue
            except OSError:
                return _deny("gate:scope", "No se pudo verificar la ruta de escritura.")
            if info.st_nlink > 1 and not Path(os.path.join(workspace, target)).is_dir():
                return _deny("gate:hardlink", "No se puede editar un archivo con varios enlaces físicos.")
    if outside:
        return _deny(
            "gate:scope",
            f"Archivo(s) fuera de alcance aprobado ({', '.join(outside)}). Archivos permitidos: "
            f"{', '.join(state.scope_files)}",
        )
    return None


# --------------------------------------------------------------------------- exploration notes and repeated reads


@dataclass
class ExplorationState:
    phase: str = ""
    # Reads since the current phase began (or since the last edit in EXECUTE).
    reads: int = 0
    # Whether an edit tool ran in the current EXECUTE phase.
    edited: bool = False
    # Read calls (name + arguments) since the last call that could change the workspace, with how often each ran.
    seen: dict[str, int] = field(default_factory=dict)


def _read_key(tool_name: str, args: Any) -> str:
    rec = dict(_record(args))
    if tool_name in SEARCH_TOOLS and isinstance(rec.get("path"), str) and not rec["path"].strip():
        rec.pop("path")  # a blank search path is the same call as no path
    return f"{tool_name}:{json.dumps(rec, sort_keys=True, ensure_ascii=False, separators=(',', ':'))}"


REPEATED_READ_MESSAGE = (
    "Llamada repetida: ya la hiciste y nada ha cambiado desde entonces; su resultado está más arriba. "
    "Si ya no lo ves (contexto compactado), cambia la llamada (otra ruta o rango). Si no, avanza con lo que sabes."
)


def repeat_denial(
    state: ExplorationState, phase: str, tool_name: str, args: Any, max_identical_reads: int
) -> Optional[str]:
    """Denial for a read that already ran ``max_identical_reads`` times with nothing changed since, or None."""
    if max_identical_reads <= 0 or state.phase != phase or tool_name not in READ_TOOLS:
        return None
    if state.seen.get(_read_key(tool_name, args), 0) < max_identical_reads:
        return None
    return REPEATED_READ_MESSAGE


def exploration_note(
    state: ExplorationState, phase: str, read_only: bool, tool_name: str, args: Any, every: int
) -> Optional[str]:
    """Exploration reminder for a tool call that just ran, or None.

    Two signals: an identical read repeated since the last call that could change the workspace, and every
    ``every`` reads in PLAN (to submit the plan/answer) or in EXECUTE after editing (to run verification).
    """
    if state.phase != phase:
        state.phase = phase
        state.reads = 0
        state.edited = False
        state.seen.clear()
    if tool_name not in READ_TOOLS:
        state.seen.clear()  # anything else may have changed what a read returns
        state.reads = 0
        if phase == "execute" and tool_name in EDIT_TOOLS:
            state.edited = True
        return None
    notes: list[str] = []
    key = _read_key(tool_name, args)
    if key in state.seen:
        notes.append(
            "Ya hiciste exactamente esta llamada y nada ha cambiado desde entonces: su resultado está más arriba. "
            "No la repitas; avanza con lo que ya sabes. Si ya terminaste los cambios, llama ya a `run_verification`."
            if phase == "execute" and state.edited and not read_only
            else "Ya hiciste exactamente esta llamada y nada ha cambiado desde entonces: su resultado está más arriba. "
            "No la repitas; avanza con lo que ya sabes."
        )
    state.seen[key] = state.seen.get(key, 0) + 1
    if phase == "plan":
        state.reads += 1
        if every > 0 and state.reads % every == 0:
            notes.append(
                f"Llevas {state.reads} lecturas. Si ya tienes los datos, responde ya."
                if read_only
                else f"Llevas {state.reads} lecturas sin presentar el plan. Si ya sabes qué archivos hay que cambiar "
                "(incluidos los que usan el símbolo, tests incluidos), llama ya a `submit_plan`."
            )
    elif phase == "execute" and state.edited and not read_only:
        state.reads += 1
        if every > 0 and state.reads % every == 0:
            notes.append(
                f"Llevas {state.reads} lecturas tras editar sin verificar. Si ya terminaste los cambios, llama ya a "
                "`run_verification`."
            )
    return " ".join(notes) if notes else None


def loaded_note_ids(text: str) -> Optional[list[str]]:
    """Note ids of a Context Kernel loading tool's JSON result, or None when it is not a package.

    A text error or non-package output does not grant plan citations.
    """
    try:
        data = json.loads(text)
    except (TypeError, ValueError):
        return None
    if isinstance(data, list):
        records = data
    elif isinstance(data, dict):
        items = data.get("items")
        records = items if isinstance(items, list) else [data.get("metadata") or data]
    else:
        return None
    ids: list[str] = []
    for item in records:
        if not isinstance(item, dict):
            continue
        nid = item.get("note_id") or item.get("id")
        if isinstance(nid, str) and not nid.startswith("hierarchy:"):
            ids.append(nid)
    return ids
