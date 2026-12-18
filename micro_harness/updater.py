"""GitHub Releases auto-check and self-update support for OmniLLm and MicroHarness."""
from __future__ import annotations

import asyncio
import base64
import hashlib
import hmac
import json
import os
import platform
import re
import shutil
import stat
import subprocess
import sys
import tarfile
import tempfile
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable, Literal, Optional
from urllib.parse import urlsplit

import httpx
from fastapi import APIRouter, HTTPException
from pydantic import BaseModel

# Base64-encoded 32-byte Ed25519 public key used to verify SHA256SUMS.sig when
# release signing is enabled (can also be overridden via OMNILLM_UPDATE_PUBKEY).
RELEASE_SIGNING_PUBLIC_KEY_B64 = "/hpqx/+oVHv/ZkrZUniLszFu/PhMhfm+GXIUq/mb8A8="

# Pure-Python RFC 8032 Ed25519 verification constants
_ED_Q = (1 << 255) - 19
_ED_L = (1 << 252) + 27742317777372353535851937790883648493
_ED_D = (-121665 * pow(121666, _ED_Q - 2, _ED_Q)) % _ED_Q
_ED_I = pow(2, (_ED_Q - 1) // 4, _ED_Q)


def _ed_xrecover(y: int) -> int:
    xx = (y * y - 1) * pow(_ED_D * y * y + 1, _ED_Q - 2, _ED_Q) % _ED_Q
    x = pow(xx, (_ED_Q + 3) // 8, _ED_Q)
    if (x * x - xx) % _ED_Q != 0:
        x = (x * _ED_I) % _ED_Q
    if x & 1:
        x = _ED_Q - x
    return x


_ED_BY = (4 * pow(5, _ED_Q - 2, _ED_Q)) % _ED_Q
_ED_BX = _ed_xrecover(_ED_BY)
_ED_B = (_ED_BX, _ED_BY, 1, (_ED_BX * _ED_BY) % _ED_Q)


def _ed_add(p: tuple[int, int, int, int], q: tuple[int, int, int, int]) -> tuple[int, int, int, int]:
    x1, y1, z1, t1 = p
    x2, y2, z2, t2 = q
    a = ((y1 - x1) * (y2 - x2)) % _ED_Q
    b = ((y1 + x1) * (y2 + x2)) % _ED_Q
    c = (2 * t1 * t2 * _ED_D) % _ED_Q
    d = (2 * z1 * z2) % _ED_Q
    e = (b - a) % _ED_Q
    f = (d - c) % _ED_Q
    g = (d + c) % _ED_Q
    h = (b + a) % _ED_Q
    return ((e * f) % _ED_Q, (g * h) % _ED_Q, (f * g) % _ED_Q, (e * h) % _ED_Q)


def _ed_scalarmult(p: tuple[int, int, int, int], e: int) -> tuple[int, int, int, int]:
    acc = (0, 1, 1, 0)
    cur = p
    while e > 0:
        if e & 1:
            acc = _ed_add(acc, cur)
        cur = _ed_add(cur, cur)
        e >>= 1
    return acc


def _ed_decode_point(raw: bytes) -> Optional[tuple[int, int, int, int]]:
    if len(raw) != 32:
        return None
    y = int.from_bytes(raw, "little") & ((1 << 255) - 1)
    sign = raw[31] >> 7
    if y >= _ED_Q:
        return None
    xx = (y * y - 1) * pow(_ED_D * y * y + 1, _ED_Q - 2, _ED_Q) % _ED_Q
    if xx == 0:
        if sign:
            return None
        x = 0
    else:
        x = pow(xx, (_ED_Q + 3) // 8, _ED_Q)
        if (x * x - xx) % _ED_Q != 0:
            x = (x * _ED_I) % _ED_Q
        if (x * x - xx) % _ED_Q != 0:
            return None
        if (x & 1) != sign:
            x = _ED_Q - x
    return (x, y, 1, (x * y) % _ED_Q)


def verify_ed25519_signature(message: bytes, signature: bytes, public_key: bytes) -> bool:
    """Verify an RFC 8032 Ed25519 signature using pure Python."""
    if len(signature) != 64 or len(public_key) != 32:
        return False
    a_pt = _ed_decode_point(public_key)
    r_bytes = signature[:32]
    r_pt = _ed_decode_point(r_bytes)
    s_int = int.from_bytes(signature[32:], "little")
    if a_pt is None or r_pt is None or s_int >= _ED_L:
        return False
    h = int.from_bytes(hashlib.sha512(r_bytes + public_key + message).digest(), "little") % _ED_L
    lhs = _ed_scalarmult(_ED_B, s_int)
    rhs = _ed_add(r_pt, _ed_scalarmult(a_pt, h))
    x1, y1, z1, _ = lhs
    x2, y2, z2, _ = rhs
    return (x1 * z2 - x2 * z1) % _ED_Q == 0 and (y1 * z2 - y2 * z1) % _ED_Q == 0


def compute_file_sha256(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as fh:
        for chunk in iter(lambda: fh.read(1024 * 256), b""):
            h.update(chunk)
    return h.hexdigest().lower()


def parse_sha256sums(content: str) -> dict[str, str]:
    """Parse standard `sha256sum` output lines into `{filename: hex_digest}`."""
    out: dict[str, str] = {}
    for line in (content or "").splitlines():
        clean = line.strip()
        if not clean or clean.startswith("#"):
            continue
        m = re.match(r"^([0-9a-fA-F]{64})\s+\*?(.+)$", clean)
        if m:
            digest = m.group(1).lower()
            fname = Path(m.group(2).strip()).name
            out[fname] = digest
    return out


UpdateStatus = Literal[
    "idle",
    "checking",
    "available",
    "up_to_date",
    "downloading",
    "installing",
    "ready_to_restart",
    "error",
]


def parse_semver(tag: str) -> tuple[int, int, int]:
    """Parse a release tag like 'v1.2.3' or '1.2.3-beta.1' into (major, minor, patch)."""
    raw = (tag or "").strip().lstrip("vV")
    core = raw.split("-", 1)[0].split("+", 1)[0]
    nums = [int(p) for p in re.findall(r"\d+", core)[:3]]
    while len(nums) < 3:
        nums.append(0)
    return (nums[0], nums[1], nums[2])


def is_newer_version(latest_tag: str, current_version: str) -> bool:
    """Return True when latest_tag represents a strictly newer semantic version."""
    return parse_semver(latest_tag) > parse_semver(current_version)


def _norm_arch(arch: Optional[str]) -> str:
    val = (arch or platform.machine() or "").strip().lower()
    if val in ("amd64", "x86_64", "x64"):
        return "x64"
    if val in ("arm64", "aarch64"):
        return "arm64"
    return val


def select_release_asset(
    assets: list[dict[str, Any]],
    app_prefix: str,
    plat: Optional[str] = None,
    arch: Optional[str] = None,
) -> Optional[dict[str, Any]]:
    """Select the best matching release binary asset for the current OS and architecture."""
    target_plat = (plat or sys.platform).lower()
    target_arch = _norm_arch(arch)
    prefix = app_prefix.lower()

    matching: list[dict[str, Any]] = []
    for asset in assets or []:
        name = str(asset.get("name") or "")
        url = str(asset.get("browser_download_url") or "")
        if not name or not url:
            continue
        lname = name.lower()
        if "-runtime-" in lname:
            continue
        if prefix in lname:
            matching.append(asset)
    pool = matching or [
        a for a in (assets or [])
        if a.get("name") and a.get("browser_download_url") and "-runtime-" not in str(a.get("name") or "").lower()
    ]
    if not pool:
        return None

    if target_plat.startswith("win"):
        exes = [a for a in pool if str(a["name"]).lower().endswith(".exe")]
        if not exes:
            return None
        setups = [a for a in exes if "setup" in str(a["name"]).lower()]
        return setups[0] if setups else exes[0]

    if target_plat == "darwin":
        dmgs = [a for a in pool if str(a["name"]).lower().endswith(".dmg")]
        if not dmgs:
            return None
        if target_arch == "arm64":
            arm = [a for a in dmgs if any(k in str(a["name"]).lower() for k in ("arm64", "aarch64", "silicon"))]
            if arm:
                return arm[0]
        elif target_arch == "x64":
            x64 = [a for a in dmgs if any(k in str(a["name"]).lower() for k in ("x64", "x86_64", "intel"))]
            if x64:
                return x64[0]
        return dmgs[0]

    if target_plat.startswith("linux"):
        for ext in (".appimage", ".deb", ".tar.gz"):
            cand = [a for a in pool if str(a["name"]).lower().endswith(ext)]
            if cand:
                if target_arch == "arm64":
                    arm = [a for a in cand if any(k in str(a["name"]).lower() for k in ("arm64", "aarch64"))]
                    if arm:
                        return arm[0]
                return cand[0]
        return None

    return None


def select_runtime_bundle_asset(assets: list[dict[str, Any]]) -> Optional[dict[str, Any]]:
    """Select the cross-platform embeddable `MicroHarness-runtime-<ver>.tar.gz` asset."""
    for asset in assets or []:
        name = str(asset.get("name") or "")
        url = str(asset.get("browser_download_url") or "")
        if not name or not url:
            continue
        lname = name.lower()
        if lname.startswith("microharness-runtime-") and lname.endswith(".tar.gz"):
            return asset
    return None


def validate_release_asset_url(url: str, github_repo: str) -> str:
    """Verify an asset URL originates strictly from the configured GitHub repository releases."""
    expected_prefix = f"https://github.com/{github_repo}/releases/download/"
    parsed = urlsplit(url)
    if parsed.scheme != "https" or parsed.netloc.lower() != "github.com":
        raise ValueError(f"URL de descarga bloqueada (host inesperado): {url}")
    if not url.startswith(expected_prefix):
        raise ValueError(f"URL de descarga no pertenece a {github_repo}/releases/download/: {url}")
    return url


def safe_download_target(updates_dir: Path, asset_name: str) -> Path:
    """Build a canonical destination path inside updates_dir, preventing path traversal."""
    clean_name = Path(asset_name).name.strip()
    if not clean_name or clean_name in (".", "..") or "/" in clean_name or "\\" in clean_name:
        raise ValueError(f"Nombre de archivo de actualización inválido: {asset_name!r}")
    root = updates_dir.resolve()
    root.mkdir(parents=True, exist_ok=True)
    target = (root / clean_name).resolve()
    if not target.is_relative_to(root):
        raise ValueError("Ruta de descarga fuera del directorio permitido")
    return target


class UpdatePreferences(BaseModel):
    auto_check_updates: bool = True
    auto_install_updates: bool = False
    dismissed_version: str = ""


class UpdatePreferencesPatch(BaseModel):
    auto_check_updates: Optional[bool] = None
    auto_install_updates: Optional[bool] = None


class UpdateState(BaseModel):
    app_name: str
    github_repo: str
    current_version: str
    latest_version: str = ""
    release_url: str = ""
    release_name: str = ""
    release_notes: str = ""
    published_at: str = ""
    asset_name: str = ""
    asset_url: str = ""
    asset_size_bytes: int = 0
    asset_sha256: str = ""
    checksums_url: str = ""
    checksums_sig_url: str = ""
    downloaded_bytes: int = 0
    download_progress_pct: float = 0.0
    status: UpdateStatus = "idle"
    error: str = ""
    message: str = ""
    checked_at: str = ""
    update_available: bool = False
    dismissed: bool = False
    auto_check_updates: bool = True
    auto_install_updates: bool = False
    can_self_update: bool = False
    is_frozen: bool = False


def _ed25519_b64_to_openssh_allowed_signer(
    pubkey_b64: str,
    principal: str = "release@omnillm",
) -> tuple[str, str]:
    """Convert a base64 32-byte Ed25519 public key into an OpenSSH allowed_signers entry and SHA256 fingerprint."""
    raw = base64.b64decode((pubkey_b64 or "").strip(), validate=True)
    if len(raw) != 32:
        raise ValueError("La clave pública Ed25519 debe tener exactamente 32 bytes.")
    key_type = b"ssh-ed25519"
    wire = len(key_type).to_bytes(4, "big") + key_type + len(raw).to_bytes(4, "big") + raw
    wire_b64 = base64.b64encode(wire).decode("ascii")
    fp_b64 = base64.b64encode(hashlib.sha256(wire).digest()).decode("ascii").rstrip("=")
    return f'{principal} namespaces="git" ssh-ed25519 {wire_b64}\n', f"SHA256:{fp_b64}"


def verify_signed_git_tag(
    project_root: Path,
    tag: str,
    release_public_key_b64: str,
) -> tuple[bool, str]:
    """Verify *tag* in *project_root* strictly against the pinned Ed25519 project key."""
    principal = "release@omnillm"
    try:
        signer_line, expected_fp = _ed25519_b64_to_openssh_allowed_signer(
            release_public_key_b64,
            principal=principal,
        )
    except Exception as exc:
        return False, f"Clave pública Ed25519 de release inválida: {exc}"

    with tempfile.TemporaryDirectory(prefix="mh-git-verify-") as tmp_dir:
        tmp_path = Path(tmp_dir)
        allowed_file = tmp_path / "allowed_signers"
        allowed_file.write_text(signer_line, encoding="utf-8")
        if os.name != "nt":
            os.chmod(allowed_file, 0o600)

        gnupg_dir = tmp_path / "gnupg"
        gnupg_dir.mkdir(mode=0o700, exist_ok=True)

        env = os.environ.copy()
        env["GNUPGHOME"] = str(gnupg_dir)
        env["GIT_CONFIG_GLOBAL"] = os.devnull
        env["GIT_CONFIG_NOSYSTEM"] = "1"
        env["LC_ALL"] = "C"
        env["LANG"] = "C"

        verify = subprocess.run(
            [
                "git",
                "-c",
                "gpg.format=ssh",
                "-c",
                f"gpg.ssh.allowedSignersFile={allowed_file}",
                "verify-tag",
                "--raw",
                tag,
            ],
            cwd=str(project_root),
            capture_output=True,
            text=True,
            timeout=30,
            env=env,
        )

    combined = "\n".join(p for p in (verify.stdout or "", verify.stderr or "") if p).strip()
    expected_prefix = f'Good "git" signature for {principal}'
    if verify.returncode != 0 or expected_prefix not in combined or expected_fp not in combined:
        return (
            False,
            f"La etiqueta {tag} no está firmada con la clave Ed25519 fijada del proyecto ({expected_fp}). {combined}".strip(),
        )
    return True, combined


class UpdateManager:
    """Tracks GitHub releases, preferences, and platform-specific self-updates."""

    def __init__(
        self,
        app_name: str,
        current_version: str,
        github_repo: str,
        data_dir: Path,
        is_frozen_fn: Callable[[], bool],
        project_root: Optional[Path] = None,
        can_auto_install_fn: Optional[Callable[[], bool]] = None,
        shutdown_callback: Optional[Callable[[], None]] = None,
        release_public_key_b64: Optional[str] = None,
        prefs_filename: str = "update_prefs.json",
        asset_selector: Optional[Callable[[list[dict[str, Any]]], Optional[dict[str, Any]]]] = None,
        custom_installer: Optional[Callable[[Path, str], tuple[bool, str]]] = None,
        version_filter: Optional[Callable[[str], bool]] = None,
    ) -> None:
        self.app_name = app_name
        self.current_version = current_version
        self.github_repo = github_repo
        self.data_dir = Path(data_dir)
        self.data_dir.mkdir(parents=True, exist_ok=True)
        self.updates_dir = self.data_dir / "updates"
        self.prefs_file = self.data_dir / prefs_filename
        self.is_frozen_fn = is_frozen_fn
        self.project_root = project_root
        self.can_auto_install_fn = can_auto_install_fn
        self.shutdown_callback = shutdown_callback
        self.asset_selector = asset_selector
        self.custom_installer = custom_installer
        self.version_filter = version_filter
        self.release_public_key_b64 = (
            release_public_key_b64
            if release_public_key_b64 is not None
            else (os.environ.get("OMNILLM_UPDATE_PUBKEY", "").strip() or RELEASE_SIGNING_PUBLIC_KEY_B64)
        )

        self._lock = asyncio.Lock()
        self._startup_task: Optional[asyncio.Task[Any]] = None
        self._prefs = self._load_prefs()
        frozen = bool(self.is_frozen_fn())
        can_git = bool(not frozen and self.project_root and (self.project_root / ".git").exists())
        self._state = UpdateState(
            app_name=self.app_name,
            github_repo=self.github_repo,
            current_version=self.current_version,
            auto_check_updates=self._prefs.auto_check_updates,
            auto_install_updates=self._prefs.auto_install_updates,
            can_self_update=frozen or can_git or (self.custom_installer is not None),
            is_frozen=frozen,
        )

    def _load_prefs(self) -> UpdatePreferences:
        if self.prefs_file.exists():
            try:
                data = json.loads(self.prefs_file.read_text(encoding="utf-8"))
                return UpdatePreferences.model_validate(data)
            except Exception:
                pass
        return UpdatePreferences()

    def _save_prefs(self) -> None:
        self.prefs_file.parent.mkdir(parents=True, exist_ok=True)
        self.prefs_file.write_text(
            json.dumps(self._prefs.model_dump(mode="json"), indent=2, ensure_ascii=False),
            encoding="utf-8",
        )

    def get_state(self) -> UpdateState:
        return self._state.model_copy()

    def get_preferences(self) -> UpdatePreferences:
        return self._prefs.model_copy()

    def save_preferences(
        self,
        auto_check_updates: Optional[bool] = None,
        auto_install_updates: Optional[bool] = None,
    ) -> UpdateState:
        if auto_check_updates is not None:
            self._prefs.auto_check_updates = bool(auto_check_updates)
        if auto_install_updates is not None:
            self._prefs.auto_install_updates = bool(auto_install_updates)
        self._save_prefs()
        self._state.auto_check_updates = self._prefs.auto_check_updates
        self._state.auto_install_updates = self._prefs.auto_install_updates
        return self.get_state()

    def dismiss_current_update(self) -> UpdateState:
        if self._state.latest_version:
            self._prefs.dismissed_version = self._state.latest_version
            self._save_prefs()
        self._state.dismissed = True
        return self.get_state()

    def set_shutdown_callback(self, cb: Callable[[], None]) -> None:
        self.shutdown_callback = cb

    def startup_check_and_maybe_update(self) -> None:
        """Schedule a non-blocking startup update check when allowed."""
        if os.environ.get("PYTEST_CURRENT_TEST"):
            return
        if os.environ.get("OMNILLM_DISABLE_AUTO_UPDATE") == "1":
            return
        if os.environ.get("MICROHARNESS_DISABLE_AUTO_UPDATE") == "1":
            return
        if not self._prefs.auto_check_updates:
            return
        if self._startup_task and not self._startup_task.done():
            return

        async def _runner() -> None:
            try:
                await asyncio.sleep(1.5)
                state = await self.check_for_updates(force=True)
                if (
                    state.update_available
                    and state.can_self_update
                    and self._prefs.auto_install_updates
                    and (self.can_auto_install_fn is None or self.can_auto_install_fn())
                ):
                    await self.apply_update()
            except asyncio.CancelledError:
                pass
            except Exception as exc:
                self._state.error = str(exc)

        self._startup_task = asyncio.create_task(_runner())

    async def stop(self) -> None:
        if self._startup_task and not self._startup_task.done():
            self._startup_task.cancel()
            try:
                await self._startup_task
            except asyncio.CancelledError:
                pass

    async def _fetch_latest_release(self) -> dict[str, Any]:
        api_url = f"https://api.github.com/repos/{self.github_repo}/releases/latest"
        headers = {
            "Accept": "application/vnd.github+json",
            "User-Agent": f"{self.app_name}/{self.current_version}",
        }
        async with httpx.AsyncClient(timeout=15.0, follow_redirects=True) as client:
            resp = await client.get(api_url, headers=headers)
            if resp.status_code == 404:
                return {"_not_found": True}
            resp.raise_for_status()
            return resp.json()

    async def check_for_updates(self, force: bool = False) -> UpdateState:
        if self._state.status in ("downloading", "installing") and not force:
            return self.get_state()

        async with self._lock:
            self._state.status = "checking"
            self._state.error = ""
            self._state.message = "Comprobando lanzamientos en GitHub..."
            try:
                payload = await self._fetch_latest_release()
                self._state.checked_at = datetime.now(timezone.utc).isoformat()
                if payload.get("_not_found"):
                    self._state.status = "up_to_date"
                    self._state.update_available = False
                    self._state.message = "Todavía no hay releases publicadas en GitHub."
                    return self.get_state()

                tag = str(payload.get("tag_name") or "").strip()
                clean_latest = tag.lstrip("vV")
                release_url = str(payload.get("html_url") or f"https://github.com/{self.github_repo}/releases/latest")
                release_name = str(payload.get("name") or tag or clean_latest)
                release_notes = str(payload.get("body") or "")
                published_at = str(payload.get("published_at") or "")
                assets = payload.get("assets") if isinstance(payload.get("assets"), list) else []

                chosen = (
                    self.asset_selector(assets)
                    if self.asset_selector is not None
                    else select_release_asset(assets, app_prefix=self.app_name)
                )
                asset_name = str(chosen.get("name") or "") if chosen else ""
                asset_url = str(chosen.get("browser_download_url") or "") if chosen else ""
                asset_size = int(chosen.get("size") or 0) if chosen else 0
                raw_digest = str(chosen.get("digest") or "") if chosen else ""
                asset_sha256 = raw_digest[len("sha256:") :].lower() if raw_digest.lower().startswith("sha256:") else ""
                if asset_url:
                    validate_release_asset_url(asset_url, self.github_repo)

                checksums_url = ""
                checksums_sig_url = ""
                for a in assets:
                    aname = str(a.get("name") or "")
                    aurl = str(a.get("browser_download_url") or "")
                    if not aurl:
                        continue
                    if aname in ("SHA256SUMS", "SHA256SUMS.txt") and not checksums_url:
                        checksums_url = validate_release_asset_url(aurl, self.github_repo)
                    elif aname == "SHA256SUMS.sig" and not checksums_sig_url:
                        checksums_sig_url = validate_release_asset_url(aurl, self.github_repo)

                newer = bool(clean_latest and is_newer_version(clean_latest, self.current_version))
                incompatible_latest = False
                if newer and self.version_filter is not None and not self.version_filter(clean_latest):
                    newer = False
                    incompatible_latest = True
                self._state.latest_version = clean_latest or tag
                self._state.release_url = release_url
                self._state.release_name = release_name
                self._state.release_notes = release_notes
                self._state.published_at = published_at
                self._state.asset_name = asset_name
                self._state.asset_url = asset_url
                self._state.asset_size_bytes = asset_size
                self._state.asset_sha256 = asset_sha256
                self._state.checksums_url = checksums_url
                self._state.checksums_sig_url = checksums_sig_url
                self._state.update_available = newer
                self._state.dismissed = bool(
                    newer and self._prefs.dismissed_version == self._state.latest_version and not force
                )
                self._state.download_progress_pct = 0.0
                self._state.downloaded_bytes = 0

                if newer:
                    self._state.status = "available"
                    self._state.message = f"Nueva versión disponible: v{self._state.latest_version}"
                elif incompatible_latest:
                    self._state.status = "up_to_date"
                    self._state.message = (
                        f"La versión v{clean_latest} está fuera del rango compatible con esta aplicación."
                    )
                else:
                    self._state.status = "up_to_date"
                    self._state.message = f"Estás en la última versión (v{self.current_version})."
            except Exception as exc:
                self._state.status = "error"
                self._state.error = f"No se pudo comprobar actualizaciones: {exc}"
                self._state.message = self._state.error
            return self.get_state()

    async def _download_text_asset(self, url: str) -> bytes:
        safe = validate_release_asset_url(url, self.github_repo)
        async with httpx.AsyncClient(timeout=20.0, follow_redirects=True) as client:
            resp = await client.get(safe, headers={"User-Agent": f"{self.app_name}/{self.current_version}"})
            resp.raise_for_status()
            return resp.content

    async def _verify_downloaded_asset(self, part: Path, asset_name: str) -> None:
        """Verify SHA256SUMS (and optional Ed25519 signature) before applying an update."""
        expected_hash = ""
        if self._state.checksums_url:
            sums_bytes = await self._download_text_asset(self._state.checksums_url)
            if self.release_public_key_b64:
                if not self._state.checksums_sig_url:
                    raise ValueError("La release no incluye firma SHA256SUMS.sig requerida.")
                sig_raw = await self._download_text_asset(self._state.checksums_sig_url)
                sig_bytes = sig_raw if len(sig_raw) == 64 else base64.b64decode(sig_raw.decode("utf-8").strip())
                pk_bytes = base64.b64decode(self.release_public_key_b64.strip())
                if not verify_ed25519_signature(sums_bytes, sig_bytes, pk_bytes):
                    raise ValueError("Firma Ed25519 inválida en SHA256SUMS.sig.")
            sums_map = parse_sha256sums(sums_bytes.decode("utf-8", errors="replace"))
            expected_hash = sums_map.get(asset_name, "")
            if not expected_hash:
                raise ValueError(f"SHA256SUMS no contiene un hash para {asset_name}.")
        elif self._state.asset_sha256 and not self.release_public_key_b64:
            expected_hash = self._state.asset_sha256
        else:
            raise ValueError("La release no incluye SHA256SUMS para verificar la integridad del instalador.")

        if self._state.asset_sha256 and not hmac.compare_digest(expected_hash, self._state.asset_sha256):
            raise ValueError("El hash de SHA256SUMS no coincide con el digest reportado por GitHub.")

        actual_hash = compute_file_sha256(part)
        if not hmac.compare_digest(actual_hash, expected_hash):
            raise ValueError(
                f"Integridad SHA-256 fallida para {asset_name}: esperado {expected_hash}, obtenido {actual_hash}."
            )

    async def apply_update(self) -> UpdateState:
        async with self._lock:
            if self._state.status in ("downloading", "installing"):
                raise HTTPException(status_code=409, detail="Ya hay una actualización en curso.")

        if not self._state.latest_version:
            await self.check_for_updates(force=True)

        if not self._state.update_available:
            return self.get_state()

        frozen = bool(self.is_frozen_fn())
        if not frozen and self.custom_installer is None:
            return await self._apply_source_git_pull()

        if not self._state.asset_url or not self._state.asset_name:
            self._state.status = "error"
            self._state.error = (
                "No se encontró un instalador compatible para tu sistema en esta release. "
                "Descárgalo manualmente desde GitHub."
            )
            return self.get_state()

        async with self._lock:
            self._state.status = "downloading"
            self._state.error = ""
            self._state.download_progress_pct = 0.0
            self._state.downloaded_bytes = 0
            self._state.message = f"Descargando {self._state.asset_name}..."
            part: Optional[Path] = None
            try:
                safe_url = validate_release_asset_url(self._state.asset_url, self.github_repo)
                target = safe_download_target(self.updates_dir, self._state.asset_name)
                part = target.with_suffix(target.suffix + ".part")

                dl_timeout = httpx.Timeout(connect=10.0, read=300.0, write=30.0, pool=10.0)
                async with httpx.AsyncClient(timeout=dl_timeout, follow_redirects=True) as client:
                    async with client.stream(
                        "GET",
                        safe_url,
                        headers={"User-Agent": f"{self.app_name}/{self.current_version}"},
                    ) as resp:
                        resp.raise_for_status()
                        total = int(resp.headers.get("content-length") or self._state.asset_size_bytes or 0)
                        if total > 0:
                            self._state.asset_size_bytes = total
                        written = 0
                        with part.open("wb") as fh:
                            async for chunk in resp.aiter_bytes(chunk_size=128 * 1024):
                                if not chunk:
                                    continue
                                fh.write(chunk)
                                written += len(chunk)
                                self._state.downloaded_bytes = written
                                if total > 0:
                                    self._state.download_progress_pct = min(100.0, round((written / total) * 100.0, 1))

                self._state.message = f"Verificando integridad de {self._state.asset_name}..."
                await self._verify_downloaded_asset(part, self._state.asset_name)

                part.replace(target)
                self._state.download_progress_pct = 100.0

                self._state.status = "installing"
                self._state.message = f"Instalando {self._state.asset_name}..."
                if self.custom_installer is not None:
                    should_exit, ready_msg = await asyncio.to_thread(
                        self.custom_installer, target, self._state.latest_version
                    )
                else:
                    should_exit, ready_msg = await asyncio.to_thread(self._launch_installer, target)
                self._state.status = "ready_to_restart"
                self._state.message = ready_msg

                if should_exit and self.shutdown_callback is not None:
                    cb = self.shutdown_callback

                    async def _delayed_exit() -> None:
                        await asyncio.sleep(0.5)
                        cb()

                    asyncio.create_task(_delayed_exit())
            except Exception as exc:
                if part is not None:
                    part.unlink(missing_ok=True)
                self._state.status = "error"
                self._state.error = f"Error al actualizar: {exc}"
                self._state.message = self._state.error
            return self.get_state()

    async def _apply_source_git_pull(self) -> UpdateState:
        async with self._lock:
            if not self.project_root or not (self.project_root / ".git").exists():
                self._state.status = "error"
                self._state.error = "Modo código fuente sin repositorio Git: descarga la nueva versión desde GitHub."
                return self.get_state()

            raw_ver = (self._state.latest_version or "").strip()
            tag = f"v{raw_ver.lstrip('v')}" if raw_ver else ""
            if not tag or not re.match(r"^v\d+(?:\.\d+){1,3}(?:[-+][A-Za-z0-9.-]+)?$", tag):
                self._state.status = "error"
                self._state.error = f"Etiqueta de release no válida para actualizar desde Git: {raw_ver!r}"
                return self.get_state()

            require_signed_tag = bool(self.release_public_key_b64) and os.environ.get(
                "OMNILLM_ALLOW_UNSIGNED_GIT_TAG", ""
            ) != "1"
            self._state.status = "installing"
            self._state.error = ""
            self._state.message = f"Descargando y verificando etiqueta {tag} desde GitHub..."

            def _pull() -> tuple[int, str]:
                fetch = subprocess.run(
                    ["git", "fetch", "--tags", "origin", "tag", tag],
                    cwd=str(self.project_root),
                    capture_output=True,
                    text=True,
                    timeout=60,
                )
                out_parts = [fetch.stdout or "", fetch.stderr or ""]
                if fetch.returncode != 0:
                    return fetch.returncode, "\n".join(p for p in out_parts if p).strip()

                if require_signed_tag:
                    ok_sig, verify_detail = verify_signed_git_tag(
                        self.project_root,
                        tag,
                        self.release_public_key_b64,
                    )
                    if verify_detail:
                        out_parts.append(verify_detail)
                    if not ok_sig:
                        return 1, "\n".join(p for p in out_parts if p).strip()

                merge = subprocess.run(
                    ["git", "merge", "--ff-only", tag],
                    cwd=str(self.project_root),
                    capture_output=True,
                    text=True,
                    timeout=60,
                )
                out_parts.extend([merge.stdout or "", merge.stderr or ""])
                if merge.returncode == 0 and (self.project_root / ".gitmodules").exists():
                    sub = subprocess.run(
                        ["git", "submodule", "update", "--init", "--recursive"],
                        cwd=str(self.project_root),
                        capture_output=True,
                        text=True,
                        timeout=60,
                    )
                    out_parts.extend([sub.stdout or "", sub.stderr or ""])
                    if sub.returncode != 0:
                        return sub.returncode, "\n".join(p for p in out_parts if p).strip()
                return merge.returncode, "\n".join(p for p in out_parts if p).strip()

            try:
                rc, output = await asyncio.to_thread(_pull)
                if rc != 0:
                    self._state.status = "error"
                    self._state.error = f"git pull falló (código {rc}): {output}"
                    return self.get_state()
                self._state.status = "ready_to_restart"
                self._state.message = "Código actualizado desde GitHub. Reinicia la aplicación para aplicar los cambios."
            except Exception as exc:
                self._state.status = "error"
                self._state.error = f"Error ejecutando git pull: {exc}"
            return self.get_state()

    def _launch_installer(self, artifact: Path) -> tuple[bool, str]:
        """Launch or stage the downloaded installer for the current OS.

        Returns (should_shutdown_app, status_message).
        """
        plat = sys.platform.lower()
        name_lower = artifact.name.lower()

        if plat.startswith("win") and name_lower.endswith(".exe"):
            cmd = [str(artifact), "/SILENT", "/CLOSEAPPLICATIONS", "/RESTARTAPPLICATIONS", "/SP-"]
            flags = getattr(subprocess, "DETACHED_PROCESS", 0) | getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0)
            subprocess.Popen(
                cmd,
                creationflags=flags,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                close_fds=True,
            )
            return True, "Instalador iniciado. La aplicación se reiniciará automáticamente..."

        if plat == "darwin" and name_lower.endswith(".dmg"):
            subprocess.Popen(["open", str(artifact)], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
            return False, (
                f"Imagen {artifact.name} abierta. Arrastra {self.app_name} a Aplicaciones y vuelve a abrirla."
            )

        if plat.startswith("linux"):
            if name_lower.endswith(".appimage"):
                artifact.chmod(artifact.stat().st_mode | stat.S_IXUSR | stat.S_IXGRP | stat.S_IXOTH)
                current_appimage = os.environ.get("APPIMAGE", "")
                if current_appimage:
                    dest = Path(current_appimage)
                    staged = dest.with_suffix(".AppImage.new")
                    shutil.copy2(artifact, staged)
                    staged.chmod(staged.stat().st_mode | stat.S_IXUSR | stat.S_IXGRP | stat.S_IXOTH)
                    os.replace(staged, dest)
                    subprocess.Popen([str(dest)], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
                    return True, "AppImage actualizado. Reiniciando la aplicación..."
                subprocess.Popen([str(artifact)], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
                return False, f"Nueva AppImage iniciada desde {artifact}."

            if name_lower.endswith(".tar.gz"):
                extract_root = (self.updates_dir / "extracted").resolve()
                extract_root.mkdir(parents=True, exist_ok=True)
                with tarfile.open(artifact, "r:gz") as tar:
                    tar.extractall(path=extract_root, filter="data")
                if shutil.which("xdg-open"):
                    subprocess.Popen(["xdg-open", str(extract_root)], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
                return False, f"Paquete extraído en {extract_root}."

            if name_lower.endswith(".deb"):
                if shutil.which("xdg-open"):
                    subprocess.Popen(["xdg-open", str(artifact)], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
                return False, f"Paquete .deb descargado en {artifact}. Instálalo y reinicia."

        return False, f"Descargado en {artifact}. Instálalo manualmente para completar la actualización."


def create_updates_router(updater: UpdateManager) -> APIRouter:
    router = APIRouter(tags=["updates"])

    @router.get("/status")
    async def update_status() -> dict[str, Any]:
        return updater.get_state().model_dump(mode="json")

    @router.post("/check")
    async def update_check() -> dict[str, Any]:
        state = await updater.check_for_updates(force=True)
        return state.model_dump(mode="json")

    @router.post("/apply")
    async def update_apply() -> dict[str, Any]:
        state = await updater.apply_update()
        return state.model_dump(mode="json")

    @router.post("/dismiss")
    async def update_dismiss() -> dict[str, Any]:
        state = updater.dismiss_current_update()
        return state.model_dump(mode="json")

    @router.put("/preferences")
    async def update_preferences(patch: UpdatePreferencesPatch) -> dict[str, Any]:
        state = updater.save_preferences(
            auto_check_updates=patch.auto_check_updates,
            auto_install_updates=patch.auto_install_updates,
        )
        return state.model_dump(mode="json")

    return router
