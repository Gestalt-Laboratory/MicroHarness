"""Transparent, file-backed self-creatable skills for MicroHarness."""
from __future__ import annotations

import asyncio
import re
import threading
from pathlib import Path
from typing import Any, Literal, Optional

from pydantic import BaseModel, Field

SkillScope = Literal["global", "workspace"]


class SkillEntry(BaseModel):
    name: str
    description: str = ""
    content: str = ""
    raw_markdown: str = ""
    enabled: bool = True
    tags: list[str] = Field(default_factory=list)
    scope: SkillScope = "global"
    file_path: str = ""


SKILL_TOOL_SCHEMA: dict[str, Any] = {
    "type": "function",
    "function": {
        "name": "skill",
        "description": (
            "Gestiona y lee skills reutilizables en Markdown (`SKILL.md`). "
            "Usa `read` para cargar una skill antes de seguirla, `list` para explorar todas, "
            "y `create` o `update` para guardar nuevas habilidades reutilizables para el futuro."
        ),
        "parameters": {
            "type": "object",
            "properties": {
                "action": {
                    "type": "string",
                    "enum": ["list", "read", "create", "update", "delete"],
                    "description": "Acción a realizar sobre las skills.",
                },
                "name": {"type": "string", "description": "Nombre slug de la skill (ej. 'fastapi-tests')."},
                "description": {"type": "string", "description": "Cuándo y cómo usar esta skill."},
                "content": {"type": "string", "description": "Instrucciones completas en Markdown de la skill."},
                "tags": {
                    "type": "array",
                    "items": {"type": "string"},
                    "description": "Etiquetas opcionales.",
                },
                "scope": {
                    "type": "string",
                    "enum": ["global", "workspace"],
                    "description": "Ámbito: 'global' (todas las sesiones) o 'workspace' (solo este proyecto).",
                },
                "enabled": {"type": "boolean", "description": "Si la skill está activa (por defecto true)."},
            },
            "required": ["action"],
        },
    },
}


def sanitize_skill_slug(raw: str) -> str:
    txt = (raw or "").strip()
    if not txt or ".." in txt or "/" in txt or "\\" in txt:
        raise ValueError(f"Nombre de skill inválido: {raw!r}")
    slug = re.sub(r"[^a-z0-9_-]+", "-", txt.lower()).strip("-_")[:64]
    if not slug:
        raise ValueError(f"Nombre de skill inválido: {raw!r}")
    return slug


def parse_skill_markdown(raw_text: str, fallback_name: str = "") -> tuple[dict[str, Any], str]:
    """Parse lightweight YAML-like frontmatter + Markdown body without external dependencies."""
    text = raw_text.lstrip("\ufeff")
    meta: dict[str, Any] = {
        "name": fallback_name,
        "description": "",
        "enabled": True,
        "tags": [],
    }
    body = text
    m = re.match(r"^---\s*\r?\n(.*?)\r?\n---\s*(?:\r?\n|$)(.*)$", text, flags=re.DOTALL)
    if m:
        fm_block, body = m.group(1), m.group(2)
        for line in fm_block.splitlines():
            stripped = line.strip()
            if not stripped or stripped.startswith("#") or ":" not in stripped:
                continue
            key, val = stripped.split(":", 1)
            k = key.strip().lower()
            v = val.strip()
            if k == "name" and v:
                meta["name"] = v.strip("\"'")
            elif k == "description":
                meta["description"] = v.strip("\"'")
            elif k == "enabled":
                meta["enabled"] = v.lower() not in ("false", "0", "no", "off")
            elif k == "tags":
                inner = v.strip("[]")
                tags = [t.strip().strip("\"'") for t in inner.split(",") if t.strip().strip("\"'")]
                meta["tags"] = tags
    return meta, body.strip()


def format_skill_markdown(
    name: str,
    description: str,
    content: str,
    enabled: bool = True,
    tags: Optional[list[str]] = None,
) -> str:
    clean_tags = [re.sub(r"[\r\n,\[\]]+", "", str(t).strip()) for t in (tags or []) if str(t).strip()]
    clean_desc = (description or "").replace("\r", " ").replace("\n", " ").strip()
    lines = [
        "---",
        f"name: {name}",
        f"description: {clean_desc}",
        f"enabled: {'true' if enabled else 'false'}",
        f"tags: [{', '.join(clean_tags)}]",
        "---",
        "",
        content.strip(),
        "",
    ]
    return "\n".join(lines)


class SkillStore:
    """Stores transparent Markdown skills on disk under global & workspace roots."""

    def __init__(self, agent_dir: Path) -> None:
        self.global_dir = agent_dir / "skills"
        self.global_dir.mkdir(parents=True, exist_ok=True)
        self._lock = threading.Lock()

    def _root_for_scope(self, scope: SkillScope, workspace: Optional[Path]) -> Path:
        if scope == "workspace":
            if workspace is None:
                raise ValueError("Se requiere `workspace` para skills de ámbito proyecto.")
            return workspace.expanduser().resolve() / ".microharness" / "skills"
        return self.global_dir.resolve()

    def _skill_file(self, root: Path, slug: str) -> Path:
        root_resolved = root.resolve()
        candidate = (root_resolved / slug / "SKILL.md").resolve()
        if not candidate.is_relative_to(root_resolved):
            raise ValueError("Ruta de skill fuera del directorio permitido.")
        return candidate

    @staticmethod
    def _read_entry(skill_file: Path, scope: SkillScope) -> Optional[SkillEntry]:
        if not skill_file.exists() or not skill_file.is_file():
            return None
        try:
            raw = skill_file.read_text(encoding="utf-8", errors="replace")
        except OSError:
            return None
        slug = skill_file.parent.name
        meta, body = parse_skill_markdown(raw, fallback_name=slug)
        return SkillEntry(
            name=slug,
            description=str(meta.get("description") or ""),
            content=body,
            raw_markdown=raw,
            enabled=bool(meta.get("enabled", True)),
            tags=list(meta.get("tags") or []),
            scope=scope,
            file_path=str(skill_file),
        )

    def list_skills(self, workspace: Optional[Path] = None) -> list[SkillEntry]:
        with self._lock:
            out: list[SkillEntry] = []
            roots: list[tuple[SkillScope, Path]] = [("global", self.global_dir)]
            if workspace is not None:
                ws_root = workspace.expanduser() / ".microharness" / "skills"
                if ws_root.exists():
                    roots.append(("workspace", ws_root))

            for scope, root in roots:
                if not root.exists():
                    continue
                for sub in sorted(root.iterdir(), key=lambda p: p.name.lower()):
                    if not sub.is_dir():
                        continue
                    entry = self._read_entry(sub / "SKILL.md", scope)
                    if entry is not None:
                        out.append(entry)
            return out

    def get_skill(
        self,
        name: str,
        workspace: Optional[Path] = None,
        scope: Optional[SkillScope] = None,
    ) -> Optional[SkillEntry]:
        slug = sanitize_skill_slug(name)
        scopes: list[SkillScope] = [scope] if scope else ["workspace", "global"]
        with self._lock:
            for sc in scopes:
                if sc == "workspace" and workspace is None:
                    continue
                root = self._root_for_scope(sc, workspace)
                sf = self._skill_file(root, slug)
                entry = self._read_entry(sf, sc)
                if entry is not None:
                    return entry
        return None

    def save_skill(
        self,
        name: str,
        description: str,
        content: str,
        enabled: bool = True,
        tags: Optional[list[str]] = None,
        scope: SkillScope = "global",
        workspace: Optional[Path] = None,
    ) -> SkillEntry:
        slug = sanitize_skill_slug(name)
        root = self._root_for_scope(scope, workspace)
        with self._lock:
            sf = self._skill_file(root, slug)
            sf.parent.mkdir(parents=True, exist_ok=True)
            raw = format_skill_markdown(
                name=slug,
                description=description,
                content=content,
                enabled=enabled,
                tags=tags,
            )
            sf.write_text(raw, encoding="utf-8")
            entry = self._read_entry(sf, scope)
            assert entry is not None
            return entry

    def delete_skill(
        self,
        name: str,
        scope: SkillScope = "global",
        workspace: Optional[Path] = None,
    ) -> bool:
        slug = sanitize_skill_slug(name)
        root = self._root_for_scope(scope, workspace)
        with self._lock:
            sf = self._skill_file(root, slug)
            if not sf.exists():
                return False
            sf.unlink()
            try:
                if sf.parent.exists() and not any(sf.parent.iterdir()):
                    sf.parent.rmdir()
            except OSError:
                pass
            return True

    def render_catalog(self, workspace: Optional[Path] = None) -> str:
        skills = [s for s in self.list_skills(workspace) if s.enabled]
        lines = ["Skills disponibles (`skill` tool):"]
        if not skills:
            lines.append("- (ninguna creada aún; puedes crear una con `skill(action='create', ...)` si descubres un flujo reutilizable)")
        else:
            for s in skills:
                desc = s.description or "(sin descripción)"
                lines.append(f"- `{s.name}` [{s.scope}]: {desc} (`{s.file_path}`)")
            lines.append("Usa `skill(action='read', name='<slug>')` cuando una skill aplique a la tarea actual.")
        return "\n".join(lines)


def _execute_skill_sync(store: SkillStore, workspace: Path, arguments: dict[str, Any]) -> tuple[bool, str]:
    action = str(arguments.get("action") or "list").strip().lower()
    scope_raw = str(arguments.get("scope") or "").strip().lower()
    scope: Optional[SkillScope] = "workspace" if scope_raw == "workspace" else ("global" if scope_raw == "global" else None)

    if action == "list":
        items = store.list_skills(workspace)
        if not items:
            return True, "No hay skills guardadas todavía (ni globales ni en este workspace)."
        lines = []
        for s in items:
            state = "activa" if s.enabled else "desactivada"
            tag_txt = f" tags={','.join(s.tags)}" if s.tags else ""
            lines.append(f"- {s.name} [{s.scope}, {state}]{tag_txt}: {s.description} -> {s.file_path}")
        return True, "\n".join(lines)

    name = str(arguments.get("name") or "").strip()
    if not name:
        return False, "Se requiere el parámetro `name` para esta acción."

    if action == "read":
        entry = store.get_skill(name, workspace=workspace, scope=scope)
        if entry is None:
            return False, f"Skill no encontrada: `{name}`"
        return True, f"# Skill: {entry.name} ({entry.scope})\nArchivo: {entry.file_path}\n\n{entry.content}"

    if action in ("create", "update"):
        target_scope: SkillScope = scope or "global"
        existing = store.get_skill(name, workspace=workspace, scope=scope)
        if action == "update" and existing is None:
            return False, f"No existe la skill `{name}` para actualizar."
        if action == "update" and scope is None and existing is not None:
            target_scope = existing.scope

        description = (
            str(arguments["description"])
            if arguments.get("description") is not None
            else (existing.description if existing else "")
        )
        content = (
            str(arguments["content"])
            if arguments.get("content") is not None
            else (existing.content if existing else "")
        )
        if not content.strip():
            return False, "El campo `content` no puede estar vacío."
        enabled = (
            bool(arguments["enabled"])
            if arguments.get("enabled") is not None
            else (existing.enabled if existing else True)
        )
        raw_tags = arguments.get("tags")
        tags = (
            [str(t).strip() for t in raw_tags if str(t).strip()]
            if isinstance(raw_tags, list)
            else (existing.tags if existing else [])
        )
        saved = store.save_skill(
            name=name,
            description=description,
            content=content,
            enabled=enabled,
            tags=tags,
            scope=target_scope,
            workspace=workspace,
        )
        return True, f"Skill `{saved.name}` guardada ({saved.scope}) en {saved.file_path}"

    if action == "delete":
        target_scope = scope or "global"
        if scope is None:
            existing = store.get_skill(name, workspace=workspace)
            if existing is not None:
                target_scope = existing.scope
        deleted = store.delete_skill(name, scope=target_scope, workspace=workspace)
        if not deleted:
            return False, f"Skill no encontrada en ámbito `{target_scope}`: `{name}`"
        return True, f"Skill `{name}` eliminada ({target_scope})."

    return False, f"Acción de skill desconocida: `{action}`"


async def execute_skill_tool(store: SkillStore, workspace: Path, arguments: dict[str, Any]) -> tuple[bool, str]:
    try:
        return await asyncio.to_thread(_execute_skill_sync, store, workspace, arguments)
    except Exception as exc:
        return False, f"Error en `skill`: {exc}"
