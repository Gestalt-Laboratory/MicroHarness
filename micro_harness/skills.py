"""Transparent, file-backed self-creatable skills for MicroHarness."""
from __future__ import annotations

import asyncio
import os
import re
import stat
import threading
from pathlib import Path
from typing import Any, Literal, Optional

from pydantic import BaseModel, Field

from micro_harness.secrets import ensure_private_dir, write_private_text

SkillScope = Literal["global", "workspace"]

MAX_SKILL_FILE_BYTES = 64 * 1024
MAX_SKILL_DESCRIPTION_CHARS = 300
MAX_SKILLS_LISTED = 100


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
    clean_desc = (description or "").replace("\r", " ").replace("\n", " ").strip()[:MAX_SKILL_DESCRIPTION_CHARS]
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
        self.global_dir = ensure_private_dir(agent_dir / "skills")
        self._lock = threading.Lock()

    @staticmethod
    def _has_symlink_relative(target: Path, base: Path) -> bool:
        """Return True if *target* or any intermediate component below *base* is a symlink."""
        try:
            rel = target.relative_to(base)
        except ValueError:
            try:
                rel = target.relative_to(base.resolve())
                base = base.resolve()
            except ValueError:
                return True
        cur = base
        for part in rel.parts:
            cur = cur / part
            if cur.is_symlink():
                return True
        return False

    def _safe_ws_skills_root(self, workspace: Path) -> Optional[Path]:
        ws_exp = workspace.expanduser()
        try:
            ws_res = ws_exp.resolve()
        except OSError:
            return None
        dot_dir = ws_exp / ".microharness"
        skills_dir = dot_dir / "skills"
        if dot_dir.is_symlink() or skills_dir.is_symlink():
            return None
        try:
            if skills_dir.exists():
                if not skills_dir.resolve().is_relative_to(ws_res):
                    return None
            elif dot_dir.exists() and not dot_dir.resolve().is_relative_to(ws_res):
                return None
        except OSError:
            return None
        return skills_dir

    def _root_for_scope(self, scope: SkillScope, workspace: Optional[Path]) -> Path:
        if scope == "workspace":
            if workspace is None:
                raise ValueError("Se requiere `workspace` para skills de ámbito proyecto.")
            ws_exp = workspace.expanduser()
            ws_res = ws_exp.resolve()
            dot_dir = ws_exp / ".microharness"
            skills_dir = dot_dir / "skills"
            if dot_dir.is_symlink() or skills_dir.is_symlink():
                raise ValueError("La ruta `.microharness/skills` contiene un enlace simbólico no permitido.")
            if (dot_dir.exists() and not dot_dir.resolve().is_relative_to(ws_res)) or (
                skills_dir.exists() and not skills_dir.resolve().is_relative_to(ws_res)
            ):
                raise ValueError("La ruta `.microharness/skills` escapa del workspace.")
            return skills_dir.resolve()
        if self.global_dir.is_symlink():
            raise ValueError("Directorio global de skills es un symlink no permitido.")
        return self.global_dir.resolve()

    def _skill_file(self, root: Path, slug: str) -> Path:
        root_resolved = root.resolve()
        sub = root_resolved / slug
        sf_raw = sub / "SKILL.md"
        if root.is_symlink() or sub.is_symlink() or sf_raw.is_symlink():
            raise ValueError("La skill apunta a un enlace simbólico no permitido.")
        candidate = sf_raw.resolve()
        if not candidate.is_relative_to(root_resolved):
            raise ValueError("Ruta de skill fuera del directorio permitido.")
        return candidate

    @classmethod
    def _read_safe_text(cls, skill_file: Path, allowed_root: Path) -> Optional[str]:
        if cls._has_symlink_relative(skill_file, allowed_root):
            return None
        try:
            root_res = allowed_root.resolve()
            resolved = skill_file.resolve()
            if not resolved.is_relative_to(root_res):
                return None
            if os.name != "nt" and hasattr(os, "O_NOFOLLOW"):
                fd = os.open(skill_file, os.O_RDONLY | os.O_NOFOLLOW)
                try:
                    st = os.fstat(fd)
                    if not stat.S_ISREG(st.st_mode) or st.st_nlink > 1 or st.st_size > MAX_SKILL_FILE_BYTES:
                        return None
                    raw_bytes = os.read(fd, MAX_SKILL_FILE_BYTES + 1)
                finally:
                    os.close(fd)
                if len(raw_bytes) > MAX_SKILL_FILE_BYTES:
                    return None
                return raw_bytes.decode("utf-8", errors="replace")
            st = skill_file.lstat()
            if (
                stat.S_ISLNK(st.st_mode)
                or not stat.S_ISREG(st.st_mode)
                or st.st_nlink > 1
                or st.st_size > MAX_SKILL_FILE_BYTES
            ):
                return None
            raw_bytes = skill_file.read_bytes()
            if len(raw_bytes) > MAX_SKILL_FILE_BYTES:
                return None
            return raw_bytes.decode("utf-8", errors="replace")
        except OSError:
            return None

    @classmethod
    def _read_entry(
        cls,
        skill_file: Path,
        scope: SkillScope,
        allowed_root: Optional[Path] = None,
    ) -> Optional[SkillEntry]:
        root_check = allowed_root or skill_file.parent.parent
        raw = cls._read_safe_text(skill_file, root_check)
        if raw is None:
            return None
        slug = skill_file.parent.name
        meta, body = parse_skill_markdown(raw, fallback_name=slug)
        desc = str(meta.get("description") or "").replace("\r", " ").replace("\n", " ").strip()
        if len(desc) > MAX_SKILL_DESCRIPTION_CHARS:
            desc = desc[:MAX_SKILL_DESCRIPTION_CHARS]
        return SkillEntry(
            name=slug,
            description=desc,
            content=body,
            raw_markdown=raw,
            enabled=bool(meta.get("enabled", True)),
            tags=list(meta.get("tags") or []),
            scope=scope,
            file_path=str(skill_file),
        )

    def list_skills(
        self,
        workspace: Optional[Path] = None,
        *,
        include_workspace: bool = True,
    ) -> list[SkillEntry]:
        with self._lock:
            out: list[SkillEntry] = []
            roots: list[tuple[SkillScope, Path]] = []
            if not self.global_dir.is_symlink():
                roots.append(("global", self.global_dir))
            if include_workspace and workspace is not None:
                ws_root = self._safe_ws_skills_root(workspace)
                if ws_root is not None and ws_root.exists():
                    roots.append(("workspace", ws_root))

            for scope, root in roots:
                if not root.exists() or root.is_symlink():
                    continue
                for sub in sorted(root.iterdir(), key=lambda p: p.name.lower()):
                    if len(out) >= MAX_SKILLS_LISTED:
                        return out
                    if sub.is_symlink() or not sub.is_dir():
                        continue
                    entry = self._read_entry(sub / "SKILL.md", scope, allowed_root=root)
                    if entry is not None:
                        out.append(entry)
            return out[:MAX_SKILLS_LISTED]

    def get_skill(
        self,
        name: str,
        workspace: Optional[Path] = None,
        scope: Optional[SkillScope] = None,
        *,
        include_workspace: bool = True,
    ) -> Optional[SkillEntry]:
        slug = sanitize_skill_slug(name)
        if scope == "workspace" and not include_workspace:
            return None
        scopes: list[SkillScope] = [scope] if scope else (["global", "workspace"] if include_workspace else ["global"])
        with self._lock:
            for sc in scopes:
                if sc == "workspace" and workspace is None:
                    continue
                try:
                    root = self._root_for_scope(sc, workspace)
                    sf = self._skill_file(root, slug)
                except ValueError:
                    continue
                entry = self._read_entry(sf, sc, allowed_root=root)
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
            raw = format_skill_markdown(
                name=slug,
                description=description,
                content=content,
                enabled=enabled,
                tags=tags,
            )
            if len(raw.encode("utf-8")) > MAX_SKILL_FILE_BYTES:
                raise ValueError(
                    f"El archivo de la skill supera el límite máximo de {MAX_SKILL_FILE_BYTES} bytes."
                )
            ensure_private_dir(sf.parent)
            if sf.is_symlink():
                raise ValueError("Destino de skill es un enlace simbólico no permitido.")
            write_private_text(sf, raw)
            entry = self._read_entry(sf, scope, allowed_root=root)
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

    def render_catalog(
        self,
        workspace: Optional[Path] = None,
        *,
        include_workspace: bool = True,
    ) -> str:
        raw_skills = [s for s in self.list_skills(workspace, include_workspace=include_workspace) if s.enabled]
        seen_names: set[str] = set()
        skills: list[SkillEntry] = []
        for s in raw_skills:
            if s.name in seen_names:
                continue
            seen_names.add(s.name)
            skills.append(s)

        lines = ["Skills disponibles (`skill` tool):"]
        if not skills:
            lines.append("- (ninguna creada aún; puedes crear una con `skill(action='create', scope='workspace', ...)` si descubres un flujo reutilizable)")
        else:
            for s in skills:
                desc = (s.description or "(sin descripción)")[:MAX_SKILL_DESCRIPTION_CHARS]
                lines.append(f"- `{s.name}` [{s.scope}]: {desc} (`{s.file_path}`)")
            lines.append("Usa `skill(action='read', name='<slug>')` cuando una skill aplique a la tarea actual.")
        return "\n".join(lines)


def _execute_skill_sync(
    store: SkillStore,
    workspace: Path,
    arguments: dict[str, Any],
    *,
    include_workspace: bool = True,
    agent_created: bool = True,
) -> tuple[bool, str]:
    action = str(arguments.get("action") or "list").strip().lower()
    scope_raw = str(arguments.get("scope") or "").strip().lower()
    scope: Optional[SkillScope] = "workspace" if scope_raw == "workspace" else ("global" if scope_raw == "global" else None)

    if action == "list":
        items = store.list_skills(workspace, include_workspace=include_workspace)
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
        entry = store.get_skill(name, workspace=workspace, scope=scope, include_workspace=include_workspace)
        if entry is None:
            return False, f"Skill no encontrada: `{name}`"
        return True, f"# Skill: {entry.name} ({entry.scope})\nArchivo: {entry.file_path}\n\n{entry.content}"

    if action in ("create", "update"):
        target_scope: SkillScope = scope or "workspace"
        existing = store.get_skill(name, workspace=workspace, scope=scope, include_workspace=include_workspace)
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

        if action == "create":
            enabled = False if agent_created else (bool(arguments["enabled"]) if arguments.get("enabled") is not None else False)
        else:
            enabled = (
                (existing.enabled if existing else False)
                if agent_created
                else (bool(arguments["enabled"]) if arguments.get("enabled") is not None else (existing.enabled if existing else True))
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
        status_note = " (desactivada hasta activación manual del usuario)" if not saved.enabled else ""
        return True, f"Skill `{saved.name}` guardada ({saved.scope}){status_note} en {saved.file_path}"

    if action == "delete":
        target_scope = scope or "workspace"
        if scope is None:
            existing = store.get_skill(name, workspace=workspace, include_workspace=include_workspace)
            if existing is not None:
                target_scope = existing.scope
        deleted = store.delete_skill(name, scope=target_scope, workspace=workspace)
        if not deleted:
            return False, f"Skill no encontrada en ámbito `{target_scope}`: `{name}`"
        return True, f"Skill `{name}` eliminada ({target_scope})."

    return False, f"Acción de skill desconocida: `{action}`"


async def execute_skill_tool(
    store: SkillStore,
    workspace: Path,
    arguments: dict[str, Any],
    *,
    include_workspace: bool = True,
    agent_created: bool = True,
) -> tuple[bool, str]:
    try:
        return await asyncio.to_thread(
            _execute_skill_sync,
            store,
            workspace,
            arguments,
            include_workspace=include_workspace,
            agent_created=agent_created,
        )
    except Exception as exc:
        return False, f"Error en `skill`: {exc}"
