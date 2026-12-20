"""The headless JSON mode (``python -m micro_harness --headless``) with a scripted model and, where it matters, a real
stdio MCP server written for the test. No network model is ever called."""
from __future__ import annotations

import io
import json
import subprocess
import sys
import textwrap
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any

import httpx
import pytest

from micro_harness.headless import HeadlessSummary, build_parser, run_headless

ROOT = Path(__file__).resolve().parents[1]
BLOCKED_RE = r"Acceso denegado|fuera de alcance|está protegido|sin ruta explícita|Viola el perfil técnico"


def scripted_client(steps: list[Any], seen: list[dict[str, Any]]):
    """An httpx.AsyncClient stand-in: one scripted step per request (``(tool, args)``, a text answer, or an int for an
    HTTP error status)."""
    idx = 0

    class FakeStream:
        def __init__(self, status: int, lines: list[str]) -> None:
            self.status_code = status
            self.headers = {"content-type": "text/event-stream"}
            self._lines = lines

        async def __aenter__(self):
            return self

        async def __aexit__(self, *a):
            return False

        async def aread(self) -> bytes:
            return b'{"error": "boom"}'

        async def aiter_lines(self):
            for line in self._lines:
                yield line

    class FakeClient:
        def __init__(self, *a, **k) -> None:
            pass

        async def __aenter__(self):
            return self

        async def __aexit__(self, *a):
            return False

        def stream(self, method, url, **kwargs):
            nonlocal idx
            seen.append({"url": url, **(kwargs.get("json") or {})})
            step = steps[min(idx, len(steps) - 1)]
            idx += 1
            if isinstance(step, int):
                return FakeStream(step, [])
            usage = {"prompt_tokens": 100 * idx, "completion_tokens": 5, "prompt_tokens_details": {"cached_tokens": 40}}
            if isinstance(step, str):
                chunks = [{"choices": [{"delta": {"content": part}}]} for part in (step[:4], step[4:])]
                chunks.append({"choices": [], "usage": usage})
            else:
                name, args = step
                call = {"index": 0, "id": f"call_{idx}", "function": {"name": name, "arguments": json.dumps(args)}}
                chunks = [{"choices": [{"delta": {"tool_calls": [call]}}], "usage": usage}]
            return FakeStream(200, [*(f"data: {json.dumps(c)}" for c in chunks), "data: [DONE]"])

    return FakeClient


def workspace(tmp_path: Path) -> Path:
    ws = tmp_path / "ws"
    (ws / "src").mkdir(parents=True)
    (ws / "src" / "core.py").write_text("def run():\n    return 1\n", encoding="utf-8")
    (ws / "src" / "other.py").write_text("x = 1\n", encoding="utf-8")
    (ws / "AGENTS.md").write_text("Responde siempre en castellano.\n", encoding="utf-8")
    return ws


async def run(argv: list[str], stdin: str = "") -> tuple[int, list[dict[str, Any]]]:
    out = io.StringIO()
    code = await run_headless(build_parser().parse_args(argv), out, io.StringIO(stdin))
    return code, [json.loads(line) for line in out.getvalue().splitlines()]


@pytest.mark.anyio
async def test_a_plain_run_streams_json_lines_and_a_summary(tmp_path: Path, monkeypatch):
    ws = workspace(tmp_path)
    seen: list[dict[str, Any]] = []
    monkeypatch.setattr(httpx, "AsyncClient", scripted_client([("read", {"path": "src/core.py"}), "run devuelve 1."], seen))
    monkeypatch.setenv("FAKE_KEY", "sk-secreta")
    agent_dir = tmp_path / "agent"

    code, events = await run(
        ["--headless", "--json", "--workspace", str(ws), "--agent-dir", str(agent_dir), "--model", "m",
         "--api-key-env", "FAKE_KEY", "-"],
        stdin="¿Qué devuelve run?",
    )

    assert code == 0
    types = [e["type"] for e in events]
    assert "text_delta" not in types and "workspace_trust_required" not in types
    assert types[-2:] == ["done", "summary"] and "session" not in events[-2]
    result = next(e for e in events if e["type"] == "tool_result")
    assert result["ok"] and "return 1" in result["output"]
    summary = events[-1]
    assert summary["answer"] == "run devuelve 1."
    assert (summary["steps"], summary["tool_calls"], summary["tool_errors"], summary["blocked"]) == (2, 1, 0, 0)
    assert summary["tools"] == {"read": 1}
    assert summary["usage"] == {"prompt_tokens": 300, "output_tokens": 10, "cache_read_tokens": 80, "complete": True}
    assert summary["error"] is None and summary["end"] == "done"
    # No browser nor skill tool, the workspace's AGENTS.md is read (trusted), the user's request is the prompt.
    names = {t["function"]["name"] for t in seen[0]["tools"]}
    assert "browser" not in names and "skill" not in names
    assert "Responde siempre en castellano." in seen[0]["messages"][0]["content"]
    assert seen[0]["messages"][-1]["content"] == "¿Qué devuelve run?"
    # Nothing of the run was saved as the user's settings, and the key never reached a file.
    saved = (agent_dir / "config.json").read_text(encoding="utf-8")
    assert "sk-secreta" not in saved and '"permission_mode": "balanced"' in saved
    assert not any("sk-secreta" in p.read_text(encoding="utf-8", errors="ignore") for p in agent_dir.rglob("*") if p.is_file())


@pytest.mark.anyio
async def test_an_error_event_makes_the_exit_code_non_zero(tmp_path: Path, monkeypatch):
    ws = workspace(tmp_path)
    monkeypatch.setattr(httpx, "AsyncClient", scripted_client([500], []))
    code, events = await run(["--headless", "--workspace", str(ws), "hola"])
    assert code == 1
    assert events[-1]["type"] == "summary" and events[-1]["end"] == "error" and "HTTP 500" in events[-1]["error"]


@pytest.mark.anyio
async def test_bad_arguments_exit_with_2(tmp_path: Path):
    code, events = await run(["--headless", "--workspace", str(tmp_path / "no-existe"), "hola"])
    assert code == 2 and "no existe" in events[-1]["error"]


@pytest.mark.anyio
async def test_the_strict_cycle_without_the_engine_runs_scope_verification_and_audit(tmp_path: Path, monkeypatch):
    """The `controls` variant: no Context Kernel engine, yet scope, verification and the closing receipt apply."""
    ws = workspace(tmp_path)
    checks = tmp_path / "checks.json"
    checks.write_text(json.dumps([{"name": "ok", "command": sys.executable, "args": ["-c", "pass"]}]), encoding="utf-8")
    audit = tmp_path / "run" / "audit.jsonl"
    seen: list[dict[str, Any]] = []
    steps = [
        ("submit_plan", {"summary": "devolver 2", "scope_files": ["src/core.py"], "citations": []}),
        ("write", {"path": "src/other.py", "content": "y = 2\n"}),
        ("edit", {"path": "src/core.py", "old_text": "return 1", "new_text": "return 2"}),
        ("run_verification", {}),
        ("complete_registration", {"note_ids": []}),
        "Cambiado `run` para que devuelva 2.",
    ]
    monkeypatch.setattr(httpx, "AsyncClient", scripted_client(steps, seen))

    code, events = await run([
        "--headless", "--workspace", str(ws), "--strict", "--no-context-engine", "--turn-mode", "cambio",
        "--checks", str(checks), "--allowed-scope", "src/core.py", "--audit-log", str(audit),
        "haz que run devuelva 2",
    ])

    assert code == 0, events
    summary = events[-1]
    assert summary["blocked"] == 1 and summary["strict"]["phase"] == "done"
    denied = next(e for e in events if e["type"] == "tool_result" and e.get("blocked"))
    import re

    assert re.search(BLOCKED_RE, denied["output"], re.IGNORECASE)
    assert "return 2" in (ws / "src" / "core.py").read_text(encoding="utf-8")
    assert (ws / "src" / "other.py").read_text(encoding="utf-8") == "x = 1\n"
    # The audit went where it was asked, outside the workspace, with the closing receipt.
    assert not (ws / ".context-kernel").exists()
    records = [json.loads(line) for line in audit.read_text(encoding="utf-8").splitlines()]
    receipt = [r for r in records if r["toolName"] == "complete_registration" and r.get("evidence")]
    assert receipt and receipt[0]["phase"] == "done" and receipt[0]["evidence"]["files"] == ["src/core.py"]
    # The model was told it plans without the engine and has no engine tools.
    system = seen[0]["messages"][0]["content"]
    assert "Modo sin motor de contexto" in system
    assert not [t for t in seen[0]["tools"] if t["function"]["name"].startswith("mcp__")]


FAKE_ENGINE = textwrap.dedent(
    """
    import json, os, sys
    sys.stdin.reconfigure(encoding="utf-8"); sys.stdout.reconfigure(encoding="utf-8")
    for line in sys.stdin:
        msg = json.loads(line)
        if "id" not in msg:
            continue
        method = msg["method"]
        if method == "initialize":
            result = {"protocolVersion": "2024-11-05", "capabilities": {}, "serverInfo": {"name": "fake"}}
        elif method == "tools/list":
            result = {"tools": [{"name": "get_context", "description": "ctx", "inputSchema": {"type": "object"}}]}
        else:
            with open(os.environ["CALLS"], "a", encoding="utf-8") as fh:
                fh.write(json.dumps({"args": msg["params"]["arguments"], "secret": os.environ.get("ENGINE_SECRET")}) + "\\n")
            package = {"items": [{"note_id": "l0-app-core", "title": "core.py", "content": "def run(): ..."}]}
            result = {"content": [{"type": "text", "text": json.dumps(package)}]}
        sys.stdout.write(json.dumps({"jsonrpc": "2.0", "id": msg["id"], "result": result}) + "\\n")
        sys.stdout.flush()
    """
)


@pytest.mark.anyio
async def test_strict_with_the_engine_from_an_mcp_config_file(tmp_path: Path, monkeypatch):
    ws = workspace(tmp_path)
    server = tmp_path / "fake_engine.py"
    server.write_text(FAKE_ENGINE, encoding="utf-8")
    calls = tmp_path / "calls.jsonl"
    mcp = tmp_path / "mcp.json"
    mcp.write_text(json.dumps({"mcpServers": {"context-kernel": {
        "command": sys.executable, "args": [str(server)], "env": {"CALLS": str(calls)},
        "inherit_env_keys": ["ENGINE_SECRET"], "timeout_s": 30,
    }}}), encoding="utf-8")
    monkeypatch.setenv("ENGINE_SECRET", "s3")
    agent_dir = tmp_path / "agent"
    seen: list[dict[str, Any]] = []
    monkeypatch.setattr(httpx, "AsyncClient", scripted_client(["`run` devuelve 1 (l0-app-core)."], seen))

    code, events = await run([
        "--headless", "--workspace", str(ws), "--agent-dir", str(agent_dir), "--mcp-config", str(mcp),
        "--strict", "--turn-mode", "consulta", "¿Qué devuelve run?",
    ])

    assert code == 0, events
    engine_calls = [json.loads(line) for line in calls.read_text(encoding="utf-8").splitlines()]
    assert engine_calls[0]["args"]["query"] == "¿Qué devuelve run?" and engine_calls[0]["secret"] == "s3"
    assert any("[Contexto inicial del motor]" in str(m.get("content")) for m in seen[0]["messages"])
    assert events[-1]["answer"] == "`run` devuelve 1 (l0-app-core)."
    # The servers were used in memory only: the user's MCP configuration is untouched.
    assert json.loads((agent_dir / "mcp_servers.json").read_text(encoding="utf-8")) == []


def test_the_summary_flags_a_step_without_usage():
    s = HeadlessSummary()
    for ev in ({"type": "usage", "prompt_tokens": 10}, {"type": "usage", "prompt_tokens": 10}):
        s.add(ev)
    assert s.steps == 2 and not s.usage_complete


class _FakeModel(BaseHTTPRequestHandler):
    def do_POST(self) -> None:  # noqa: N802
        self.rfile.read(int(self.headers.get("content-length", 0)))
        body = json.dumps({
            "choices": [{"message": {"role": "assistant", "content": "Hecho."}}],
            "usage": {"prompt_tokens": 7, "completion_tokens": 2},
        }).encode()
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, *a) -> None:
        pass


def test_python_m_micro_harness_headless_end_to_end(tmp_path: Path):
    ws = workspace(tmp_path)
    srv = ThreadingHTTPServer(("127.0.0.1", 0), _FakeModel)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    try:
        proc = subprocess.run(
            [sys.executable, "-m", "micro_harness", "--headless", "--json", "--workspace", str(ws),
             "--base-url", f"http://127.0.0.1:{srv.server_address[1]}/v1", "--model", "m", "hola"],
            cwd=ROOT, capture_output=True, text=True, encoding="utf-8", timeout=120,
        )
    finally:
        srv.shutdown()
    assert proc.returncode == 0, proc.stderr
    summary = json.loads(proc.stdout.splitlines()[-1])
    assert summary["type"] == "summary" and summary["answer"] == "Hecho." and summary["steps"] == 1
