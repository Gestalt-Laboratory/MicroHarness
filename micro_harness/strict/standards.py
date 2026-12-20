"""Technical profile (``ck-standards.yml``, spec/standards.md): the "how" the harness enforces.

Loaded from the agent's workspace; its checks feed VERIFY and its summary goes into the prompt.
Port of Context Kernel's ``phase-machine/src/standards.ts``.
"""

from __future__ import annotations

import os
import re
from dataclasses import dataclass
from typing import Any, Literal

import yaml

from micro_harness.strict.verification import VerificationCheck

STANDARDS_SCHEMA = "context-kernel/standards@1"
DEFAULT_STANDARDS_FILE = "ck-standards.yml"


@dataclass
class LoadedStandards:
    """Result of loading a profile: ``absent``, ``invalid`` (with ``error``) or ``ok`` (with ``profile``)."""

    kind: Literal["absent", "invalid", "ok"]
    path: str
    error: str = ""
    profile: dict[str, Any] | None = None


# --------------------------------------------------------------------------- YAML (1.2-like booleans)


class _ProfileLoader(yaml.SafeLoader):
    """SafeLoader whose booleans are only ``true``/``false`` (as js-yaml's YAML 1.2 core schema).

    PyYAML follows YAML 1.1, where ``yes``/``no``/``on``/``off`` are booleans: a dependency or
    naming value spelled like that must stay a string, as it does for the TypeScript harness.
    """


_ProfileLoader.yaml_implicit_resolvers = {
    key: [(tag, rx) for tag, rx in resolvers if tag != "tag:yaml.org,2002:bool"]
    for key, resolvers in yaml.SafeLoader.yaml_implicit_resolvers.items()
}
_ProfileLoader.add_implicit_resolver(
    "tag:yaml.org,2002:bool",
    re.compile(r"^(?:true|True|TRUE|false|False|FALSE)$"),
    list("tTfF"),
)


def js_str(value: Any) -> str:
    """``String(value)`` as JavaScript renders the scalars YAML can produce."""
    if value is None:
        return "null"
    if isinstance(value, bool):
        return "true" if value else "false"
    if isinstance(value, float):
        if value != value:
            return "NaN"
        if value in (float("inf"), float("-inf")):
            return "Infinity" if value > 0 else "-Infinity"
        if value.is_integer() and abs(value) < 1e21:
            return str(int(value))
        return repr(value)
    return str(value)


# --------------------------------------------------------------------------- validation


def _is_record(value: Any) -> bool:
    return isinstance(value, dict)


def validate_standards(data: Any) -> str | None:
    """Structural validation of what the harness relies on (the full JSON Schema lives in spec/)."""
    if not _is_record(data):
        return "el perfil no es un objeto YAML"
    if data.get("schema") != STANDARDS_SCHEMA:
        return f'schema debe ser "{STANDARDS_SCHEMA}"'
    if data.get("status") not in ("borrador", "vigente"):
        return 'status debe ser "borrador" o "vigente"'
    components = data.get("components")
    if not isinstance(components, list) or len(components) == 0:
        return "components debe ser una lista no vacía"
    for i, comp in enumerate(components):
        if (
            not _is_record(comp)
            or not isinstance(comp.get("id"), str)
            or not isinstance(comp.get("path"), str)
            or not _is_record(comp.get("language"))
        ):
            return f"components[{i}] necesita id, path y language"
        checks = comp.get("checks")
        if checks is None:
            checks = []
        if not isinstance(checks, list):
            # TS would throw here; a clean error is more useful than a crash.
            return f"components[{i}].checks debe ser una lista"
        for j, check in enumerate(checks):
            if not _is_record(check) or not isinstance(check.get("name"), str) or not isinstance(check.get("command"), str):
                return f"components[{i}].checks[{j}] necesita name y command"
            if "args" in check and not (
                isinstance(check["args"], list) and all(isinstance(a, str) for a in check["args"])
            ):
                return f"components[{i}].checks[{j}].args debe ser una lista de textos"
    rules = data.get("rules")
    if rules is None:
        rules = []
    if not isinstance(rules, list):
        return "rules debe ser una lista"
    for i, rule in enumerate(rules):
        if not _is_record(rule) or not isinstance(rule.get("id"), str) or not isinstance(rule.get("description"), str):
            return f"rules[{i}] necesita id y description"
    return None


def load_standards(workspace: str, file: str = DEFAULT_STANDARDS_FILE) -> LoadedStandards:
    """Read and validate the profile; ``absent`` only when the file does not exist."""
    path = file if os.path.isabs(file) else os.path.normpath(os.path.join(workspace, file))
    try:
        with open(path, encoding="utf-8", errors="replace") as fh:
            text = fh.read()
    except FileNotFoundError:
        return LoadedStandards(kind="absent", path=path)
    except OSError as err:
        return LoadedStandards(kind="invalid", path=path, error=str(err))
    try:
        data = yaml.load(text, Loader=_ProfileLoader)  # noqa: S506 - SafeLoader subclass
    except yaml.YAMLError as err:
        first = str(err).split("\n")[0]
        return LoadedStandards(kind="invalid", path=path, error=f"YAML no válido: {first}")
    error = validate_standards(data)
    if error:
        return LoadedStandards(kind="invalid", path=path, error=error)
    return LoadedStandards(kind="ok", path=path, profile=data)


# --------------------------------------------------------------------------- checks


def _timeout_ms(check: dict[str, Any]) -> int | None:
    value = check.get("timeoutMs", check.get("timeout_ms"))
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    return int(value)


def standards_checks(loaded: LoadedStandards) -> list[VerificationCheck]:
    """Profile checks with ``cwd`` resolved against the repository root (the profile's directory)."""
    if loaded.kind != "ok" or loaded.profile is None:
        return []
    root = os.path.dirname(loaded.path)
    out: list[VerificationCheck] = []
    for comp in loaded.profile["components"]:
        for check in comp.get("checks") or []:
            cwd = check.get("cwd")
            base = cwd if isinstance(cwd, str) else comp["path"]
            out.append(
                VerificationCheck(
                    name=check["name"],
                    command=check["command"],
                    args=list(check.get("args") or []),
                    cwd=os.path.abspath(os.path.join(root, base)),
                    timeout_ms=_timeout_ms(check),
                )
            )
    return out


# --------------------------------------------------------------------------- prompt summary

MAX_DEPS_LISTED = 30


def _dep_names(deps: Any) -> str:
    names = [js_str(k) for k in deps] if isinstance(deps, dict) else []
    if not names:
        return "ninguna"
    shown = ", ".join(names[:MAX_DEPS_LISTED])
    return f"{shown} (+{len(names) - MAX_DEPS_LISTED})" if len(names) > MAX_DEPS_LISTED else shown


def _get(value: Any, key: str) -> Any:
    return value.get(key) if isinstance(value, dict) else None


def summarize_standards(loaded: LoadedStandards) -> str:
    """Compact prompt section: what the agent must respect before writing any code."""
    if loaded.kind == "absent":
        return "## Perfil técnico\nEste repositorio no tiene `ck-standards.yml`: sigue las convenciones del código existente."
    if loaded.kind == "invalid" or loaded.profile is None:
        return (
            f"## Perfil técnico\n`{loaded.path}` no es válido ({loaded.error}). "
            "La verificación fallará hasta que se corrija; no lo edites tú."
        )
    profile = loaded.profile
    status = "vigente" if profile.get("status") == "vigente" else "BORRADOR sin revisión humana"
    lines = [
        f"## Perfil técnico (`ck-standards.yml`, {status})",
        "Cúmplelo en todo el código que escribas; el harness lo verifica y no puedes modificar este fichero.",
    ]
    for comp in profile["components"]:
        lang = comp["language"]
        rt = lang.get("runtime")
        runtime = ""
        if rt:
            rt_version = _get(rt, "version")
            runtime = f" en {js_str(_get(rt, 'name'))}{f' {js_str(rt_version)}' if rt_version else ''}"
        naming_parts: list[str] = []
        naming = comp.get("naming")
        for kind, rule in (naming.items() if isinstance(naming, dict) else []):
            prefix = _get(rule, "prefix")
            naming_parts.append(
                f"{js_str(kind)}={f'{js_str(prefix)}+' if prefix else ''}{js_str(_get(rule, 'style'))}"
                f"{' (como su tipo)' if _get(rule, 'match_type') else ''}"
            )
        naming_text = ", ".join(naming_parts)
        version = lang.get("version")
        manager = comp.get("package_manager")
        deps = comp.get("dependencies")
        lines.append(
            f"- **{comp['id']}** (`{comp['path']}/`): {js_str(lang.get('name'))}"
            f"{f' {js_str(version)}' if version else ''}{runtime}"
            f"{f' · gestor {js_str(manager)}' if manager else ''}"
            f"{f' · nombres: {naming_text}' if naming_text else ''}"
            f"\n  - dependencias permitidas: {_dep_names(_get(deps, 'runtime'))}; "
            f"desarrollo: {_dep_names(_get(deps, 'dev'))}. Cualquier otra requiere aprobación."
        )
    for rule in profile.get("rules") or []:
        lines.append(f"- Regla `{rule['id']}`: {rule['description']}")
    checks = [c.name for c in standards_checks(loaded)]
    if checks:
        lines.append(f"Comprobaciones de VERIFICAR: {', '.join(checks)}.")
    return "\n".join(lines)
