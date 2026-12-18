"""Port of Context Kernel's harness/tests/standards-guard.test.ts (pure functions, no dsh)."""

from __future__ import annotations

import copy
import os
import re
import tempfile
from pathlib import Path
from typing import Any

import pytest

from micro_harness.strict.guard_analysis import (
    InstalledPackages,
    Violation,
    check_shell,
    check_write,
    declared_names,
    extract_writes,
    follows_style,
    format_violations,
    imported_modules,
    installed_packages,
    package_of,
    strip_noise,
)
from micro_harness.strict.standards import LoadedStandards, load_standards, summarize_standards

PROFILE = "\n".join(
    [
        "schema: context-kernel/standards@1",
        "status: vigente",
        "components:",
        "  - id: api",
        "    path: services/api",
        '    language: { name: python, version: ">=3.12" }',
        "    package_name: acme-api",
        "    manifest: services/api/pyproject.toml",
        '    dependencies: { runtime: { httpx: ">=0.28", pyyaml: ">=6" }, dev: { pytest: ">=8" } }',
        "    naming: { function: { style: snake_case }, class: { style: PascalCase }, module_file: { style: snake_case } }",
        "  - id: web",
        "    path: web",
        '    language: { name: typescript, version: "5.9.2", runtime: { name: bun, version: "1.4.4" } }',
        '    package_name: "@acme/web"',
        "    manifest: web/package.json",
        '    dependencies: { runtime: { zod: "4.1.0" }, dev: { "@types/express": "^5" } }',
        "    naming: { function: { style: camelCase }, interface: { style: PascalCase }, module_file: { style: kebab-case } }",
        "rules:",
        r'  - { id: no-print, description: "Usa logging, no print()", forbidden_pattern: "\\bprint\\(", paths: [services/] }',
        "",
    ]
)


@pytest.fixture(scope="module")
def repo(tmp_path_factory: pytest.TempPathFactory) -> str:
    root = tmp_path_factory.mktemp("ck-guard-")
    (root / "ck-standards.yml").write_text(PROFILE, encoding="utf-8")
    app = root / "services" / "api" / "app"
    app.mkdir(parents=True)
    (app / "__init__.py").write_text("", encoding="utf-8")
    (app / "existing.py").write_text('def legacyName():\n    print("old")\n', encoding="utf-8")
    (root / "web" / "src").mkdir(parents=True)
    (root / "web" / "src" / "old-file.ts").write_text("import axios from 'axios'\nexport function OldBad() {}\n", encoding="utf-8")
    return str(root)


@pytest.fixture(scope="module")
def profile(repo: str) -> LoadedStandards:
    loaded = load_standards(repo)
    assert loaded.kind == "ok", loaded.error
    return loaded


def violations_of(repo: str, profile: LoadedStandards, tool: str, args: dict[str, Any]) -> list[str]:
    return [v.rule for w in extract_writes(tool, args, repo) for v in check_write(w, profile)]


def test_python_naming_of_new_symbols_and_files(repo: str, profile: LoadedStandards) -> None:
    assert violations_of(
        repo,
        profile,
        "write",
        {
            "file_path": "services/api/app/userService.py",
            "content": "def loadData():\n    pass\n\nclass user_store:\n    pass\n\ndef load_data():\n    pass\n# def notCode(): comment\n",
        },
    ) == ["api.naming.function", "api.naming.class", "api.naming.module_file"]
    # Editing around a legacy non-conforming name is fine; introducing a new one is not.
    legacy = os.path.join(repo, "services", "api", "app", "existing.py")
    assert (
        violations_of(
            repo, profile, "edit",
            {"file_path": legacy, "old_string": "def legacyName():", "new_string": "def legacyName():  # still legacy"},
        )
        == []
    )
    assert violations_of(
        repo, profile, "edit", {"file_path": legacy, "old_string": "x", "new_string": "def newBad():\n    pass"}
    ) == ["api.naming.function"]
    # Dunders and private helpers follow the style once the underscores are ignored.
    assert (
        violations_of(
            repo, profile, "edit",
            {"file_path": legacy, "old_string": "x", "new_string": "def __init__(self): pass\ndef _helper_fn(): pass"},
        )
        == []
    )


def test_python_imports_must_be_declared(repo: str, profile: LoadedStandards) -> None:
    file = os.path.join(repo, "services", "api", "app", "existing.py")
    added = "\n".join(
        [
            "import os, json",
            "from __future__ import annotations",
            "import yaml  # pyyaml",
            "from httpx import Client",
            "from app.models import Thing",
            "from . import sibling",
            "import acme_api",
            "import requests",
            "from numpy.linalg import norm",
        ]
    )
    violations = [
        v for w in extract_writes("edit", {"file_path": file, "old_string": "x", "new_string": added}, repo)
        for v in check_write(w, profile)
    ]
    assert [v.message.split(":")[0] for v in violations] == [
        "import `requests` en services/api/app/existing.py",
        "import `numpy` en services/api/app/existing.py",
    ]


def test_typescript_naming_files_imports_and_patches(repo: str, profile: LoadedStandards) -> None:
    assert violations_of(
        repo,
        profile,
        "write",
        {
            "file_path": os.path.join(repo, "web", "src", "UserCard.ts"),
            "content": "\n".join(
                [
                    "import { z } from 'zod'",
                    "import { readFile } from 'node:fs'",
                    "import path from 'path'",
                    "import { test } from 'bun:test'",
                    "import type { Request } from 'express'",
                    "import { util } from '@acme/web/util'",
                    "import { local } from './local'",
                    "import { alias } from '@/alias'",
                    "import _ from 'lodash'",
                    "const lazy = await import('@scope/pkg/sub')",
                    "// function NotCode() {} and interface notCode {}",
                    "const s = 'function NotInString() {}'",
                    "export function LoadUser() {}",
                    "export function loadUser() {}",
                    "export interface userProps {}",
                ]
            ),
        },
    ) == ["web.naming.function", "web.naming.interface", "web.naming.module_file", "web.dependencies", "web.dependencies"]

    # apply_patch: only `+` lines are new; a name present in `-` lines is a rename-in-place, not new.
    patch = "\n".join(
        [
            "*** Begin Patch",
            "*** Update File: web/src/old-file.ts",
            "@@",
            "-import axios from 'axios'",
            "+import axios from 'axios' // unchanged import, re-emitted",
            "-export function OldBad() {}",
            "+export function OldBad() { return 1 }",
            "+export function NewBad() {}",
            "*** Update File: web/src/old-file.ts",
            "*** Move to: web/src/NewName.ts",
            "*** End Patch",
        ]
    )
    assert violations_of(repo, profile, "apply_patch", {"input": patch}) == ["web.naming.function", "web.naming.module_file"]

    assert package_of("@scope/pkg/deep/path") == "@scope/pkg"
    assert package_of("fs/promises") is None
    assert package_of("bun", "bun") is None
    assert package_of("bun", "node") == "bun"
    assert list(declared_names("type Props<T = string> = { a: T }\nenum Color { Red }", "typescript").items()) == [
        ("Props", "type"),
        ("Color", "enum"),
    ]


def test_forbidden_patterns_and_files_outside_the_repo(repo: str, profile: LoadedStandards) -> None:
    file = os.path.join(repo, "services", "api", "app", "existing.py")
    assert violations_of(repo, profile, "edit", {"file_path": file, "old_string": "x", "new_string": 'print("debug")'}) == [
        "rules.no-print"
    ]
    # The legacy print was already there: re-emitting it is not a new violation.
    assert (
        violations_of(
            repo, profile, "edit",
            {"file_path": file, "old_string": '    print("old")', "new_string": '    print("old")\n    return 1'},
        )
        == []
    )
    # Outside `paths` the rule does not apply.
    assert violations_of(repo, profile, "write", {"file_path": os.path.join(repo, "web", "src", "log-it.ts"), "content": 'print("x")'}) == []
    # Outside the repository governed by the profile nothing is checked.
    elsewhere = os.path.join(tempfile.gettempdir(), "elsewhere", "BadName.py")
    assert violations_of(repo, profile, "write", {"file_path": elsewhere, "content": "def badName(): pass"}) == []


def test_shell_installs_package_names(profile: LoadedStandards) -> None:
    assert installed_packages(
        "npm install lodash@4 --save-dev && uv add 'requests>=2' ; pip install -r req.txt flask[async]==3 | cat"
    ) == InstalledPackages(["lodash"], ["requests", "flask"])
    assert installed_packages("bun add @scope/pkg@^1.2 -d\npython -m pip install --upgrade numpy") == InstalledPackages(
        ["@scope/pkg"], ["numpy"]
    )
    assert installed_packages("npm install && uv sync && pip install -e . && npm ci") == InstalledPackages([], [])

    def rules(cmd: str) -> list[str]:
        return [v.message for v in check_shell(cmd, profile)]

    assert rules("npm i zod && uv add httpx pyyaml") == []
    assert rules("bun add left-pad") == ["instalar `left-pad`: no es una dependencia permitida por el perfil"]
    assert rules("uv add requests") == ["instalar `requests`: no es una dependencia permitida por el perfil"]
    assert rules("npm test && uv run pytest -q") == []


def test_shell_installs_pinned_versions(profile: LoadedStandards) -> None:
    def rules(cmd: str) -> list[str]:
        return [v.rule for v in check_shell(cmd, profile)]

    assert rules("uv add httpx==0.28.1") == []
    assert rules("pip install httpx==0.10") == ["dependencies.version"]
    assert rules('pip install "httpx>=0.10"') == []  # a range is not a pin: the manifest decides
    assert rules("npm i zod@4.1.0") == []
    assert rules("npm i zod@3.9.9") == ["dependencies.version"]
    assert rules("npm i zod@^4.0.0") == []
    assert rules("pip install flask==1.0") == ["dependencies.install"]  # undeclared: caught by the other rule
    assert rules("uv add pyyaml==6.0.2 && npm i @acme/web@1.0.0") == []
    messages = [v.message for v in check_shell("npm i zod@3.9.9", profile)]
    assert messages == ["instalar `zod@3.9.9`: fuera del rango declarado en el perfil (4.1.0)"]


def test_naming_exceptions(repo: str, profile: LoadedStandards) -> None:
    assert follows_style("delete_", "camelCase") is True
    assert follows_style("class_", "snake_case") is True
    assert follows_style("Bad_", "camelCase") is False

    # A rule's `exclude` prefixes exempt generated code (e.g. timestamped migrations).
    with_exclude = copy.deepcopy(profile)
    assert with_exclude.profile is not None
    with_exclude.profile["components"][0]["naming"]["module_file"] = {
        "style": "snake_case",
        "exclude": ["services/api/migrations/"],
    }

    def intents(file: str) -> list[Any]:
        return extract_writes("write", {"file_path": file, "content": ""}, repo)

    assert [v for w in intents("services/api/migrations/2026-01-01-init.py") for v in check_write(w, with_exclude)] == []
    assert [v.rule for w in intents("services/api/app/Bad-Name.py") for v in check_write(w, with_exclude)] == [
        "api.naming.module_file"
    ]


def test_csharp_component_is_not_judged_and_nuget_does_not_authorize(tmp_path: Path) -> None:
    (tmp_path / "ck-standards.yml").write_text(
        "\n".join(
            [
                "schema: context-kernel/standards@1",
                "status: borrador",
                "components:",
                "  - id: tienda",
                "    path: Tienda",
                '    language: { name: csharp, version: "7.3", runtime: { name: .NET Framework, version: 4.5.1 }, targets: [net451] }',
                "    package_manager: nuget",
                "    manifest: Tienda/Tienda.sln",
                "    projects: [Tienda/Tienda.Web/Tienda.Web.csproj]",
                "    dependencies: { runtime: { Newtonsoft.Json: 7.0.1 }, dev: { xunit: 2.1.0 } }",
                "    naming:",
                "      class: { style: PascalCase }",
                "      function: { style: PascalCase }",
                "      interface: { style: PascalCase, prefix: I }",
                "      module_file: { style: PascalCase, match_type: true }",
                "",
            ]
        ),
        encoding="utf-8",
    )
    dotnet = str(tmp_path)
    ok = load_standards(dotnet)
    assert ok.kind == "ok", ok.error

    def write(file: str, content: str) -> list[str]:
        return [v.rule for w in extract_writes("write", {"file_path": file, "content": content}, dotnet) for v in check_write(w, ok)]

    # A .js in the project's web does not inherit the names or NuGet dependencies of the C# component.
    assert write("Tienda/Tienda.Web/Scripts/carrito.js", "import _ from 'lodash'\nexport function anadeLinea() {}\n") == []
    assert write("Tienda/Tienda.Web/Pedido.cs", "public class pedido { }\n") == []
    assert [v.rule for v in check_shell("npm install Newtonsoft.Json", ok)] == ["dependencies.install"]
    summary = summarize_standards(ok)
    assert re.search(r"tienda\*\* \(`Tienda/`\): csharp 7\.3 en \.NET Framework 4\.5\.1 · gestor nuget", summary)
    assert re.search(r"interface=I\+PascalCase", summary)
    assert re.search(r"module_file=PascalCase \(como su tipo\)", summary)


# --------------------------------------------------------------------------- MicroHarness specifics


def test_microharness_write_and_edit_spellings(repo: str, profile: LoadedStandards) -> None:
    # MicroHarness core `write`: {path, content}.
    assert violations_of(
        repo, profile, "write", {"path": "services/api/app/otherModule.py", "content": "def badName():\n    pass\n"}
    ) == ["api.naming.function", "api.naming.module_file"]
    [intent] = extract_writes("write", {"path": "services/api/app/existing.py", "content": "x = 1\n"}, repo)
    assert intent.is_new_file is False
    assert intent.removed == 'def legacyName():\n    print("old")\n'
    assert intent.path == os.path.join(repo, "services", "api", "app", "existing.py")

    # MicroHarness core `edit`: {path, old_text, new_text}.
    legacy = "services/api/app/existing.py"
    assert violations_of(
        repo, profile, "edit", {"path": legacy, "old_text": "x", "new_text": "import requests\ndef newBad(): pass"}
    ) == ["api.naming.function", "api.dependencies"]
    assert violations_of(
        repo, profile, "edit", {"path": legacy, "old_text": "def legacyName():", "new_text": "def legacyName():  # ok"}
    ) == []
    [edit] = extract_writes("edit", {"path": legacy, "old_text": "a", "new_text": "b"}, repo)
    assert (edit.added, edit.removed, edit.is_new_file) == ("b", "a", False)

    # Non-writing tools and malformed arguments produce nothing.
    assert extract_writes("read", {"path": legacy}, repo) == []
    assert extract_writes("write", None, repo) == []
    assert extract_writes("edit", {"path": 3}, repo) == []


def test_str_replace_editor_and_patch_add_delete(repo: str) -> None:
    created = extract_writes("str_replace_editor", {"command": "create", "path": "web/src/new.ts", "file_text": "x"}, repo)
    assert [(w.added, w.is_new_file) for w in created] == [("x", True)]
    replaced = extract_writes(
        "str_replace_editor", {"command": "str_replace", "path": "web/src/a.ts", "old_str": "o", "new_str": "n"}, repo
    )
    assert [(w.added, w.removed, w.is_new_file) for w in replaced] == [("n", "o", False)]
    assert extract_writes("str_replace_editor", {"command": "view", "path": "a"}, repo) == []
    patch = "*** Begin Patch\r\n*** Add File: web/src/fresh.ts\r\n+export const a = 1\r\n*** Delete File: web/src/old.ts\r\n-gone\r\n*** End Patch"
    [added] = extract_writes("apply_patch", {"input": patch}, repo)
    assert added.is_new_file and added.added == "export const a = 1\n" and added.removed == ""


def test_strip_noise_keeps_positions() -> None:
    code = "x = '#not' # comment 'q'\ny = \"\"\"doc\n'''\"\"\" + 'a\\'b'\n"
    masked = strip_noise(code, "python", True)
    assert len(masked) == len(code)
    assert masked == "x = 'xxxx'" + " " * 14 + "\ny = \"\"\"xxx\nxxx\"\"\" + 'xxxx'\n"
    assert strip_noise(code, "python", False) == "x = '#not'" + " " * 14 + "\ny = \"\"\"doc\n'''\"\"\" + 'a\\'b'\n"
    ts = "a = `t // ${x}` // c\n/* b\n'*/ s = 'unterminated\nnext"
    masked_ts = strip_noise(ts, "typescript", True)
    assert len(masked_ts) == len(ts)
    assert masked_ts == "a = `xxxxxxxxx`     \n    \n    s = 'xxxxxxxxxxxx\nnext"
    # Code inside a string is not an import; specifiers are read back from the original text.
    assert imported_modules("const s = \"import x from 'y'\"\nimport z from 'zz'", "typescript") == ["zz"]
    assert imported_modules("s = '''\nimport fake\n'''\nimport real.sub, other", "python") == ["real", "other"]


def test_format_violations() -> None:
    text = format_violations([Violation("api.dependencies", "m1"), Violation("rules.x", "m2")], "/r/ck-standards.yml")
    assert text == (
        "Viola el perfil técnico (ck-standards.yml):\n"
        "- [api.dependencies] m1\n"
        "- [rules.x] m2\n"
        "Ajusta el código al perfil. Si la regla es incorrecta, pide a una persona que actualice el perfil (tú no puedes modificarlo)."
    )
