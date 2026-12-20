"""Port of 'technical profile: absent, invalid and valid files; checks resolved from the repo root'
(Context Kernel harness/tests/harness.test.ts) plus validation edge cases."""

from __future__ import annotations

import os
import re
from pathlib import Path

from micro_harness.strict.standards import (
    DEFAULT_STANDARDS_FILE,
    load_standards,
    standards_checks,
    summarize_standards,
    validate_standards,
)
from micro_harness.strict.verification import VerificationCheck

VALID = "\n".join(
    [
        "schema: context-kernel/standards@1",
        "status: borrador",
        "components:",
        "  - id: api",
        "    path: services/api",
        '    language: { name: python, version: ">=3.12", runtime: { name: cpython, version: "3.12.7" } }',
        "    package_manager: uv",
        '    dependencies: { runtime: { httpx: ">=0.28" }, dev: { pytest: ">=8" } }',
        "    naming: { function: { style: snake_case }, class: { style: PascalCase } }",
        "    checks:",
        "      - { name: api-tests, command: uv, args: [run, pytest, -q], cwd: services/api }",
        "      - { name: api-lint, command: uv, args: [run, ruff, check, .], timeoutMs: 60000 }",
        "rules:",
        '  - { id: no-print, description: "No uses print(); usa logging." }',
        "",
    ]
)


def test_technical_profile_absent_invalid_valid(tmp_path: Path) -> None:
    repo = str(tmp_path)
    profile_file = tmp_path / DEFAULT_STANDARDS_FILE
    absent = load_standards(repo)
    assert absent.kind == "absent"
    assert absent.path == os.path.join(repo, "ck-standards.yml")
    assert re.search(r"no tiene `ck-standards.yml`", summarize_standards(absent))
    assert standards_checks(absent) == []

    profile_file.write_text("schema: otra-cosa\nstatus: vigente\ncomponents: []\n", encoding="utf-8")
    invalid = load_standards(repo)
    assert invalid.kind == "invalid"
    assert invalid.error == 'schema debe ser "context-kernel/standards@1"'
    assert re.search(r"no es válido", summarize_standards(invalid))
    profile_file.write_text("schema: [unclosed\n", encoding="utf-8")
    broken = load_standards(repo)
    assert broken.kind == "invalid"
    assert broken.error.startswith("YAML no válido: ")

    profile_file.write_text(VALID, encoding="utf-8")
    ok = load_standards(repo)
    assert ok.kind == "ok", ok.error
    checks = standards_checks(ok)
    assert [c.name for c in checks] == ["api-tests", "api-lint"]
    assert checks[0].cwd == os.path.join(repo, "services", "api")
    assert checks[1].cwd == os.path.join(repo, "services", "api")  # defaults to the component path
    assert checks[0] == VerificationCheck(
        name="api-tests", command="uv", args=["run", "pytest", "-q"], cwd=os.path.join(repo, "services", "api")
    )
    assert checks[1].timeout_ms == 60000

    summary = summarize_standards(ok)
    assert re.search(r"BORRADOR sin revisión humana", summary)
    assert re.search(
        r"python >=3\.12 en cpython 3\.12\.7 · gestor uv · nombres: function=snake_case, class=PascalCase", summary
    )
    assert re.search(r"dependencias permitidas: httpx; desarrollo: pytest", summary)
    assert re.search(r"Regla `no-print`", summary)
    assert re.search(r"Comprobaciones de VERIFICAR: api-tests, api-lint", summary)


def test_summary_exact_text_and_absolute_file(tmp_path: Path) -> None:
    other = tmp_path / "elsewhere.yml"
    other.write_text(VALID.replace("status: borrador", "status: vigente"), encoding="utf-8")
    loaded = load_standards("/ignored/workspace", str(other))
    assert loaded.kind == "ok"
    assert summarize_standards(loaded) == "\n".join(
        [
            "## Perfil técnico (`ck-standards.yml`, vigente)",
            "Cúmplelo en todo el código que escribas; el harness lo verifica y no puedes modificar este fichero.",
            "- **api** (`services/api/`): python >=3.12 en cpython 3.12.7 · gestor uv · nombres: function=snake_case, class=PascalCase",
            "  - dependencias permitidas: httpx; desarrollo: pytest. Cualquier otra requiere aprobación.",
            "- Regla `no-print`: No uses print(); usa logging.",
            "Comprobaciones de VERIFICAR: api-tests, api-lint.",
        ]
    )
    # Checks resolve from the profile's folder, not the workspace.
    assert standards_checks(loaded)[0].cwd == os.path.join(str(tmp_path), "services", "api")


def test_summary_without_deps_and_many_deps(tmp_path: Path) -> None:
    deps = ", ".join(f"d{i}: '1'" for i in range(32))
    (tmp_path / "ck-standards.yml").write_text(
        "schema: context-kernel/standards@1\nstatus: vigente\ncomponents:\n"
        "  - { id: a, path: a, language: { name: go } }\n"
        f"  - {{ id: b, path: b, language: {{ name: python, version: 3.10 }}, dependencies: {{ runtime: {{ {deps} }} }} }}\n",
        encoding="utf-8",
    )
    summary = summarize_standards(load_standards(str(tmp_path)))
    assert "- **a** (`a/`): go\n  - dependencias permitidas: ninguna; desarrollo: ninguna." in summary
    assert "python 3.1\n" in summary  # YAML float rendered as JavaScript would
    assert "d29 (+2); desarrollo: ninguna" in summary
    assert "Comprobaciones" not in summary


def test_validate_standards_messages() -> None:
    base = {"schema": "context-kernel/standards@1", "status": "vigente"}
    comp = {"id": "a", "path": "a", "language": {"name": "python"}}
    assert validate_standards([]) == "el perfil no es un objeto YAML"
    assert validate_standards(None) == "el perfil no es un objeto YAML"
    assert validate_standards({**base, "status": "otro"}) == 'status debe ser "borrador" o "vigente"'
    assert validate_standards({**base, "components": []}) == "components debe ser una lista no vacía"
    assert validate_standards({**base, "components": [{"id": "a"}]}) == "components[0] necesita id, path y language"
    assert (
        validate_standards({**base, "components": [{**comp, "checks": [{"name": "x"}]}]})
        == "components[0].checks[0] necesita name y command"
    )
    assert (
        validate_standards({**base, "components": [{**comp, "checks": [{"name": "x", "command": "y", "args": [1]}]}]})
        == "components[0].checks[0].args debe ser una lista de textos"
    )
    assert validate_standards({**base, "components": [comp], "rules": [{"id": "r"}]}) == "rules[0] necesita id y description"
    assert validate_standards({**base, "components": [comp]}) is None


def test_yes_no_stay_strings(tmp_path: Path) -> None:
    (tmp_path / "ck-standards.yml").write_text(
        "schema: context-kernel/standards@1\nstatus: vigente\ncomponents:\n"
        "  - { id: a, path: a, language: { name: python }, dependencies: { runtime: { on: yes } } }\n",
        encoding="utf-8",
    )
    loaded = load_standards(str(tmp_path))
    assert loaded.kind == "ok" and loaded.profile is not None
    assert loaded.profile["components"][0]["dependencies"]["runtime"] == {"on": "yes"}
