"""Context Kernel hub inside MicroHarness: the API the «Context Kernel» page talks to.

Port of the host half of Context Kernel's dsh panel (`harness/packages/ck-web-panel/lib/index.js`). The hub has no
page of its own, only the local API of `ck-hub serve`; this module starts it when nothing answers (and stops it with
MicroHarness), forwards to it only the routes of an allowlist, keeps each chat's Context Kernel projects and
requirement capabilities (the files the strict mode reads) and drafts specs with MicroHarness's model.

Routes that write to the disk, read arbitrary files, launch agents with the user's account or expose the vault are
answered only when the page was opened on this machine (loopback `Host` and client), as the hub's own UI did.
"""
from __future__ import annotations

import asyncio
import contextlib
import json
import os
import re
import secrets
import sqlite3
import subprocess
import sys
import time
import unicodedata
import urllib.parse
from pathlib import Path
from typing import Any, Awaitable, Callable, Mapping, Optional
from urllib.parse import urlsplit

import httpx
from fastapi import APIRouter, Depends, HTTPException, Request
from fastapi.responses import JSONResponse, Response

from micro_harness.context_kernel import is_verified_confidential_session
from micro_harness.local_only import (
    is_loopback_host,
    parse_host_port,
    platform_account,
    platform_nda,
    platform_projects,
    platform_role_restricted,
    sees_confidential_projects,
)
from micro_harness.strict.chat_selections import chat_specs_file, read_chat_selections
from micro_harness.strict.kag import chat_projects_file

DEFAULT_HUB_URL = "http://127.0.0.1:8765"
LOCAL_ONLY_ERROR = ("Esta acción sólo está disponible con MicroHarness abierto en este equipo (localhost), o para un "
                    "administrador de la Plataforma.")

SESSION_ID = re.compile(r"^[A-Za-z0-9_.:-]{1,200}$")
CAPABILITY_ID = re.compile(r"^[a-z0-9][a-z0-9._-]{0,80}$")
PROJECT_ID = re.compile(r"^[a-z0-9][a-z0-9-]{0,99}$")

_P = r"/api/projects/[a-z0-9][a-z0-9-]*"


def _re(src: str) -> re.Pattern[str]:
    return re.compile(f"^{src}$")


# Routes any client of the page may use: read and operate on what is registered.
ALLOWED: tuple[tuple[str, re.Pattern[str]], ...] = (
    ("GET", _re(r"/api/projects")),
    ("GET", _re(_P)),
    ("GET", _re(rf"{_P}/(sessions|agents|vault|governance|requirements|requirements/context|status)")),
    # The spec wizard's preview: validates the draft without writing anything.
    ("POST", _re(rf"{_P}/requirements/preview")),
    ("GET", _re(rf"{_P}/vault/note/[^/]+")),
    ("GET", _re(rf"{_P}/setup/[a-z-]+")),
    ("GET", _re(rf"{_P}/(threads|runtimes)")),
    # The project's skills (name, description, folder); their content only from this machine.
    ("GET", _re(rf"{_P}/skills")),
    ("GET", _re(rf"{_P}/threads/[a-f0-9]{{12}}")),
    (
        "POST",
        _re(
            rf"{_P}/(sessions/sync|ingest|status/code|agents/claude-code/(connect|check)|agents/(codex|opencode|kimi-code)/connect)"
        ),
    ),
    ("GET", _re(r"/api/jobs/[a-f0-9]+")),
    # «Nuevo proyecto» wizard: whether there is a local LLM for the ingest (no paths, no keys).
    ("GET", _re(r"/api/wizard/llm")),
    ("GET", _re(r"/api/sessions")),
    ("GET", _re(r"/api/sessions/[^/]+")),
)

# Routes answered only on this machine: they register or remove projects (any folder of the disk), read any file
# (importing a chat), write to the repository (standards, handoff, disconnecting an agent), expose the vault over HTTP
# (engine for ChatGPT), launch Claude Code or Codex with the user's account or read, create, copy or remove skills.
LOCAL_ONLY: tuple[tuple[str, re.Pattern[str]], ...] = (
    ("POST", _re(r"/api/projects")),
    ("GET", _re(r"/api/wizard/(fs|inspect)")),
    ("PUT", _re(_P)),
    ("DELETE", _re(_P)),
    (
        "POST",
        _re(
            rf"{_P}/(sessions/import|rules/sync|bridge/clear|standards/(draft|approve)|agents/(claude-code|codex|opencode|kimi-code)/disconnect|agents/chatgpt/(start|stop))"
        ),
    ),
    ("POST", _re(rf"{_P}/sessions/[^/]+/handoff")),
    # Approving a requirements change rewrites openspec/specs/ and archives the change in the repository.
    ("POST", _re(rf"{_P}/requirements/changes/[a-z0-9][a-z0-9._-]*/approve")),
    # The spec wizard: saving the draft writes openspec/changes/ in the repository.
    ("POST", _re(rf"{_P}/requirements/changes")),
    # Reindexing starts the project's engine, which may call a paid embeddings provider.
    ("POST", _re(rf"{_P}/index")),
    ("POST", _re(rf"{_P}/threads")),
    ("POST", _re(rf"{_P}/threads/[a-f0-9]{{12}}/(turns|cancel)")),
    ("DELETE", _re(rf"{_P}/threads/[a-f0-9]{{12}}")),
    ("GET", _re(rf"{_P}/skills/file")),
    ("POST", _re(rf"{_P}/skills(/(import|remove))?")),
)

_DOT_SEGMENT = re.compile(r"(^|/)\.\.?(/|$)")


def is_allowed(method: str, path: str, *, local: bool = False) -> bool:
    if _DOT_SEGMENT.search(path):
        return False

    def match(rule: tuple[str, re.Pattern[str]]) -> bool:
        return rule[0] == method and bool(rule[1].match(path))

    return any(map(match, ALLOWED)) or (local and any(map(match, LOCAL_ONLY)))


def is_local_only(method: str, path: str) -> bool:
    return any(m == method and p.match(path) for m, p in LOCAL_ONLY)


NOT_YOURS_ERROR = ("Ese proyecto no está entre los tuyos: un administrador lo publica en tu clave del router "
                   "(«Usuarios y claves»).")
NDA_PROJECT_ERROR = ("Ese proyecto es confidencial (NDA) y tu cuenta no está marcada como NDA: la marca la pone un "
                     "administrador en «Cuentas».")
_PROJECT_PATH = re.compile(r"^/api/projects/([^/]+)")


def project_refused(request: Request, pathname: str) -> str | None:
    """Why a hub route is refused to someone the Plataforma restricts to some projects (None: allowed). The global
    chat routes list every project's chats, so they are only for whoever sees them all."""
    allowed = platform_projects(request.scope)
    if allowed is None:
        return None
    match = _PROJECT_PATH.match(pathname)
    if match and urllib.parse.unquote(match.group(1)) not in allowed:
        return NOT_YOURS_ERROR
    if pathname == "/api/sessions" or pathname.startswith("/api/sessions/"):
        return "Los chats se ven desde cada uno de tus proyectos."
    return None


def only_allowed_projects(request: Request, payload: Any) -> Any:
    """`GET /api/projects` with only the projects that request may see."""
    allowed, sees_nda = platform_projects(request.scope), sees_confidential_projects(request.scope)
    if (allowed is None and sees_nda) or not isinstance(payload, dict) or not isinstance(payload.get("items"), list):
        return payload
    items = [
        p for p in payload["items"]
        if isinstance(p, dict)
        and (allowed is None or p.get("project_id") in allowed)
        and (sees_nda or p.get("confidential") is False)
    ]
    return {**payload, "items": items, **({"count": len(items)} if "count" in payload else {})}


def is_local_request(request: Request) -> bool:
    """True when the page was opened on this machine: loopback `Host` and a loopback client, and the Plataforma's
    gateway didn't mark it for someone who isn't an administrator."""
    if platform_role_restricted(request.scope):
        return False
    host, _ = parse_host_port(request.headers.get("host", ""))
    if not is_loopback_host(host):
        return False
    client = request.client.host if request.client else ""
    # A request without a client address (a misconfigured proxy, a raw ASGI call) is not known to be local.
    return client == "testclient" or (bool(client) and is_loopback_host(client))


# --- Per-chat selections ----------------------------------------------------------------------------------------


def selection_of(file: str, session_id: str) -> list[str]:
    return list(read_chat_selections(file).get(session_id, []))


def write_selection(file: str, session_id: str, values: list[str]) -> None:
    """Replace one chat's selection (an empty list removes it), atomically when the OS allows it."""
    sessions = dict(read_chat_selections(file))
    if values:
        sessions[session_id] = values
    else:
        sessions.pop(session_id, None)
    path = Path(file)
    path.parent.mkdir(parents=True, exist_ok=True)
    text = json.dumps({"version": 1, "sessions": sessions}, ensure_ascii=False, indent=2)
    tmp = path.with_name(f"{path.name}.{os.getpid()}.tmp")
    tmp.write_text(text, encoding="utf-8")
    try:
        os.replace(tmp, path)  # atomic: the strict mode never reads half a file
    except OSError:
        # Windows refuses to replace a file another process has open: write in place.
        tmp.unlink(missing_ok=True)
        path.write_text(text, encoding="utf-8")


def _unique(values: list[Any], pattern: re.Pattern[str]) -> list[str]:
    out: list[str] = []
    for v in values:
        if isinstance(v, str) and pattern.match(v) and v not in out:
            out.append(v)
    return out


# --- The hub service --------------------------------------------------------------------------------------------


# What `ck-hub serve` inherits from MicroHarness: system and locale basics, uv's own settings and Context Kernel's
# `CK_*` (hub database, LLM for the ingest...). Never MicroHarness's or OmniLLm's tokens nor other cloud API keys (only `HUB_CLOUD_KEYS`), and never
# a global `CK_CONFIDENTIAL`: each engine or ingest the hub starts takes its mode from its project (ecosistema.md §4).
HUB_ENV_KEYS = frozenset(
    {
        "PATH", "HOME", "USERPROFILE", "HOMEDRIVE", "HOMEPATH", "SYSTEMROOT", "SYSTEMDRIVE", "COMSPEC", "PATHEXT",
        "WINDIR", "PROGRAMFILES", "PROGRAMFILES(X86)", "PROGRAMDATA", "APPDATA", "LOCALAPPDATA", "TEMP", "TMP",
        "TMPDIR", "USER", "USERNAME", "LOGNAME", "SHELL", "TERM", "LANG", "LANGUAGE", "TZ", "SSL_CERT_FILE",
        "SSL_CERT_DIR", "XDG_CONFIG_HOME", "XDG_CACHE_HOME", "XDG_DATA_HOME", "XDG_RUNTIME_DIR", "CODEX_HOME",
        "CLAUDE_CONFIG_DIR",
    }
)
# Embedding and ingest keys a normal project may use through the hub (reindex with cloud embeddings, `ck-ingest
# --llm`): Context Kernel itself refuses them for confidential projects. The same set OmniLLm leaves to its hub.
HUB_CLOUD_KEYS = frozenset({"OPENAI_API_KEY", "OPENAI_BASE_URL", "OPENROUTER_API_KEY", "GEMINI_API_KEY", "GOOGLE_API_KEY",
                            "DEEPSEEK_API_KEY"})
HUB_ENV_PREFIXES: tuple[str, ...] = ("LC_", "UV_", "CK_")
HUB_ENV_DROPPED = frozenset({"CK_CONFIDENTIAL"})


def hub_service_env(env: Mapping[str, str] | None = None) -> dict[str, str]:
    """The scrubbed environment `ck-hub serve` is started with."""
    source = os.environ if env is None else env
    out: dict[str, str] = {}
    for key, value in source.items():
        upper = str(key).upper()
        if upper in HUB_ENV_DROPPED:
            continue
        if upper in HUB_ENV_KEYS or upper in HUB_CLOUD_KEYS or upper.startswith(HUB_ENV_PREFIXES):
            out[str(key)] = str(value)
    return out


def hub_service_command(hub_url: str, repo_dir: str, env: Mapping[str, str] | None = None) -> list[str]:
    """`uv … ck-hub serve` for `hub_url`, with the hub database the strict mode uses (`CK_HUB_DB_PATH`)."""
    environ = os.environ if env is None else env
    url = urlsplit(hub_url)
    args = ["uv", "--directory", str(Path(repo_dir) / "hub"), "run", "ck-hub"]
    db = (environ.get("CK_HUB_DB_PATH") or "").strip()
    if db:
        args += ["--db", db]
    host = (url.hostname or "127.0.0.1").strip("[]")
    args += ["serve", "--host", host, "--port", str(url.port or 80), "--workspace", str(repo_dir)]
    return args


class HubService:
    """The hub's API as a service of the page: reused when something answers at `hub_url`, otherwise started
    (`ck-hub serve`, only for a local URL and a known Context Kernel checkout) and stopped with MicroHarness."""

    def __init__(
        self,
        hub_url: str,
        repo_dir: str = "",
        *,
        autostart: bool = True,
        timeout_s: float = 60.0,
        transport: Optional[httpx.AsyncBaseTransport] = None,
        popen: Callable[..., Any] = subprocess.Popen,
        token: Optional[str] = None,
    ) -> None:
        self.hub_url = hub_url.rstrip("/")
        # `CK_HUB_TOKEN`: a hub started with it (the Plataforma's) answers only requests carrying it as a bearer token.
        self.token = (os.environ.get("CK_HUB_TOKEN", "") if token is None else token).strip()
        self.repo_dir = repo_dir
        host = urlsplit(self.hub_url).hostname or ""
        self.autostart = autostart and is_loopback_host(host)
        self.timeout_s = timeout_s
        self.transport = transport
        self.popen = popen
        self.child: Any = None
        self.last_error = ""
        self._lock = asyncio.Lock()

    def client(self, timeout: float = 120.0) -> httpx.AsyncClient:
        headers = {"Authorization": f"Bearer {self.token}"} if self.token else None
        return httpx.AsyncClient(
            base_url=self.hub_url, timeout=timeout, transport=self.transport, headers=headers, trust_env=False
        )

    def registry_files(self) -> list[Path]:
        """Where the hub's registry of projects (`hub.db`) may be: with none there, there are no NDA projects."""
        db = (os.environ.get("CK_HUB_DB_PATH") or "").strip()
        files = [Path(db).expanduser()] if db else []
        if self.repo_dir:
            files.append(Path(self.repo_dir) / "hub" / ".context-kernel" / "hub.db")
        return [*files, Path.home() / ".context-kernel" / "hub.db"]

    def token_files(self) -> list[Path]:
        """Where a hub started without `CK_HUB_TOKEN` leaves the one it made up (`hub.token`, next to `hub.db`)."""
        files = []
        db = (os.environ.get("CK_HUB_DB_PATH") or "").strip()
        if db:
            files.append(Path(db).expanduser().parent / "hub.token")
        if self.repo_dir:
            files.append(Path(self.repo_dir) / "hub" / ".context-kernel" / "hub.token")
        return files

    def _token_from_file(self) -> str:
        for path in self.token_files():
            try:
                token = path.read_text(encoding="utf-8").strip()
            except OSError:
                continue
            if token:
                return token
        return ""

    async def healthy(self) -> bool:
        try:
            async with self.client(timeout=2.0) as c:
                status = (await c.get("/api/projects")).status_code
        except Exception:
            return False
        if status == 401 and is_loopback_host(urlsplit(self.hub_url).hostname or ""):
            # A hub started by someone else on this machine without a token we were given: its `hub.token`.
            token = self._token_from_file()
            if token and token != self.token:
                self.token = token
                return await self.healthy()
        return status < 400

    async def ensure(self) -> bool:
        """True once the hub answers (starting it if needed); False when it can't be reached."""
        async with self._lock:
            if await self.healthy():
                return True
            if not self.autostart:
                self.last_error = self.last_error or f"nada responde en {self.hub_url}"
                return False
            if not self.repo_dir or not (Path(self.repo_dir) / "hub").is_dir():
                self.last_error = (
                    "no se sabe dónde está Context Kernel para arrancar el hub: indica su carpeta en "
                    "Ajustes → Context Kernel (o CK_REPO_DIR), o arranca «ck-hub serve» tú mismo"
                )
                return False
            if self.child is None or self.child.poll() is not None:
                cmd = hub_service_command(self.hub_url, self.repo_dir)
                try:
                    kwargs: dict[str, Any] = {
                        "stdin": subprocess.DEVNULL,
                        "stdout": subprocess.DEVNULL,
                        "stderr": subprocess.DEVNULL,
                        "env": hub_service_env(),
                    }
                    # The hub always wants a token (CK-006): the one we were given, or one we pick for the hub we start.
                    if not self.token:
                        self.token = secrets.token_urlsafe(32)
                    kwargs["env"] = {**kwargs["env"], "CK_HUB_TOKEN": self.token}
                    if sys.platform == "win32":
                        kwargs["creationflags"] = getattr(subprocess, "CREATE_NO_WINDOW", 0)
                    else:
                        kwargs["start_new_session"] = True
                    self.child = self.popen(cmd, **kwargs)
                except Exception as exc:
                    self.last_error = f"no se pudo lanzar «{' '.join(cmd)}»: {exc}"
                    return False
            deadline = time.monotonic() + self.timeout_s
            while time.monotonic() < deadline:
                if await self.healthy():
                    self.last_error = ""
                    return True
                if self.child.poll() is not None:
                    self.last_error = f"ck-hub serve terminó (código {self.child.poll()})"
                    self.child = None
                    return False
                await asyncio.sleep(0.5)
            self.last_error = f"ck-hub serve no respondió en {round(self.timeout_s)} s"
            return False

    def stop(self) -> None:
        """Stop the service if this page started it (the whole process tree: uv, the venv launcher, Python)."""
        child, self.child = self.child, None
        if child is None or child.poll() is not None:
            return
        try:
            if sys.platform == "win32":
                subprocess.run(
                    ["taskkill", "/pid", str(child.pid), "/T", "/F"],
                    stdout=subprocess.DEVNULL,
                    stderr=subprocess.DEVNULL,
                    creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
                )
            else:
                os.killpg(child.pid, 15)
        except Exception:
            pass


# --- Spec drafts with MicroHarness's model ----------------------------------------------------------------------

DRAFT_MAX_INPUT_CHARS = 40_000
DRAFT_MAX_OUTPUT_TOKENS = 4_000
_NAME = re.compile(r"^[a-z0-9][a-z0-9._-]{0,80}$")

SPEC_SYSTEM = "\n".join(
    [
        "Eres un analista de requisitos. Redactas requisitos de software en español con el formato de OpenSpec que usa Context Kernel.",
        "Responde SÓLO con un objeto JSON, sin texto antes ni después y sin bloque de código, con esta forma:",
        '{"change_id": "kebab-case corto", "why": "por qué hace falta, 1-3 frases", "capability": "id-de-capacidad",',
        ' "capability_meta": {"description": "…", "paths": ["carpeta/"], "group": "…"} (sólo si la capacidad es nueva; si no, null),',
        ' "requirements": [{"op": "added" | "modified", "name": "nombre corto", "text": "El sistema DEBE …",',
        '   "scenarios": [{"name": "…", "when": ["condición"], "then": ["resultado observable"], "checks": ["check"]}]}]}',
        "Reglas: cada requisito dice qué DEBE cumplirse (no cómo implementarlo) y tiene al menos un escenario verificable.",
        "Usa SÓLO checks de la lista dada, y sólo si de verdad comprueban ese escenario; si ninguno, deja \"checks\": [].",
        "Las rutas de capability_meta.paths salen de la lista de carpetas. Ids en minúsculas con guiones, sin tildes.",
        'Para modificar un requisito usa "op": "modified" con su nombre exacto y escribe el requisito completo tal como debe quedar.',
    ]
)


def _capability_lines(context: Mapping[str, Any], focus: str) -> str:
    lines = []
    for cap in context.get("capabilities") or []:
        meta = "; ".join(
            x
            for x in (
                cap.get("description") or "",
                f"grupo {cap['group']}" if cap.get("group") else "",
                f"código {', '.join(cap['paths'])}" if cap.get("paths") else "",
            )
            if x
        )
        reqs = "\n".join(f"  - {r.get('name')}" for r in cap.get("requirements") or [])
        lines.append(f"- {cap.get('id')}{f' ({meta})' if meta else ''}{' ← la elegida' if cap.get('id') == focus else ''}\n{reqs}")
    return "\n".join(lines)


def build_spec_prompt(context: Mapping[str, Any], request: Mapping[str, Any]) -> dict[str, Any]:
    mode = "modify" if request.get("mode") == "modify" else "add"
    capability = str(request.get("capability") or "").strip()
    target = None
    if mode == "modify":
        for cap in context.get("capabilities") or []:
            for r in cap.get("requirements") or []:
                if r.get("id") == request.get("requirement_id"):
                    target = r
                    break
            if target:
                break
    known = any(c.get("id") == capability for c in context.get("capabilities") or [])
    if mode == "modify" and target:
        where = f'Modifica este requisito vigente (mantén su nombre exacto, "op": "modified"):\n{target.get("text", "")}'
    elif capability:
        where = f"Añádelo a la capacidad «{capability}»{' (ya existe)' if known else ' (nueva: propón capability_meta)'}."
    else:
        where = "Elige una capacidad existente si encaja; si no, propón una nueva con capability_meta."
    parts = [
        f"Petición de la persona:\n{str(request.get('description') or '').strip()}",
        where,
        f"Capacidades y requisitos vigentes:\n{_capability_lines(context, capability) or '(ninguno todavía)'}",
        f"Checks disponibles (ck-standards.yml): {', '.join(context.get('checks') or []) or '(ninguno)'}",
        "Carpetas del repositorio:\n" + "\n".join(context.get("folders") or []),
    ]
    text = "\n\n".join(parts)
    if len(text) > DRAFT_MAX_INPUT_CHARS:
        text = f"{text[:DRAFT_MAX_INPUT_CHARS]}\n…"
    return {"system": SPEC_SYSTEM, "input": text, "mode": mode, "capability": capability, "target": target}


def parse_spec_draft(text: str) -> dict[str, Any]:
    """The first JSON object in the model's answer (it may wrap it in a code fence or add text around it)."""
    raw = str(text or "").lstrip("\ufeff")
    start = raw.find("{")
    if start < 0:
        raise ValueError("El modelo no devolvió un objeto JSON")
    depth = 0
    in_string = False
    i = start
    while i < len(raw):
        ch = raw[i]
        if in_string:
            if ch == "\\":
                i += 1
            elif ch == '"':
                in_string = False
        elif ch == '"':
            in_string = True
        elif ch == "{":
            depth += 1
        elif ch == "}":
            depth -= 1
            if depth == 0:
                try:
                    parsed = json.loads(raw[start : i + 1])
                except json.JSONDecodeError as exc:
                    raise ValueError(f"El JSON del modelo no es válido: {exc}") from exc
                if not isinstance(parsed, dict):
                    raise ValueError("El modelo no devolvió un objeto JSON")
                return parsed
        i += 1
    raise ValueError("El JSON del modelo está incompleto (¿se cortó la respuesta?)")


def _str_list(value: Any) -> list[str]:
    items = value if isinstance(value, list) else [] if value is None else [value]
    return [s for s in (str(x if x is not None else "").strip() for x in items) if s]


def _slug(value: Any) -> str:
    s = unicodedata.normalize("NFKD", str(value or ""))
    s = "".join(ch for ch in s if not unicodedata.combining(ch)).lower()
    return re.sub(r"[^a-z0-9._-]+", "-", s).strip("-")


def shape_spec_draft(parsed: Mapping[str, Any], context: Mapping[str, Any], prompt: Mapping[str, Any]) -> dict[str, Any]:
    """The model's draft in the wizard's shape, keeping only checks that exist and forcing the chosen mode/target."""
    checks = set(context.get("checks") or [])
    known = {c.get("id") for c in context.get("capabilities") or []}
    target = prompt.get("target")
    modify = prompt.get("mode") == "modify"
    capability = str(target["id"]).split("/")[0] if modify and target else _slug(prompt.get("capability") or parsed.get("capability"))
    target_name = ""
    if modify and target:
        target_name = re.sub(r"^###\s+(?:Requirement|Requisito):\s*", "", str(target.get("text") or "").split("\n")[0])
    requirements = []
    for r in parsed.get("requirements") if isinstance(parsed.get("requirements"), list) else []:
        r = r if isinstance(r, dict) else {}
        requirements.append(
            {
                "op": "modified" if modify else "added",
                "name": target_name if modify and target else str(r.get("name") or "").strip(),
                "text": str(r.get("text") or "").strip(),
                "scenarios": [
                    {
                        "name": str((s or {}).get("name") or "").strip(),
                        "when": _str_list((s or {}).get("when")),
                        "then": _str_list((s or {}).get("then")),
                        "checks": [c for c in _str_list((s or {}).get("checks")) if c in checks],
                    }
                    for s in (r.get("scenarios") if isinstance(r.get("scenarios"), list) else [])
                    if isinstance(s, dict) or s is None
                ],
            }
        )
    meta = parsed.get("capability_meta")
    meta = meta if isinstance(meta, dict) and capability not in known else None
    change_id = _slug(parsed.get("change_id")) or _slug(requirements[0]["name"] if requirements else "") or "nueva-spec"
    shaped_meta = None
    if meta is not None:
        shaped_meta = {}
        if meta.get("description"):
            shaped_meta["description"] = str(meta["description"])
        if _str_list(meta.get("paths")):
            shaped_meta["paths"] = _str_list(meta.get("paths"))
        if meta.get("group"):
            shaped_meta["group"] = _slug(meta["group"])
    return {
        "change_id": change_id if _NAME.match(change_id) else "nueva-spec",
        "why": str(parsed.get("why") or "").strip(),
        "capability": capability,
        "capability_meta": shaped_meta,
        "requirements": requirements[:1] if modify else requirements,
    }


# --- The router -------------------------------------------------------------------------------------------------


def _json(status: int, payload: Any) -> JSONResponse:
    return JSONResponse(payload, status_code=status, headers={"cache-control": "no-store"})


Complete = Callable[[str, str, int, bool], Awaitable[tuple[str, str]]]


def create_ck_hub_router(
    hub: HubService,
    *,
    is_confidential: Callable[[], bool],
    complete: Complete,
    session_workspace: Callable[[str], Optional[str]],
    session_owner: Optional[Callable[[str], str]] = None,
    env: Mapping[str, str] | None = None,
) -> APIRouter:
    """`/api/ck/...`: `info`, the chat selections, `specs-draft` and `hub/<path>` (the allowlisted hub API).

    `complete(system, user, max_tokens, private)` asks MicroHarness's model (*private*: only if it is a private one) and
    returns `(text, model_label)`.
    """

    def chat_access(request: Request) -> None:
        """The routes of a chat: as in `/api/agent`, an account that isn't an administrator reaches only its own."""
        account, session_id = platform_account(request.scope), request.path_params.get("session_id")
        if session_owner is None or account is None or session_id is None:
            return
        if not account or session_owner(session_id) != account:
            raise HTTPException(status_code=404, detail="Chat no encontrado")

    router = APIRouter(tags=["context-kernel"], dependencies=[Depends(chat_access)])

    def projects_file() -> str:
        return chat_projects_file(dict(os.environ if env is None else env))

    def specs_file() -> str:
        return chat_specs_file(os.environ if env is None else env)

    async def hub_projects() -> list[dict[str, Any]]:
        async with hub.client(timeout=10.0) as c:
            res = await c.get("/api/projects")
            if res.status_code >= 400:
                raise RuntimeError(f"el hub respondió {res.status_code}")
            data = res.json()
        return list(data.get("items") or data.get("projects") or [])

    async def nda_refusal(request: Request, projects: list[str]) -> str | None:
        """Why this account can't use *projects*: one of them is confidential and it isn't marked NDA. Fail closed: a
        project the hub doesn't know, or doesn't say it isn't confidential, counts."""
        if not projects or sees_confidential_projects(request.scope):
            return None
        await hub.ensure()
        try:
            open_ones = {p.get("project_id") for p in await hub_projects() if p.get("confidential") is False}
        except Exception as exc:  # noqa: BLE001
            return f"No se pudo comprobar si el proyecto es confidencial (NDA): {type(exc).__name__}."
        return None if open_ones.issuperset(projects) else NDA_PROJECT_ERROR

    @router.get("/info")
    async def info(request: Request) -> JSONResponse:
        ok = await hub.ensure()
        return _json(
            200,
            {
                "hubUrl": hub.hub_url,
                "local": is_local_request(request),
                "confidential": is_confidential(),
                "running": ok,
                "error": "" if ok else hub.last_error,
            },
        )

    @router.get("/chat-projects/{session_id}")
    async def get_chat_projects(session_id: str, request: Request) -> JSONResponse:
        if not SESSION_ID.match(session_id):
            return _json(400, {"error": "Id de chat no válido"})
        projects = selection_of(projects_file(), session_id)
        allowed = platform_projects(request.scope)
        if allowed is not None:
            projects = [p for p in projects if p in allowed]
        projects = [p for p in projects if not await nda_refusal(request, [p])]
        return _json(200, {"session_id": session_id, "projects": projects})

    @router.put("/chat-projects/{session_id}")
    async def put_chat_projects(session_id: str, request: Request) -> JSONResponse:
        if not SESSION_ID.match(session_id):
            return _json(400, {"error": "Id de chat no válido"})
        body = await _body(request)
        requested = body.get("projects") if isinstance(body, dict) else None
        if not isinstance(requested, list):
            return _json(400, {"error": "`projects` debe ser una lista de ids de proyecto"})
        projects = _unique(requested, PROJECT_ID)
        allowed = platform_projects(request.scope)
        if allowed is not None:  # only the projects their router key publishes
            not_yours = [p for p in projects if p not in allowed]
            if not_yours:
                return _json(403, {"error": NOT_YOURS_ERROR, "projects": not_yours})
        nda = await nda_refusal(request, projects)
        if nda:
            return _json(403, {"error": nda, "projects": projects})
        refused: list[str] = []
        # Only projects the hub knows (best effort: with the hub down, the ids are kept as given and the engine still
        # refuses a confidential project to a session that isn't confidential).
        try:
            known = {p.get("project_id"): p for p in await hub_projects()}
            projects = [p for p in projects if p in known]
            # A confidential project is never chosen from a session that isn't confidential: its model may be in the cloud.
            if not is_confidential():
                refused = [p for p in projects if known[p].get("confidential") is True]
                projects = [p for p in projects if p not in refused]
        except Exception:
            pass
        write_selection(projects_file(), session_id, projects)
        return _json(200, {"session_id": session_id, "projects": projects, "refused_confidential": refused})

    @router.get("/chat-specs/{session_id}")
    async def get_chat_specs(session_id: str) -> JSONResponse:
        if not SESSION_ID.match(session_id):
            return _json(400, {"error": "Id de chat no válido"})
        return _json(200, {"session_id": session_id, "capabilities": selection_of(specs_file(), session_id)})

    @router.put("/chat-specs/{session_id}")
    async def put_chat_specs(session_id: str, request: Request) -> JSONResponse:
        if not SESSION_ID.match(session_id):
            return _json(400, {"error": "Id de chat no válido"})
        body = await _body(request)
        requested = body.get("capabilities") if isinstance(body, dict) else None
        if not isinstance(requested, list):
            return _json(400, {"error": "`capabilities` debe ser una lista de capacidades (vacía = automático)"})
        capabilities = _unique(requested, CAPABILITY_ID)
        write_selection(specs_file(), session_id, capabilities)
        return _json(200, {"session_id": session_id, "capabilities": capabilities})

    @router.get("/chat-workspace/{session_id}")
    async def chat_workspace(session_id: str) -> JSONResponse:
        ws = session_workspace(session_id)
        return _json(200, {"session_id": session_id, "workspace": {"path": ws} if ws else None})

    @router.post("/specs-draft")
    async def specs_draft(request: Request) -> JSONResponse:
        # Uses the user's model (and maybe its key) and reads the repository's structure: only from this machine.
        if not is_local_request(request):
            return _json(403, {"error": LOCAL_ONLY_ERROR})
        body = await _body(request)
        body = body if isinstance(body, dict) else {}
        pid = str(body.get("project_id") or "")
        if not PROJECT_ID.match(pid):
            return _json(400, {"error": "`project_id` no válido"})
        if not str(body.get("description") or "").strip():
            return _json(400, {"error": "Describe qué debe cumplirse"})
        await hub.ensure()
        try:
            project = next((p for p in await hub_projects() if p.get("project_id") == pid), None)
        except Exception as exc:
            return _json(502, {"error": f"No se pudieron leer los proyectos del hub: {exc}"})
        if project is None:
            return _json(404, {"error": f"Proyecto no encontrado: {pid}"})
        if project.get("confidential") is True and not is_confidential():
            return _json(
                403,
                {
                    "error": "[confidencial] Proyecto confidencial (NDA): su borrador sólo se pide desde una sesión "
                    "confidencial de MicroHarness (Context Kernel confidencial activado y un modelo local)."
                },
            )
        async with hub.client() as c:
            res = await c.get(f"/api/projects/{pid}/requirements/context")
        try:
            context = res.json()
        except Exception:
            context = {}
        if res.status_code >= 400:
            return _json(res.status_code, {"error": context.get("error") or f"El hub respondió {res.status_code}"})
        prompt = build_spec_prompt(context, body)
        try:
            private = platform_nda(request.scope)
            text, model = await complete(prompt["system"], prompt["input"], DRAFT_MAX_OUTPUT_TOKENS, private)
        except Exception as exc:
            return _json(
                422,
                {"error": f"El modelo falló: {exc}. Revisa el proveedor en Ajustes del agente o rellena el borrador a mano."},
            )
        try:
            draft = shape_spec_draft(parse_spec_draft(text), context, prompt)
        except ValueError as exc:
            return _json(422, {"error": str(exc)})
        return _json(200, {"draft": draft, "model": model})

    @router.api_route("/hub/{path:path}", methods=["GET", "POST", "PUT", "DELETE"])
    async def proxy(path: str, request: Request) -> Response:
        method = request.method.upper()
        pathname = "/" + path
        local = is_local_request(request)
        if not is_allowed(method, pathname, local=local):
            if is_local_only(method, pathname):
                return _json(403, {"error": LOCAL_ONLY_ERROR})
            return _json(403, {"error": f"Ruta del hub no permitida: {method} {pathname}"})
        refused = project_refused(request, pathname)
        match = _PROJECT_PATH.match(pathname)
        if refused is None and match:
            refused = await nda_refusal(request, [urllib.parse.unquote(match.group(1))])
        if refused is not None:
            return _json(403, {"error": refused})
        await hub.ensure()
        body = None
        if method != "GET":
            raw = await request.body()
            body = raw if raw else b"{}"
        try:
            async with hub.client() as c:
                res = await c.request(
                    method,
                    pathname,
                    params=list(request.query_params.multi_items()),
                    content=body,
                    headers={} if body is None else {"content-type": "application/json"},
                )
        except Exception as exc:
            why = f" ({hub.last_error})" if hub.last_error else ""
            return _json(502, {"error": f"No se pudo contactar con el servicio del hub en {hub.hub_url}{why}: {exc}."})
        content = res.content
        if method == "GET" and pathname == "/api/projects" and res.status_code == 200 and platform_role_restricted(
                request.scope):
            try:
                content = json.dumps(only_allowed_projects(request, res.json()), ensure_ascii=False).encode("utf-8")
            except ValueError:
                content = b'{"items": []}'
        return Response(
            content=content,
            status_code=res.status_code,
            media_type="application/json",
            headers={"cache-control": "no-store"},
        )

    return router


async def _body(request: Request) -> Any:
    try:
        return await request.json()
    except Exception:
        return None


def project_for_workspace(workspace: str, projects: list[dict[str, Any]]) -> str:
    """The project whose repository holds *workspace* (the deepest, if they nest), or ""."""
    if not workspace:
        return ""

    def norm(path: str) -> str:
        return os.path.normcase(os.path.realpath(os.path.expanduser(path)))

    ws = norm(workspace)
    best, depth = "", -1
    for project in projects:
        pid, repo = str(project.get("project_id") or ""), str(project.get("repo_path") or "")
        if not pid or not repo or not PROJECT_ID.match(pid):
            continue
        root = norm(repo)
        if (ws == root or ws.startswith(root.rstrip(os.sep) + os.sep)) and len(root) > depth:
            best, depth = pid, len(root)
    return best


def _forms(path: Any) -> set[str]:
    """A path as written and as resolved (symlinks, junctions), to compare it with another."""
    text = str(path or "").strip()
    if not text:
        return set()
    text = os.path.expanduser(text)
    # Each from what was written: `abspath` drops a `..` without following the symlink before it (`link/..`).
    return {os.path.normcase(os.path.abspath(text)), os.path.normcase(os.path.realpath(text))}


def nda_projects_of(workspace: str, projects: list[dict[str, Any]]) -> list[str]:
    """The confidential projects whose repository, vault or index folder is *workspace*, holds it or lies inside it: from
    the folder above an NDA repository its files are one `read` away. The engine's rule (`confidential_owner`)."""
    ws = _forms(workspace)

    def within(paths: set[str], roots: set[str]) -> bool:
        return any(p == r or p.startswith(r.rstrip(os.sep) + os.sep) for p in paths for r in roots)

    out = []
    for project in projects:
        if not ws or project.get("confidential") is False:
            continue
        index = str(project.get("index_db_path") or "").strip()
        folders = (project.get("repo_path"), project.get("vault_path"), os.path.dirname(index) if index else "")
        if any(roots and (within(ws, roots) or within(roots, ws)) for roots in map(_forms, folders)):
            out.append(str(project.get("project_id") or ""))
    return out


def projects_on_disk(files: list[Path]) -> Optional[list[dict[str, Any]]]:
    """The projects of the registries in *files* (`hub.db`), opened read only as the engine does; None if one can't
    be read. A record from before `confidential` existed is a normal project, as the hub and the engine take it."""
    projects: list[dict[str, Any]] = []
    for db in {path.resolve() for path in files}:
        posix = "/" + db.as_posix() if db.drive[1:2] == ":" else db.as_posix()  # D:/x → /D:/x; //server/x stays
        uri = "file://" + urllib.parse.quote(posix, safe="/:") + "?mode=ro"
        try:
            with contextlib.closing(sqlite3.connect(uri, uri=True, timeout=1.0)) as conn:
                rows = conn.execute("SELECT record_json FROM projects")
                projects += [{"confidential": False, **json.loads(row[0])} for row in rows]
        except (sqlite3.Error, OSError, ValueError, TypeError):  # also one without its table: the hub creates it when it starts
            return None
    return projects


#: What `SessionProjects.nda` answers when there is a registry of projects but it can't be read: any chat may be NDA.
REGISTRY_UNREADABLE = "(registro de proyectos de Context Kernel ilegible)"


class SessionProjects:
    """Which Context Kernel project a chat works on, for OmniLLm's usage ledger (`X-OmniLLm-Project`): the one chosen
    in the chat when it is just one, else the project whose repository holds its workspace. The hub's project list is
    kept `TTL_S` seconds; with the hub down, the last one read is used."""

    TTL_S = 60.0
    RETRY_S = 5.0  # a hub that didn't answer is asked again soon

    def __init__(self, hub: "HubService", projects_file: Callable[[], str]) -> None:
        self.hub = hub
        self.projects_file = projects_file
        self._last: Optional[list[dict[str, Any]]] = None
        self._again = float("-inf")  # when to ask the hub again (`time.monotonic`)

    async def _read(self) -> Optional[list[dict[str, Any]]]:
        """The hub's projects, or those of its registry on this disk when it doesn't answer (down, slow, another
        token); None when neither could ever be read."""
        if time.monotonic() < self._again:
            return self._last
        read: Optional[list[dict[str, Any]]]
        try:
            async with self.hub.client(timeout=2.0) as c:
                res = await c.get("/api/projects")
            data = res.json() if res.status_code < 400 else None
            found = data.get("items", data.get("projects")) if isinstance(data, dict) else None
            read = found if isinstance(found, list) else None  # without a list it isn't the hub: another service answered
            if read and not all(isinstance(p, dict) and p.get("project_id") for p in read):  # nor with a list of its own
                read = None
        except Exception:  # noqa: BLE001 - no hub
            read = None
        # An empty list may also be another service's: the registry on this disk, if any, has the last word.
        files = [] if read else [db for db in self.hub.registry_files() if db.exists()]
        if files:
            read = await asyncio.to_thread(projects_on_disk, files)
        if read is not None:
            self._last = read
        self._again = time.monotonic() + (self.RETRY_S if read is None and files else self.TTL_S)
        return self._last

    async def _projects(self) -> list[dict[str, Any]]:
        return await self._read() or []

    async def nda(self, session_id: str, workspace: str) -> list[str]:
        """The confidential (NDA) projects among those this chat consults: the ones its workspace is in, holds or shares
        a folder with, and the ones chosen in it. Fail closed: with a registry that can't be read, any chat counts."""
        chosen = selection_of(self.projects_file(), session_id) if SESSION_ID.match(session_id or "") else []
        items = await self._read()
        if items is None:
            # What was chosen counts too, but nobody knows whether it is NDA: it doesn't mark the chat (`turn_nda`).
            unreadable = [REGISTRY_UNREADABLE] if chosen or any(db.exists() for db in self.hub.registry_files()) else []
            return sorted({*chosen, *unreadable})
        by_id = {str(p.get("project_id")): p for p in items if isinstance(p, dict)}
        ids = {i for i in chosen if i in by_id and by_id[i].get("confidential") is not False}
        return sorted(ids | set(nda_projects_of(workspace, list(by_id.values()))))

    async def of_folder(self, folder: str) -> str:
        """The project whose repository holds *folder*, "" if none; `REGISTRY_UNREADABLE` when it can't be known."""
        items = await self._read()
        if items is None and any(db.exists() for db in self.hub.registry_files()):
            return REGISTRY_UNREADABLE
        return project_for_workspace(folder, items or [])

    async def resolve(self, session_id: str, workspace: str) -> str:
        chosen = selection_of(self.projects_file(), session_id) if SESSION_ID.match(session_id or "") else []
        if len(chosen) == 1:
            return chosen[0]
        return project_for_workspace(workspace, await self._projects())


def confidential_checker(get_config: Callable[[], Any], get_endpoint: Callable[[], Any]) -> Callable[[], bool]:
    """Whether this MicroHarness runs a confidential session: Context Kernel confidential on and a verified local model."""

    def check() -> bool:
        cfg = get_config()
        try:
            endpoint = get_endpoint()
        except Exception:
            endpoint = None
        return is_verified_confidential_session(bool(getattr(cfg, "ck_confidential", False)), endpoint)

    return check


def guard_nda_projects(harness: Any) -> None:
    """The NDA rule of the web chats for the modes without one (console, headless): it reads the hub's registry, without
    starting the hub."""
    cfg = harness.get_config()
    hub = HubService(os.environ.get("CK_HUB_URL") or cfg.ck_hub_url or DEFAULT_HUB_URL,
                     cfg.ck_repo_dir or os.environ.get("CK_REPO_DIR", ""), autostart=False)
    harness.nda_resolver = SessionProjects(hub, lambda: chat_projects_file(dict(os.environ))).nda


def create_context_kernel_router(harness: Any, endpoint_provider: Callable[[], Any]) -> tuple[APIRouter, HubService]:
    """The `/api/ck` router for an `AgentHarness`, with the hub service it starts (stop it on shutdown)."""
    cfg = harness.get_config()
    hub = HubService(
        os.environ.get("CK_HUB_URL") or cfg.ck_hub_url or DEFAULT_HUB_URL,
        cfg.ck_repo_dir or os.environ.get("CK_REPO_DIR", ""),
        autostart=cfg.ck_hub_autostart and os.environ.get("CK_HUB_AUTOSTART", "1") != "0",
    )

    def refresh() -> None:
        # Settings may change while running: pick up the checkout and autostart before each use.
        current = harness.get_config()
        hub.hub_url = (os.environ.get("CK_HUB_URL") or current.ck_hub_url or DEFAULT_HUB_URL).rstrip("/")
        hub.repo_dir = current.ck_repo_dir or os.environ.get("CK_REPO_DIR", "")
        host = urlsplit(hub.hub_url).hostname or ""
        hub.autostart = (
            current.ck_hub_autostart and os.environ.get("CK_HUB_AUTOSTART", "1") != "0" and is_loopback_host(host)
        )

    original_ensure = hub.ensure

    async def ensure() -> bool:
        refresh()
        return await original_ensure()

    hub.ensure = ensure  # type: ignore[method-assign]

    def resolved():
        # A confidential session's requests to OmniLLm's router carry `X-OmniLLm-Confidencial: 1` (spec drafts too).
        return harness.session_endpoint(harness.resolve_endpoint(endpoint_provider()), harness.get_config())

    async def complete(system: str, user: str, max_tokens: int, private: bool = False) -> tuple[str, str]:
        ep = resolved()
        if not ep.ready or not ep.base_url:
            raise RuntimeError(ep.reason or "no hay un modelo configurado")
        if private:
            models, _ = await harness.nda_models(ep)
            ep_private = await harness.private_endpoint(ep) if ep.model in {m["id"] for m in models} else None
            if ep_private is None:
                raise RuntimeError(f"[confidencial] tu cuenta está marcada NDA y «{ep.model}» no es un modelo privado")
            ep = ep_private
        text = await harness.complete_text(ep, system, user, max_tokens=max_tokens, temperature=0.2, timeout=180.0)
        return text, f"{ep.provider_name}/{ep.model}"

    def workspace_of(session_id: str) -> Optional[str]:
        sess = harness.sessions.get_session(session_id)
        return (sess.workspace or None) if sess else None

    def owner_of(session_id: str) -> str:
        sess = harness.sessions.get_session(session_id)
        return sess.owner if sess else ""

    session_projects = SessionProjects(hub, lambda: chat_projects_file(dict(os.environ)))
    harness.project_resolver = session_projects.resolve
    harness.nda_resolver = session_projects.nda
    harness.folder_project = session_projects.of_folder

    router = create_ck_hub_router(
        hub,
        is_confidential=confidential_checker(harness.get_config, resolved),
        complete=complete,
        session_workspace=workspace_of,
        session_owner=owner_of,
    )
    return router, hub
