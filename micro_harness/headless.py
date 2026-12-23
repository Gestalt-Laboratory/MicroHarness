"""Headless JSON mode: one agent turn without UI, its events as JSON lines on stdout.

The equivalent of ``dsh headless --json`` for scripts and evaluations (Context Kernel's ``bench/agent_eval``)::

    python -m micro_harness --headless --json --workspace <dir> [--mcp-config servers.json] [--strict]
        [--no-context-engine] [--turn-mode auto|consulta|cambio] [--checks checks.json] [--allowed-scope PATH]...
        [--audit-log FILE] [--max-steps N] [--agent-dir DIR] --base-url URL --model ID
        [--api-key-env VAR | --api-key KEY] [--api-format openai|anthropic] "<prompt>" | -

It never opens a browser and never asks for permissions (``allow_all``; any confirmation that still came up would be
refused), trusts the workspace so its ``AGENTS.md``/``CLAUDE.md`` are read, and changes none of the user's saved
settings: the config and the MCP servers live only in this process (``AgentHarness.use_config``,
``MCPManager.use_servers``) and, without ``--agent-dir``, the sessions go to a temporary folder deleted at the end.

Output, one JSON object per line: the turn's events as ``run_turn`` yields them (``system_prompt``, ``step_start``,
``tool_call``, ``tool_result`` — ``blocked: true`` when the strict gate or the profile refused it —, ``usage`` with the
turn's running totals, ``info``, ``strict_state``, ``error``, ``done`` without the session), without the token deltas
unless ``--include-deltas``; then one ``summary`` line (``HeadlessSummary``). The exit code is 1 if any ``error`` event
was emitted (the summary carries the first one), 2 for bad arguments, else 0.
"""
from __future__ import annotations

import argparse
import asyncio
import contextlib
import json
import os
import signal
import sys
import tempfile
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import IO, Any, Optional

from micro_harness.ck_hub import guard_nda_projects
from micro_harness.engine import AgentHarness, EndpointInfo
from micro_harness.mcp_client import MCPServerConfig

DELTA_EVENTS = frozenset({"text_delta", "thinking_delta"})


@dataclass
class HeadlessSummary:
    """What a turn did, from its events: the last line of the headless output."""

    answer: str = ""
    steps: int = 0
    tool_calls: int = 0
    tool_errors: int = 0
    blocked: int = 0
    tools: dict[str, int] = field(default_factory=dict)
    prompt_tokens: int = 0
    output_tokens: int = 0
    cache_read_tokens: int = 0
    # False when a step reported no prompt tokens (the provider gave no usage).
    usage_complete: bool = True
    error: Optional[str] = None
    errors: int = 0
    strict: Optional[dict[str, Any]] = None
    _step_text: list[str] = field(default_factory=list)
    # The step's `usage` came: text after it is the engine's own addition to that step's answer (the question the
    # strict mode's `ask_user` waits for, when the model left it out).
    _step_closed: bool = False
    _last_text: str = ""
    _last_prompt: int = 0

    def add(self, ev: dict[str, Any]) -> None:
        t = ev.get("type")
        if t == "step_start":
            self._step_text = []
            self._step_closed = False
        elif t == "text_delta":
            self._step_text.append(str(ev.get("delta") or ""))
            if self._step_closed:
                self._last_text = "".join(self._step_text).strip()
        elif t == "usage":
            self._step_closed = True
            # `usage` closes a model step and carries the turn's running totals.
            self.steps += 1
            prompt = int(ev.get("prompt_tokens") or 0)
            if prompt <= self._last_prompt:
                self.usage_complete = False
            self._last_prompt = prompt
            self.prompt_tokens = prompt
            self.output_tokens = int(ev.get("output_tokens") or 0)
            self.cache_read_tokens = int(ev.get("cache_read_tokens") or 0)
            text = "".join(self._step_text).strip()
            if text:
                self._last_text = text
        elif t == "tool_call":
            self.tool_calls += 1
            name = str(ev.get("name") or "?")
            self.tools[name] = self.tools.get(name, 0) + 1
        elif t == "tool_result":
            if not ev.get("ok"):
                self.tool_errors += 1
            if ev.get("blocked"):
                self.blocked += 1
        elif t == "strict_state":
            self.strict = {k: v for k, v in ev.items() if k != "type"}
        elif t == "error":
            self.errors += 1
            if self.error is None:
                self.error = str(ev.get("error") or "error")

    def to_dict(self, seconds: float) -> dict[str, Any]:
        return {
            "type": "summary",
            "end": "error" if self.errors else "done",
            "answer": self._last_text,
            "steps": self.steps,
            "tool_calls": self.tool_calls,
            "tool_errors": self.tool_errors,
            "blocked": self.blocked,
            "tools": self.tools,
            "usage": {
                "prompt_tokens": self.prompt_tokens,
                "output_tokens": self.output_tokens,
                "cache_read_tokens": self.cache_read_tokens,
                "complete": self.usage_complete,
            },
            "error": self.error,
            "strict": self.strict,
            "seconds": round(seconds, 1),
        }


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(
        prog="python -m micro_harness --headless",
        description="Una ejecución sin interfaz: un turno del agente, sus eventos como líneas JSON.",
    )
    p.add_argument("--headless", action="store_true", help="(este modo)")
    p.add_argument("--json", action="store_true", help="salida en líneas JSON (la única que hay)")
    p.add_argument("--workspace", default=".", help="directorio de trabajo del agente")
    p.add_argument("--agent-dir", default="", help="carpeta de prompts y sesiones (por defecto, una temporal)")
    p.add_argument("--base-url", default="http://127.0.0.1:8080/v1", help="endpoint del modelo")
    p.add_argument("--model", default="default")
    p.add_argument("--api-format", choices=("openai", "anthropic"), default="openai",
                   help="openai: Chat Completions; anthropic: API Messages")
    p.add_argument("--api-key", default="", help="clave (mejor --api-key-env: la línea de órdenes es visible)")
    p.add_argument("--api-key-env", default="", help="variable de entorno con la clave")
    p.add_argument("--mcp-config", default="",
                   help="JSON con los servidores MCP: lista de MCPServerConfig o {\"mcpServers\": {...}}")
    p.add_argument("--strict", action="store_true", help="modo estricto (fases, compuertas, perfil, auditoría)")
    p.add_argument("--no-context-engine", action="store_true",
                   help="ciclo estricto sin el motor de Context Kernel (sin contexto inicial ni citas)")
    p.add_argument("--turn-mode", choices=("auto", "consulta", "cambio"), default="auto")
    p.add_argument("--checks", default="", help="JSON con las comprobaciones de VERIFICAR [{name, command, args, cwd}]")
    p.add_argument("--allowed-scope", action="append", default=[], metavar="PATH",
                   help="alcance máximo que un plan puede editar (repetible: una ruta por opción)")
    p.add_argument("--audit-log", default="", help="registro de auditoría del modo estricto")
    p.add_argument("--max-session-tokens", type=int, default=0, help="tope de contexto del modo estricto")
    p.add_argument("--max-tool-output-chars", type=int, default=0, help="recorte de salidas del modo estricto")
    p.add_argument("--ck-server-name", default="context-kernel", help="servidor MCP del motor")
    p.add_argument("--confidential", action="store_true",
                   help="sesión confidencial de Context Kernel (sólo vale con un modelo local verificado: "
                        "--local-engine o el router de OmniLLm en 127.0.0.1:7870)")
    p.add_argument("--local-engine", action="store_true",
                   help="el endpoint es un motor local, no un proxy (necesario para --confidential salvo con el "
                        "router de OmniLLm)")
    p.add_argument("--max-steps", type=int, default=20)
    p.add_argument("--max-tokens", type=int, default=8192, help="salida máxima por petición")
    p.add_argument("--temperature", type=float, default=0.3)
    p.add_argument("--skills", action="store_true", help="ofrece la herramienta skill (apagada por defecto)")
    p.add_argument("--include-deltas", action="store_true", help="emite también text_delta/thinking_delta")
    p.add_argument("prompt", help="la petición; «-» la lee de la entrada estándar")
    return p


def load_mcp_servers(path: Path) -> list[MCPServerConfig]:
    raw = json.loads(path.read_text(encoding="utf-8"))
    if isinstance(raw, dict) and isinstance(raw.get("mcpServers"), dict):
        return [
            MCPServerConfig.model_validate(
                {"name": name, "transport": "http" if cfg.get("url") else "stdio", **cfg}
            )
            for name, cfg in raw["mcpServers"].items()
            if isinstance(cfg, dict)
        ]
    if isinstance(raw, list):
        return [MCPServerConfig.model_validate(item) for item in raw]
    raise ValueError("Formato de servidores MCP no reconocido: una lista o {\"mcpServers\": {...}}.")


def load_checks(path: Path) -> list[dict[str, Any]]:
    raw = json.loads(path.read_text(encoding="utf-8"))
    if not isinstance(raw, list) or not all(isinstance(c, dict) and c.get("command") for c in raw):
        raise ValueError("Las comprobaciones son una lista de objetos con `command`.")
    return raw


def _emit(out: IO[str], obj: dict[str, Any]) -> None:
    out.write(json.dumps(obj, ensure_ascii=False, default=str) + "\n")
    out.flush()


async def _deny_permission(_req: dict[str, Any]) -> tuple[str, str]:
    return "deny", "modo headless: no hay a quién preguntar"


async def run_headless(args: argparse.Namespace, out: IO[str], stdin: Optional[IO[str]] = None) -> int:
    start = time.monotonic()
    summary = HeadlessSummary()

    def fail(message: str, code: int = 2) -> int:
        summary.add({"type": "error", "error": message})
        _emit(out, {"type": "error", "error": message})
        _emit(out, summary.to_dict(time.monotonic() - start))
        return code

    prompt = (stdin or sys.stdin).read() if args.prompt == "-" else args.prompt
    if not prompt.strip():
        return fail("La petición está vacía.")
    ws = Path(args.workspace).expanduser().resolve()
    if not ws.is_dir():
        return fail(f"El workspace no existe: {ws}")
    api_key = args.api_key
    if args.api_key_env:
        api_key = os.environ.get(args.api_key_env, "")
    try:
        servers = load_mcp_servers(Path(args.mcp_config)) if args.mcp_config else None
        checks = load_checks(Path(args.checks)) if args.checks else []
    except (OSError, ValueError) as exc:
        return fail(str(exc))

    tmp = None if args.agent_dir else tempfile.TemporaryDirectory(prefix="mh-headless-", ignore_cleanup_errors=True)
    agent_dir = Path(args.agent_dir).expanduser() if args.agent_dir else Path(tmp.name)  # type: ignore[union-attr]
    harness = AgentHarness(agent_dir=agent_dir, default_workspace=ws)
    finished = False
    try:
        if servers is not None:
            harness.mcp.use_servers(servers)
        cfg = harness.get_config()
        cfg.workspace_dir = str(ws)
        cfg.permission_mode = "allow_all"
        cfg.enable_browser = False
        cfg.enable_skills = bool(args.skills)
        cfg.enable_mcp = True
        cfg.max_steps = max(1, int(args.max_steps))
        cfg.max_tokens = max(256, int(args.max_tokens))
        cfg.temperature = float(args.temperature)
        # The endpoint goes in as an override: no provider preset, and its key stays in this process.
        cfg.base_url_override = args.base_url.strip().rstrip("/")
        cfg.model_override = args.model
        cfg.api_key_override = api_key
        cfg.base_url_override_local_engine = bool(args.local_engine)
        cfg.trusted_workspaces = [*cfg.trusted_workspaces, str(ws)]
        cfg.strict_mode = bool(args.strict)
        cfg.strict_turn_mode = args.turn_mode
        cfg.strict_require_context = not args.no_context_engine
        cfg.strict_checks = checks
        cfg.strict_allowed_scope = list(args.allowed_scope)
        cfg.strict_audit_log = args.audit_log
        cfg.strict_max_session_tokens = max(0, int(args.max_session_tokens))
        cfg.strict_max_tool_output_chars = max(0, int(args.max_tool_output_chars))
        cfg.ck_server_name = args.ck_server_name
        cfg.ck_confidential = bool(args.confidential)
        harness.use_config(cfg)
        guard_nda_projects(harness)

        ep = EndpointInfo(
            base_url=cfg.base_url_override,
            model=args.model,
            api_key=api_key,
            engine="headless",
            ready=True,
            api_format=args.api_format,
            provider_id="custom",
            provider_name="Endpoint personalizado",
            local_engine=bool(args.local_engine),
        )
        session = harness.sessions.create_session(title="Headless", workspace=str(ws))
        async for ev in harness.run_turn(
            session.id,
            prompt,
            ep,
            workspace_override=str(ws),
            permission_callback=_deny_permission,  # type: ignore[arg-type]
        ):
            summary.add(ev)
            t = ev.get("type")
            if t in DELTA_EVENTS and not args.include_deltas:
                continue
            if t == "done":
                ev = {k: v for k, v in ev.items() if k != "session"}
            _emit(out, ev)
        finished = True
    except Exception as exc:  # noqa: BLE001 - reported as the run's error, never a traceback on stdout
        finished = True
        summary.add({"type": "error", "error": str(exc)})
        _emit(out, {"type": "error", "error": str(exc)})
    finally:
        await harness.close(keep_leftovers=finished)  # stopped (SIGTERM), nothing of it stays
        if tmp is not None:
            tmp.cleanup()
    _emit(out, summary.to_dict(time.monotonic() - start))
    return 1 if summary.errors else 0


async def _run_until_stopped(args: argparse.Namespace, out: IO[str]) -> int:
    """`run_headless`, cancelled by SIGTERM: its command, in a process group of its own, doesn't outlive it."""
    task = asyncio.current_task()
    if task is not None:
        with contextlib.suppress(NotImplementedError):  # Windows
            asyncio.get_running_loop().add_signal_handler(signal.SIGTERM, task.cancel)
    return await run_headless(args, out)


def main(argv: Optional[list[str]] = None) -> int:
    args = build_parser().parse_args(argv)
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8")  # type: ignore[union-attr]
    if args.prompt == "-" and hasattr(sys.stdin, "reconfigure"):
        sys.stdin.reconfigure(encoding="utf-8")  # type: ignore[union-attr]
    try:
        return asyncio.run(_run_until_stopped(args, sys.stdout))
    except asyncio.CancelledError:
        return 143  # 128 + SIGTERM


if __name__ == "__main__":
    sys.exit(main())
