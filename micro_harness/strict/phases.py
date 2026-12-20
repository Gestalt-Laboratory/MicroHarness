"""Strict workflow phase machine: understand -> plan -> execute -> verify -> register -> done.

Port of ``phase-machine/src/index.ts`` (Context Kernel's strict harness): the state of one agent's turn and its
pure transitions. The host-facing service that wires them into MicroHarness lives in ``service.py``.
"""
from __future__ import annotations

import os
import re
import unicodedata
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
    # Set (with the question) when the agent asked the person something it can't do the change without
    # (`ask_user`, only with `allow_ask_user`): the turn may end — with the question in its answer: the stop gate asks
    # for it once, then the host adds it —, and nothing that writes, plans, verifies or closes (a product's own tools
    # included) runs until the next turn brings the answer.
    awaiting_user: Optional[str] = None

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
    # A new plan after a closed cycle (DONE) starts the change over: what was verified and closed was the old plan.
    state.verified_passed = False
    state.registered_notes = []
    state.declined = None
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


# `ask_user` (with `allow_ask_user`): its own refusals and, once the agent asked, the denial of every tool that writes
# (`MUTATING_TOOLS`) or moves the cycle on (`AWAITING_PHASE_TOOLS`) for the rest of the turn.
ASK_USER_RULE = "strict:ask-user"
AWAITING_RULE = "strict:esperando"
AWAITING_PHASE_TOOLS: frozenset[str] = frozenset(
    {"submit_plan", "run_verification", "complete_registration", "start_change", "ask_user"}
)
AWAITING_DENIAL = (
    "[Harness] Has preguntado a la persona: termina el turno y espera su respuesta. Escríbele la pregunta en tu "
    "respuesta, en lenguaje llano, y no hagas nada más en este turno."
)


def ask_user_refusal(state: PhaseState, wrote: bool) -> Optional[tuple[str, str]]:
    """(rule, message) when this turn can't ask the person with ``ask_user``, or None when it can.

    Only a change turn (not a query) that hasn't asked yet, hasn't written anything in this turn (``wrote``), and
    whose cycle is neither stopped nor closed may ask: once something changed, the agent finishes the cycle and asks
    at the end, in its answer."""
    if state.awaiting_user is not None:
        return AWAITING_RULE, AWAITING_DENIAL
    if state.read_only:
        return ASK_USER_RULE, (
            "`ask_user` no hace falta en una consulta: escribe la pregunta a la persona en tu respuesta y termina el "
            "turno."
        )
    if state.stopped is not None:
        return ASK_USER_RULE, (
            "`ask_user` no está disponible: el ciclo está parado y ya puedes terminar el turno. Explícale a la persona, "
            "en llano, qué falla y pregúntale en tu respuesta lo que necesites."
        )
    if state.phase == "done":
        return ASK_USER_RULE, (
            "`ask_user` no está disponible: el ciclo ya está cerrado. Pregunta a la persona en tu respuesta y termina "
            "el turno."
        )
    if wrote:
        return ASK_USER_RULE, (
            "`ask_user` no está disponible: ya has cambiado ficheros en este turno. Termina el ciclo — verifica "
            "(`run_verification`) y cierra (`complete_registration`) — y pregunta a la persona al final, en tu "
            "respuesta."
        )
    return None


def ask_user(state: PhaseState, question: str) -> None:
    """The agent asked the person ``question``: the turn may end, and waits for the answer (``AWAITING_DENIAL``)."""
    state.awaiting_user = question


# What the stop gate says about `ask_user` while the turn offers it and may still ask.
ASK_USER_STEER = (
    "Si de verdad no puedes seguir sin saber algo de la persona, llama a `ask_user` con la pregunta y termina."
)


def _plain_words(text: str) -> str:
    """*text* as lowercase words separated by one space: no punctuation (``¿?«»``…), accents and digits kept."""
    return " ".join(re.sub(r"[\W_]+", " ", unicodedata.normalize("NFKC", text).casefold()).split())


def question_in_answer(question: str, answer: str) -> bool:
    """Whether the turn's answer puts the question it asked with ``ask_user`` to the person: its words, in order,
    whatever the punctuation, case or spacing. A question without words counts as asked (nothing to look for)."""
    wanted = _plain_words(question)
    return not wanted or f" {wanted} " in f" {_plain_words(answer)} "


# The phases in which a change turn that ends asking the person something in its answer, instead of calling `ask_user`,
# asked it (`implicit_question`): before verifying, where nothing has been checked or closed yet.
IMPLICIT_ASK_PHASES: frozenset[str] = frozenset({"understand", "plan", "execute"})
# What is no question to the person whatever `?` it holds: fenced or inline code, and URLs (their last character is
# no punctuation, so a question ending right after one keeps its `?`).
_NOT_PROSE = re.compile(
    r"```[\s\S]*?(?:```|\Z)|~~~[\s\S]*?(?:~~~|\Z)|`[^`\n]*`"
    r"|\b[a-zA-Z][a-zA-Z0-9+.-]{0,31}://[^\s)>\]»]*[^\s)>\]».,;:!?¿]"
)
# What ends a sentence (followed by what may close it and a space, the end of the paragraph or a line break).
_SENTENCE_END = ".!?…"
# What may close a sentence after its last mark: quotes, brackets, Markdown emphasis.
_QUESTION_CLOSERS = "»”’\"')]*_"
# List, quote and heading marks at the start of a line.
_LEADING_MARKS = re.compile(r"^(?:[-*+>#]+\s+)+")
# What, written after a question, still waits for the person's answer («Si no, dime.», «Dímelo y sigo.»): the words
# that ask her to answer or choose, accents and case folded. Forms that are also a third person («confirma», «elige»,
# «responde»: «la prueba confirma que…») are left out: a sentence that only tells something isn't waiting for her.
_REPLY_CUE = re.compile(
    r"\b(?:dime(?:lo)?|cuentame|avisame|indicame|confirmame(?:lo)?|contestame|respondeme|aclarame(?:lo)?|escribeme"
    r"|me (?:dices|diras|confirmas|avisas|indicas|cuentas|contestas|respondes|aclaras)"
    r"|(?:lo )?que (?:prefieras|elijas|decidas|digas|quieras)|como (?:prefieras|quieras|digas)"
    r"|cuando (?:puedas|quieras)|si (?:lo )?(?:prefieres|quieres|ves bien)|si te (?:parece|va bien|encaja)"
    r"|si estas de acuerdo|visto bueno|espero tu|a la espera|tu (?:respuesta|decision|eleccion|confirmacion)"
    r"|let me know|tell me|please confirm|your call|if you (?:prefer|want|agree|like)|otherwise)\b"
    r"|\b(?:si no|if not),"
)


def _folded(text: str) -> str:
    """*text* without accents, casefolded (``_REPLY_CUE`` reads it so)."""
    decomposed = unicodedata.normalize("NFKD", text)
    return "".join(ch for ch in decomposed if not unicodedata.combining(ch)).casefold()


def _sentences(para: str) -> list[tuple[int, int, bool]]:
    """*para*'s sentences with words, as ``(start, end, asks)``: each ends at a line break, or at ``.``, ``!``, ``?``
    or ``…`` followed (after what closes it: quotes, Markdown emphasis) by a space or the paragraph's end. *asks*:
    its end is a ``?``. What is inside parentheses is an aside, not where a sentence ends nor a question to the
    person («(…, ¿recuerdas el Excel de marzo?)»)."""
    found: list[tuple[int, int, bool]] = []

    def add(start: int, end: int, asks: bool) -> None:
        if re.search(r"\w", para[start:end]):
            found.append((start, end, asks))

    start = depth = i = 0
    while i < len(para):
        ch = para[i]
        if ch == "\n":
            add(start, i, False)
            start, depth, i = i + 1, 0, i + 1
            continue
        if ch == "(":
            depth += 1
        elif ch == ")":
            depth = max(0, depth - 1)
        elif ch in _SENTENCE_END and depth == 0:
            end = i + 1
            while end < len(para) and para[end] in _QUESTION_CLOSERS:
                end += 1
            if end == len(para) or para[end].isspace():
                marks = i
                while marks > start and para[marks - 1] in "?!":
                    marks -= 1
                add(start, end, "?" in para[marks : i + 1])
                start = i = end
                continue
        i += 1
    add(start, len(para), False)
    return found


def _last_paragraph(text: str) -> Optional[tuple[int, int]]:
    """Where *text*'s last paragraph (a run of lines with something written) starts and ends, or None."""
    span: Optional[tuple[int, int]] = None
    start: Optional[int] = None
    offset = 0
    for line in text.split("\n"):
        if line.strip():
            start = offset if start is None else start
            span = (start, offset + len(line))
        else:
            start = None
        offset += len(line) + 1
    return span


def _bounded_question(text: str, limit: int) -> str:
    """*text*'s last words that fit in *limit* characters (whole words, so its end, with the `?`, stays)."""
    if len(text) <= limit:
        return text
    kept: list[str] = []
    size = -1
    for word in reversed(text.split(" ")):
        if kept and size + 1 + len(word) > limit:
            break
        kept.append(word)
        size += 1 + len(word)
    return " ".join(reversed(kept))[-limit:]


def implicit_question(answer: str, limit: int = 1000) -> Optional[str]:
    """The question *answer* ends asking the person, or None. Its last paragraph, outside code, URLs and parentheses,
    ends in a question (a sentence whose end is ``?``, with what closes it: quotes, Markdown emphasis), or has one
    followed only by sentences that wait for her answer (``_REPLY_CUE``: «¿Te parece bien? Si no, dime.»). A question
    answered or followed by what the agent goes on to do is rhetorical, not one to the person: «¿El motivo? Las
    devoluciones no se restan. Lo corrijo ahora…».

    The question is that sentence with the questions right before it in the paragraph («¿Qué columnas? ¿Qué
    formato?»), on one line, without Markdown emphasis or list marks, and at most *limit* characters (its last words).
    It is always in *answer* as ``question_in_answer`` reads it, so the host never adds it to the answer again."""
    masked = _NOT_PROSE.sub(lambda m: re.sub(r"[^\n]", "x", m.group(0)), answer)
    last_paragraph = _last_paragraph(masked)
    if last_paragraph is None:
        return None
    para_start, para_end = last_paragraph
    para = masked[para_start:para_end]
    sentences = _sentences(para)
    asking = [k for k, (_, _, asks) in enumerate(sentences) if asks]
    if not asking:
        return None
    last = asking[-1]
    if not all(_REPLY_CUE.search(_folded(para[s:e])) for s, e, _ in sentences[last + 1 :]):
        return None
    first = last
    while first > 0 and sentences[first - 1][2]:
        first -= 1
    raw = answer[para_start + sentences[first][0] : para_start + sentences[last][1]]
    lines = [_LEADING_MARKS.sub("", line.strip()) for line in raw.splitlines()]
    cleaned = " ".join(re.sub(r"[*`]+", "", " ".join(lines)).split())
    for candidate in (cleaned, " ".join(raw.split())):
        question = _bounded_question(candidate, limit)
        if question and question_in_answer(question, answer):
            return question
    return None


# A last sentence that asks for the reply without a «?» («Cuéntame qué columnas usas.», «Dime cuál prefieres.»).
_REQUEST_START = re.compile(
    r"^(?:y |ahora |entonces |por favor,? )?(?:dime(?:lo)?|cuentame|indicame|confirmame(?:lo)?|contestame|respondeme"
    r"|aclarame(?:lo)?|explicame|avisame)\b"
)


def requested_reply(answer: str, limit: int = 1000) -> Optional[str]:
    """After ``ask_user``: the last sentence of *answer*'s last paragraph when it asks for the person's reply without
    a ``?`` («Cuéntame qué columnas usas…»), else None. Like ``implicit_question`` it is taken from the answer, so the
    host never adds it again. Only for a turn that already asked with ``ask_user``: alone it is no question."""
    masked = _NOT_PROSE.sub(lambda m: re.sub(r"[^\n]", "x", m.group(0)), answer)
    last_paragraph = _last_paragraph(masked)
    if last_paragraph is None:
        return None
    para_start, para_end = last_paragraph
    para = masked[para_start:para_end]
    sentences = _sentences(para)
    if not sentences:
        return None
    start, end, _ = sentences[-1]
    raw = answer[para_start + start : para_start + end]
    cleaned = " ".join(re.sub(r"[*`]+", "", _LEADING_MARKS.sub("", raw.strip())).split())
    if not _REQUEST_START.search(_folded(cleaned)):
        return None
    question = _bounded_question(cleaned, limit)
    return question if question and question_in_answer(question, answer) else None


def ask_user_reminder(question: str) -> str:
    """The stop gate's notice, once, when the answer that would end the turn after ``ask_user`` leaves the question
    out (empty, or about something else): the person only reads the answer."""
    return (
        "Tu respuesta no incluye la pregunta que le has hecho a la persona con `ask_user`, y ella sólo lee tu "
        f"respuesta. Escríbele ahora, en lenguaje llano, esta pregunta: «{question}». Después termina el turno sin "
        "hacer nada más."
    )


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


def stop_steer_message(
    state: PhaseState, used: int, max_steers: int, context_tool: str, ask_user: bool = False
) -> Optional[str]:
    """Message that keeps a turn open while the cycle is unfinished, or None to let it stop.

    Every phase before DONE counts: weak models closed change tasks in UNDERSTAND/PLAN without touching a file.
    After ``max_steers`` fruitless attempts the turn may stop, so a model that cannot comply does not loop forever;
    a cycle stopped after repeated identical failures (``state.stopped``) may stop at once, to explain them, and so
    may a turn that asked the person something (``state.awaiting_user``), to wait for the answer.

    ``ask_user``: the turn may ask the person now (``ask_user``: nothing written yet); the notice then says to call it
    when something only the person knows is missing, instead of asking in the answer (which the gate would not let end
    the turn), and, past the plan, to decline without undoing edits it hasn't made.
    """
    if (
        state.read_only
        or state.phase == "done"
        or state.stopped is not None
        or state.awaiting_user is not None
        or used >= max_steers
    ):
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
        missing = ASK_USER_STEER if ask_user else "Si de verdad falta información, pregúntaselo al usuario."
        return (
            f"{head} {nxt}. Después ejecuta el plan y completa: {close}. No afirmes cambios que no hayas hecho con una "
            f"herramienta. {missing} Si un requisito del proyecto impide el cambio pedido, ciérralo con "
            "`decline_change` citándolo, sin cambiar código."
        )
    if ask_user:
        # Past the plan but nothing written in this turn: no edit to undo, and it may still ask the person.
        return (
            f"{head} Debes completar {close}. {ASK_USER_STEER} Si un requisito del proyecto impide el cambio pedido, "
            "ciérralo con `decline_change` citándolo, sin cambiar código."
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
