"""KAG/CAG context of the strict mode: the turn's initial context, deduplication and engine arguments.

Port of ``kag-context/src/index.ts`` and ``chat-projects.ts`` (pure parts; the turn flow lives in ``service.py``):

- At a turn's first step the harness runs ``get_context`` itself with the user's own words and injects the package as
  compact text (a weak model wrote poor queries and repeated them).
- Every later ``get_context`` result in the same turn drops the notes already delivered, listing their ids instead.
- Every Context Kernel call carries the agent's ``workspace`` (multi-project engine) and, for the fan-out tools, the
  projects chosen for the chat: both are the user's choice, never the model's.
"""
from __future__ import annotations

import json
import re
from typing import Any, Optional

from micro_harness.strict.chat_selections import chat_selection_file, selection_for_session
from micro_harness.strict.request_kind import MAX_QUERY_CHARS

# Engine tools whose project comes from `workspace` in multi-project mode (spec/mcp_contract.md).
PROJECT_TOOLS: tuple[str, ...] = (
    "get_context",
    "search",
    "read_note",
    "neighbors",
    "explain",
    "remember",
    "mark_stale",
    "reindex",
    "hub_sync_session",
    "hub_record_turn",
)
# Engine tools that consult the projects chosen in the chat (`projects`) and merge their results.
FANOUT_TOOLS: tuple[str, ...] = ("get_context", "search")

CHAT_PROJECTS_FILENAME = "chat-projects.json"
# The engine's marker for a workspace outside every project (`engine/.../projects.py`, `SIN_PROYECTO`).
NO_PROJECT_MARK = "[sin-proyecto]"
CONFIDENTIAL_MARK = "[confidencial]"


def chat_projects_file(env: Optional[dict[str, str]] = None) -> str:
    return chat_selection_file(CHAT_PROJECTS_FILENAME, "CK_CHAT_PROJECTS_FILE", env)


def projects_for_session(file: str, session_id: Optional[str]) -> list[str]:
    """The projects the user chose for ``session_id``, or [] (the workspace's project)."""
    return selection_for_session(file, session_id)


def with_project_args(
    args: Any, workspace: str, projects: list[str], fanout: bool = False
) -> Optional[dict[str, Any]]:
    """The call's arguments with the agent's ``workspace`` and, for fan-out tools, the chat's ``projects``.

    None when nothing changes (or the arguments are not an object, which the tool rejects by itself). A different
    value is replaced, and ``projects`` the chat didn't choose are dropped.
    """
    if not isinstance(args, dict):
        return None
    nxt: dict[str, Any] = {**args, "workspace": workspace}
    if fanout and projects:
        nxt["projects"] = list(projects)
    else:
        nxt.pop("projects", None)
    same = args.get("workspace") == workspace and args.get("projects") == nxt.get("projects")
    return None if same else nxt


def _item_key(item: dict[str, Any]) -> str:
    return f"{item.get('note_id') or ''}#{item.get('section') or ''}"


def dedupe_package(text: str, seen: set[str]) -> Optional[str]:
    """Drop from a ``get_context`` JSON result the items already delivered in this turn and record the new ones.

    Returns the rewritten text, or None when nothing changes (or the text is not a package).
    """
    try:
        pkg = json.loads(text)
    except (TypeError, ValueError):
        return None
    if not isinstance(pkg, dict) or not isinstance(pkg.get("items"), list):
        return None
    fresh: list[Any] = []
    repeated: list[str] = []
    for item in pkg["items"]:
        if not isinstance(item, dict):
            fresh.append(item)
            continue
        key = _item_key(item)
        if key in seen:
            repeated.append(f"{item.get('note_id')} ({item['section']})" if item.get("section") else str(item.get("note_id")))
        else:
            seen.add(key)
            fresh.append(item)
    if not repeated:
        return None
    return json.dumps(
        {
            **pkg,
            "items": fresh,
            "ya_en_contexto": repeated,
            "nota": "Estas notas ya se entregaron en este turno: búscalas arriba.",
        },
        ensure_ascii=False,
        indent=2,
    )


def format_initial_context(query: str, text: str, read_only: bool = False) -> Optional[str]:
    """The initial package as compact text: one heading per item, with its governance flags."""
    try:
        pkg = json.loads(text)
    except (TypeError, ValueError):
        return None
    items = pkg.get("items") if isinstance(pkg, dict) else None
    if not items:
        return None
    body: list[str] = []
    for item in items:
        if not isinstance(item, dict):
            continue
        flags = ", ".join(str(f) for f in (item.get("provenance"), item.get("status"), item.get("warning")) if f)
        source_path = re.sub(r"^repo:[^:]+:", "", item["source"]) if item.get("source") else ""
        origin = f"\nFuente: {source_path}" if source_path else ""
        where = f" — {item['section']}" if item.get("section") else ""
        body.append(
            f"### {item.get('note_id')}: {item.get('title') or ''}{where} [{flags}]{origin}\n"
            f"{str(item.get('content') or '').strip()}"
        )
    guidance = (
        "Consulta de solo lectura: si estas notas bastan, responde directamente respetando exactamente el formato "
        "pedido por el usuario (si pide JSON, usa directamente los valores escalares o cadenas indicados sin "
        "envolverlos en objetos; la ruta del fichero está en `Fuente:`). Si te falta un dato, abre el archivo "
        "indicado en `Fuente:` o búscalo con read/grep/glob (no hace falta `submit_plan`)."
        if read_only
        else "Usa estas notas: aprueba el alcance con `submit_plan` citando sus ids (los ficheros salen de las notas). "
        "Puedes leer y buscar en el repositorio antes de presentarlo: si el cambio afecta a un símbolo usado en otros "
        "archivos (renombrar, cambiar su firma), búscalo con grep en todo el repositorio, tests incluidos, e incluye "
        "en `scope_files` todos los archivos que lo usan. Llama a `get_context` sólo si falta algo concreto, con una "
        "consulta distinta."
    )
    return "\n".join(
        [
            f"[Contexto inicial del motor] El harness ya consultó el motor con tu petición "
            f"(«{query[:MAX_QUERY_CHARS]}»). Estás en PLANIFICAR.",
            guidance,
            "",
            *body,
        ]
    )


def no_project_reason(text: str) -> str:
    at = text.find(NO_PROJECT_MARK)
    return (text[at + len(NO_PROJECT_MARK) :] if at >= 0 else text).strip()


def unmarked(text: str, mark: str) -> str:
    return " ".join(part.strip() for part in text.split(mark) if part.strip())


def _package_field(package_text: str, key: str) -> Optional[str]:
    try:
        pkg = json.loads(package_text)
    except (TypeError, ValueError):
        return None
    value = pkg.get(key) if isinstance(pkg, dict) else None
    return value if isinstance(value, str) else None


def no_project_of(package_text: str) -> Optional[str]:
    """The ``sin_proyecto`` notice of a package read from the chat's projects while the workspace is no project."""
    value = _package_field(package_text, "sin_proyecto")
    return no_project_reason(value) if value is not None else None


def confidential_omitted_of(package_text: str) -> Optional[str]:
    """The ``confidencial`` notice of a package whose chosen projects included some this process may not open."""
    value = _package_field(package_text, "confidencial")
    return unmarked(value, CONFIDENTIAL_MARK) if value is not None else None


def confidential_notice(reason: str) -> str:
    """What the agent is told when the engine refused a confidential project: a query that reads nothing."""
    return (
        f"[Proyecto confidencial] {reason} No leas archivos del workspace ni intentes cargar su contexto: responde sólo "
        "que este proyecto se abre en una sesión confidencial de MicroHarness, con un modelo local."
    )


def engine_refused_notice(reason: str) -> str:
    """What a confidential session is told when the engine refused the workspace's (normal) project."""
    return (
        f"[Motor sin este proyecto] {reason} Este turno es una consulta sin contexto del motor: responde con lo que "
        "puedas leer en el workspace, no edites archivos y dile al usuario lo que indica el motor para consultarlo."
    )


def no_project_change_notice(reason: str) -> str:
    """What the agent is told when the user asked for a change in a workspace that is no project (reduced cycle)."""
    return (
        f"[Sin proyecto de Context Kernel] {reason} Este turno es un cambio sin el contexto ni las comprobaciones de un "
        "proyecto: presenta el plan con `submit_plan` (sin citas de notas; `scope_files` con los ficheros exactos que "
        "vas a tocar), edita sólo esos ficheros, llama a `run_verification` (sin comprobaciones, el cambio queda "
        "pendiente de revisión humana) y cierra con `complete_registration` (note_ids: []). Al terminar, dile al "
        "usuario qué cambiaste, que no se ha comprobado automáticamente y que, si va a seguir trabajando en esta "
        "carpeta, la dé de alta con «Nuevo proyecto» en la sección «Context Kernel» para tener contexto y "
        "comprobaciones."
    )


def server_context_notice(project: str) -> str:
    """What the agent is told when OmniLLm's router adds the project's context to the turn (the team's single context)."""
    return (
        f"[Contexto del proyecto {project}] Lo añade el servidor (el router de OmniLLm) al principio de la petición del "
        "usuario, con la etiqueta <contexto-del-proyecto>: es el mismo para todo el equipo. Úsalo y cita sus notas en el "
        "plan como harías con el del motor; si necesitas más, consulta el motor con sus herramientas."
    )


def no_project_notice(reason: str, unavailable: bool) -> str:
    """What the agent is told when its workspace is no project: a query, and what the user can do about it."""
    if unavailable:
        return (
            f"[Sin proyecto de Context Kernel] {reason} Este turno es una consulta sin contexto del motor: responde con "
            "lo que puedas leer en el workspace y, si hace falta el conocimiento de un proyecto, dile al usuario que lo "
            "elija en el selector «Context Kernel» del chat."
        )
    return (
        f"[Sin proyecto de Context Kernel] {reason} Este turno es una consulta sobre los proyectos elegidos en el "
        "chat: no edites archivos; para cambiar código abre el chat en el repositorio de un proyecto."
    )


def _mode_label(kind: str) -> str:
    return "consulta (solo lectura)" if kind == "question" else "cambio (ciclo completo)"


def turn_mode_text(kind: str, kind_reason: str = "") -> str:
    """The turn's kind alone, injected instead of the snapshot when the strict mode runs without the engine."""
    return f"[Modo del turno] modo={_mode_label(kind)}: {kind_reason}"


def snapshot_text(
    phase: str,
    scope_files: list[str],
    citations: list[str],
    default_budget: int,
    kind: Optional[str] = None,
    kind_reason: str = "",
) -> str:
    """The «[KAG/CAG Snapshot]» line injected at every turn's first step."""
    parts = ["[KAG/CAG Snapshot]"]
    if kind:
        parts.append(f"modo={_mode_label(kind)}: {kind_reason}")
    parts += [
        f"phase={phase}",
        f"scope={','.join(scope_files) or 'none'}",
        f"recommended_token_budget={default_budget}",
        "pinned_core_resource=vault://pinned",
        f"citations={','.join(citations) or 'none'}",
    ]
    return " | ".join(parts)
