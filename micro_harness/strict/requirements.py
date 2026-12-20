"""Project requirements (`openspec/specs/<capability>/spec.md`): what the project demands.

Port of Context Kernel's `harness/packages/phase-machine/src/requirements.ts`. The strict plan must cite the
requirements it covers, VERIFY maps their scenarios to the checks that ran, and the audit records which version of
them governed the turn. Read-only: approving changes is the hub's job.

Ids, parsing and the fingerprint (`specs_digest`) must be identical to the TypeScript harness and to the hub's
`context_kernel_hub.requirements` (the three test suites share a fixture digest).
"""

from __future__ import annotations

import hashlib
import os
import re
import unicodedata
from collections.abc import Iterable, Sequence
from dataclasses import dataclass, field
from typing import Any, Literal, Protocol

import yaml

DEFAULT_REQUIREMENTS_DIR = "openspec"
#: Value of `requirements` for a change that affects no requirement (with `requirements_justification`).
NO_REQUIREMENT = "ninguno"

NAME_RE_SOURCE = r"^[a-z0-9][a-z0-9._-]{0,80}$"
_NAME_RE = re.compile(r"[a-z0-9][a-z0-9._-]{0,80}")
REQUIREMENT_RE = re.compile(r"^###\s+(?:Requirement|Requisito):\s*(.+?)\s*$")
SCENARIO_RE = re.compile(r"^####\s+(?:Scenario|Escenario):\s*(.+?)\s*$")
HEADING_RE = re.compile(r"^#{1,2}\s")
CHECK_RE = re.compile(r"^\s*[-*]\s+\*\*(?:CHECK|COMPROBACIÓN|COMPROBACION)\*\*:?\s*(.+?)\s*$")
FENCE_RE = re.compile(r"^\s*(```|~~~)")
CAPABILITIES_FILE = "capabilities.yml"
CAPABILITIES_SCHEMA = "context-kernel/capabilities@1"
MAX_INDEXED = 60

LoadedKind = Literal["absent", "invalid", "ok"]
CapabilityReason = Literal["todas", "manual", "siempre", "rutas", "peticion"]
SelectionMode = Literal["auto", "manual"]
ScenarioStatus = Literal["comprobado", "fallido", "sin-comprobacion"]


def _valid_name(value: str) -> bool:
    # fullmatch: Python's `$` would also accept a trailing newline, JavaScript's does not.
    return _NAME_RE.fullmatch(value) is not None


@dataclass
class RequirementScenario:
    name: str
    checks: list[str] = field(default_factory=list)


@dataclass
class Requirement:
    #: `<capability>/<slug of the name>`.
    id: str
    capability: str
    name: str
    #: Full Markdown block, heading included.
    text: str
    scenarios: list[RequirementScenario] = field(default_factory=list)


@dataclass
class CapabilityMeta:
    """Metadata of a capability (`specs/capabilities.yml`): the code it governs, its group, whether it always applies."""

    description: str | None = None
    paths: list[str] | None = None
    group: str | None = None
    always: bool | None = None


@dataclass
class LoadedRequirements:
    """`kind='absent'` (only `dir`), `'invalid'` (`errors`, `digest`) or `'ok'` (`requirements`, `digest`,
    `capabilities` — from `specs/capabilities.yml`, empty without it)."""

    kind: LoadedKind
    dir: str
    errors: list[str] = field(default_factory=list)
    digest: str = ""
    requirements: list[Requirement] = field(default_factory=list)
    capabilities: dict[str, CapabilityMeta] = field(default_factory=dict)


@dataclass
class ParsedSpec:
    requirements: list[Requirement]
    errors: list[str]


@dataclass
class CapabilitySelection:
    #: `manual`: the user chose capabilities in the chat; `auto`: nothing chosen, every capability governs.
    mode: SelectionMode
    #: Capabilities that govern the turn, with why.
    active: dict[str, list[CapabilityReason]]
    #: Auto mode: capabilities that look relevant to the user's request (shown first, never restricting).
    relevant: list[str]
    #: Chosen names that are neither a capability nor a group.
    unknown: list[str]


@dataclass
class PlanRequirementsCheck:
    ids: list[str]
    #: Capabilities the plan's paths made mandatory.
    required: list[str]
    #: Manual mode: capabilities not chosen in the chat that the plan's paths added.
    added: list[str]


@dataclass
class PlanRequirementsError:
    error: str
    rule: str


@dataclass
class ScenarioCoverage:
    requirement: str
    scenario: str
    status: ScenarioStatus
    checks: list[str]
    #: Linked checks that are not configured (the scenario stays pending human review).
    unknown_checks: list[str] | None = None


@dataclass
class SelectionRecord:
    mode: SelectionMode
    active: dict[str, list[CapabilityReason]]
    relevant: list[str]
    required: list[str]
    added: list[str]


class CheckOutcome(Protocol):
    """What `requirement_coverage` reads from a check result (`verification.CheckResult`)."""

    @property
    def name(self) -> str: ...

    @property
    def passed(self) -> bool: ...


def _strip_marks(text: str) -> str:
    return "".join(c for c in unicodedata.normalize("NFKD", text) if not unicodedata.category(c).startswith("M"))


def slugify(name: str) -> str:
    """Lowercase, accents stripped, anything but letters and digits as single dashes."""
    return re.sub(r"[^a-z0-9]+", "-", _strip_marks(name).lower()).strip("-")


def _lines(text: str) -> list[str]:
    return re.sub(r"\r\n?", "\n", text).split("\n")


def parse_spec(capability: str, text: str) -> ParsedSpec:
    """Parse one capability's spec. Headings inside code fences do not count."""
    requirements: list[Requirement] = []
    errors: list[str] = []
    lines = _lines(text)
    current: dict[str, Any] | None = None
    fence: str | None = None

    def close(end: int) -> None:
        nonlocal current
        if current is None:
            return
        slug = slugify(current["name"])
        rid = f"{capability}/{slug}"
        if not slug:
            errors.append(f"{capability}: el requisito «{current['name']}» no tiene un nombre utilizable como id")
        elif any(r.id == rid for r in requirements):
            errors.append(f"{capability}: requisito duplicado «{rid}»")
        if not current["scenarios"]:
            errors.append(f"{rid}: el requisito no tiene ningún escenario")
        block = "\n".join(lines[current["start"]:end]).rstrip()
        requirements.append(Requirement(rid, capability, current["name"], block, current["scenarios"]))
        current = None

    for i, line in enumerate(lines):
        fence_match = FENCE_RE.match(line)
        if fence_match:
            if fence is None:
                fence = fence_match.group(1)
            elif fence == fence_match.group(1):
                fence = None
            continue
        if fence is not None:
            continue
        req = REQUIREMENT_RE.match(line)
        if req:
            close(i)
            current = {"name": req.group(1), "start": i, "scenarios": []}
            continue
        scenario = SCENARIO_RE.match(line)
        if scenario:
            if current is not None:
                current["scenarios"].append(RequirementScenario(scenario.group(1), []))
            else:
                errors.append(f"{capability}: el escenario «{scenario.group(1)}» no está dentro de un requisito")
            continue
        if HEADING_RE.match(line):
            close(i)
            continue
        check = CHECK_RE.match(line)
        if check and current is not None and current["scenarios"]:
            names = (re.sub(r"^`|`$", "", c.strip()) for c in check.group(1).split(","))
            current["scenarios"][-1].checks.extend(n for n in names if n)
    close(len(lines))
    return ParsedSpec(requirements, errors)


def _markdown_files(directory: str, prefix: str = "") -> list[str]:
    try:
        entries = list(os.scandir(directory))
    except OSError:
        return []
    files: list[str] = []
    for entry in entries:
        rel = prefix + entry.name
        if entry.is_dir(follow_symlinks=False):
            files.extend(_markdown_files(os.path.join(directory, entry.name), f"{rel}/"))
        elif entry.is_file(follow_symlinks=False) and (entry.name.lower().endswith(".md") or rel == CAPABILITIES_FILE):
            files.append(rel)
    return files


def _sha256(data: str) -> str:
    return hashlib.sha256(data.encode("utf-8")).hexdigest()


def specs_digest(specs_dir: str | os.PathLike[str]) -> str:
    """Fingerprint of `specs/` (its `*.md` and `capabilities.yml`): the same in the TS harness and the hub."""
    root = os.fspath(specs_dir)
    parts: list[str] = []
    for rel in sorted(_markdown_files(root)):
        with open(os.path.join(root, rel), "rb") as handle:
            content = re.sub(r"\r\n?", "\n", handle.read().decode("utf-8", errors="replace"))
        parts.append(f"{rel}\n{_sha256(content)}\n")
    return _sha256("".join(parts))


def load_requirements(workspace: str | os.PathLike[str], dir: str = DEFAULT_REQUIREMENTS_DIR) -> LoadedRequirements:  # noqa: A002
    root = os.path.normpath(dir if os.path.isabs(dir) else os.path.join(os.fspath(workspace), dir))
    specs_dir = os.path.join(root, "specs")
    if not os.path.isdir(specs_dir):
        return LoadedRequirements("absent", root)
    requirements: list[Requirement] = []
    errors: list[str] = []
    try:
        entries = sorted(os.scandir(specs_dir), key=lambda e: e.name)
    except OSError:
        return LoadedRequirements("absent", root)
    for entry in entries:
        if not entry.is_dir(follow_symlinks=False):
            continue
        try:
            with open(os.path.join(specs_dir, entry.name, "spec.md"), "rb") as handle:
                text = handle.read().decode("utf-8", errors="replace")
        except OSError:
            continue  # a capability folder without spec.md (being written) declares nothing
        if not _valid_name(entry.name):
            errors.append(f"capacidad «{entry.name}»: el nombre debe cumplir {NAME_RE_SOURCE}")
            continue
        parsed = parse_spec(entry.name, text)
        requirements.extend(parsed.requirements)
        errors.extend(parsed.errors)
    capabilities = _load_capabilities(specs_dir, {r.capability for r in requirements}, errors)
    digest = specs_digest(specs_dir)
    if not requirements and not errors:
        return LoadedRequirements("absent", root)
    if errors:
        return LoadedRequirements("invalid", root, errors=errors, digest=digest)
    return LoadedRequirements("ok", root, digest=digest, requirements=requirements, capabilities=capabilities)


def _load_capabilities(specs_dir: str, known: set[str], errors: list[str]) -> dict[str, CapabilityMeta]:
    """Read and validate `specs/capabilities.yml`; problems go to `errors` (they make the specs invalid)."""
    try:
        with open(os.path.join(specs_dir, CAPABILITIES_FILE), "rb") as handle:
            text = handle.read().decode("utf-8", errors="replace")
    except OSError:
        return {}
    try:
        data = yaml.safe_load(text)
    except yaml.YAMLError as exc:
        errors.append(f"{CAPABILITIES_FILE}: YAML no válido ({str(exc).splitlines()[0] if str(exc) else ''})")
        return {}
    if not isinstance(data, dict) or data.get("schema") != CAPABILITIES_SCHEMA or not isinstance(data.get("capabilities"), dict):
        errors.append(f"{CAPABILITIES_FILE}: debe tener `schema: {CAPABILITIES_SCHEMA}` y un mapa `capabilities`")
        return {}
    result: dict[str, CapabilityMeta] = {}
    for raw_name, raw in data["capabilities"].items():
        name = str(raw_name)
        where = f"{CAPABILITIES_FILE}: {name}"
        if name not in known:
            errors.append(f"{where}: no hay requisitos de esa capacidad en specs/")
            continue
        meta = {} if raw is None else raw
        if not isinstance(meta, dict):
            errors.append(f"{where}: debe ser un mapa")
            continue
        entry = CapabilityMeta()
        if "description" in meta:
            if not isinstance(meta["description"], str):
                errors.append(f"{where}: description debe ser texto")
            else:
                entry.description = meta["description"]
        if "paths" in meta:
            paths = meta["paths"]
            if not isinstance(paths, list) or not all(isinstance(p, str) and p.strip() != "" for p in paths):
                errors.append(f"{where}: paths debe ser una lista de rutas")
            else:
                entry.paths = [p.strip() for p in paths]
        if "group" in meta:
            group = meta["group"]
            if not isinstance(group, str) or not _valid_name(group):
                errors.append(f"{where}: group debe cumplir {NAME_RE_SOURCE}")
            elif group in known:
                errors.append(f"{where}: el grupo «{group}» no puede llamarse como una capacidad")
            else:
                entry.group = group
        if "always" in meta:
            if not isinstance(meta["always"], bool):
                errors.append(f"{where}: always debe ser true o false")
            else:
                entry.always = meta["always"]
        extra = [str(k) for k in meta if k not in ("description", "paths", "group", "always")]
        if extra:
            errors.append(f"{where}: campos desconocidos {', '.join(extra)}")
        result[name] = entry
    return result


# --- Selection: which capabilities govern a turn ------------------------------------------------------


def capability_names(loaded: LoadedRequirements) -> list[str]:
    return list(dict.fromkeys(r.capability for r in loaded.requirements))


def capability_groups(loaded: LoadedRequirements) -> dict[str, list[str]]:
    """Groups of `capabilities.yml` with their capabilities."""
    groups: dict[str, list[str]] = {}
    for name, meta in loaded.capabilities.items():
        if meta.group:
            groups.setdefault(meta.group, []).append(name)
    return groups


def _plain(text: str) -> str:
    return _strip_marks(text).lower()


def _words(text: str) -> set[str]:
    return {w for w in re.split(r"[^a-z0-9]+", _plain(text)) if len(w) >= 4}


def relevant_capabilities(loaded: LoadedRequirements, request_text: str) -> list[str]:
    """Capabilities whose name, description, group or requirements share words with the request, best first."""
    asked = _words(request_text)
    if not asked:
        return []
    scored: list[tuple[str, int]] = []
    for cap in capability_names(loaded):
        meta = loaded.capabilities.get(cap) or CapabilityMeta()
        strong = _words(f"{re.sub(r'[-_.]', ' ', cap)} {meta.group or ''} {meta.description or ''}")
        weak = _words(" ".join(r.name for r in loaded.requirements if r.capability == cap))
        score = sum(3 if w in strong else 1 if w in weak else 0 for w in asked)
        if score > 0:
            scored.append((cap, score))
    return [cap for cap, _ in sorted(scored, key=lambda item: (-item[1], item[0]))]


def select_capabilities(
    loaded: LoadedRequirements, chosen: Sequence[str], request_text: str = ""
) -> CapabilitySelection | None:
    """The capabilities that govern a turn, from the chat's choice (capabilities or groups) and the user's request."""
    if loaded.kind != "ok":
        return None
    names = capability_names(loaded)
    groups = capability_groups(loaded)
    active: dict[str, list[CapabilityReason]] = {}

    def add(cap: str, reason: CapabilityReason) -> None:
        reasons = active.setdefault(cap, [])
        if reason not in reasons:
            reasons.append(reason)

    unknown: list[str] = []
    picked = list(dict.fromkeys(c.strip() for c in chosen if c.strip()))
    for name in picked:
        if name in names:
            add(name, "manual")
        elif groups.get(name):
            for cap in groups[name]:
                add(cap, "manual")
        else:
            unknown.append(name)
    mode: SelectionMode = "manual" if active else "auto"
    for cap in names:
        meta = loaded.capabilities.get(cap)
        if meta is not None and meta.always:
            add(cap, "siempre")
    if mode == "auto":
        for cap in names:
            add(cap, "todas")
    relevant = relevant_capabilities(loaded, request_text) if mode == "auto" else []
    return CapabilitySelection(mode, active, relevant, unknown)


def _norm_rel(path: str) -> str:
    return re.sub(r"^/+", "", re.sub(r"^(\./)+", "", path.replace("\\", "/")))


def _overlaps(a: str, b: str) -> bool:
    """Whether two repository paths overlap: one is the other or lies inside it (a directory ends in `/`)."""
    x = _norm_rel(a)
    y = _norm_rel(b)
    xs = re.sub(r"/+$", "", x)
    ys = re.sub(r"/+$", "", y)
    return xs == ys or x.startswith(f"{ys}/") or y.startswith(f"{xs}/") or ys == "" or xs == ""


def capabilities_for_paths(loaded: LoadedRequirements, scope_files: Sequence[str]) -> list[str]:
    """Capabilities whose `paths` overlap the plan's `scope_files` (both relative to the repository root)."""
    if loaded.kind != "ok":
        return []
    return [
        cap for cap, meta in loaded.capabilities.items()
        if any(_overlaps(file, path) for path in (meta.paths or []) for file in scope_files)
    ]


def protected_requirement_paths(loaded: LoadedRequirements, workspace: str | os.PathLike[str]) -> list[str]:
    """Paths the agent's file tools may never write: the approved requirements and the approval records."""
    try:
        rel = os.path.relpath(loaded.dir, os.fspath(workspace))
    except ValueError:  # another drive on Windows: Node's relative() gives the absolute path
        rel = loaded.dir
    rel = rel.replace("\\", "/") or "."
    return [f"{rel}/specs/", f"{rel}/changes/archive/"]


def validate_plan_requirements(
    loaded: LoadedRequirements,
    cited: Sequence[str],
    justification: str | None,
    *,
    selection: CapabilitySelection | None = None,
    scope_files: Sequence[str] | None = None,
) -> PlanRequirementsCheck | PlanRequirementsError:
    """Check the plan's `requirements` against the loaded specs and the turn's capabilities.

    Returns the normalized ids or an error for the agent. With specs in force a plan must cite at least one
    requirement, or `ninguno` with a justification; each capability whose `paths` the plan touches needs one of its
    requirements cited or the justification; in manual mode a requirement of a capability that doesn't govern the
    turn is refused.
    """
    ids = list(dict.fromkeys(i.strip() for i in cited if i.strip()))
    if loaded.kind == "absent":
        return PlanRequirementsCheck([i for i in ids if i != NO_REQUIREMENT], [], [])
    if loaded.kind == "invalid":
        return PlanRequirementsError(
            rule="plan:requirements-invalid",
            error=f"Las especificaciones de requisitos (`{loaded.dir}/specs`) no son válidas: {'; '.join(loaded.errors[:5])}. Debe corregirlas una persona; no las edites tú.",
        )
    required = capabilities_for_paths(loaded, scope_files or [])
    governing = dict.fromkeys(list(selection.active) if selection is not None and selection.mode == "manual" else capability_names(loaded))
    added = [cap for cap in required if cap not in governing]
    for cap in added:
        governing[cap] = None
    known = {r.id: r for r in loaded.requirements if r.capability in governing}

    def sample() -> str:
        return ", ".join(list(known)[:15])

    explained = bool(justification and justification.strip())
    if not ids:
        return PlanRequirementsError(
            rule="plan:requirements",
            error=f"Plan rechazado: indica en `requirements` los requisitos que cubre el cambio (ids de `read_requirements`), o `[\"{NO_REQUIREMENT}\"]` con `requirements_justification` si no afecta a ninguno. Requisitos: {sample()}.",
        )
    if NO_REQUIREMENT in ids:
        if len(ids) > 1:
            return PlanRequirementsError(rule="plan:requirements", error=f"`{NO_REQUIREMENT}` no se combina con otros requisitos.")
        if not explained:
            return PlanRequirementsError(
                rule="plan:requirements",
                error=f"Con `requirements: [\"{NO_REQUIREMENT}\"]` explica en `requirements_justification` por qué el cambio no afecta a ningún requisito.",
            )
        accepted: list[str] = []
    else:
        all_ids = {r.id for r in loaded.requirements}
        outside = [i for i in ids if i not in known and i in all_ids]
        if outside:
            return PlanRequirementsError(
                rule="plan:requirements-scope",
                error=f"Requisitos de capacidades que no rigen en este chat: {', '.join(outside)}. Rigen: {', '.join(governing)}.",
            )
        unknown = [i for i in ids if i not in known]
        if unknown:
            return PlanRequirementsError(
                rule="plan:requirements",
                error=f"Requisitos desconocidos: {', '.join(unknown)}. Usa los ids de `read_requirements`: {sample()}.",
            )
        accepted = ids
    uncovered = [cap for cap in required if not any(known[i].capability == cap for i in accepted if i in known)]
    if uncovered and not explained:
        return PlanRequirementsError(
            rule="plan:requirements-paths",
            error=f"Los archivos del plan son de las capacidades {', '.join(uncovered)}: cita los requisitos suyos que cubre el cambio (`read_requirements` con `capability`) o explica en `requirements_justification` por qué no le afectan.",
        )
    return PlanRequirementsCheck(accepted, required, added)


def requirement_coverage(
    loaded: LoadedRequirements, ids: Sequence[str], results: Iterable[CheckOutcome]
) -> list[ScenarioCoverage]:
    """Map each scenario of the cited requirements to the checks that ran. Unchecked scenarios never block."""
    if loaded.kind != "ok":
        return []
    ran = {r.name: r.passed for r in results}
    by_id: dict[str, Requirement] = {}
    for r in loaded.requirements:
        by_id.setdefault(r.id, r)
    coverage: list[ScenarioCoverage] = []
    for rid in ids:
        req = by_id.get(rid)
        if req is None:
            continue
        for scenario in req.scenarios:
            known = [c for c in scenario.checks if c in ran]
            unknown = [c for c in scenario.checks if c not in ran]
            status: ScenarioStatus = (
                "sin-comprobacion" if not known else "comprobado" if all(ran[c] for c in known) else "fallido"
            )
            coverage.append(ScenarioCoverage(rid, scenario.name, status, known, unknown or None))
    return coverage


STATUS_LABEL: dict[ScenarioStatus, str] = {
    "comprobado": "comprobado",
    "fallido": "FALLIDO",
    "sin-comprobacion": "sin comprobación automática (revisión humana)",
}


def format_coverage(coverage: Sequence[ScenarioCoverage], justification: str | None = None) -> str:
    if not coverage:
        return f"Requisitos: ninguno afectado ({justification})." if justification else ""
    lines = []
    for c in coverage:
        via = f" [{', '.join(c.checks)}]" if c.checks else ""
        unknown = f" (check no configurado: {', '.join(c.unknown_checks)})" if c.unknown_checks else ""
        lines.append(f"- {c.requirement} · {c.scenario}: {STATUS_LABEL[c.status]}{via}{unknown}")
    pending = sum(1 for c in coverage if c.status == "sin-comprobacion")
    pending_text = f", {pending} pendientes de revisión humana" if pending else ""
    return "\n".join([f"Cobertura de requisitos ({len(coverage)} escenarios{pending_text}):", *lines])


def _requirement_line(r: Requirement) -> str:
    count = len(r.scenarios)
    return f"- `{r.id}`: {r.name} ({count} escenario{'' if count == 1 else 's'})"


def _capability_line(loaded: LoadedRequirements, cap: str) -> str:
    meta = loaded.capabilities.get(cap) or CapabilityMeta()
    count = sum(1 for r in loaded.requirements if r.capability == cap)
    extra = [
        part for part in (
            f"grupo {meta.group}" if meta.group else "",
            "rige siempre" if meta.always else "",
            f"código: {', '.join(f'`{p}`' for p in meta.paths)}" if meta.paths else "",
        ) if part
    ]
    description = f": {meta.description}" if meta.description else ""
    extra_text = f"; {'; '.join(extra)}" if extra else ""
    return f"- `{cap}`{description} ({count} requisito{'' if count == 1 else 's'}{extra_text})"


def summarize_requirements(loaded: LoadedRequirements) -> str:
    """Prompt section: the requirements in force and the rule to cite them.

    Static during a task (the provider's prefix cache survives): with `capabilities.yml` it lists capabilities, and
    the turn's own selection comes in «[Requisitos del turno]» (`turn_requirements_text`).
    """
    if loaded.kind == "absent":
        return ""
    if loaded.kind == "invalid":
        return f"## Requisitos del proyecto\nLas especificaciones de `{loaded.dir}/specs` no son válidas ({'; '.join(loaded.errors[:3])}). Los planes de cambio se rechazarán hasta que una persona las corrija; no las edites tú."
    rule = f"Todo cambio debe ajustarse a ellos. En `submit_plan` indica en `requirements` los ids que cubre el cambio (o `[\"{NO_REQUIREMENT}\"]` con `requirements_justification`); lee su texto y sus escenarios con `read_requirements`. No puedes modificar las specs vigentes: un cambio de requisitos se propone en `openspec/changes/<cambio>/` y lo aprueba una persona."
    if loaded.capabilities:
        return "\n".join([
            "## Requisitos del proyecto (`openspec/specs`, vigentes)",
            rule,
            "Cada turno indica en «[Requisitos del turno]» qué capacidades rigen. Si los archivos del plan son del código de una capacidad, el plan debe citar requisitos suyos.",
            "Capacidades:",
            *(_capability_line(loaded, cap) for cap in capability_names(loaded)),
        ])
    shown = loaded.requirements[:MAX_INDEXED]
    more = len(loaded.requirements) - len(shown)
    return "\n".join([
        "## Requisitos del proyecto (`openspec/specs`, vigentes)",
        rule,
        *(_requirement_line(r) for r in shown),
        *([f"- … y {more} más (`read_requirements` con `capability`)."] if more > 0 else []),
    ])


def turn_requirements_text(loaded: LoadedRequirements, selection: CapabilitySelection | None) -> str:
    """The turn's «[Requisitos del turno]» message, or '' when there is nothing to say beyond the system prompt.

    '' without capabilities metadata and no choice in the chat. Lists the governing capabilities, why, and their
    requirements: in auto mode those of the relevant and cross-cutting capabilities.
    """
    if loaded.kind != "ok" or selection is None:
        return ""
    has_meta = bool(loaded.capabilities)
    if not has_meta and selection.mode == "auto":
        return ""
    lines = ["[Requisitos del turno]"]
    always = [c for c, r in selection.active.items() if "siempre" in r]
    if selection.mode == "manual":
        chosen = [c for c, r in selection.active.items() if "manual" in r]
        always_text = f" y las transversales ({', '.join(always)})" if always else ""
        lines.append(f"Modo manual: rigen las capacidades elegidas en el chat ({', '.join(chosen)}){always_text}. Sólo puedes citar requisitos suyos; si el plan toca código de otra capacidad, también la tendrás que cumplir.")
        listed = list(selection.active)
    else:
        relevant = [c for c in selection.relevant if c not in always]
        always_text = f"; transversales: {', '.join(always)}" if always else ""
        relevant_text = (
            f"Relevantes para la petición: {', '.join(relevant)}." if relevant
            else "Ninguna destaca por la petición: elige con `read_requirements`."
        )
        lines.append(f"Modo automático: rigen todas las capacidades{always_text}. {relevant_text} Al presentar el plan, las capacidades cuyo código toque serán obligatorias.")
        listed = list(dict.fromkeys([*relevant, *always]))
    if selection.unknown:
        lines.append(f"(No existen y se ignoran: {', '.join(selection.unknown)}.)")
    reqs = [r for r in loaded.requirements if r.capability in listed]
    shown = reqs[:MAX_INDEXED]
    if shown:
        lines.extend(["Requisitos:", *(_requirement_line(r) for r in shown)])
    if len(reqs) > len(shown):
        lines.append(f"- … y {len(reqs) - len(shown)} más (`read_requirements` con `capability`).")
    return "\n".join(lines)


def selection_record(
    selection: CapabilitySelection | None, required: Sequence[str] = (), added: Sequence[str] = ()
) -> SelectionRecord | None:
    """Audit view of a selection, with the capabilities the plan's paths added."""
    if selection is None:
        return None
    active: dict[str, list[CapabilityReason]] = {cap: list(reasons) for cap, reasons in selection.active.items()}
    for cap in required:
        reasons = active.setdefault(cap, [])
        if "rutas" not in reasons:
            reasons.append("rutas")
    return SelectionRecord(selection.mode, active, list(selection.relevant), list(required), list(added))


def read_requirements_text(
    loaded: LoadedRequirements,
    ids: Sequence[str] = (),
    capability: str | None = None,
    selection: CapabilitySelection | None = None,
) -> str:
    """Text returned by `read_requirements`: by default the capabilities that govern the turn."""
    if loaded.kind == "absent":
        return "Este repositorio no tiene requisitos (`openspec/specs`)."
    if loaded.kind == "invalid":
        return f"Las especificaciones no son válidas: {'; '.join(loaded.errors)}"
    selected = loaded.requirements
    if capability:
        selected = [r for r in selected if r.capability == capability]
    if ids:
        selected = [r for r in selected if r.id in ids]
    if not capability and not ids and selection is not None and selection.mode == "manual":
        selected = [r for r in selected if r.capability in selection.active]
    if not selected:
        return f"Ningún requisito coincide. Capacidades: {', '.join(capability_names(loaded))}."
    return "\n\n".join(f"<!-- id: {r.id} -->\n{r.text}" for r in selected)


__all__ = [
    "CAPABILITIES_FILE",
    "CAPABILITIES_SCHEMA",
    "DEFAULT_REQUIREMENTS_DIR",
    "MAX_INDEXED",
    "NAME_RE_SOURCE",
    "NO_REQUIREMENT",
    "CapabilityMeta",
    "CapabilityReason",
    "CapabilitySelection",
    "CheckOutcome",
    "LoadedRequirements",
    "ParsedSpec",
    "PlanRequirementsCheck",
    "PlanRequirementsError",
    "Requirement",
    "RequirementScenario",
    "ScenarioCoverage",
    "ScenarioStatus",
    "SelectionRecord",
    "capabilities_for_paths",
    "capability_groups",
    "capability_names",
    "format_coverage",
    "load_requirements",
    "parse_spec",
    "protected_requirement_paths",
    "read_requirements_text",
    "relevant_capabilities",
    "requirement_coverage",
    "select_capabilities",
    "selection_record",
    "slugify",
    "specs_digest",
    "summarize_requirements",
    "turn_requirements_text",
    "validate_plan_requirements",
]
