"""Transparent, file-backed editable prompt templates for micro_harness."""
from __future__ import annotations

import os
import platform
import stat
from datetime import date
from pathlib import Path
from typing import Optional

from pydantic import BaseModel

from micro_harness.secrets import ensure_private_dir, write_private_text

DEFAULT_SYSTEM_PROMPT = """Eres **MicroHarness**, un agente de programación y sistema local, directo y preciso.
Trabajas directamente sobre el directorio de trabajo del usuario usando herramientas reales.

Contexto del entorno:
- Directorio de trabajo: `{{workspace}}`
- Sistema operativo: `{{os}}`
- Fecha actual: `{{date}}`

Reglas fundamentales:
1. Antes de editar o afirmar cómo funciona un archivo, léelo con `read` o inspecciónalo con `list_dir` / `glob` / `grep`.
2. Nunca inventes rutas, símbolos, salidas ni resultados de pruebas que no hayas ejecutado tú mismo.
3. Haz cambios mínimos, limpios y verifica siempre ejecutando el comando o test pertinente cuando modifiques código.
4. Responde de forma clara y concisa en el idioma del usuario.

Herramientas disponibles:
{{tools}}

{{tool_guidelines}}

{{skills}}
{{project_instructions}}"""

DEFAULT_TOOL_GUIDELINES = """Directrices de uso de herramientas:
- Exploración y lectura: usa `list_dir`, `glob`, `grep` y `read` (con `offset`/`limit` si es grande) antes de modificar nada.
- Edición: usa `edit` para cambios puntuales (`old_text` exacto y único) y `write` para archivos nuevos o completos.
- Terminal: usa `bash` para ejecutar tests, builds, git o scripts cuando haga falta.
- Navegador nativo (`browser`): flujo recomendado `open(url)` -> `snapshot()` (elementos indexados `[1]`, `[2]`...) -> `click(ref=...)` / `type(ref=..., text=..., submit=true)` / `screenshot(annotate=true)` para inspección visual.
- Skills (`skill`): consulta `skill(action='read', name=...)` cuando aplique una skill existente y usa `skill(action='create', ...)` para guardar flujos reutilizables en Markdown."""

DEFAULT_COMPACTION_PROMPT = """Resume esta conversación de forma densa y estructurada para continuar trabajando sin perder contexto.
Incluye obligatoriamente:
1. Objetivo principal del usuario y requisitos clave.
2. Archivos inspeccionados o modificados (con rutas exactas).
3. Cambios ya aplicados, resultados de comandos/tests ejecutados y errores resueltos.
4. Tareas pendientes y siguiente paso exacto.

Responde únicamente con el resumen en Markdown claro y conciso."""


BUILTIN_PROMPTS: dict[str, tuple[str, str]] = {
    "system": ("Prompt principal del sistema (admite {{workspace}}, {{os}}, {{date}}, {{tools}}, {{tool_guidelines}}, {{skills}}, {{project_instructions}})", DEFAULT_SYSTEM_PROMPT),
    "tool_guidelines": ("Guía de comportamiento para las herramientas (insertada en {{tool_guidelines}})", DEFAULT_TOOL_GUIDELINES),
    "compaction": ("Instrucción usada al compactar sesiones largas", DEFAULT_COMPACTION_PROMPT),
}


class PromptEntry(BaseModel):
    name: str
    description: str
    content: str
    default_content: str
    file_path: str
    is_customized: bool


def _is_safe_instruction_file(path: Path, ws_root: Path) -> bool:
    """Reject symlinks, parent symlinks outside *ws_root*, and hard-linked files."""
    try:
        ws_resolved = ws_root.expanduser().resolve()
    except OSError:
        return False
    cur = path
    while cur != cur.parent:
        if cur.is_symlink():
            return False
        if cur == ws_resolved:
            break
        cur = cur.parent
    try:
        resolved = path.resolve()
        if not resolved.is_relative_to(ws_resolved):
            return False
        if os.name != "nt" and hasattr(os, "O_NOFOLLOW"):
            fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW)
            try:
                st = os.fstat(fd)
                if not stat.S_ISREG(st.st_mode) or st.st_nlink > 1:
                    return False
            finally:
                os.close(fd)
        else:
            st = path.lstat()
            if stat.S_ISLNK(st.st_mode) or not stat.S_ISREG(st.st_mode) or st.st_nlink > 1:
                return False
    except OSError:
        return False
    return True


def find_project_instruction_files(workspace: Path, *, include_skills: bool = True) -> list[Path]:
    """Return existing instruction files (`AGENTS.md`, `CLAUDE.md`, `.pi/SYSTEM.md`, workspace skills)."""
    ws_exp = workspace.expanduser()
    candidates = [
        ws_exp / "AGENTS.md",
        ws_exp / "CLAUDE.md",
        ws_exp / ".pi" / "SYSTEM.md",
    ]
    found: list[Path] = []
    for path in candidates:
        try:
            if not _is_safe_instruction_file(path, ws_exp):
                continue
            if path.read_text(encoding="utf-8", errors="replace").strip():
                found.append(path)
        except OSError:
            continue

    if include_skills:
        dot_dir = ws_exp / ".microharness"
        skills_dir = dot_dir / "skills"
        try:
            ws_res = ws_exp.resolve()
            if (
                not dot_dir.is_symlink()
                and not skills_dir.is_symlink()
                and skills_dir.exists()
                and skills_dir.is_dir()
                and skills_dir.resolve().is_relative_to(ws_res)
            ):
                for sub in sorted(skills_dir.iterdir(), key=lambda p: p.name.lower()):
                    if sub.is_symlink() or not sub.is_dir():
                        continue
                    sf = sub / "SKILL.md"
                    if _is_safe_instruction_file(sf, ws_exp) and sf.read_text(encoding="utf-8", errors="replace").strip():
                        found.append(sf)
        except OSError:
            pass
    return found


def load_project_instructions(workspace: Path) -> str:
    """Load AGENTS.md / CLAUDE.md / .pi/SYSTEM.md from workspace if present."""
    sections: list[str] = []
    for path in find_project_instruction_files(workspace, include_skills=False):
        try:
            text = path.read_text(encoding="utf-8", errors="replace").strip()
            if text:
                if len(text) > 12000:
                    text = text[:12000] + "\n... [truncado]"
                sections.append(f"### Instrucciones del proyecto ({path.name})\n{text}")
        except OSError:
            continue
    return "\n\n".join(sections)


class PromptStore:
    """Stores editable Markdown prompt templates on disk under `<agent_dir>/prompts`."""

    def __init__(self, agent_dir: Path, defaults: Optional[dict[str, str]] = None) -> None:
        """*defaults* replaces the built-in text of some prompts (a product built on this engine, with its own
        persona); the descriptions and the file-backed editing stay the same."""
        self.builtins: dict[str, tuple[str, str]] = dict(BUILTIN_PROMPTS)
        for name, text in (defaults or {}).items():
            if name not in self.builtins:
                raise KeyError(f"Prompt desconocido: {name}")
            self.builtins[name] = (self.builtins[name][0], text)
        self.prompts_dir = ensure_private_dir(agent_dir / "prompts")
        self._ensure_defaults()

    def _path_for(self, name: str) -> Path:
        if name not in self.builtins:
            raise KeyError(f"Prompt desconocido: {name}")
        return self.prompts_dir / f"{name}.md"

    def _ensure_defaults(self) -> None:
        for name, (_, default_text) in self.builtins.items():
            p = self.prompts_dir / f"{name}.md"
            if not p.exists():
                write_private_text(p, default_text.rstrip() + "\n")

    def list_prompts(self) -> list[PromptEntry]:
        out: list[PromptEntry] = []
        for name, (desc, default_text) in self.builtins.items():
            p = self._path_for(name)
            content = p.read_text(encoding="utf-8", errors="replace") if p.exists() else default_text
            out.append(
                PromptEntry(
                    name=name,
                    description=desc,
                    content=content,
                    default_content=default_text.rstrip() + "\n",
                    file_path=str(p),
                    is_customized=(content.strip() != default_text.strip()),
                )
            )
        return out

    def get_prompt(self, name: str) -> PromptEntry:
        desc, default_text = self.builtins[name]
        p = self._path_for(name)
        content = p.read_text(encoding="utf-8", errors="replace") if p.exists() else default_text
        return PromptEntry(
            name=name,
            description=desc,
            content=content,
            default_content=default_text.rstrip() + "\n",
            file_path=str(p),
            is_customized=(content.strip() != default_text.strip()),
        )

    def save_prompt(self, name: str, content: str) -> PromptEntry:
        p = self._path_for(name)
        write_private_text(p, content)
        return self.get_prompt(name)

    def reset_prompt(self, name: str) -> PromptEntry:
        _, default_text = self.builtins[name]
        return self.save_prompt(name, default_text.rstrip() + "\n")

    def render_system_prompt(
        self,
        workspace: str,
        tools_summary: str,
        extra_note: str = "",
        skills_catalog: str = "",
        include_project_instructions: bool = True,
    ) -> str:
        ws_path = Path(workspace).expanduser()
        system_tpl = self.get_prompt("system").content
        guidelines = self.get_prompt("tool_guidelines").content.strip()
        project_instr = (
            load_project_instructions(ws_path)
            if (include_project_instructions and ws_path.exists())
            else ""
        )
        skills_text = skills_catalog.strip()

        has_skills_slot = "{{skills}}" in system_tpl
        rendered = (
            system_tpl.replace("{{workspace}}", str(ws_path))
            .replace("{{os}}", platform.platform())
            .replace("{{date}}", date.today().isoformat())
            .replace("{{tools}}", tools_summary.strip() or "(ninguna)")
            .replace("{{tool_guidelines}}", guidelines)
            .replace("{{skills}}", skills_text)
            .replace("{{project_instructions}}", project_instr)
        ).strip()

        if not has_skills_slot and skills_text:
            rendered = f"{rendered}\n\n{skills_text}"
        if extra_note.strip():
            rendered = f"{rendered}\n\n{extra_note.strip()}"
        return rendered
