"""Native desktop launcher for standalone MicroHarness (PyWebView + Uvicorn)."""
from __future__ import annotations

import argparse
import asyncio
import os
import secrets
import shutil
import socket
import ssl
import subprocess
import sys
import threading
import time
import urllib.request
import webbrowser
from pathlib import Path

import uvicorn

from micro_harness.command_env import hide_environ
from micro_harness.local_only import (
    build_allowed_origins,
    get_lan_ipv4_addresses,
    install_uvicorn_token_log_filter,
    is_loopback_host,
    print_lan_access_banner,
    resolve_lan_tls_config,
)

ROOT_DIR = Path(__file__).resolve().parent
if str(ROOT_DIR) not in sys.path:
    sys.path.insert(0, str(ROOT_DIR))

from micro_harness.__main__ import (  # noqa: E402
    build_standalone_app,
    bundle_root,
    default_standalone_agent_dir,
    is_frozen,
    run_interactive_cli,
)

EDGE_PATHS = [
    Path(r"C:\Program Files (x86)\Microsoft\Edge\Application\msedge.exe"),
    Path(r"C:\Program Files\Microsoft\Edge\Application\msedge.exe"),
]


def select_webview_gui(plat: str | None = None) -> str | None:
    target = plat or sys.platform
    if target == "win32":
        return "edgechromium"
    if target == "darwin":
        return "cocoa"
    return None


def find_free_port(host: str, preferred: int, strict: bool = False, max_tries: int = 40) -> int:
    candidates = [preferred] if strict else [preferred + i for i in range(max_tries)]
    for port in candidates:
        with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
            sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
            try:
                sock.bind((host, port))
                return port
            except OSError:
                continue
    return preferred


def wait_for_server(
    url: str,
    timeout: float = 20.0,
    auth_token: str = "",
    ssl_certfile: str = "",
) -> bool:
    deadline = time.monotonic() + timeout
    headers = {"Authorization": f"Bearer {auth_token}"} if auth_token else {}
    ssl_ctx = ssl.create_default_context(cafile=ssl_certfile) if ssl_certfile else None
    # Straight to this server: through `http_proxy` the LAN token would go to the proxy, and its answer would count.
    direct = urllib.request.build_opener(urllib.request.ProxyHandler({}), urllib.request.HTTPSHandler(context=ssl_ctx))
    while time.monotonic() < deadline:
        try:
            req = urllib.request.Request(url, headers=headers)
            with direct.open(req, timeout=1.5) as resp:
                if resp.status == 200:
                    return True
        except Exception:
            time.sleep(0.2)
    return False


def _find_browser_app_bin() -> str:
    if sys.platform == "win32":
        for p in EDGE_PATHS:
            if p.exists():
                return str(p)
        return shutil.which("msedge") or ""
    if sys.platform == "darwin":
        for p in (
            "/Applications/Google Chrome.app/Contents/MacOS/Google Chrome",
            "/Applications/Microsoft Edge.app/Contents/MacOS/Microsoft Edge",
            "/Applications/Chromium.app/Contents/MacOS/Chromium",
        ):
            if Path(p).exists():
                return p
        return ""
    for cmd in ("chromium", "chromium-browser", "google-chrome", "microsoft-edge"):
        found = shutil.which(cmd)
        if found:
            return found
    return ""


def open_browser_app_window(url: str, data_dir: Path) -> None:
    browser_bin = _find_browser_app_bin()
    if browser_bin:
        profile_dir = data_dir / "browser_profile"
        profile_dir.mkdir(parents=True, exist_ok=True)
        try:
            subprocess.Popen(
                [
                    browser_bin,
                    f"--app={url}",
                    "--window-size=1320,860",
                    f"--user-data-dir={profile_dir}",
                    "--no-first-run",
                ],
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
            )
            return
        except Exception:
            pass
    webbrowser.open(url)


def resolve_window_icon() -> str | None:
    if sys.platform == "win32":
        candidates = [
            bundle_root() / "frontend" / "dist" / "favicon.ico",
            bundle_root() / "frontend" / "public" / "favicon.ico",
            ROOT_DIR / "frontend" / "dist" / "favicon.ico",
            ROOT_DIR / "frontend" / "public" / "favicon.ico",
        ]
    else:
        candidates = [
            bundle_root() / "frontend" / "dist" / "logo-icon.png",
            bundle_root() / "frontend" / "public" / "logo-icon.png",
            ROOT_DIR / "frontend" / "dist" / "logo-icon.png",
            ROOT_DIR / "frontend" / "public" / "logo-icon.png",
        ]
    for p in candidates:
        if p.exists() and p.is_file():
            return str(p)
    return None


def main() -> None:
    hide_environ()  # the commands of the agent are its children: they would read its tokens from /proc
    parser = argparse.ArgumentParser(description="MicroHarness Desktop Launcher")
    parser.add_argument("--host", default="127.0.0.1")
    parser.add_argument("--port", type=int, default=8787)
    parser.add_argument("--strict-port", action="store_true")
    parser.add_argument("--no-window", action="store_true")
    parser.add_argument("--browser", action="store_true")
    parser.add_argument("--cli", action="store_true", help="Run interactive terminal CLI instead of GUI")
    parser.add_argument("--workspace", default="", help="Default workspace directory")
    parser.add_argument("--base-url", default="http://127.0.0.1:8080/v1")
    parser.add_argument("--model", default="default")
    parser.add_argument("--api-key", default="")
    parser.add_argument("--no-tls", action="store_true", help="Disable auto-TLS when binding beyond loopback")
    parser.add_argument("--ssl-certfile", default="", help="Path to TLS certificate PEM file")
    parser.add_argument("--ssl-keyfile", default="", help="Path to TLS private key PEM file")
    args = parser.parse_args()

    agent_dir = default_standalone_agent_dir()
    workspace = Path(args.workspace).expanduser().resolve() if args.workspace else Path.home()

    if args.cli:
        asyncio.run(run_interactive_cli(agent_dir, workspace, args.base_url, args.model, args.api_key))
        return

    install_uvicorn_token_log_filter(env_vars=("MICROHARNESS_LAN_TOKEN", "OMNILLM_LAN_TOKEN"))

    probe_host = "127.0.0.1" if args.host in ("0.0.0.0", "::", "") else args.host
    port = find_free_port(probe_host, args.port, strict=args.strict_port)

    lan_token = os.environ.get("MICROHARNESS_LAN_TOKEN", "").strip()
    allowed_hosts = [args.host]
    tls_info = None
    if not is_loopback_host(args.host):
        if not lan_token:
            lan_token = secrets.token_urlsafe(32)
            os.environ["MICROHARNESS_LAN_TOKEN"] = lan_token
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
    url = f"{scheme}://{probe_host}:{port}/"
    health_url = f"{scheme}://{probe_host}:{port}/api/app/mode"

    origin_hosts = [
        *os.environ.get("MICROHARNESS_ALLOWED_HOSTS", "").split(","),
        *allowed_hosts,
        probe_host,
        "127.0.0.1",
        "localhost",
        "::1",
    ]
    allowed_origins = build_allowed_origins(origin_hosts, port, schemes=(scheme,))

    if not is_loopback_host(args.host):
        print_lan_access_banner("MicroHarness", args.host, probe_host, port, lan_token, tls_info)

    app = build_standalone_app(
        agent_dir=agent_dir,
        workspace=workspace,
        base_url=args.base_url,
        model=args.model,
        api_key=args.api_key,
        allowed_hosts=allowed_hosts,
        allowed_origins=allowed_origins,
    )

    frozen = is_frozen()
    uv_kwargs: dict = {
        "host": args.host,
        "port": port,
        "log_level": "warning" if frozen else "info",
        "ws": "websockets",
        # An open turn is cancelled, and its command with it, instead of keeping the server up.
        "timeout_graceful_shutdown": 2,
    }
    if tls_info:
        uv_kwargs["ssl_certfile"] = str(tls_info[0])
        uv_kwargs["ssl_keyfile"] = str(tls_info[1])
    if frozen:
        uv_kwargs["log_config"] = None

    server = uvicorn.Server(uvicorn.Config(app, **uv_kwargs))

    def _request_shutdown() -> None:
        server.should_exit = True
        try:
            import webview

            for win in list(webview.windows):
                win.destroy()
        except Exception:
            pass

    if hasattr(app.state, "updater"):
        app.state.updater.set_shutdown_callback(_request_shutdown)

    if args.no_window:
        if not frozen:
            print(f"[MicroHarness] Sirviendo en {url}", flush=True)
        server.run()
        return

    server_thread = threading.Thread(target=server.run, daemon=True)
    server_thread.start()

    if not wait_for_server(
        health_url,
        timeout=20.0,
        auth_token=lan_token,
        ssl_certfile=str(tls_info[0]) if tls_info else "",
    ):
        server.should_exit = True
        raise SystemExit("MicroHarness failed to start in time.")

    if args.browser:
        open_browser_app_window(url, agent_dir)
        try:
            while server_thread.is_alive():
                time.sleep(0.5)
        except KeyboardInterrupt:
            pass
        finally:
            server.should_exit = True
            server_thread.join(timeout=5)
        return

    try:
        import webview

        icon_path = resolve_window_icon()
        webview.create_window(
            "MicroHarness — Harness Agéntico Ligero",
            url,
            width=1320,
            height=860,
            min_size=(960, 640),
            background_color="#070a10",
            text_select=True,
        )
        storage_dir = agent_dir / "webview_cache"
        storage_dir.mkdir(parents=True, exist_ok=True)
        start_kwargs: dict = {
            "private_mode": False,
            "storage_path": str(storage_dir),
        }
        gui_backend = select_webview_gui()
        if gui_backend:
            start_kwargs["gui"] = gui_backend
        if icon_path and sys.platform != "darwin":
            start_kwargs["icon"] = icon_path
        webview.start(**start_kwargs)
    except Exception:
        open_browser_app_window(url, agent_dir)
        try:
            while server_thread.is_alive():
                time.sleep(0.5)
        except KeyboardInterrupt:
            pass
    finally:
        server.should_exit = True
        server_thread.join(timeout=5)


if __name__ == "__main__":
    main()
