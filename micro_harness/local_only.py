"""Keep the local HTTP/WebSocket API reachable only from the app itself.

The API can write files, run commands and start MCP servers, so a web page open in
another origin or port must not be able to call it. Browsers attach `Origin` to
cross-site/cross-port fetches and WebSocket handshakes and `Sec-Fetch-Site` to every
request; DNS rebinding is caught by `Host`. When exposed beyond loopback, a bearer/cookie
token is required and dangerous local administration paths from remote hosts are blocked.
"""
from __future__ import annotations

import hmac
import ipaddress
import os
from http.cookies import SimpleCookie
from pathlib import Path
from typing import Any, Awaitable, Callable, Iterable, MutableMapping, Optional
from urllib.parse import parse_qs, urlencode, urlsplit, urlunsplit

Scope = MutableMapping[str, Any]
Message = MutableMapping[str, Any]
Receive = Callable[[], Awaitable[Message]]
Send = Callable[[Message], Awaitable[None]]
ASGIApp = Callable[[Scope, Receive, Send], Awaitable[None]]

LOCAL_HOSTS = frozenset({"127.0.0.1", "localhost", "::1"})
LAN_TOKEN_COOKIE = "omnillm_lan_token"


def host_name(value: str) -> str:
    """Host name of a `Host` value or an origin URL, lowercase, without port or brackets."""
    text = (value or "").strip()
    if not text:
        return ""
    if "://" not in text:
        text = f"//{text}"
    try:
        return (urlsplit(text).hostname or "").lower()
    except ValueError:
        return ""


def parse_host_port(value: str) -> tuple[str, Optional[int]]:
    """Return lowercase `(hostname, port)` from a `Host` header value."""
    text = (value or "").strip()
    if not text:
        return "", None
    if "://" not in text:
        text = f"//{text}"
    try:
        parsed = urlsplit(text)
        return (parsed.hostname or "").lower(), parsed.port
    except ValueError:
        return "", None


def parse_origin(value: str) -> tuple[str, str, Optional[int]]:
    """Return `(scheme, hostname, effective_port)` from an `Origin` header."""
    text = (value or "").strip()
    if not text or text.lower() == "null":
        return "", "", None
    try:
        parsed = urlsplit(text)
    except ValueError:
        return "", "", None
    scheme = (parsed.scheme or "").lower()
    hostname = (parsed.hostname or "").lower()
    if not scheme or not hostname:
        return "", "", None
    port = parsed.port
    if port is None:
        port = 443 if scheme == "https" else (80 if scheme == "http" else None)
    return scheme, hostname, port


def is_loopback_host(host: str) -> bool:
    """Return True when *host* is a loopback literal: `localhost`, an IPv4 in 127.0.0.0/8 or `::1`.

    Accepts a bare host, `host:port`, a bracketed IPv6 (`[::1]:8080`) or an origin URL. A name that merely starts
    with `127.` (`127.evil.example`) is a DNS name anyone can point anywhere, so it is not loopback.
    """
    clean = host_name(host)
    if not clean:
        # `host_name` can't parse a bare IPv6 without brackets (`::1`): try the raw value as an address.
        clean = (host or "").strip().strip("[]").lower()
    if clean == "localhost":
        return True
    try:
        return ipaddress.ip_address(clean.split("%", 1)[0]).is_loopback
    except ValueError:
        return False


def is_remote_scope(scope: Any) -> bool:
    """Whether an ASGI request comes from another machine (a non-loopback client address)."""
    client = scope.get("client") if hasattr(scope, "get") else None
    if not client or not isinstance(client, (tuple, list)):
        return False
    ip = str(client[0] or "").strip().lower()
    if not ip:
        return False
    # TestClient uses 'testclient'; treat only explicit remote/non-loopback IPs as remote
    if ip in ("testclient", "127.0.0.1", "::1", "localhost") or ip.startswith("127."):
        return False
    return True


def _real(raw: str) -> Optional[Path]:
    try:
        return Path(os.path.realpath(Path(raw).expanduser()))
    except (OSError, ValueError, RuntimeError):
        return None


def workspace_within(raw: str, roots: Iterable[str]) -> bool:
    """Whether the folder *raw* is one of *roots* or inside one (real paths: a link can't lead out of them)."""
    target = _real(raw)
    if target is None:
        return False
    for root in roots:
        if not str(root or "").strip():
            continue
        base = _real(str(root))
        if base is not None and (target == base or target.is_relative_to(base)):
            return True
    return False


def hosts_from_env(var_name: str) -> list[str]:
    """Comma-separated extra hosts from an environment variable (e.g. `my-pc.local,192.168.1.20`)."""
    if not var_name:
        return []
    return [h.strip() for h in os.environ.get(var_name, "").split(",") if h.strip()]


def allowed_host_names(extra_hosts: Iterable[str] = ()) -> frozenset[str]:
    """Loopback names plus the extra hosts (the address the server was bound to, hosts from the environment)."""
    return LOCAL_HOSTS | frozenset(n for n in (host_name(h) for h in extra_hosts) if n)


def build_allowed_origins(hosts: Iterable[str], port: int) -> list[str]:
    """Build exact `http://<host>:<port>` and `http://<host>` origin strings."""
    origins: list[str] = []
    for raw in hosts:
        h = host_name(raw)
        if not h or h in ("0.0.0.0", "::"):
            continue
        formatted = f"[{h}]" if ":" in h else h
        origins.append(f"http://{formatted}:{port}")
        if port == 80:
            origins.append(f"http://{formatted}")
    return list(dict.fromkeys(origins))


def _extract_token_from_headers(headers: dict[str, str], is_websocket: bool = False) -> str:
    auth = (headers.get("authorization") or "").strip()
    if auth.lower().startswith("bearer "):
        return auth[7:].strip()

    raw_cookie = headers.get("cookie") or ""
    if raw_cookie:
        jar: SimpleCookie[str] = SimpleCookie()
        try:
            jar.load(raw_cookie)
            morsel = jar.get(LAN_TOKEN_COOKIE)
            if morsel and morsel.value:
                return morsel.value.strip()
        except Exception:
            pass

    if is_websocket:
        raw_proto = headers.get("sec-websocket-protocol") or ""
        for item in raw_proto.split(","):
            clean = item.strip()
            for prefix in ("bearer.", "omnillm-token."):
                if clean.lower().startswith(prefix):
                    return clean[len(prefix) :].strip()
    return ""


def _selected_ws_subprotocol(headers: dict[str, str]) -> Optional[bytes]:
    raw_proto = headers.get("sec-websocket-protocol") or ""
    for item in raw_proto.split(","):
        clean = item.strip()
        low = clean.lower()
        if low.startswith("bearer.") or low.startswith("omnillm-token."):
            return clean.encode("ascii", errors="ignore")
    return None


def _restricted(rule: str, method: str, path: str) -> bool:
    """Whether a LAN-restricted rule covers this request: a path prefix (every method) or `METHOD /prefix`."""
    verb, sep, prefix = rule.partition(" ")
    if not sep:
        return path.startswith(rule)
    return method == verb.upper() and path.startswith(prefix.strip())


class LocalOnlyMiddleware:
    """Reject HTTP/WS requests from other origins/ports, unexpected hosts, or unauthenticated LAN callers."""

    def __init__(
        self,
        app: ASGIApp,
        extra_hosts: Iterable[str] = (),
        env_var: str = "",
        allowed_origins: Iterable[str] = (),
        origins_env_var: str = "",
        auth_token: str = "",
        auth_token_env_var: str = "",
        lan_restricted_prefixes: Iterable[str] = (),
    ) -> None:
        self.app = app
        self._extra_hosts = list(extra_hosts)
        self._env_var = env_var
        self._allowed_origins = list(allowed_origins)
        self._origins_env_var = origins_env_var
        self._auth_token = auth_token
        self._auth_token_env_var = auth_token_env_var
        self._lan_restricted_prefixes = tuple(lan_restricted_prefixes)

        self.allowed = allowed_host_names([*self._extra_hosts, *hosts_from_env(self._env_var)])
        self.allowed_origins_set = self._build_origin_set()

    def _build_origin_set(self) -> frozenset[tuple[str, str, Optional[int]]]:
        raw = [*self._allowed_origins, *hosts_from_env(self._origins_env_var)]
        parsed: set[tuple[str, str, Optional[int]]] = set()
        for item in raw:
            sch, hn, port = parse_origin(item)
            if sch and hn and port is not None:
                parsed.add((sch, hn, port))
        return frozenset(parsed)

    def _effective_token(self) -> str:
        if self._auth_token:
            return self._auth_token
        if self._auth_token_env_var:
            return os.environ.get(self._auth_token_env_var, "").strip()
        return ""

    def is_allowed(self, headers: dict[str, str]) -> bool:
        req_host, req_port = parse_host_port(headers.get("host", ""))
        if req_host not in self.allowed:
            return False

        sec_fetch_site = (headers.get("sec-fetch-site") or "").strip().lower()
        if sec_fetch_site and sec_fetch_site not in ("same-origin", "none"):
            return False

        origin = headers.get("origin")
        if origin is not None:
            o_scheme, o_host, o_port = parse_origin(origin)
            if not o_host or o_host not in self.allowed:
                return False
            if self.allowed_origins_set:
                if (o_scheme, o_host, o_port) not in self.allowed_origins_set:
                    return False
            else:
                expected_port = req_port if req_port is not None else (443 if o_scheme == "https" else 80)
                if o_port != expected_port:
                    return False
        return True

    @staticmethod
    def _is_remote_client(scope: Scope) -> bool:
        return is_remote_scope(scope)

    @staticmethod
    async def _send_text(send: Send, status: int, text: str) -> None:
        body = text.encode("utf-8")
        await send(
            {
                "type": "http.response.start",
                "status": status,
                "headers": [
                    (b"content-type", b"text/plain; charset=utf-8"),
                    (b"content-length", str(len(body)).encode("ascii")),
                ],
            }
        )
        await send({"type": "http.response.body", "body": body})

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] not in ("http", "websocket"):
            await self.app(scope, receive, send)
            return

        headers = {k.decode("latin-1").lower(): v.decode("latin-1") for k, v in scope.get("headers", [])}
        if not self.is_allowed(headers):
            if scope["type"] == "websocket":
                await send({"type": "websocket.close", "code": 1008})
                return
            await self._send_text(
                send,
                403,
                "Solicitud rechazada: origen o destino no permitido.",
            )
            return

        expected_token = self._effective_token()
        path = str(scope.get("path") or "/")

        if self._is_remote_client(scope) and not expected_token:
            if scope["type"] == "websocket":
                await send({"type": "websocket.close", "code": 1008})
                return
            await self._send_text(
                send,
                403,
                "Acceso remoto rechazado: se requiere MICROHARNESS_LAN_TOKEN para conexiones fuera de loopback.",
            )
            return

        if expected_token:
            if scope["type"] == "http" and scope.get("method") == "GET" and not path.startswith("/api/"):
                raw_qs = (scope.get("query_string") or b"").decode("latin-1")
                qs = parse_qs(raw_qs, keep_blank_values=True)
                q_tok = (qs.get("token") or [""])[0].strip()
                if q_tok and hmac.compare_digest(q_tok, expected_token):
                    remaining = {k: v for k, v in qs.items() if k != "token"}
                    new_qs = urlencode(remaining, doseq=True)
                    location = urlunsplit(("", "", path, new_qs, "")) or "/"
                    cookie = f"{LAN_TOKEN_COOKIE}={expected_token}; HttpOnly; SameSite=Strict; Path=/"
                    await send(
                        {
                            "type": "http.response.start",
                            "status": 302,
                            "headers": [
                                (b"location", location.encode("ascii")),
                                (b"set-cookie", cookie.encode("ascii")),
                                (b"content-length", b"0"),
                            ],
                        }
                    )
                    await send({"type": "http.response.body", "body": b""})
                    return

            supplied = _extract_token_from_headers(headers, is_websocket=(scope["type"] == "websocket"))
            if not supplied or not hmac.compare_digest(supplied, expected_token):
                if scope["type"] == "websocket":
                    await send({"type": "websocket.close", "code": 1008})
                    return
                await self._send_text(
                    send,
                    401,
                    "No autorizado: se requiere el token de acceso local/LAN.",
                )
                return

        if expected_token and self._is_remote_client(scope) and self._lan_restricted_prefixes:
            method = str(scope.get("method") or "").upper()
            if any(_restricted(rule, method, path) for rule in self._lan_restricted_prefixes):
                if scope["type"] == "websocket":
                    await send({"type": "websocket.close", "code": 1008})
                    return
                await self._send_text(
                    send,
                    403,
                    "Acción restringida: esta ruta administrativa solo está permitida desde el equipo local.",
                )
                return

        if scope["type"] == "websocket":
            proto_hdr = _selected_ws_subprotocol(headers)
            if proto_hdr:
                async def _send_with_proto(msg: Message) -> None:
                    if msg.get("type") == "websocket.accept" and not msg.get("subprotocol"):
                        msg = {**msg, "subprotocol": proto_hdr.decode("ascii")}
                    await send(msg)

                await self.app(scope, receive, _send_with_proto)
                return

        await self.app(scope, receive, send)
