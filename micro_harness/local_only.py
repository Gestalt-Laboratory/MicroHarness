"""Keep the local HTTP/WebSocket API reachable only from the app itself.

The API can write files, run commands and start MCP servers, so a web page open in
another origin or port must not be able to call it. Browsers attach `Origin` to
cross-site/cross-port fetches and WebSocket handshakes and `Sec-Fetch-Site` to every
request; DNS rebinding is caught by `Host`. When exposed beyond loopback, a bearer/cookie
token is required and dangerous local administration paths from remote hosts are blocked.
"""
from __future__ import annotations

import hashlib
import hmac
import html
import ipaddress
import json
import logging
import os
import re
import shutil
import socket
import ssl
import subprocess
import tempfile
import time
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
MICROHARNESS_LAN_TOKEN_COOKIE = "microharness_lan_token"
LAN_AUTH_PATH = "/_lan_auth"

_TOKEN_QUERY_RE = re.compile(r"([?&]token=)[^&#\s\"']*", re.IGNORECASE)
_TOKEN_SUBPROTO_RE = re.compile(r"((?:bearer|omnillm-token)\.)[^\s,;\"']+", re.IGNORECASE)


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


#: Header with which the Plataforma's gateway says the role of the person behind a request (`administrador`,
#: `desarrollador`, `lector`). It can only take rights away: any role but `administrador` makes the request count as
#: remote (`is_remote_scope`), so the routes kept for this machine (`lan_restricted_prefixes`, the hub's local-only
#: actions, any workspace) are refused, whoever sent it.
PLATFORM_ROLE_HEADER = "x-plataforma-rol"
PLATFORM_ROLE_SCOPE_KEY = "plataforma_rol"
PLATFORM_ADMIN_ROLE = "administrador"
#: The Context Kernel projects that person may see (`*`, ids separated by commas, or empty = none): the ones their
#: router key publishes. Only read with a non-administrator role, so it too can only take rights away.
PLATFORM_PROJECTS_HEADER = "x-plataforma-proyectos"
PLATFORM_PROJECTS_SCOPE_KEY = "plataforma_proyectos"
PLATFORM_ACCOUNT_HEADER = "x-plataforma-usuario"
PLATFORM_ACCOUNT_SCOPE_KEY = "plataforma_usuario"
#: `1` when that person's account is marked NDA, whatever its role: what it writes only goes to private models. An
#: account that isn't (nor administers) doesn't see the confidential projects, not even with `*`.
PLATFORM_NDA_HEADER = "x-plataforma-nda"
PLATFORM_NDA_SCOPE_KEY = "plataforma_nda"


def _same_token(supplied: str, expected: str) -> bool:
    """In constant time and as bytes: `compare_digest` raises on a str that isn't ASCII, and that was a 500."""
    return hmac.compare_digest(supplied.encode("utf-8", "replace"), expected.encode("utf-8", "replace"))


def platform_projects(scope: Any) -> set[str] | None:
    """The projects a request through the Plataforma may see; None = no restriction (an administrator, or no gateway)."""
    if not platform_role_restricted(scope):
        return None
    raw = scope.get(PLATFORM_PROJECTS_SCOPE_KEY) if hasattr(scope, "get") else None
    values = {p.strip() for p in str(raw or "").split(",") if p.strip()}
    return None if "*" in values else values


def platform_user(scope: Any) -> str:
    """The Plataforma account a request comes from, whatever its role; "" without a gateway in front."""
    return str(scope.get(PLATFORM_ACCOUNT_SCOPE_KEY) or "").strip().lower() if hasattr(scope, "get") else ""


def platform_account(scope: Any) -> str | None:
    """`platform_user`, when it may only see its own chats; None = no restriction (an administrator, or no gateway).
    "" (a gateway that didn't say who) owns nothing."""
    return platform_user(scope) if platform_role_restricted(scope) else None


def platform_nda(scope: Any) -> bool:
    """Whether the Plataforma account a request comes from is marked NDA."""
    return bool(scope.get(PLATFORM_NDA_SCOPE_KEY)) if hasattr(scope, "get") else False


def sees_confidential_projects(scope: Any) -> bool:
    """False for an account that isn't NDA nor an administrator; a gateway that doesn't say counts as «not NDA»."""
    return not platform_role_restricted(scope) or platform_nda(scope)


def platform_role_restricted(scope: Any) -> bool:
    """Whether the gateway marked the request with a role that isn't `administrador`."""
    role = scope.get(PLATFORM_ROLE_SCOPE_KEY) if hasattr(scope, "get") else None
    return bool(role) and role != PLATFORM_ADMIN_ROLE


def is_remote_scope(scope: Any) -> bool:
    """Whether an ASGI request comes from another machine (a non-loopback client address), or the Plataforma's gateway
    sent it for someone who isn't an administrator (`PLATFORM_ROLE_HEADER`)."""
    return client_is_remote(scope) or platform_role_restricted(scope)


def client_is_remote(scope: Any) -> bool:
    """Whether the request's client address is not loopback."""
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


def build_allowed_origins(
    hosts: Iterable[str],
    port: int,
    schemes: Iterable[str] = ("http",),
) -> list[str]:
    """Build exact `<scheme>://<host>:<port>` and default-port origin strings."""
    origins: list[str] = []
    clean_schemes = [s.strip().lower() for s in schemes if s and s.strip()] or ["http"]
    for raw in hosts:
        h = host_name(raw)
        if not h or h in ("0.0.0.0", "::"):
            continue
        formatted = f"[{h}]" if ":" in h else h
        for scheme in clean_schemes:
            origins.append(f"{scheme}://{formatted}:{port}")
            if (scheme == "http" and port == 80) or (scheme == "https" and port == 443):
                origins.append(f"{scheme}://{formatted}")
    return list(dict.fromkeys(origins))


def get_lan_ipv4_addresses() -> list[str]:
    """Return non-loopback local IPv4 addresses reachable on the LAN (best-effort)."""
    ips: list[str] = []
    try:
        for info in socket.getaddrinfo(socket.gethostname(), None, socket.AF_INET):
            addr = str(info[4][0])
            if addr and not addr.startswith("127."):
                ips.append(addr)
    except OSError:
        pass
    try:
        with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as sock:
            sock.connect(("10.255.255.255", 1))
            addr = sock.getsockname()[0]
            if addr and not addr.startswith("127."):
                ips.append(addr)
    except OSError:
        pass
    return list(dict.fromkeys(ips))


def redact_token_text(text: str, extra_tokens: Iterable[str] = ()) -> str:
    """Redact LAN tokens from query strings, subprotocol headers, and exact token strings."""
    out = _TOKEN_QUERY_RE.sub(r"\1REDACTED", text)
    out = _TOKEN_SUBPROTO_RE.sub(r"\1REDACTED", out)
    for tok in extra_tokens:
        clean = (tok or "").strip()
        if clean:
            out = out.replace(clean, "REDACTED")
    return out


class TokenRedactingFilter(logging.Filter):
    """Logging filter that strips LAN tokens from uvicorn access/error records."""

    def __init__(
        self,
        extra_tokens: Iterable[str] = (),
        env_vars: Iterable[str] = (),
    ) -> None:
        super().__init__()
        self._extra_tokens: set[str] = {t.strip() for t in extra_tokens if t and t.strip()}
        self._env_vars: set[str] = {v.strip() for v in env_vars if v and v.strip()}

    def add_source(self, extra_tokens: Iterable[str] = (), env_vars: Iterable[str] = ()) -> None:
        for t in extra_tokens:
            if t and t.strip():
                self._extra_tokens.add(t.strip())
        for v in env_vars:
            if v and v.strip():
                self._env_vars.add(v.strip())

    def _active_tokens(self) -> list[str]:
        tokens = list(self._extra_tokens)
        for var in self._env_vars:
            val = os.environ.get(var, "").strip()
            if val:
                tokens.append(val)
        return tokens

    def filter(self, record: logging.LogRecord) -> bool:
        tokens = self._active_tokens()
        args = record.args
        if args:
            if isinstance(record.msg, str) and tokens:
                for tok in tokens:
                    record.msg = record.msg.replace(tok, "REDACTED")
            if isinstance(args, tuple):
                record.args = tuple(
                    redact_token_text(a, tokens) if isinstance(a, str) else a
                    for a in args
                )
            elif isinstance(args, dict):
                record.args = {
                    k: redact_token_text(v, tokens) if isinstance(v, str) else v
                    for k, v in args.items()
                }
            elif isinstance(args, str):
                record.args = redact_token_text(args, tokens)
        elif isinstance(record.msg, str):
            record.msg = redact_token_text(record.msg, tokens)
        return True


def install_uvicorn_token_log_filter(
    extra_tokens: Iterable[str] = (),
    env_vars: Iterable[str] = ("MICROHARNESS_LAN_TOKEN", "OMNILLM_LAN_TOKEN"),
) -> TokenRedactingFilter:
    """Attach a single idempotent TokenRedactingFilter to uvicorn access/error loggers."""
    installed: Optional[TokenRedactingFilter] = None
    for logger_name in ("uvicorn.access", "uvicorn.error"):
        logger = logging.getLogger(logger_name)
        flt = next((f for f in logger.filters if isinstance(f, TokenRedactingFilter)), None)
        if flt is None:
            if installed is None:
                installed = TokenRedactingFilter(extra_tokens=extra_tokens, env_vars=env_vars)
            flt = installed
            logger.addFilter(flt)
        else:
            flt.add_source(extra_tokens=extra_tokens, env_vars=env_vars)
            if installed is None:
                installed = flt
    assert installed is not None
    return installed


def cert_sha256_fingerprint(cert_path: Path) -> str:
    """Return colon-separated uppercase SHA-256 fingerprint of a PEM X.509 certificate."""
    pem_text = cert_path.read_text(encoding="utf-8")
    der = ssl.PEM_cert_to_DER_cert(pem_text)
    digest = hashlib.sha256(der).hexdigest().upper()
    return ":".join(digest[i : i + 2] for i in range(0, len(digest), 2))


def _find_openssl_bin() -> str:
    found = shutil.which("openssl")
    if found:
        return found
    if os.name != "nt":
        for candidate in ("/usr/bin/openssl", "/opt/homebrew/bin/openssl", "/usr/local/bin/openssl"):
            if Path(candidate).is_file():
                return candidate
    return ""


def _build_san_entries(extra_hosts: Iterable[str] = ()) -> list[str]:
    entries: list[str] = ["IP:127.0.0.1", "IP:::1", "DNS:localhost"]
    candidates = [*extra_hosts, *get_lan_ipv4_addresses()]
    for raw in candidates:
        hn = host_name(raw)
        if not hn or hn in ("0.0.0.0", "::", "localhost", "127.0.0.1", "::1"):
            continue
        try:
            socket.inet_pton(socket.AF_INET, hn)
            entries.append(f"IP:{hn}")
            continue
        except OSError:
            pass
        try:
            socket.inet_pton(socket.AF_INET6, hn)
            entries.append(f"IP:{hn}")
            continue
        except OSError:
            pass
        if re.fullmatch(r"[a-z0-9.-]+", hn):
            entries.append(f"DNS:{hn}")
    return list(dict.fromkeys(entries))


def ensure_lan_tls_cert(
    tls_dir: Path,
    extra_hosts: Iterable[str] = (),
    max_age_days: int = 30,
) -> Optional[tuple[Path, Path, str]]:
    """Create or reuse a self-signed TLS cert/key in *tls_dir*; return `(cert, key, sha256_fp)` or None."""
    openssl_bin = _find_openssl_bin()
    if not openssl_bin:
        return None

    tls_dir.mkdir(parents=True, exist_ok=True)
    cert_path = tls_dir / "lan_cert.pem"
    key_path = tls_dir / "lan_key.pem"
    meta_path = tls_dir / "lan_cert_sans.txt"

    san_entries = _build_san_entries(extra_hosts)
    san_line = ",".join(san_entries)

    if cert_path.is_file() and key_path.is_file() and meta_path.is_file():
        try:
            age_secs = time.time() - cert_path.stat().st_mtime
            if meta_path.read_text(encoding="utf-8").strip() == san_line and age_secs < max_age_days * 86400:
                return cert_path, key_path, cert_sha256_fingerprint(cert_path)
        except Exception:
            pass

    cnf_body = (
        "[req]\n"
        "distinguished_name = req_distinguished_name\n"
        "x509_extensions = v3_req\n"
        "prompt = no\n"
        "[req_distinguished_name]\n"
        "CN = MicroHarness LAN\n"
        "[v3_req]\n"
        "basicConstraints = CA:FALSE\n"
        "keyUsage = digitalSignature, keyEncipherment\n"
        "extendedKeyUsage = serverAuth\n"
        f"subjectAltName = {san_line}\n"
    )

    with tempfile.NamedTemporaryFile("w", suffix=".cnf", encoding="utf-8", delete=False) as tf:
        tf.write(cnf_body)
        cnf_path = Path(tf.name)

    try:
        proc = subprocess.run(
            [
                openssl_bin,
                "req",
                "-x509",
                "-newkey",
                "rsa:2048",
                "-nodes",
                "-sha256",
                "-days",
                "365",
                "-keyout",
                str(key_path),
                "-out",
                str(cert_path),
                "-config",
                str(cnf_path),
                "-extensions",
                "v3_req",
            ],
            capture_output=True,
            text=True,
            timeout=30,
        )
        if proc.returncode != 0 or not cert_path.is_file() or not key_path.is_file():
            return None
        if os.name != "nt":
            try:
                os.chmod(key_path, 0o600)
            except OSError:
                pass
        meta_path.write_text(san_line, encoding="utf-8")
        return cert_path, key_path, cert_sha256_fingerprint(cert_path)
    except Exception:
        return None
    finally:
        try:
            cnf_path.unlink(missing_ok=True)
        except OSError:
            pass


def resolve_lan_tls_config(
    tls_dir: Path,
    extra_hosts: Iterable[str] = (),
    no_tls: bool = False,
    ssl_certfile: str = "",
    ssl_keyfile: str = "",
) -> Optional[tuple[Path, Path, str]]:
    """Return `(cert_path, key_path, sha256_fingerprint)` when TLS is active, or None."""
    if no_tls:
        return None
    if ssl_certfile and ssl_keyfile:
        cert_p = Path(ssl_certfile).expanduser()
        key_p = Path(ssl_keyfile).expanduser()
        if cert_p.is_file() and key_p.is_file():
            try:
                return cert_p, key_p, cert_sha256_fingerprint(cert_p)
            except Exception:
                return cert_p, key_p, ""
        return None
    return ensure_lan_tls_cert(tls_dir, extra_hosts=extra_hosts)


def print_lan_access_banner(
    app_name: str,
    bind_host: str,
    probe_host: str,
    port: int,
    lan_token: str,
    tls_info: Optional[tuple[Path, Path, str]],
) -> str:
    """Print LAN URL, TLS fingerprint or cleartext warning, and token without `?token=` in URLs."""
    scheme = "https" if tls_info else "http"
    base_url = f"{scheme}://{probe_host}:{port}/"
    lan_ips = get_lan_ipv4_addresses()
    lan_urls = ", ".join(f"{scheme}://{ip}:{port}/" for ip in lan_ips) if lan_ips else base_url
    if tls_info:
        fp = tls_info[2] or "(no disponible)"
        print(
            f"[AVISO DE SEGURIDAD] {app_name} escuchando fuera de loopback ({bind_host}:{port}) con TLS.\n"
            f"  URL local: {base_url} | URL LAN: {lan_urls}\n"
            f"  Huella SHA-256 del certificado TLS: {fp}\n"
            f"  Token LAN (introducir en el formulario POST de acceso): {lan_token}",
            flush=True,
        )
    else:
        print(
            f"[AVISO DE SEGURIDAD] {app_name} escuchando fuera de loopback ({bind_host}:{port}) SIN TLS (HTTP en claro).\n"
            f"  ADVERTENCIA: El token LAN y el tráfico viajan sin cifrar por la red.\n"
            f"  URL local: {base_url} | URL LAN: {lan_urls}\n"
            f"  Token LAN (introducir en el formulario POST de acceso): {lan_token}",
            flush=True,
        )
    return base_url


def _extract_token_from_headers(
    headers: dict[str, str],
    is_websocket: bool = False,
    cookie_name: str = LAN_TOKEN_COOKIE,
) -> str:
    auth = (headers.get("authorization") or "").strip()
    if auth.lower().startswith("bearer "):
        return auth[7:].strip()

    raw_cookie = headers.get("cookie") or ""
    if raw_cookie:
        jar: SimpleCookie[str] = SimpleCookie()
        try:
            jar.load(raw_cookie)
            morsel = jar.get(cookie_name)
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


# Header that carries the internal token (`internal_token_env_var`): set by whoever hosts this service (the Plataforma's
# gateway and supervisor), never by a browser.
INTERNAL_TOKEN_HEADER = "x-internal-token"


class LocalOnlyMiddleware:
    """Reject HTTP/WS requests from other origins/ports, unexpected hosts, or unauthenticated LAN callers.

    With `internal_token_env_var` set and that variable holding a value, every request must also carry it in
    `X-Internal-Token`, loopback included: a host that supervises this service (the Plataforma) makes it answer only to
    itself, not to any other program on the machine."""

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
        cookie_name: str = "",
        auth_path: str = LAN_AUTH_PATH,
        internal_token_env_var: str = "",
    ) -> None:
        self.app = app
        self._internal_token_env_var = internal_token_env_var
        self._extra_hosts = list(extra_hosts)
        self._env_var = env_var
        self._allowed_origins = list(allowed_origins)
        self._origins_env_var = origins_env_var
        self._auth_token = auth_token
        self._auth_token_env_var = auth_token_env_var
        self._lan_restricted_prefixes = tuple(lan_restricted_prefixes)
        self._auth_path = auth_path or LAN_AUTH_PATH

        if cookie_name and cookie_name.strip():
            self._cookie_name = cookie_name.strip()
        elif self._auth_token_env_var == "MICROHARNESS_LAN_TOKEN":
            self._cookie_name = MICROHARNESS_LAN_TOKEN_COOKIE
        else:
            self._cookie_name = LAN_TOKEN_COOKIE

        self.allowed = allowed_host_names([*self._extra_hosts, *hosts_from_env(self._env_var)])
        self.allowed_origins_set = self._build_origin_set()

        env_vars = [self._auth_token_env_var] if self._auth_token_env_var else []
        if self._internal_token_env_var:
            env_vars.append(self._internal_token_env_var)
        install_uvicorn_token_log_filter(
            extra_tokens=[self._auth_token] if self._auth_token else (),
            env_vars=env_vars or ("MICROHARNESS_LAN_TOKEN", "OMNILLM_LAN_TOKEN"),
        )

    def _build_origin_set(self) -> frozenset[tuple[str, str, Optional[int]]]:
        raw = [*self._allowed_origins, *hosts_from_env(self._origins_env_var)]
        parsed: set[tuple[str, str, Optional[int]]] = set()
        for item in raw:
            sch, hn, port = parse_origin(item)
            if sch and hn and port is not None:
                parsed.add((sch, hn, port))
        return frozenset(parsed)

    def _internal_token(self) -> str:
        if not self._internal_token_env_var:
            return ""
        return os.environ.get(self._internal_token_env_var, "").strip()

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
        return client_is_remote(scope)

    @staticmethod
    async def _send_text(
        send: Send,
        status: int,
        text: str,
        extra_headers: Iterable[tuple[bytes, bytes]] = (),
    ) -> None:
        body = text.encode("utf-8")
        await send(
            {
                "type": "http.response.start",
                "status": status,
                "headers": [
                    (b"content-type", b"text/plain; charset=utf-8"),
                    (b"content-length", str(len(body)).encode("ascii")),
                    (b"cache-control", b"no-store"),
                    *extra_headers,
                ],
            }
        )
        await send({"type": "http.response.body", "body": body})

    @staticmethod
    async def _send_html(
        send: Send,
        status: int,
        markup: str,
        extra_headers: Iterable[tuple[bytes, bytes]] = (),
    ) -> None:
        body = markup.encode("utf-8")
        await send(
            {
                "type": "http.response.start",
                "status": status,
                "headers": [
                    (b"content-type", b"text/html; charset=utf-8"),
                    (b"content-length", str(len(body)).encode("ascii")),
                    (b"cache-control", b"no-store"),
                    *extra_headers,
                ],
            }
        )
        await send({"type": "http.response.body", "body": body})

    @staticmethod
    async def _send_json(
        send: Send,
        status: int,
        payload: dict[str, Any],
        extra_headers: Iterable[tuple[bytes, bytes]] = (),
    ) -> None:
        body = json.dumps(payload).encode("utf-8")
        await send(
            {
                "type": "http.response.start",
                "status": status,
                "headers": [
                    (b"content-type", b"application/json; charset=utf-8"),
                    (b"content-length", str(len(body)).encode("ascii")),
                    (b"cache-control", b"no-store"),
                    *extra_headers,
                ],
            }
        )
        await send({"type": "http.response.body", "body": body})

    @staticmethod
    async def _read_body(receive: Receive, max_bytes: int = 8192) -> Optional[bytes]:
        chunks: list[bytes] = []
        total = 0
        while True:
            msg = await receive()
            if msg.get("type") == "http.disconnect":
                return b""
            chunk = msg.get("body") or b""
            total += len(chunk)
            if total > max_bytes:
                return None
            chunks.append(chunk)
            if not msg.get("more_body", False):
                break
        return b"".join(chunks)

    @staticmethod
    def _sanitize_next_path(raw: str) -> str:
        candidate = (raw or "").strip()
        if (
            not candidate
            or not candidate.startswith("/")
            or candidate.startswith("//")
            or "\\" in candidate
            or "\r" in candidate
            or "\n" in candidate
        ):
            return "/"
        try:
            parsed = urlsplit(candidate)
        except ValueError:
            return "/"
        if parsed.scheme or parsed.netloc:
            return "/"
        qs = parse_qs(parsed.query, keep_blank_values=True)
        clean_qs = urlencode({k: v for k, v in qs.items() if k.lower() != "token"}, doseq=True)
        safe_path = parsed.path or "/"
        if not safe_path.startswith("/") or safe_path.startswith("//"):
            return "/"
        return urlunsplit(("", "", safe_path, clean_qs, "")) or "/"

    def _build_session_cookie(self, token: str, is_https: bool) -> str:
        attrs = [f"{self._cookie_name}={token}", "HttpOnly", "SameSite=Strict", "Path=/"]
        if is_https:
            attrs.append("Secure")
        return "; ".join(attrs)

    def _render_lan_login_html(self, next_path: str, is_https: bool, error: str = "") -> str:
        safe_next = html.escape(self._sanitize_next_path(next_path), quote=True)
        safe_action = html.escape(self._auth_path, quote=True)
        warning_block = ""
        if not is_https:
            warning_block = (
                '<div class="warn" role="alert">'
                "<strong>Aviso de seguridad (HTTP sin cifrar):</strong> "
                "Esta conexión no usa TLS. El token LAN y el tráfico viajan en texto claro por la red."
                "</div>"
            )
        error_block = ""
        if error:
            error_block = f'<div class="err" role="alert">{html.escape(error)}</div>'
        return (
            "<!doctype html>"
            '<html lang="es"><head><meta charset="utf-8">'
            '<meta name="viewport" content="width=device-width,initial-scale=1">'
            "<title>Acceso LAN</title>"
            "<style>"
            "body{margin:0;min-height:100vh;display:flex;align-items:center;justify-content:center;"
            "background:#070a10;color:#e5e7eb;font-family:system-ui,-apple-system,sans-serif;padding:16px}"
            ".card{width:100%;max-width:420px;background:#111827;border:1px solid #1f2937;"
            "border-radius:12px;padding:24px;box-sizing:border-box}"
            "h1{margin:0 0 8px;font-size:18px}p{margin:0 0 16px;font-size:13px;color:#9ca3af}"
            ".warn{background:rgba(245,158,11,.14);border:1px solid rgba(245,158,11,.45);"
            "color:#fbbf24;padding:10px 12px;border-radius:8px;font-size:12.5px;margin-bottom:14px}"
            ".err{background:rgba(239,68,68,.14);border:1px solid rgba(239,68,68,.45);"
            "color:#fca5a5;padding:10px 12px;border-radius:8px;font-size:12.5px;margin-bottom:14px}"
            "label{display:block;font-size:12.5px;margin-bottom:6px;color:#d1d5db}"
            "input[type=password]{width:100%;box-sizing:border-box;padding:10px 12px;border-radius:8px;"
            "border:1px solid #374151;background:#0b1120;color:#f9fafb;font-size:14px;margin-bottom:14px}"
            "button{width:100%;padding:10px 14px;border:0;border-radius:8px;background:#2563eb;"
            "color:#fff;font-weight:600;font-size:14px;cursor:pointer}"
            "</style></head><body><main class=\"card\">"
            "<h1>Acceso protegido por token LAN</h1>"
            "<p>Introduce el token mostrado en la consola local del servidor.</p>"
            f"{warning_block}{error_block}"
            f'<form method="post" action="{safe_action}">'
            f'<input type="hidden" name="next" value="{safe_next}">'
            '<label for="lan-token">Token LAN</label>'
            '<input id="lan-token" name="token" type="password" autocomplete="off" required autofocus>'
            '<button type="submit">Continuar</button>'
            "</form></main></body></html>"
        )

    async def _handle_lan_auth_post(
        self,
        scope: Scope,
        receive: Receive,
        send: Send,
        headers: dict[str, str],
        expected_token: str,
        is_https: bool,
    ) -> None:
        raw_body = await self._read_body(receive)
        if raw_body is None:
            await self._send_text(send, 413, "Solicitud demasiado grande.")
            return

        content_type = (headers.get("content-type") or "").split(";", 1)[0].strip().lower()
        accept = (headers.get("accept") or "").lower()
        wants_json = content_type == "application/json" or (
            "application/json" in accept and "text/html" not in accept
        )

        supplied = ""
        raw_next = "/"
        if content_type == "application/json":
            try:
                parsed_json = json.loads(raw_body.decode("utf-8"))
                if isinstance(parsed_json, dict):
                    supplied = str(parsed_json.get("token") or "").strip()
                    raw_next = str(parsed_json.get("next") or "/")
            except Exception:
                await self._send_json(send, 400, {"detail": "JSON inválido."})
                return
        else:
            form = parse_qs(raw_body.decode("utf-8", errors="replace"), keep_blank_values=True)
            supplied = (form.get("token") or [""])[0].strip()
            raw_next = (form.get("next") or ["/"])[0]

        next_path = self._sanitize_next_path(raw_next)
        if not supplied or not _same_token(supplied, expected_token):
            if wants_json:
                await self._send_json(send, 401, {"detail": "Token LAN inválido."})
            else:
                await self._send_html(
                    send,
                    401,
                    self._render_lan_login_html(
                        next_path,
                        is_https=is_https,
                        error="Token inválido. Comprueba el token mostrado en la consola local.",
                    ),
                )
            return

        cookie = self._build_session_cookie(expected_token, is_https=is_https)
        if wants_json:
            await self._send_json(
                send,
                200,
                {"ok": True},
                extra_headers=[(b"set-cookie", cookie.encode("ascii"))],
            )
            return

        await send(
            {
                "type": "http.response.start",
                "status": 303,
                "headers": [
                    (b"location", next_path.encode("ascii")),
                    (b"set-cookie", cookie.encode("ascii")),
                    (b"cache-control", b"no-store"),
                    (b"content-length", b"0"),
                ],
            }
        )
        await send({"type": "http.response.body", "body": b""})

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

        internal = self._internal_token()
        if internal:
            supplied_internal = headers.get(INTERNAL_TOKEN_HEADER, "")
            if not _same_token(supplied_internal, internal):
                if scope["type"] == "websocket":
                    await send({"type": "websocket.close", "code": 1008})
                    return
                await self._send_text(send, 401, "Solicitud rechazada: falta el token interno del servicio.")
                return

        role = headers.get(PLATFORM_ROLE_HEADER, "").strip().lower()
        if role:
            scope[PLATFORM_ROLE_SCOPE_KEY] = role
            scope[PLATFORM_PROJECTS_SCOPE_KEY] = headers.get(PLATFORM_PROJECTS_HEADER, "")
            scope[PLATFORM_ACCOUNT_SCOPE_KEY] = headers.get(PLATFORM_ACCOUNT_HEADER, "")
            scope[PLATFORM_NDA_SCOPE_KEY] = headers.get(PLATFORM_NDA_HEADER, "").strip() == "1"
        else:
            scope.pop(PLATFORM_NDA_SCOPE_KEY, None)
            scope.pop(PLATFORM_ACCOUNT_SCOPE_KEY, None)
            scope.pop(PLATFORM_ROLE_SCOPE_KEY, None)
            scope.pop(PLATFORM_PROJECTS_SCOPE_KEY, None)

        expected_token = self._effective_token()
        path = str(scope.get("path") or "/")
        is_https = str(scope.get("scheme") or "").lower() == "https"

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
            if scope["type"] == "http" and scope.get("method") == "POST" and path == self._auth_path:
                await self._handle_lan_auth_post(scope, receive, send, headers, expected_token, is_https)
                return

            supplied = _extract_token_from_headers(
                headers,
                is_websocket=(scope["type"] == "websocket"),
                cookie_name=self._cookie_name,
            )
            if not supplied or not _same_token(supplied, expected_token):
                if scope["type"] == "websocket":
                    await send({"type": "websocket.close", "code": 1008})
                    return
                accept = (headers.get("accept") or "").lower()
                if (
                    scope.get("method") == "GET"
                    and not path.startswith("/api/")
                    and "text/html" in accept
                ):
                    raw_qs = (scope.get("query_string") or b"").decode("latin-1")
                    next_target = urlunsplit(("", "", path, raw_qs, ""))
                    await self._send_html(
                        send,
                        401,
                        self._render_lan_login_html(next_target, is_https=is_https),
                    )
                    return
                await self._send_text(
                    send,
                    401,
                    "No autorizado: se requiere el token de acceso local/LAN.",
                )
                return

        if self._lan_restricted_prefixes and (
            (expected_token and self._is_remote_client(scope)) or platform_role_restricted(scope)
        ):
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
