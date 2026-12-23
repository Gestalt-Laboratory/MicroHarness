"""Standalone CLI and independent FastAPI + SPA server entrypoint for micro_harness."""
from __future__ import annotations

import argparse
import asyncio
import os
import secrets
import string
import sys
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any, Iterable, Literal, Optional

import uvicorn
from fastapi import FastAPI, HTTPException, Query
from fastapi.responses import FileResponse
from fastapi.staticfiles import StaticFiles

from micro_harness.ck_hub import create_context_kernel_router, guard_nda_projects
from micro_harness.command_env import hide_environ
from micro_harness.engine import AgentHarness, EndpointInfo
from micro_harness.local_only import (
    MICROHARNESS_LAN_TOKEN_COOKIE,
    LocalOnlyMiddleware,
    build_allowed_origins,
    get_lan_ipv4_addresses,
    install_uvicorn_token_log_filter,
    is_loopback_host,
    print_lan_access_banner,
    resolve_lan_tls_config,
)
from micro_harness.router import create_agent_router
from micro_harness.updater import UpdateManager, create_updates_router
from micro_harness.version import APP_NAME as MH_APP_NAME, APP_VERSION as MH_APP_VERSION, GITHUB_REPO as MH_GITHUB_REPO


def is_frozen() -> bool:
    return bool(getattr(sys, "frozen", False))


def bundle_root() -> Path:
    return Path(getattr(sys, "_MEIPASS", Path(__file__).resolve().parents[1]))


def default_standalone_agent_dir() -> Path:
    if is_frozen():
        if sys.platform == "win32":
            local_app = Path(os.environ.get("LOCALAPPDATA", Path.home()))
            return local_app / "MicroHarness" / "data"
        if sys.platform == "darwin":
            return Path.home() / "Library" / "Application Support" / "MicroHarness" / "data"
        xdg_data = Path(os.environ.get("XDG_DATA_HOME", Path.home() / ".local" / "share"))
        return xdg_data / "micro-harness" / "data"
    return Path.home() / ".micro_harness"


def resolve_frontend_dist() -> Path:
    bundled = bundle_root() / "frontend" / "dist"
    if bundled.exists():
        return bundled
    return Path(__file__).resolve().parents[1] / "frontend" / "dist"


# Routes only this machine may use when the UI is exposed on the LAN (with MICROHARNESS_LAN_TOKEN): they start MCP
# servers, browse the disk, or set commands, paths and URLs (`PUT /api/agent/config`: strict_checks, ck_repo_dir,
# ck_hub_url, strict_audit_log, provider URLs; trusting a workspace loads its instructions and skills).
# A `METHOD /prefix` entry restricts only that method: the LAN UI can still read the settings.
LAN_RESTRICTED_PREFIXES: tuple[str, ...] = (
    "/api/agent/mcp",
    "/api/fs/browse",
    "/api/ck/specs-draft",
    "PUT /api/agent/config",
    "POST /api/agent/workspace/trust",
    # Administration that only a person at this machine (or a Plataforma administrator) may do.
    "PUT /api/agent/prompts",
    "POST /api/agent/prompts",
    "POST /api/agent/providers",
    "PUT /api/agent/skills",
    "DELETE /api/agent/skills",
    "POST /api/updates",
    "PUT /api/updates",
)


def build_standalone_app(
    agent_dir: Path,
    workspace: Path,
    base_url: str = "http://127.0.0.1:8080/v1",
    model: str = "default",
    api_key: str = "",
    frontend_dist: Optional[Path] = None,
    allowed_hosts: Iterable[str] = (),
    allowed_origins: Iterable[str] = (),
) -> FastAPI:
    harness = AgentHarness(agent_dir=agent_dir, default_workspace=workspace)
    ep = EndpointInfo(
        base_url=base_url,
        model=model,
        api_key=api_key,
        engine="standalone",
        ready=bool(base_url),
    )
    updater = UpdateManager(
        app_name=MH_APP_NAME,
        current_version=MH_APP_VERSION,
        github_repo=MH_GITHUB_REPO,
        data_dir=agent_dir,
        is_frozen_fn=is_frozen,
        project_root=Path(__file__).resolve().parents[1],
    )

    ck_router, ck_hub = create_context_kernel_router(harness, lambda: ep)

    @asynccontextmanager
    async def lifespan(_app: FastAPI):
        updater.startup_check_and_maybe_update()
        try:
            yield
        finally:
            ck_hub.stop()
            await harness.close()
            await updater.stop()

    # No /docs nor /redoc: they run a script from a CDN in this origin, which can do whatever the UI can.
    app = FastAPI(title="MicroHarness Standalone", version=MH_APP_VERSION, lifespan=lifespan,
                  docs_url=None, redoc_url=None, openapi_url=None)
    # No CORS: the UI is served from the same origin (in development, through Vite's proxy).
    # Extra hosts to open it from another machine: MICROHARNESS_ALLOWED_HOSTS=my-pc.local,192.168.1.20
    app.add_middleware(
        LocalOnlyMiddleware,
        extra_hosts=list(allowed_hosts),
        env_var="MICROHARNESS_ALLOWED_HOSTS",
        allowed_origins=list(allowed_origins),
        origins_env_var="MICROHARNESS_ALLOWED_ORIGINS",
        auth_token_env_var="MICROHARNESS_LAN_TOKEN",
        lan_restricted_prefixes=LAN_RESTRICTED_PREFIXES,
        cookie_name=MICROHARNESS_LAN_TOKEN_COOKIE,
        # Set by a host that supervises MicroHarness (the Plataforma): only it may call this service.
        internal_token_env_var="MICROHARNESS_INTERNAL_TOKEN",
    )

    @app.get("/api/app/mode")
    async def app_mode() -> dict[str, Any]:
        return {
            "mode": "microharness",
            "name": MH_APP_NAME,
            "version": MH_APP_VERSION,
            "lan_token_enabled": bool(os.environ.get("MICROHARNESS_LAN_TOKEN", "").strip()),
        }

    @app.get("/api/fs/browse")
    async def fs_browse(
        path: str = Query(default=""),
        mode: Literal["file", "folder"] = Query(default="folder"),
        extensions: str = Query(default=""),
    ) -> dict[str, Any]:
        def _browse() -> dict[str, Any]:
            if os.name == "nt":
                drives = [f"{d}:\\" for d in string.ascii_uppercase if os.path.exists(f"{d}:\\")]
            else:
                drives = ["/"]

            home = Path.home()
            candidates: list[tuple[str, Path]] = []
            if os.name != "nt":
                candidates.append(("Inicio", home))
            candidates.extend(
                [
                    ("Escritorio", home / "Desktop"),
                    ("Documentos", home / "Documents"),
                    ("Descargas", home / "Downloads"),
                ]
            )
            if sys.platform == "darwin":
                candidates.append(("Volúmenes", Path("/Volumes")))
            elif os.name != "nt":
                candidates.extend([("Montajes (/mnt)", Path("/mnt")), ("Discos (/media)", Path("/media"))])

            shortcuts: list[dict[str, str]] = []
            seen: set[str] = set()
            for lbl, p in candidates:
                if p.exists() and p.is_dir():
                    norm = str(p).rstrip("\\/").lower()
                    if norm not in seen:
                        seen.add(norm)
                        shortcuts.append({"label": lbl, "path": str(p)})

            ext_set = {
                e.strip().lower() if e.strip().startswith(".") else f".{e.strip().lower()}"
                for e in extensions.split(",")
                if e.strip()
            }
            raw_path = path.strip()
            if not raw_path:
                return {
                    "current_path": "",
                    "parent_path": "",
                    "drives": drives,
                    "shortcuts": shortcuts,
                    "entries": [{"name": drv, "path": drv, "is_dir": True, "size_bytes": 0} for drv in drives],
                }

            target = Path(raw_path).expanduser()
            if target.is_file():
                target = target.parent
            if not target.exists() or not target.is_dir():
                raise HTTPException(status_code=400, detail=f"La carpeta no existe: {raw_path}")

            resolved = target.resolve()
            parent = str(resolved.parent) if resolved.parent != resolved else ""
            dirs: list[dict[str, Any]] = []
            files: list[dict[str, Any]] = []
            with os.scandir(resolved) as it:
                for entry in it:
                    try:
                        is_dir = entry.is_dir(follow_symlinks=False)
                    except OSError:
                        continue
                    if is_dir:
                        dirs.append({"name": entry.name, "path": entry.path, "is_dir": True, "size_bytes": 0})
                    elif mode == "file":
                        if ext_set and Path(entry.name).suffix.lower() not in ext_set:
                            continue
                        try:
                            sz = entry.stat(follow_symlinks=False).st_size
                        except OSError:
                            sz = 0
                        files.append({"name": entry.name, "path": entry.path, "is_dir": False, "size_bytes": sz})
            dirs.sort(key=lambda x: x["name"].lower())
            files.sort(key=lambda x: x["name"].lower())
            return {
                "current_path": str(resolved),
                "parent_path": parent,
                "drives": drives,
                "shortcuts": shortcuts,
                "entries": [*dirs, *files],
            }

        return await asyncio.to_thread(_browse)

    app.include_router(create_agent_router(harness, lambda: ep), prefix="/api/agent")
    app.include_router(ck_router, prefix="/api/ck")
    app.include_router(create_updates_router(updater), prefix="/api/updates")
    app.state.harness = harness
    app.state.updater = updater

    dist = frontend_dist or resolve_frontend_dist()
    if dist.exists():
        assets_dir = dist / "assets"
        if assets_dir.exists():
            app.mount("/assets", StaticFiles(directory=assets_dir), name="assets")

        dist_root = dist.resolve()

        @app.get("/{full_path:path}")
        async def serve_spa(full_path: str):
            if full_path.startswith("api/"):
                raise HTTPException(status_code=404, detail="Endpoint no encontrado")
            # uvicorn decodes %2e/%2f and pathlib drops the base for absolute paths ("//etc/passwd"):
            # serve only files that resolve inside dist.
            candidate = (dist_root / full_path.lstrip("/\\")).resolve()
            if full_path and candidate.is_relative_to(dist_root) and candidate.is_file():
                return FileResponse(candidate)
            index_file = dist_root / "index.html"
            if index_file.exists():
                # Always revalidated: a cached index.html keeps loading the previous build's bundle after an update
                # (the bundles under /assets carry a content hash, so those can stay cached).
                return FileResponse(index_file, headers={"Cache-Control": "no-cache"})
            raise HTTPException(status_code=404, detail="Frontend no compilado")

    return app


async def run_interactive_cli(
    agent_dir: Path,
    workspace: Path,
    base_url: str,
    model: str,
    api_key: str,
) -> None:
    harness = AgentHarness(agent_dir=agent_dir, default_workspace=workspace)
    guard_nda_projects(harness)
    ep = EndpointInfo(base_url=base_url, model=model, api_key=api_key, engine="standalone", ready=True)
    session = harness.sessions.create_session(title="CLI Session", workspace=str(workspace))

    print(f"MicroHarness — tu harness ligero y transparente -> {base_url} [{model}]")
    print(f"Workspace: {workspace} | Config/Prompts: {agent_dir}")
    print(f"Modo de permisos: {harness.get_config().permission_mode}")
    print("Comandos: /mode <strict|balanced|allow_all> | /skills | /browser | /prompts | /mcp | /compact | /exit\n")

    async def _cli_permission_prompt(req: dict[str, Any]) -> tuple[str, str]:
        print(f"\n[PERMISO · {req.get('risk')}] {req.get('summary')}", flush=True)
        ans = (await asyncio.to_thread(input, "Permitir? [s]í / [a] siempre en sesión / [n]o: ")).strip().lower()
        if ans in ("s", "si", "sí", "y", "yes", ""):
            return "allow_once", ""
        if ans in ("a", "always", "sesion", "sesión"):
            return "allow_session", ""
        reason = (await asyncio.to_thread(input, "Motivo opcional: ")).strip()
        return "deny", reason

    try:
        while True:
            try:
                user_input = input("tu> ").strip()
            except (EOFError, KeyboardInterrupt):
                print()
                break
            if not user_input:
                continue
            if user_input in ("/exit", "/quit"):
                break
            if user_input.startswith("/mode"):
                parts = user_input.split(maxsplit=1)
                cfg = harness.get_config()
                if len(parts) == 1:
                    print(f"Modo actual: {cfg.permission_mode} (strict | balanced | allow_all)\n")
                    continue
                target_mode = parts[1].strip().lower()
                if target_mode not in ("strict", "balanced", "allow_all"):
                    print("Modo inválido. Usa: strict, balanced o allow_all\n")
                    continue
                cfg.permission_mode = target_mode  # type: ignore[assignment]
                harness.save_config(cfg)
                print(f"Modo de permisos cambiado a: {target_mode}\n")
                continue
            if user_input == "/skills":
                skills = harness.skills.list_skills(workspace)
                if not skills:
                    print("Sin skills guardadas.\n")
                else:
                    for sk in skills:
                        print(f"- {sk.name} [{sk.scope}, enabled={sk.enabled}]: {sk.description} -> {sk.file_path}")
                    print()
                continue
            if user_input == "/browser":
                st = harness.browser.get_state()
                print(f"Navegador: running={st['running']} headless={st['headless']} url={st['url'] or '-'}\n")
                continue
            if user_input == "/prompts":
                for p in harness.prompts.list_prompts():
                    print(f"- {p.name}: {p.file_path} (custom={p.is_customized})")
                continue
            if user_input == "/mcp":
                schemas, discovered, errs = await harness.mcp.discover_all_tools()
                print(f"MCP tools ({len(schemas)}): {[t.qualified_name for t in discovered]}")
                for e in errs:
                    print(f"WARN: {e}")
                continue
            if user_input == "/compact":
                await harness.compact_session(session.id, ep)
                print("[Sesión compactada]\n")
                continue

            async for ev in harness.run_turn(
                session.id,
                user_input,
                ep,
                permission_callback=_cli_permission_prompt,  # type: ignore[arg-type]
            ):
                t = ev.get("type")
                if t == "thinking_delta":
                    pass
                elif t == "text_delta":
                    print(ev.get("delta", ""), end="", flush=True)
                elif t == "tool_call":
                    print(f"\n[tool -> {ev.get('name')}] {ev.get('arguments')}", flush=True)
                elif t == "tool_result":
                    preview = str(ev.get("output") or "")[:300]
                    print(f"[result ok={ev.get('ok')}] {preview}\n", flush=True)
                elif t == "info":
                    print(f"\n[INFO] {ev.get('message')}\n", flush=True)
                elif t == "error":
                    print(f"\n[ERROR] {ev.get('error')}\n", flush=True)
            print("\n")
    finally:
        await harness.close(keep_leftovers=True)


def ensure_lan_token_for_host(host: str) -> str:
    """Ensure MICROHARNESS_LAN_TOKEN is set when binding to a non-loopback address."""
    if is_loopback_host(host):
        return ""
    existing = os.environ.get("MICROHARNESS_LAN_TOKEN", "").strip()
    if existing:
        return existing
    token = secrets.token_urlsafe(32)
    os.environ["MICROHARNESS_LAN_TOKEN"] = token
    print(
        f"[MicroHarness] Binding fuera de loopback ({host}): "
        "token LAN generado automáticamente en MICROHARNESS_LAN_TOKEN."
    )
    return token


def main() -> None:
    hide_environ()  # the commands of the agent are its children: they would read its tokens from /proc
    if "--headless" in sys.argv[1:]:
        # One turn without UI, JSON lines on stdout (micro_harness/headless.py; `--headless --help` lists its options).
        from micro_harness.headless import main as headless_main

        sys.exit(headless_main(sys.argv[1:]))
    parser = argparse.ArgumentParser(description="MicroHarness — Standalone Agentic Harness")
    parser.add_argument("--base-url", default="http://127.0.0.1:8080/v1", help="OpenAI-compatible /v1 endpoint")
    parser.add_argument("--model", default="default", help="Model ID")
    parser.add_argument("--api-key", default="", help="Optional API key")
    parser.add_argument("--workspace", default=".", help="Working directory")
    parser.add_argument("--agent-dir", default="", help="Directory for prompts, MCP config & JSONL sessions")
    parser.add_argument("--serve", action="store_true", help="Run standalone FastAPI + Web UI server instead of CLI")
    parser.add_argument("--headless", action="store_true", help="One turn without UI, JSON lines on stdout (see --headless --help)")
    parser.add_argument("--host", default="127.0.0.1")
    parser.add_argument("--port", type=int, default=8787)
    parser.add_argument("--no-tls", action="store_true", help="Disable auto-TLS when binding beyond loopback")
    parser.add_argument("--ssl-certfile", default="", help="Path to TLS certificate PEM file")
    parser.add_argument("--ssl-keyfile", default="", help="Path to TLS private key PEM file")
    args = parser.parse_args()

    agent_dir = Path(args.agent_dir).expanduser() if args.agent_dir else default_standalone_agent_dir()
    workspace = Path(args.workspace).expanduser().resolve()

    if args.serve:
        install_uvicorn_token_log_filter(env_vars=("MICROHARNESS_LAN_TOKEN", "OMNILLM_LAN_TOKEN"))
        uv_kwargs: dict[str, Any] = {}
        allowed_hosts = [args.host]
        allowed_origins: list[str] = []
        if not is_loopback_host(args.host):
            lan_token = ensure_lan_token_for_host(args.host)
            probe_host = "127.0.0.1" if args.host in ("0.0.0.0", "::", "") else args.host
            lan_ips = get_lan_ipv4_addresses()
            allowed_hosts.extend(lan_ips)
            tls_info = resolve_lan_tls_config(
                agent_dir / "tls",
                extra_hosts=[args.host, probe_host, *lan_ips],
                no_tls=args.no_tls,
                ssl_certfile=args.ssl_certfile,
                ssl_keyfile=args.ssl_keyfile,
            )
            scheme = "https" if tls_info else "http"
            origin_hosts = [
                *os.environ.get("MICROHARNESS_ALLOWED_HOSTS", "").split(","),
                *allowed_hosts,
                probe_host,
                "127.0.0.1",
                "localhost",
                "::1",
            ]
            allowed_origins = build_allowed_origins(origin_hosts, args.port, schemes=(scheme,))
            print_lan_access_banner("MicroHarness", args.host, probe_host, args.port, lan_token, tls_info)
            if tls_info:
                uv_kwargs["ssl_certfile"] = str(tls_info[0])
                uv_kwargs["ssl_keyfile"] = str(tls_info[1])
        app = build_standalone_app(
            agent_dir,
            workspace,
            args.base_url,
            args.model,
            args.api_key,
            allowed_hosts=allowed_hosts,
            allowed_origins=allowed_origins,
        )
        # An open turn doesn't keep the server up: it is cancelled, and its command with it, before whoever stops us kills.
        uvicorn.run(app, host=args.host, port=args.port, timeout_graceful_shutdown=2, **uv_kwargs)
    else:
        asyncio.run(run_interactive_cli(agent_dir, workspace, args.base_url, args.model, args.api_key))


if __name__ == "__main__":
    main()
