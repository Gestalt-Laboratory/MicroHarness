"""Native integrated browser controller over pure-Python Chrome DevTools Protocol (CDP)."""
from __future__ import annotations

import asyncio
import base64
import json
import os
import re
import shutil
import socket
import subprocess
import sys
import time
import urllib.parse
import uuid
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Optional

import httpx
import websockets

BROWSER_TOOL_SCHEMA: dict[str, Any] = {
    "type": "function",
    "function": {
        "name": "browser",
        "description": (
            "Controla el navegador nativo integrado (Edge/Chrome/Chromium por CDP). "
            "Flujo recomendado: `open(url)` -> `snapshot()` (devuelve elementos indexados [1], [2]...) -> "
            "`click(ref=...)` / `type(ref=..., text=..., submit=true)` / `screenshot(annotate=true)`."
        ),
        "parameters": {
            "type": "object",
            "properties": {
                "action": {
                    "type": "string",
                    "enum": [
                        "open",
                        "snapshot",
                        "screenshot",
                        "click",
                        "type",
                        "press",
                        "scroll",
                        "wait",
                        "back",
                        "forward",
                        "reload",
                        "eval",
                        "tabs",
                        "close",
                    ],
                    "description": "Acción a ejecutar en el navegador.",
                },
                "url": {"type": "string", "description": "URL para `open` o `tabs(subaction='new')`."},
                "ref": {"type": "integer", "description": "Índice numérico [ref] de un elemento del último snapshot."},
                "selector": {"type": "string", "description": "Selector CSS alternativo a `ref`."},
                "x": {"type": "number", "description": "Coordenada X en píxeles (para `click`)."},
                "y": {"type": "number", "description": "Coordenada Y en píxeles (para `click`)."},
                "text": {"type": "string", "description": "Texto a escribir en `type`."},
                "clear": {"type": "boolean", "description": "Limpiar el campo antes de escribir (por defecto true si hay ref/selector)."},
                "submit": {"type": "boolean", "description": "Pulsar Enter tras escribir en `type`."},
                "key": {"type": "string", "description": "Tecla para `press` (Enter, Escape, Tab, Backspace, ArrowDown, etc.)."},
                "direction": {"type": "string", "enum": ["down", "up", "top", "bottom"], "description": "Dirección para `scroll`."},
                "amount": {"type": "integer", "description": "Píxeles a desplazar en `scroll` (por defecto 600)."},
                "seconds": {"type": "number", "description": "Segundos para `wait` (por defecto 1.5, máx 15)."},
                "script": {"type": "string", "description": "Código JavaScript a evaluar en `eval`."},
                "annotate": {"type": "boolean", "description": "Superponer badges [1], [2]... en `screenshot` (por defecto true)."},
                "full_page": {"type": "boolean", "description": "Captura de página completa en `screenshot`."},
                "subaction": {"type": "string", "enum": ["list", "new", "switch", "close"], "description": "Subacción para `tabs`."},
                "tab_index": {"type": "integer", "description": "Índice de pestaña (0-based) para `tabs(switch/close)`."},
            },
            "required": ["action"],
        },
    },
}

_MAX_SCREENSHOTS = 40

_INDEX_JS = r"""
(() => {
  const MAX_ITEMS = 120;
  const selector = 'a[href],button,input,textarea,select,[role="button"],[role="link"],[role="textbox"],[role="tab"],[role="menuitem"],[role="checkbox"],[role="radio"],[contenteditable="true"],[onclick],summary';
  document.querySelectorAll('[data-mh-ref]').forEach(el => el.removeAttribute('data-mh-ref'));
  const raw = Array.from(document.querySelectorAll(selector));
  const elements = [];
  let idx = 0;
  for (const el of raw) {
    if (idx >= MAX_ITEMS) break;
    if (el.closest('#mh-som-overlay')) continue;
    const style = window.getComputedStyle(el);
    if (style.display === 'none' || style.visibility === 'hidden' || parseFloat(style.opacity || '1') === 0) continue;
    const rect = el.getBoundingClientRect();
    if (rect.width < 4 || rect.height < 4) continue;
    if (rect.bottom < 0 || rect.top > window.innerHeight || rect.right < 0 || rect.left > window.innerWidth) continue;
    idx += 1;
    el.setAttribute('data-mh-ref', String(idx));
    const tag = el.tagName.toLowerCase();
    const role = el.getAttribute('role') || '';
    const type = el.getAttribute('type') || '';
    const aria = el.getAttribute('aria-label') || el.getAttribute('title') || '';
    const text = (el.innerText || el.textContent || aria || el.value || '').replace(/\s+/g, ' ').trim().slice(0, 80);
    const placeholder = (el.getAttribute('placeholder') || '').slice(0, 60);
    const href = (el.getAttribute('href') || '').slice(0, 140);
    const val = (tag === 'input' || tag === 'textarea' || tag === 'select') && type !== 'password' ? String(el.value || '').slice(0, 60) : '';
    elements.push({
      ref: idx,
      tag,
      role,
      type,
      text,
      placeholder,
      href,
      value: val,
      x: Math.round(rect.left),
      y: Math.round(rect.top),
      width: Math.round(rect.width),
      height: Math.round(rect.height),
    });
  }
  const bodyText = (document.body ? (document.body.innerText || '') : '').replace(/\n{3,}/g, '\n\n').trim().slice(0, 5000);
  return {
    url: location.href,
    title: document.title || '',
    scrollY: Math.round(window.scrollY || 0),
    scrollHeight: Math.round(document.documentElement ? document.documentElement.scrollHeight : 0),
    viewportWidth: window.innerWidth || 1280,
    viewportHeight: window.innerHeight || 800,
    visibleText: bodyText,
    elements,
  };
})()
"""

_SHOW_SOM_OVERLAY_JS = r"""
(() => {
  const prev = document.getElementById('mh-som-overlay');
  if (prev) prev.remove();
  const root = document.createElement('div');
  root.id = 'mh-som-overlay';
  root.style.cssText = 'position:fixed;inset:0;pointer-events:none;z-index:2147483647;';
  document.querySelectorAll('[data-mh-ref]').forEach(el => {
    const ref = el.getAttribute('data-mh-ref');
    const r = el.getBoundingClientRect();
    if (!ref || r.width < 2 || r.height < 2) return;
    const box = document.createElement('div');
    box.style.cssText = `position:fixed;left:${r.left}px;top:${r.top}px;width:${r.width}px;height:${r.height}px;border:1.5px solid #22d3ee;border-radius:3px;box-sizing:border-box;`;
    const badge = document.createElement('span');
    badge.textContent = ref;
    badge.style.cssText = 'position:absolute;left:-1px;top:-14px;background:#0e131e;color:#22d3ee;border:1px solid #22d3ee;font:700 10px/12px monospace;padding:0 3px;border-radius:3px;';
    box.appendChild(badge);
    root.appendChild(box);
  });
  (document.body || document.documentElement).appendChild(root);
  return true;
})()
"""

_HIDE_SOM_OVERLAY_JS = r"""
(() => {
  const prev = document.getElementById('mh-som-overlay');
  if (prev) prev.remove();
  return true;
})()
"""

_KEY_MAP: dict[str, tuple[str, str, int]] = {
    "enter": ("Enter", "Enter", 13),
    "return": ("Enter", "Enter", 13),
    "escape": ("Escape", "Escape", 27),
    "esc": ("Escape", "Escape", 27),
    "tab": ("Tab", "Tab", 9),
    "backspace": ("Backspace", "Backspace", 8),
    "delete": ("Delete", "Delete", 46),
    "space": (" ", "Space", 32),
    " ": (" ", "Space", 32),
    "arrowdown": ("ArrowDown", "ArrowDown", 40),
    "down": ("ArrowDown", "ArrowDown", 40),
    "arrowup": ("ArrowUp", "ArrowUp", 38),
    "up": ("ArrowUp", "ArrowUp", 38),
    "arrowleft": ("ArrowLeft", "ArrowLeft", 37),
    "left": ("ArrowLeft", "ArrowLeft", 37),
    "arrowright": ("ArrowRight", "ArrowRight", 39),
    "right": ("ArrowRight", "ArrowRight", 39),
    "home": ("Home", "Home", 36),
    "end": ("End", "End", 35),
    "pageup": ("PageUp", "PageUp", 33),
    "pagedown": ("PageDown", "PageDown", 34),
}


def find_chromium_binary(custom_path: str = "") -> str:
    """Locate a Chromium-based browser executable (Chrome, Edge, Brave, Chromium)."""
    custom = (custom_path or "").strip()
    if custom:
        cp = Path(custom).expanduser()
        if cp.exists() and cp.is_file():
            return str(cp)

    if sys.platform == "win32":
        pf = os.environ.get("ProgramFiles", r"C:\Program Files")
        pf86 = os.environ.get("ProgramFiles(x86)", r"C:\Program Files (x86)")
        local_app = os.environ.get("LOCALAPPDATA", str(Path.home() / "AppData" / "Local"))
        candidates = [
            Path(pf) / "Google" / "Chrome" / "Application" / "chrome.exe",
            Path(pf86) / "Google" / "Chrome" / "Application" / "chrome.exe",
            Path(local_app) / "Google" / "Chrome" / "Application" / "chrome.exe",
            Path(pf86) / "Microsoft" / "Edge" / "Application" / "msedge.exe",
            Path(pf) / "Microsoft" / "Edge" / "Application" / "msedge.exe",
            Path(pf) / "BraveSoftware" / "Brave-Browser" / "Application" / "brave.exe",
            Path(local_app) / "Chromium" / "Application" / "chrome.exe",
        ]
        for p in candidates:
            if p.exists() and p.is_file():
                return str(p)
        for cmd in ("chrome", "msedge", "chromium", "brave"):
            found = shutil.which(cmd)
            if found:
                return found
        return ""

    if sys.platform == "darwin":
        mac_candidates = [
            "/Applications/Google Chrome.app/Contents/MacOS/Google Chrome",
            "/Applications/Microsoft Edge.app/Contents/MacOS/Microsoft Edge",
            "/Applications/Brave Browser.app/Contents/MacOS/Brave Browser",
            "/Applications/Chromium.app/Contents/MacOS/Chromium",
        ]
        for p in mac_candidates:
            if Path(p).exists():
                return p
        return ""

    for cmd in ("google-chrome", "chromium", "chromium-browser", "microsoft-edge", "brave-browser"):
        found = shutil.which(cmd)
        if found:
            return found
    return ""


def _find_free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.bind(("127.0.0.1", 0))
        return int(s.getsockname()[1])


def _normalize_url(raw_url: str) -> str:
    u = (raw_url or "").strip()
    if not u:
        return ""
    low = u.lower()
    if low.startswith(("http://", "https://", "about:", "file://", "data:")):
        return u
    return f"https://{u}"


@dataclass
class BrowserActionResult:
    ok: bool
    output: str
    screenshot_path: str = ""
    screenshot_url: str = ""
    attach_image: bool = False
    state: dict[str, Any] = field(default_factory=dict)


class NativeBrowserManager:
    """Manages a persistent Chromium/Edge instance via CDP with Set-of-Marks and live screenshots."""

    def __init__(self, agent_dir: Path) -> None:
        self.agent_dir = agent_dir
        self.profile_dir = agent_dir / "browser_profile"
        self.shots_dir = agent_dir / "browser_shots"
        self.profile_dir.mkdir(parents=True, exist_ok=True)
        self.shots_dir.mkdir(parents=True, exist_ok=True)

        self._lock = asyncio.Lock()
        self._proc: Optional[subprocess.Popen[Any]] = None
        self._port: int = 0
        self._ws: Any = None
        self._ws_url: str = ""
        self._target_id: str = ""
        self._rpc_id: int = 0

        self.headless: bool = True
        self.custom_binary: str = ""
        self.current_url: str = ""
        self.current_title: str = ""
        self.viewport_width: int = 1280
        self.viewport_height: int = 800
        self.last_screenshot_file: str = ""
        self.last_elements: list[dict[str, Any]] = []
        self.tabs: list[dict[str, Any]] = []

    def is_running(self) -> bool:
        if self._proc is not None and self._proc.poll() is None:
            return True
        if self._ws is not None and self._port > 0:
            return True
        return False

    def get_state(self) -> dict[str, Any]:
        shot_url = (
            f"/api/agent/browser/screenshots/{self.last_screenshot_file}"
            if self.last_screenshot_file
            else ""
        )
        return {
            "running": self.is_running(),
            "headless": self.headless,
            "url": self.current_url,
            "title": self.current_title,
            "viewport_width": self.viewport_width,
            "viewport_height": self.viewport_height,
            "last_screenshot_url": shot_url,
            "elements_count": len(self.last_elements),
            "elements": self.last_elements[:60],
            "tabs": self.tabs,
            "binary_found": bool(find_chromium_binary(self.custom_binary)),
        }

    def resolve_screenshot_path(self, filename: str) -> Optional[Path]:
        if not filename or not re.fullmatch(r"[A-Za-z0-9_.-]+\.png", filename):
            return None
        root = self.shots_dir.resolve()
        candidate = (root / filename).resolve()
        if not candidate.is_relative_to(root) or not candidate.is_file():
            return None
        return candidate

    async def _connect_ws(self, ws_url: str) -> None:
        if self._ws is not None:
            try:
                await self._ws.close()
            except Exception:
                pass
            self._ws = None
        self._ws = await websockets.connect(ws_url, max_size=32 * 1024 * 1024)
        self._ws_url = ws_url
        await self._cdp("Page.enable")
        await self._cdp("Runtime.enable")

    async def _refresh_tabs(self) -> list[dict[str, Any]]:
        if not self._port:
            self.tabs = []
            return []
        async with httpx.AsyncClient(timeout=3.0) as client:
            r = await client.get(f"http://127.0.0.1:{self._port}/json/list")
            r.raise_for_status()
            pages = [t for t in r.json() if isinstance(t, dict) and t.get("type") == "page"]
        self.tabs = [
            {
                "index": idx,
                "id": str(t.get("id") or ""),
                "title": str(t.get("title") or ""),
                "url": str(t.get("url") or ""),
                "ws_url": str(t.get("webSocketDebuggerUrl") or ""),
                "active": str(t.get("id") or "") == self._target_id,
            }
            for idx, t in enumerate(pages)
        ]
        return self.tabs

    async def _ensure_browser(self, headless: bool, custom_binary: str = "") -> None:
        if custom_binary:
            self.custom_binary = custom_binary
        if self.is_running() and self._ws is not None:
            return

        binary = find_chromium_binary(self.custom_binary)
        if not binary:
            raise RuntimeError(
                "No se encontró Edge, Chrome ni Chromium instalado en el sistema. "
                "Instala uno o configura su ruta en Opciones."
            )

        self.headless = headless
        self._port = _find_free_port()
        argv = [
            binary,
            f"--remote-debugging-port={self._port}",
            "--remote-allow-origins=*",
            f"--user-data-dir={self.profile_dir}",
            f"--window-size={self.viewport_width},{self.viewport_height}",
            "--no-first-run",
            "--no-default-browser-check",
            "--disable-background-networking",
            "--disable-sync",
            "--disable-features=Translate",
        ]
        if headless:
            argv.append("--headless=new")
        argv.append("about:blank")

        popen_kwargs: dict[str, Any] = {
            "stdout": subprocess.DEVNULL,
            "stderr": subprocess.DEVNULL,
        }
        if os.name == "nt" and headless:
            popen_kwargs["creationflags"] = getattr(subprocess, "CREATE_NO_WINDOW", 0)

        self._proc = subprocess.Popen(argv, **popen_kwargs)

        deadline = time.monotonic() + 12.0
        target: Optional[dict[str, Any]] = None
        async with httpx.AsyncClient(timeout=1.5) as client:
            while time.monotonic() < deadline:
                if self._proc.poll() is not None:
                    raise RuntimeError("El navegador se cerró inesperadamente al iniciar.")
                try:
                    r = await client.get(f"http://127.0.0.1:{self._port}/json/list")
                    if r.status_code == 200:
                        pages = [
                            t
                            for t in r.json()
                            if isinstance(t, dict)
                            and t.get("type") == "page"
                            and t.get("webSocketDebuggerUrl")
                        ]
                        if pages:
                            target = pages[0]
                            break
                        nr = await client.put(
                            f"http://127.0.0.1:{self._port}/json/new?{urllib.parse.quote('about:blank')}"
                        )
                        if nr.status_code == 200 and nr.json().get("webSocketDebuggerUrl"):
                            target = nr.json()
                            break
                except Exception:
                    pass
                await asyncio.sleep(0.2)

        if target is None:
            await self._close_internal()
            raise RuntimeError("No se pudo conectar al puerto DevTools (CDP) del navegador.")

        self._target_id = str(target.get("id") or "")
        await self._connect_ws(str(target["webSocketDebuggerUrl"]))
        await self._refresh_tabs()

    async def _cdp(
        self,
        method: str,
        params: Optional[dict[str, Any]] = None,
        timeout: float = 20.0,
    ) -> dict[str, Any]:
        if self._ws is None:
            raise RuntimeError("No hay conexión CDP activa con el navegador.")
        self._rpc_id += 1
        req_id = self._rpc_id
        payload = json.dumps({"id": req_id, "method": method, "params": params or {}})
        await self._ws.send(payload)

        deadline = time.monotonic() + timeout
        while True:
            rem = max(0.05, deadline - time.monotonic())
            raw = await asyncio.wait_for(self._ws.recv(), timeout=rem)
            msg = json.loads(raw)
            if isinstance(msg, dict) and msg.get("id") == req_id:
                if "error" in msg:
                    err = msg["error"]
                    detail = err.get("message") if isinstance(err, dict) else str(err)
                    raise RuntimeError(f"CDP `{method}` error: {detail}")
                return msg.get("result") or {}

    async def _eval_js(self, expression: str, timeout: float = 15.0) -> Any:
        res = await self._cdp(
            "Runtime.evaluate",
            {
                "expression": expression,
                "awaitPromise": True,
                "returnByValue": True,
            },
            timeout=timeout,
        )
        if res.get("exceptionDetails"):
            exc_obj = (res["exceptionDetails"].get("exception") or {}).get("description") or res["exceptionDetails"].get("text")
            raise RuntimeError(f"Error JS: {exc_obj}")
        return (res.get("result") or {}).get("value")

    async def _index_and_snapshot(self) -> dict[str, Any]:
        snap = await self._eval_js(_INDEX_JS)
        if not isinstance(snap, dict):
            snap = {}
        self.current_url = str(snap.get("url") or self.current_url)
        self.current_title = str(snap.get("title") or self.current_title)
        self.viewport_width = int(snap.get("viewportWidth") or self.viewport_width or 1280)
        self.viewport_height = int(snap.get("viewportHeight") or self.viewport_height or 800)
        self.last_elements = list(snap.get("elements") or [])
        return snap

    def _prune_screenshots(self) -> None:
        files = sorted(self.shots_dir.glob("shot_*.png"), key=lambda p: p.stat().st_mtime)
        while len(files) > _MAX_SCREENSHOTS:
            old = files.pop(0)
            try:
                old.unlink()
            except OSError:
                pass

    async def capture_screenshot(self, annotate: bool = False, full_page: bool = False) -> tuple[str, str, str]:
        if annotate:
            await self._index_and_snapshot()
            await self._eval_js(_SHOW_SOM_OVERLAY_JS)
        try:
            res = await self._cdp(
                "Page.captureScreenshot",
                {"format": "png", "captureBeyondViewport": bool(full_page)},
                timeout=25.0,
            )
        finally:
            if annotate:
                try:
                    await self._eval_js(_HIDE_SOM_OVERLAY_JS)
                except Exception:
                    pass

        b64 = str(res.get("data") or "")
        if not b64:
            raise RuntimeError("CDP no devolvió datos de imagen en la captura.")
        png_bytes = base64.b64decode(b64)
        filename = f"shot_{int(time.time() * 1000)}_{uuid.uuid4().hex[:6]}.png"
        out_path = self.shots_dir / filename
        out_path.write_bytes(png_bytes)
        self.last_screenshot_file = filename
        self._prune_screenshots()
        return filename, str(out_path), f"/api/agent/browser/screenshots/{filename}"

    @staticmethod
    def _format_snapshot_text(snap: dict[str, Any]) -> str:
        lines = [
            f"URL: {snap.get('url') or ''}",
            f"Título: {snap.get('title') or ''}",
            f"Scroll: {snap.get('scrollY', 0)} / {snap.get('scrollHeight', 0)} px (viewport {snap.get('viewportWidth', 1280)}x{snap.get('viewportHeight', 800)})",
        ]
        elems = snap.get("elements") or []
        lines.append(f"\nElementos interactivos ({len(elems)}):")
        for el in elems[:80]:
            parts = [f"[{el['ref']}] <{el['tag']}>"]
            if el.get("role"):
                parts.append(f"role={el['role']}")
            if el.get("type"):
                parts.append(f"type={el['type']}")
            if el.get("text"):
                parts.append(f'"{el["text"]}"')
            elif el.get("placeholder"):
                parts.append(f'placeholder="{el["placeholder"]}"')
            if el.get("value"):
                parts.append(f'value="{el["value"]}"')
            if el.get("href"):
                parts.append(f"href={el['href']}")
            lines.append(" ".join(parts))
        vis = str(snap.get("visibleText") or "").strip()
        if vis:
            lines.append(f"\nTexto visible:\n{vis}")
        return "\n".join(lines)

    async def _resolve_target_coords(
        self,
        ref: Optional[int] = None,
        selector: str = "",
        x: Optional[float] = None,
        y: Optional[float] = None,
    ) -> tuple[float, float]:
        if ref is not None:
            js = f"""(() => {{
                const el = document.querySelector('[data-mh-ref="{int(ref)}"]');
                if (!el) return null;
                el.scrollIntoView({{block: 'center', inline: 'center'}});
                const r = el.getBoundingClientRect();
                return {{x: r.left + r.width / 2, y: r.top + r.height / 2}};
            }})()"""
            pt = await self._eval_js(js)
            if not isinstance(pt, dict):
                raise RuntimeError(f"No se encontró el elemento `[ref={ref}]`. Ejecuta `snapshot` para refrescar los índices.")
            return float(pt["x"]), float(pt["y"])

        if selector.strip():
            sel_json = json.dumps(selector.strip())
            js = f"""(() => {{
                const el = document.querySelector({sel_json});
                if (!el) return null;
                el.scrollIntoView({{block: 'center', inline: 'center'}});
                const r = el.getBoundingClientRect();
                return {{x: r.left + r.width / 2, y: r.top + r.height / 2}};
            }})()"""
            pt = await self._eval_js(js)
            if not isinstance(pt, dict):
                raise RuntimeError(f"No se encontró el selector `{selector}`.")
            return float(pt["x"]), float(pt["y"])

        if x is not None and y is not None:
            return float(x), float(y)

        raise ValueError("Debes indicar `ref`, `selector` o coordenadas (`x`, `y`).")

    async def _dispatch_click(self, cx: float, cy: float) -> None:
        await self._cdp("Input.dispatchMouseEvent", {"type": "mouseMoved", "x": cx, "y": cy})
        await self._cdp(
            "Input.dispatchMouseEvent",
            {"type": "mousePressed", "x": cx, "y": cy, "button": "left", "clickCount": 1},
        )
        await self._cdp(
            "Input.dispatchMouseEvent",
            {"type": "mouseReleased", "x": cx, "y": cy, "button": "left", "clickCount": 1},
        )

    async def _dispatch_key(self, raw_key: str) -> None:
        k = (raw_key or "").strip()
        if not k:
            raise ValueError("Falta el parámetro `key`.")
        mapped = _KEY_MAP.get(k.lower())
        if mapped:
            key_name, code, vk = mapped
            text = "\r" if key_name == "Enter" else (" " if key_name == " " else "")
        else:
            key_name = k[0]
            code = f"Key{key_name.upper()}" if key_name.isalpha() else key_name
            vk = ord(key_name.upper())
            text = key_name

        down_params: dict[str, Any] = {
            "type": "keyDown",
            "key": key_name,
            "code": code,
            "windowsVirtualKeyCode": vk,
            "nativeVirtualKeyCode": vk,
        }
        if text:
            down_params["text"] = text
            down_params["unmodifiedText"] = text
        await self._cdp("Input.dispatchKeyEvent", down_params)
        await self._cdp(
            "Input.dispatchKeyEvent",
            {
                "type": "keyUp",
                "key": key_name,
                "code": code,
                "windowsVirtualKeyCode": vk,
                "nativeVirtualKeyCode": vk,
            },
        )

    async def _wait_for_settle(self, max_seconds: float = 3.0) -> None:
        deadline = time.monotonic() + max_seconds
        await asyncio.sleep(0.45)
        while time.monotonic() < deadline:
            try:
                state = await self._eval_js("document.readyState", timeout=2.0)
                if state in ("interactive", "complete"):
                    break
            except Exception:
                pass
            await asyncio.sleep(0.2)

    async def _close_internal(self) -> None:
        if self._ws is not None:
            try:
                await self._ws.close()
            except Exception:
                pass
            self._ws = None
        if self._proc is not None:
            proc = self._proc
            self._proc = None
            try:
                proc.terminate()
                await asyncio.to_thread(proc.wait, 2.0)
            except Exception:
                try:
                    proc.kill()
                except Exception:
                    pass
        self._port = 0
        self._target_id = ""
        self._ws_url = ""
        self.last_elements = []
        self.tabs = []

    async def close(self) -> None:
        async with self._lock:
            await self._close_internal()

    async def execute_action(
        self,
        arguments: dict[str, Any],
        headless_default: bool = True,
        custom_binary: str = "",
    ) -> BrowserActionResult:
        action = str(arguments.get("action") or "snapshot").strip().lower()
        async with self._lock:
            try:
                if action == "close":
                    await self._close_internal()
                    return BrowserActionResult(ok=True, output="Navegador cerrado.", state=self.get_state())

                if action == "toggle_headless":
                    want_headless = (
                        bool(arguments["headless"])
                        if arguments.get("headless") is not None
                        else (not self.headless)
                    )
                    saved_url = self.current_url
                    await self._close_internal()
                    await self._ensure_browser(headless=want_headless, custom_binary=custom_binary)
                    if saved_url and saved_url != "about:blank":
                        await self._cdp("Page.navigate", {"url": saved_url})
                        await self._wait_for_settle(3.5)
                    snap = await self._index_and_snapshot()
                    _, shot_path, shot_url = await self.capture_screenshot(annotate=False)
                    await self._refresh_tabs()
                    mode_label = "segundo plano (headless)" if want_headless else "ventana visible"
                    return BrowserActionResult(
                        ok=True,
                        output=f"Navegador cambiado a {mode_label}.\n{self._format_snapshot_text(snap)}",
                        screenshot_path=shot_path,
                        screenshot_url=shot_url,
                        state=self.get_state(),
                    )

                await self._ensure_browser(headless=headless_default, custom_binary=custom_binary)

                if action == "open":
                    url = _normalize_url(str(arguments.get("url") or ""))
                    if not url:
                        return BrowserActionResult(ok=False, output="Falta el parámetro `url`.", state=self.get_state())
                    await self._cdp("Page.navigate", {"url": url})
                    await self._wait_for_settle(4.0)
                    snap = await self._index_and_snapshot()
                    _, shot_path, shot_url = await self.capture_screenshot(annotate=False)
                    await self._refresh_tabs()
                    return BrowserActionResult(
                        ok=True,
                        output=self._format_snapshot_text(snap),
                        screenshot_path=shot_path,
                        screenshot_url=shot_url,
                        state=self.get_state(),
                    )

                if action in ("snapshot", "get_text"):
                    snap = await self._index_and_snapshot()
                    _, shot_path, shot_url = await self.capture_screenshot(annotate=False)
                    await self._refresh_tabs()
                    return BrowserActionResult(
                        ok=True,
                        output=self._format_snapshot_text(snap),
                        screenshot_path=shot_path,
                        screenshot_url=shot_url,
                        state=self.get_state(),
                    )

                if action == "screenshot":
                    annotate = bool(arguments.get("annotate", True))
                    full_page = bool(arguments.get("full_page", False))
                    snap = await self._index_and_snapshot()
                    _, shot_path, shot_url = await self.capture_screenshot(annotate=annotate, full_page=full_page)
                    await self._refresh_tabs()
                    note = "con anotaciones [ref]" if annotate else "limpia"
                    return BrowserActionResult(
                        ok=True,
                        output=f"Captura ({note}) guardada en {shot_path}.\nURL: {snap.get('url', '')} · Título: {snap.get('title', '')}",
                        screenshot_path=shot_path,
                        screenshot_url=shot_url,
                        attach_image=True,
                        state=self.get_state(),
                    )

                if action == "click":
                    cx, cy = await self._resolve_target_coords(
                        ref=arguments.get("ref"),
                        selector=str(arguments.get("selector") or ""),
                        x=arguments.get("x"),
                        y=arguments.get("y"),
                    )
                    await self._dispatch_click(cx, cy)
                    await asyncio.sleep(0.55)
                    snap = await self._index_and_snapshot()
                    _, shot_path, shot_url = await self.capture_screenshot(annotate=False)
                    await self._refresh_tabs()
                    return BrowserActionResult(
                        ok=True,
                        output=f"Click en ({round(cx)}, {round(cy)}).\n{self._format_snapshot_text(snap)}",
                        screenshot_path=shot_path,
                        screenshot_url=shot_url,
                        state=self.get_state(),
                    )

                if action == "type":
                    text = str(arguments.get("text") or "")
                    ref = arguments.get("ref")
                    selector = str(arguments.get("selector") or "")
                    has_target = ref is not None or bool(selector.strip())
                    if has_target:
                        cx, cy = await self._resolve_target_coords(ref=ref, selector=selector)
                        await self._dispatch_click(cx, cy)
                        await asyncio.sleep(0.1)

                    should_clear = bool(arguments.get("clear", has_target))
                    if should_clear:
                        await self._eval_js(
                            """(() => {
                                const el = document.activeElement;
                                if (!el) return;
                                if ('value' in el) {
                                    const proto = Object.getOwnPropertyDescriptor(Object.getPrototypeOf(el), 'value')
                                        || Object.getOwnPropertyDescriptor(HTMLInputElement.prototype, 'value')
                                        || Object.getOwnPropertyDescriptor(HTMLTextAreaElement.prototype, 'value');
                                    if (proto && proto.set) proto.set.call(el, '');
                                    else el.value = '';
                                    el.dispatchEvent(new Event('input', {bubbles: true}));
                                } else if (el.isContentEditable) {
                                    el.textContent = '';
                                }
                            })()"""
                        )

                    if text:
                        await self._cdp("Input.insertText", {"text": text})
                    if arguments.get("submit"):
                        await self._dispatch_key("Enter")
                        await asyncio.sleep(0.6)
                    else:
                        await asyncio.sleep(0.25)

                    snap = await self._index_and_snapshot()
                    _, shot_path, shot_url = await self.capture_screenshot(annotate=False)
                    await self._refresh_tabs()
                    return BrowserActionResult(
                        ok=True,
                        output=f"Texto introducido ({len(text)} chars).\n{self._format_snapshot_text(snap)}",
                        screenshot_path=shot_path,
                        screenshot_url=shot_url,
                        state=self.get_state(),
                    )

                if action == "press":
                    key = str(arguments.get("key") or "")
                    await self._dispatch_key(key)
                    await asyncio.sleep(0.4)
                    snap = await self._index_and_snapshot()
                    _, shot_path, shot_url = await self.capture_screenshot(annotate=False)
                    return BrowserActionResult(
                        ok=True,
                        output=f"Tecla `{key}` pulsada.\n{self._format_snapshot_text(snap)}",
                        screenshot_path=shot_path,
                        screenshot_url=shot_url,
                        state=self.get_state(),
                    )

                if action == "scroll":
                    direction = str(arguments.get("direction") or "down").strip().lower()
                    amount = max(50, min(5000, int(arguments.get("amount") or 600)))
                    if direction == "top":
                        js = "window.scrollTo({top: 0, behavior: 'instant'})"
                    elif direction == "bottom":
                        js = "window.scrollTo({top: document.documentElement.scrollHeight, behavior: 'instant'})"
                    elif direction == "up":
                        js = f"window.scrollBy(0, -{amount})"
                    else:
                        js = f"window.scrollBy(0, {amount})"
                    await self._eval_js(js)
                    await asyncio.sleep(0.25)
                    snap = await self._index_and_snapshot()
                    _, shot_path, shot_url = await self.capture_screenshot(annotate=False)
                    return BrowserActionResult(
                        ok=True,
                        output=f"Scroll `{direction}`.\n{self._format_snapshot_text(snap)}",
                        screenshot_path=shot_path,
                        screenshot_url=shot_url,
                        state=self.get_state(),
                    )

                if action == "wait":
                    seconds = max(0.1, min(15.0, float(arguments.get("seconds") or 1.5)))
                    selector = str(arguments.get("selector") or "").strip()
                    if selector:
                        sel_json = json.dumps(selector)
                        deadline = time.monotonic() + seconds
                        found = False
                        while time.monotonic() < deadline:
                            if await self._eval_js(f"Boolean(document.querySelector({sel_json}))"):
                                found = True
                                break
                            await asyncio.sleep(0.25)
                        if not found:
                            return BrowserActionResult(
                                ok=False,
                                output=f"Timeout esperando selector `{selector}` tras {seconds:.1f}s.",
                                state=self.get_state(),
                            )
                    else:
                        await asyncio.sleep(seconds)
                    snap = await self._index_and_snapshot()
                    _, shot_path, shot_url = await self.capture_screenshot(annotate=False)
                    return BrowserActionResult(
                        ok=True,
                        output=self._format_snapshot_text(snap),
                        screenshot_path=shot_path,
                        screenshot_url=shot_url,
                        state=self.get_state(),
                    )

                if action in ("back", "forward", "reload"):
                    if action == "reload":
                        await self._cdp("Page.reload", {"ignoreCache": False})
                    else:
                        hist = await self._cdp("Page.getNavigationHistory")
                        idx = int(hist.get("currentIndex") or 0)
                        entries = hist.get("entries") or []
                        next_idx = idx - 1 if action == "back" else idx + 1
                        if next_idx < 0 or next_idx >= len(entries):
                            return BrowserActionResult(
                                ok=False,
                                output=f"No hay entrada en el historial para `{action}`.",
                                state=self.get_state(),
                            )
                        await self._cdp("Page.navigateToHistoryEntry", {"entryId": entries[next_idx]["id"]})
                    await self._wait_for_settle(3.0)
                    snap = await self._index_and_snapshot()
                    _, shot_path, shot_url = await self.capture_screenshot(annotate=False)
                    await self._refresh_tabs()
                    return BrowserActionResult(
                        ok=True,
                        output=self._format_snapshot_text(snap),
                        screenshot_path=shot_path,
                        screenshot_url=shot_url,
                        state=self.get_state(),
                    )

                if action == "eval":
                    script = str(arguments.get("script") or "")
                    if not script.strip():
                        return BrowserActionResult(ok=False, output="Falta el parámetro `script`.", state=self.get_state())
                    val = await self._eval_js(script)
                    serialized = json.dumps(val, ensure_ascii=False, indent=2) if not isinstance(val, str) else val
                    if len(serialized) > 16000:
                        serialized = serialized[:16000] + "\n... [salida truncada]"
                    _, shot_path, shot_url = await self.capture_screenshot(annotate=False)
                    return BrowserActionResult(
                        ok=True,
                        output=serialized,
                        screenshot_path=shot_path,
                        screenshot_url=shot_url,
                        state=self.get_state(),
                    )

                if action == "tabs":
                    sub = str(arguments.get("subaction") or "list").strip().lower()
                    tabs = await self._refresh_tabs()
                    if sub == "list":
                        lines = [f"[{t['index']}] {'* ' if t['active'] else ''}{t['title'] or '(sin título)'} -> {t['url']}" for t in tabs]
                        return BrowserActionResult(ok=True, output="\n".join(lines) or "(sin pestañas)", state=self.get_state())
                    if sub == "new":
                        new_url = _normalize_url(str(arguments.get("url") or "about:blank")) or "about:blank"
                        async with httpx.AsyncClient(timeout=5.0) as client:
                            r = await client.put(f"http://127.0.0.1:{self._port}/json/new?{urllib.parse.quote(new_url)}")
                            r.raise_for_status()
                            nt = r.json()
                        self._target_id = str(nt.get("id") or "")
                        await self._connect_ws(str(nt["webSocketDebuggerUrl"]))
                        await self._wait_for_settle(3.0)
                        snap = await self._index_and_snapshot()
                        _, shot_path, shot_url = await self.capture_screenshot(annotate=False)
                        await self._refresh_tabs()
                        return BrowserActionResult(
                            ok=True,
                            output=f"Nueva pestaña abierta.\n{self._format_snapshot_text(snap)}",
                            screenshot_path=shot_path,
                            screenshot_url=shot_url,
                            state=self.get_state(),
                        )
                    t_idx = int(arguments.get("tab_index") if arguments.get("tab_index") is not None else -1)
                    if t_idx < 0 or t_idx >= len(tabs):
                        return BrowserActionResult(ok=False, output=f"Índice de pestaña inválido: {t_idx}", state=self.get_state())
                    chosen = tabs[t_idx]
                    if sub == "switch":
                        async with httpx.AsyncClient(timeout=5.0) as client:
                            await client.get(f"http://127.0.0.1:{self._port}/json/activate/{chosen['id']}")
                        self._target_id = chosen["id"]
                        await self._connect_ws(chosen["ws_url"])
                        snap = await self._index_and_snapshot()
                        _, shot_path, shot_url = await self.capture_screenshot(annotate=False)
                        await self._refresh_tabs()
                        return BrowserActionResult(
                            ok=True,
                            output=f"Pestaña [{t_idx}] activada.\n{self._format_snapshot_text(snap)}",
                            screenshot_path=shot_path,
                            screenshot_url=shot_url,
                            state=self.get_state(),
                        )
                    if sub == "close":
                        if len(tabs) <= 1:
                            return BrowserActionResult(ok=False, output="No se puede cerrar la única pestaña abierta (usa `close` para cerrar el navegador).", state=self.get_state())
                        async with httpx.AsyncClient(timeout=5.0) as client:
                            await client.get(f"http://127.0.0.1:{self._port}/json/close/{chosen['id']}")
                        tabs_after = await self._refresh_tabs()
                        if chosen["id"] == self._target_id and tabs_after:
                            self._target_id = tabs_after[0]["id"]
                            await self._connect_ws(tabs_after[0]["ws_url"])
                        snap = await self._index_and_snapshot()
                        _, shot_path, shot_url = await self.capture_screenshot(annotate=False)
                        await self._refresh_tabs()
                        return BrowserActionResult(
                            ok=True,
                            output=f"Pestaña [{t_idx}] cerrada.",
                            screenshot_path=shot_path,
                            screenshot_url=shot_url,
                            state=self.get_state(),
                        )
                    return BrowserActionResult(ok=False, output=f"Subacción de tabs desconocida: {sub}", state=self.get_state())

                return BrowserActionResult(ok=False, output=f"Acción de navegador desconocida: `{action}`", state=self.get_state())
            except Exception as exc:
                return BrowserActionResult(ok=False, output=f"Error en navegador (`{action}`): {exc}", state=self.get_state())
