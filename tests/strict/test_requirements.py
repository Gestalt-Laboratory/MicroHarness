"""Port of Context Kernel's harness/tests/requirements.test.ts (the pure functions of requirements.ts and
chat-selections.ts). Tests that need dsh/Cordis (StrictPhaseService, context-gate, opencode-bridge, audit-recorder)
are ported elsewhere."""

from __future__ import annotations

import json
import os
import re
from dataclasses import dataclass
from pathlib import Path

import pytest

from micro_harness.strict.chat_selections import (
    chat_selection_file,
    chat_specs_file,
    read_chat_selections,
    selection_for_session,
)
from micro_harness.strict.requirements import (
    CapabilityMeta,
    LoadedRequirements,
    PlanRequirementsCheck,
    PlanRequirementsError,
    RequirementScenario,
    format_coverage,
    load_requirements,
    parse_spec,
    protected_requirement_paths,
    read_requirements_text,
    requirement_coverage,
    select_capabilities,
    selection_record,
    slugify,
    specs_digest,
    summarize_requirements,
    turn_requirements_text,
    validate_plan_requirements,
)

try:
    from micro_harness.strict.verification import CheckResult as _CheckResult  # type: ignore[attr-defined]

    def check(name: str, passed: bool) -> object:
        return _CheckResult(
            name=name, command=name, passed=passed, exit_code=0 if passed else 1,
            timed_out=False, duration_ms=0, output_tail="",
        )
except ImportError:  # verification.py is written by someone else; requirement_coverage only reads name/passed

    @dataclass
    class _LocalCheck:
        name: str
        passed: bool

    def check(name: str, passed: bool) -> object:
        return _LocalCheck(name, passed)


# The same text as hub/tests/test_requirements.py and the TS suite: ids and fingerprint must match theirs.
AUTH_SPEC = """# Autenticación

## Purpose
Acceso de usuarios.

## Requirements

### Requirement: Inicio de sesión con SSO
El sistema DEBE permitir iniciar sesión con el SSO.

#### Scenario: Usuario válido
- **WHEN** un usuario activo se autentica
- **THEN** obtiene una sesión
- **CHECK** `unit-tests`, e2e

#### Scenario: Usuario bloqueado
- **WHEN** el usuario está bloqueado
- **THEN** se rechaza el acceso

```markdown
### Requirement: Esto es un ejemplo dentro de un bloque
```

### Requisito: Caducidad de la sesión
La sesión DEBE caducar a las 8 horas.

#### Escenario: Sesión antigua
- **CUANDO** han pasado 8 horas
- **ENTONCES** se pide de nuevo el acceso
- **COMPROBACIÓN** unit-tests
"""
AUTH_DIGEST = "8bab38920fa87b79a5cd4001cb1e10647a488df4c3ff9889989e58319f9afb98"


def write_bytes_text(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(text.encode("utf-8"))  # exact bytes: no newline translation


def workspace_with(root: Path, specs: dict[str, str]) -> Path:
    root.mkdir(parents=True, exist_ok=True)
    for cap, text in specs.items():
        write_bytes_text(root / "openspec" / "specs" / cap / "spec.md", text)
    return root


def test_parse_spec_ids_scenarios_aliases_and_fences() -> None:
    parsed = parse_spec("autenticacion", AUTH_SPEC)
    assert parsed.errors == []
    assert [r.id for r in parsed.requirements] == [
        "autenticacion/inicio-de-sesion-con-sso",
        "autenticacion/caducidad-de-la-sesion",
    ]
    assert parsed.requirements[0].scenarios == [
        RequirementScenario("Usuario válido", ["unit-tests", "e2e"]),
        RequirementScenario("Usuario bloqueado", []),
    ]
    assert parsed.requirements[1].scenarios == [RequirementScenario("Sesión antigua", ["unit-tests"])]
    assert parsed.requirements[0].text.startswith("### Requirement: Inicio de sesión con SSO")
    assert "Caducidad" not in parsed.requirements[0].text
    assert slugify("Ñandú: Límite (P95) < 200 ms") == "nandu-limite-p95-200-ms"


def test_parse_spec_without_scenarios_or_duplicated_is_invalid() -> None:
    parsed = parse_spec("x", "### Requirement: A\ntexto\n\n### Requirement: B\n#### Scenario: s\n\n### Requirement: b\n#### Scenario: t\n")
    assert len(parsed.errors) == 2
    assert "x/a: el requisito no tiene ningún escenario" in parsed.errors[0]
    assert "duplicado «x/b»" in parsed.errors[1]


def test_parse_spec_scenario_outside_a_requirement_and_backticks() -> None:
    parsed = parse_spec("c", "#### Scenario: suelto\n### Requirement: R\n#### Scenario: s\n- **CHECK**: `a`, ``b``,  , c`\n")
    assert parsed.errors == ["c: el escenario «suelto» no está dentro de un requisito"]
    # Like the TS: one backtick stripped at each end, empty names dropped.
    assert parsed.requirements[0].scenarios[0].checks == ["a", "`b`", "c"]


def test_load_requirements_absent_ok_digest_invalid(tmp_path: Path) -> None:
    empty = tmp_path / "empty"
    empty.mkdir()
    ok = workspace_with(tmp_path / "ok", {"autenticacion": AUTH_SPEC})
    crlf = workspace_with(tmp_path / "crlf", {"autenticacion": AUTH_SPEC.replace("\n", "\r\n")})
    bad = workspace_with(tmp_path / "bad", {"autenticacion": AUTH_SPEC, "Mal Nombre": "### Requirement: x\n#### Scenario: y\n"})
    assert load_requirements(empty).kind == "absent"
    loaded = load_requirements(ok)
    assert loaded.kind == "ok"
    assert len(loaded.requirements) == 2
    assert loaded.digest == AUTH_DIGEST
    assert specs_digest(ok / "openspec" / "specs") == specs_digest(crlf / "openspec" / "specs")
    # The TS harness and the hub compute the same fingerprint (AUTH_DIGEST in both suites).
    assert specs_digest(ok / "openspec" / "specs") == AUTH_DIGEST
    assert "`autenticacion/inicio-de-sesion-con-sso`: Inicio de sesión con SSO (2 escenarios)" in summarize_requirements(loaded)
    assert re.search(
        r"id: autenticacion/caducidad-de-la-sesion -->\n### Requisito: Caducidad",
        read_requirements_text(loaded, ["autenticacion/caducidad-de-la-sesion"]),
    )
    assert "Capacidades: autenticacion" in read_requirements_text(loaded, [], "otra")
    invalid = load_requirements(bad)
    assert invalid.kind == "invalid"
    assert "no son válidas" in summarize_requirements(invalid)
    assert any("capacidad «Mal Nombre»: el nombre debe cumplir" in e for e in invalid.errors)


def test_load_requirements_absolute_dir_and_folder_without_spec(tmp_path: Path) -> None:
    ws = workspace_with(tmp_path / "ws", {"autenticacion": AUTH_SPEC})
    (ws / "openspec" / "specs" / "a-medias").mkdir()
    loaded = load_requirements(tmp_path / "otro", str(ws / "openspec"))
    assert loaded.kind == "ok" and loaded.dir == os.path.normpath(str(ws / "openspec"))
    assert load_requirements(ws).digest == AUTH_DIGEST


def test_texts_for_absent_specs(tmp_path: Path) -> None:
    absent = load_requirements(tmp_path)
    assert summarize_requirements(absent) == ""
    assert read_requirements_text(absent) == "Este repositorio no tiene requisitos (`openspec/specs`)."
    assert turn_requirements_text(absent, None) == ""
    assert select_capabilities(absent, ["x"]) is None
    assert requirement_coverage(absent, ["x"], [check("x", True)]) == []


def test_protected_requirement_paths(tmp_path: Path) -> None:
    ws = workspace_with(tmp_path / "ws", {"autenticacion": AUTH_SPEC})
    assert protected_requirement_paths(load_requirements(ws), ws) == ["openspec/specs/", "openspec/changes/archive/"]
    nested = load_requirements(ws, os.path.join("docs", "req"))
    assert protected_requirement_paths(nested, ws) == ["docs/req/specs/", "docs/req/changes/archive/"]
    assert protected_requirement_paths(LoadedRequirements("absent", str(ws)), ws) == ["./specs/", "./changes/archive/"]


def test_validate_plan_requirements(tmp_path: Path) -> None:
    ws = workspace_with(tmp_path / "ws", {"autenticacion": AUTH_SPEC})
    loaded = load_requirements(ws)
    assert validate_plan_requirements(LoadedRequirements("absent", str(ws)), [], None) == PlanRequirementsCheck([], [], [])
    missing = validate_plan_requirements(loaded, [], None)
    assert isinstance(missing, PlanRequirementsError) and missing.rule == "plan:requirements"
    assert "autenticacion/inicio-de-sesion-con-sso" in missing.error
    assert isinstance(validate_plan_requirements(loaded, ["ninguno"], "  "), PlanRequirementsError)
    assert validate_plan_requirements(loaded, ["ninguno"], "Sólo cambia un comentario") == PlanRequirementsCheck([], [], [])
    assert isinstance(validate_plan_requirements(loaded, ["ninguno", "autenticacion/caducidad-de-la-sesion"], "x"), PlanRequirementsError)
    unknown = validate_plan_requirements(loaded, ["autenticacion/otra"], None)
    assert isinstance(unknown, PlanRequirementsError) and "desconocidos: autenticacion/otra" in unknown.error
    assert validate_plan_requirements(loaded, [" autenticacion/caducidad-de-la-sesion "], None) == PlanRequirementsCheck(
        ["autenticacion/caducidad-de-la-sesion"], [], []
    )
    invalid = validate_plan_requirements(LoadedRequirements("invalid", str(ws), errors=["roto"]), ["x"], None)
    assert isinstance(invalid, PlanRequirementsError) and invalid.rule == "plan:requirements-invalid"
    assert invalid.error.endswith("no son válidas: roto. Debe corregirlas una persona; no las edites tú.")


def test_requirement_coverage_and_format(tmp_path: Path) -> None:
    ws = workspace_with(tmp_path / "ws", {"autenticacion": AUTH_SPEC})
    loaded = load_requirements(ws)
    coverage = requirement_coverage(
        loaded,
        ["autenticacion/inicio-de-sesion-con-sso", "autenticacion/caducidad-de-la-sesion"],
        [check("unit-tests", True)],
    )
    assert [c.status for c in coverage] == ["comprobado", "sin-comprobacion", "comprobado"]
    assert coverage[0].unknown_checks == ["e2e"]
    assert coverage[1].unknown_checks is None
    failed = requirement_coverage(loaded, ["autenticacion/caducidad-de-la-sesion"], [check("unit-tests", False)])
    assert failed[0].status == "fallido"
    text = format_coverage(coverage)
    assert "3 escenarios, 1 pendientes de revisión humana" in text
    assert "check no configurado: e2e" in text
    assert text.splitlines()[1] == "- autenticacion/inicio-de-sesion-con-sso · Usuario válido: comprobado [unit-tests] (check no configurado: e2e)"
    assert format_coverage([], "Sólo documentación") == "Requisitos: ninguno afectado (Sólo documentación)."
    assert format_coverage([]) == ""


# --- Capabilities: paths, groups, cross-cutting ones, and the chat's selection ---------------------------------


def spec(name: str, check_name: str = "unit-tests") -> str:
    return f"### Requirement: {name}\nDEBE cumplirse.\n\n#### Scenario: Caso\n- **WHEN** a\n- **THEN** b\n- **CHECK** {check_name}\n"


CAPABILITIES = """schema: context-kernel/capabilities@1
capabilities:
  backend: {description: API y servicios de pedidos, paths: [backend/]}
  controles: {group: frontend, paths: [frontend/src/controls/]}
  tipografia: {group: frontend, description: Fuentes y tamaños de letra, paths: [frontend/src/styles/]}
  seguridad: {always: true}
"""


def capability_workspace(root: Path, capabilities: str = CAPABILITIES) -> Path:
    ws = workspace_with(root, {
        "backend": spec("Pedidos idempotentes"),
        "controles": spec("Botones accesibles"),
        "tipografia": spec("Escala tipográfica"),
        "seguridad": spec("Sin secretos en el código"),
    })
    write_bytes_text(ws / "openspec" / "specs" / "capabilities.yml", capabilities)
    return ws


def test_capabilities_yml_metadata_fingerprint_and_invalid_entries(tmp_path: Path) -> None:
    ws = capability_workspace(tmp_path / "ws")
    bad = capability_workspace(
        tmp_path / "bad",
        "schema: context-kernel/capabilities@1\ncapabilities:\n  pagos: {}\n  backend: {group: controles, extra: 1, always: si}\n",
    )
    loaded = load_requirements(ws)
    assert loaded.kind == "ok"
    assert loaded.capabilities["controles"] == CapabilityMeta(group="frontend", paths=["frontend/src/controls/"])
    before = specs_digest(ws / "openspec" / "specs")
    write_bytes_text(ws / "openspec" / "specs" / "capabilities.yml", CAPABILITIES.replace("always: true", "always: false"))
    assert specs_digest(ws / "openspec" / "specs") != before
    invalid = load_requirements(bad)
    assert invalid.kind == "invalid"
    errors = " | ".join(invalid.errors)
    assert "pagos: no hay requisitos" in errors
    assert "no puede llamarse como una capacidad" in errors
    assert "always debe ser true o false" in errors
    assert "campos desconocidos extra" in errors
    assert "`controles` (1 requisito; grupo frontend; código: `frontend/src/controls/`)" in summarize_requirements(load_requirements(ws))


def test_capabilities_yml_bad_schema_and_types(tmp_path: Path) -> None:
    wrong = capability_workspace(tmp_path / "wrong", "schema: otro\ncapabilities: {}\n")
    assert load_requirements(wrong).errors == [
        "capabilities.yml: debe tener `schema: context-kernel/capabilities@1` y un mapa `capabilities`"
    ]
    broken = capability_workspace(tmp_path / "broken", "schema: [\n")
    assert load_requirements(broken).errors[0].startswith("capabilities.yml: YAML no válido (")
    types = capability_workspace(
        tmp_path / "types",
        "schema: context-kernel/capabilities@1\ncapabilities:\n  backend: [x]\n"
        "  controles: {description: 3, paths: ['  '], group: Mal}\n  seguridad:\n",
    )
    loaded = load_requirements(types)
    assert loaded.errors == [
        "capabilities.yml: backend: debe ser un mapa",
        "capabilities.yml: controles: description debe ser texto",
        "capabilities.yml: controles: paths debe ser una lista de rutas",
        "capabilities.yml: controles: group debe cumplir ^[a-z0-9][a-z0-9._-]{0,80}$",
    ]


def test_select_capabilities_manual_auto_and_turn_text(tmp_path: Path) -> None:
    ws = capability_workspace(tmp_path / "ws")
    loaded = load_requirements(ws)
    manual = select_capabilities(loaded, ["frontend", "nada"])
    assert manual is not None and manual.mode == "manual"
    assert manual.active == {"controles": ["manual"], "tipografia": ["manual"], "seguridad": ["siempre"]}
    assert manual.unknown == ["nada"]
    auto = select_capabilities(loaded, [], "Cambia el tamaño de letra de los títulos")
    assert auto is not None and auto.mode == "auto"
    assert sorted(auto.active) == ["backend", "controles", "seguridad", "tipografia"]
    assert auto.relevant == ["tipografia"]
    turn = turn_requirements_text(loaded, auto)
    assert re.search(r"Modo automático.*transversales: seguridad.*Relevantes para la petición: tipografia", turn)
    assert "tipografia/escala-tipografica" in turn
    assert "backend/pedidos" not in turn
    manual_turn = turn_requirements_text(loaded, manual)
    assert re.search(r"Modo manual.*\(controles, tipografia\) y las transversales \(seguridad\)", manual_turn)
    assert "No existen y se ignoran: nada" in manual_turn
    assert "backend" not in read_requirements_text(loaded, [], None, manual)
    assert "Pedidos idempotentes" in read_requirements_text(loaded, [], "backend", manual)  # reading is free
    plain = load_requirements(workspace_with(tmp_path / "plain", {"x": spec("Uno")}))
    assert turn_requirements_text(plain, select_capabilities(load_requirements(ws), [])) == ""
    nothing = select_capabilities(loaded, [], "xyz")
    assert nothing is not None
    assert "Ninguna destaca por la petición: elige con `read_requirements`." in turn_requirements_text(loaded, nothing)


def test_the_plan_paths_make_capabilities_mandatory(tmp_path: Path) -> None:
    ws = capability_workspace(tmp_path / "ws")
    loaded = load_requirements(ws)
    manual = select_capabilities(loaded, ["backend"])
    outside = validate_plan_requirements(loaded, ["tipografia/escala-tipografica"], None, selection=manual, scope_files=["backend/api.py"])
    assert isinstance(outside, PlanRequirementsError) and outside.rule == "plan:requirements-scope"
    uncovered = validate_plan_requirements(
        loaded, ["backend/pedidos-idempotentes"], None, selection=manual,
        scope_files=["backend/api.py", "frontend/src/controls/Button.tsx"],
    )
    assert isinstance(uncovered, PlanRequirementsError) and uncovered.rule == "plan:requirements-paths"
    assert "capacidades controles" in uncovered.error
    widened = validate_plan_requirements(
        loaded, ["backend/pedidos-idempotentes", "controles/botones-accesibles"], None, selection=manual,
        scope_files=["./backend/", "frontend/src/controls/Button.tsx"],
    )
    assert widened == PlanRequirementsCheck(
        ["backend/pedidos-idempotentes", "controles/botones-accesibles"], ["backend", "controles"], ["controles"]
    )
    justified = validate_plan_requirements(
        loaded, ["backend/pedidos-idempotentes"], "Sólo renombra un import del control", selection=manual,
        scope_files=["backend/api.py", "frontend/src/controls/Button.tsx"],
    )
    assert isinstance(justified, PlanRequirementsCheck) and justified.added[0] == "controles"
    auto = select_capabilities(loaded, [])
    assert isinstance(
        validate_plan_requirements(loaded, ["seguridad/sin-secretos-en-el-codigo"], None, selection=auto, scope_files=["docs/README.md"]),
        PlanRequirementsCheck,
    )
    record = selection_record(manual, ["backend", "controles"], ["controles"])
    assert record is not None
    assert record.active == {"backend": ["manual", "rutas"], "seguridad": ["siempre"], "controles": ["rutas"]}
    assert record.required == ["backend", "controles"] and record.added == ["controles"]
    assert selection_record(None) is None


def test_summary_without_capabilities_lists_requirements_and_caps_them(tmp_path: Path) -> None:
    text = "".join(spec(f"Requisito {i}") for i in range(65))
    loaded = load_requirements(workspace_with(tmp_path / "ws", {"muchos": text}))
    summary = summarize_requirements(loaded)
    assert "- `muchos/requisito-0`: Requisito 0 (1 escenario)" in summary
    assert summary.endswith("- … y 5 más (`read_requirements` con `capability`).")


# --- chat-specs.json (chat-selections.ts) ---------------------------------------------------------------------


def test_chat_specs_file_location(tmp_path: Path) -> None:
    assert chat_specs_file({"CK_HUB_DB_PATH": os.path.join("x", "hub.db")}) == os.path.join("x", "chat-specs.json")
    assert chat_specs_file({"CK_CHAT_SPECS_FILE": " /a/b.json ", "CK_HUB_DB_PATH": "x/hub.db"}) == "/a/b.json"
    assert chat_specs_file({}) == os.path.join(str(Path.home()), ".context-kernel", "chat-specs.json")
    assert chat_selection_file("chat-projects.json", "CK_CHAT_PROJECTS_FILE", {"CK_HUB_DB_PATH": "  "}).endswith(
        os.path.join(".context-kernel", "chat-projects.json")
    )


def test_chat_selections_reading(tmp_path: Path) -> None:
    file = tmp_path / "chat-specs.json"
    assert read_chat_selections(file) == {}
    file.write_text(json.dumps({"version": 1, "sessions": {
        "ses-1": ["backend", " ", 3], "ses-2": "no", "__proto__": ["x"],
    }}), encoding="utf-8")
    assert read_chat_selections(file) == {"ses-1": ["backend"], "__proto__": ["x"]}
    assert selection_for_session(file, "ses-1") == ["backend"]
    assert selection_for_session(file, "constructor") == []
    assert selection_for_session(file, "__proto__") == ["x"]
    assert selection_for_session(file, None) == []
    file.write_text(json.dumps({"version": 1, "sessions": {"ses-1": ["frontend", "seguridad"]}}), encoding="utf-8")
    assert selection_for_session(file, "ses-1") == ["frontend", "seguridad"]  # size changed: read again
    file.write_text("{roto", encoding="utf-8")
    assert read_chat_selections(file) == {}


@pytest.mark.parametrize("content", ["null", "[]", "{\"sessions\": 3}"])
def test_chat_selections_odd_json(tmp_path: Path, content: str) -> None:
    file = tmp_path / "chat-specs.json"
    file.write_text(content, encoding="utf-8")
    assert read_chat_selections(file) == {}
