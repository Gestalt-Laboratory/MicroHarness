"""Keep the local HTTP/WebSocket API reachable only from the app itself.

The API can write files, run commands and start MCP servers, so a web page open in
the user's browser must not be able to call it. Browsers attach `Origin` to
cross-site fetches and WebSocket handshakes and `Sec-Fetch-Site` to every request;
DNS rebinding is caught by `Host`. Clients that are not browsers (CLI, health
checks, `httpx`) send no `Origin` and are not affected.

Other hosts (to open the UI from another machine) are added explicitly: the address
the server was bound to and a comma-separated environment variable. Starlette builds
the middleware at the first request or at startup, so that variable may still be set
after the app object has been created.
"""
from __future__ import annotations

import os
from typing import Any, Awaitable, Callable, Iterable, MutableMapping
from urllib.parse import urlsplit

Scope = MutableMapping[str, Any]
Message = MutableMapping[str, Any]
Receive = Callable[[], Awaitable[Message]]
Send = Callable[[Message], Awaitable[None]]
ASGIApp = Callable[[Scope, Receive, Send], Awaitable[None]]

LOCAL_HOSTS = frozenset({"127.0.0.1", "localhost", "::1"})


def host_name(value: str) -> str:
    """Host name of a `Host` value or an origin URL, lowercase, without port or brackets."""
    text = (value or "").strip()
    if not text:
        return ""
    if "://" not in text:
        text = f"//{text}"
    try:
        return urlsplit(text).hostname or ""
    except ValueError:
        return ""


def hosts_from_env(var_name: str) -> list[str]:
    """Comma-separated extra hosts from an environment variable (e.g. `my-pc.local,192.168.1.20`)."""
    return [h.strip() for h in os.environ.get(var_name, "").split(",") if h.strip()]


def allowed_host_names(extra_hosts: Iterable[str] = ()) -> frozenset[str]:
    """Loopback names plus the extra hosts (the address the server was bound to, hosts from the environment)."""
    return LOCAL_HOSTS | frozenset(n for n in (host_name(h) for h in extra_hosts) if n)


class LocalOnlyMiddleware:
    """Reject HTTP and WebSocket requests coming from other sites or unexpected hosts."""

    def __init__(self, app: ASGIApp, extra_hosts: Iterable[str] = (), env_var: str = "") -> None:
        self.app = app
        self.allowed = allowed_host_names([*extra_hosts, *(hosts_from_env(env_var) if env_var else [])])

    def is_allowed(self, headers: dict[str, str]) -> bool:
        if host_name(headers.get("host", "")) not in self.allowed:
            return False
        origin = headers.get("origin")
        if origin is not None and host_name(origin) not in self.allowed:
            return False
        return headers.get("sec-fetch-site", "") != "cross-site"

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] not in ("http", "websocket"):
            await self.app(scope, receive, send)
            return
        headers = {k.decode("latin-1").lower(): v.decode("latin-1") for k, v in scope.get("headers", [])}
        if self.is_allowed(headers):
            await self.app(scope, receive, send)
            return
        if scope["type"] == "websocket":
            await send({"type": "websocket.close", "code": 1008})
            return
        body = "Solicitud rechazada: la API solo acepta peticiones de la propia aplicación.".encode("utf-8")
        await send(
            {
                "type": "http.response.start",
                "status": 403,
                "headers": [
                    (b"content-type", b"text/plain; charset=utf-8"),
                    (b"content-length", str(len(body)).encode("ascii")),
                ],
            }
        )
        await send({"type": "http.response.body", "body": body})
