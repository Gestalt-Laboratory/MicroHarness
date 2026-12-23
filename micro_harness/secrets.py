"""Secret masking, log redaction, and OS keyring-backed credential storage."""
from __future__ import annotations

import json
import os
import re
import shlex
import shutil
import subprocess
import sys
import tempfile
import threading
from pathlib import Path
from typing import Iterable, Optional

_SECRET_FLAG_RE = re.compile(
    r"(--(?:api[-_]?key|hf[-_]?token|auth[-_]?token|token|password|secret))(\s*=\s*|\s+)(\"[^\"]*\"|'[^']*'|[^\s]+)",
    re.IGNORECASE,
)
_BEARER_RE = re.compile(r"(Bearer\s+)([A-Za-z0-9._\-+/=]{4,})", re.IGNORECASE)
CLEAR_SECRET_SENTINEL = "__CLEAR__"


def mask_secret(value: str) -> str:
    """Return a masked representation such as `sk-…abcd`, or '' when unset."""
    clean = (value or "").strip()
    if not clean:
        return ""
    if len(clean) <= 8:
        return "****"
    return f"{clean[:3]}…{clean[-4:]}"


def is_masked_or_empty(value: Optional[str]) -> bool:
    """Return True when a caller sent empty, null, or an already-masked token."""
    if value is None:
        return True
    clean = str(value).strip()
    if not clean or clean == "****":
        return True
    if "…" in clean and len(clean) <= 16:
        return True
    return False


def ensure_private_dir(path: Path) -> Path:
    """Create directory *path* and restrict permissions to owner-only (0o700) on POSIX."""
    path = Path(path)
    path.mkdir(parents=True, exist_ok=True)
    if os.name != "nt":
        try:
            os.chmod(path, 0o700)
        except OSError:
            pass
    return path


def write_private_text(path: Path, text: str) -> None:
    """Atomically write *text* to *path* created with owner-only permissions (0o600)."""
    path = Path(path)
    ensure_private_dir(path.parent)
    fd, tmp_name = tempfile.mkstemp(prefix=f".{path.name}.", suffix=".tmp", dir=str(path.parent))
    tmp_path = Path(tmp_name)
    try:
        if os.name != "nt":
            try:
                os.fchmod(fd, 0o600)
            except OSError:
                pass
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            fh.write(text)
        os.replace(tmp_path, path)
        if os.name != "nt":
            try:
                os.chmod(path, 0o600)
            except OSError:
                pass
    except BaseException:
        try:
            tmp_path.unlink(missing_ok=True)
        except OSError:
            pass
        raise


def redact_secrets_in_text(text: str, secrets: Iterable[str] = ()) -> str:
    """Scrub known secret values and CLI secret flags from logs or previews."""
    if not text:
        return text
    out = text
    for sec in sorted({s for s in secrets if s and len(s) >= 4}, key=len, reverse=True):
        out = out.replace(sec, "****")
    out = _SECRET_FLAG_RE.sub(r"\1\2****", out)
    out = _BEARER_RE.sub(r"\1****", out)
    return out


class SecretStore:
    """Stores secrets in the OS credential store with a 0o600 local file fallback."""

    def __init__(
        self,
        service_name: str,
        fallback_file: Path,
        use_os_keyring: Optional[bool] = None,
    ) -> None:
        self.service_name = service_name
        self.fallback_file = Path(fallback_file)
        self._lock = threading.Lock()
        if use_os_keyring is not None:
            self.use_os_keyring = use_os_keyring
        else:
            in_pytest = bool(os.environ.get("PYTEST_CURRENT_TEST"))
            disabled = os.environ.get("OMNILLM_DISABLE_KEYRING") == "1"
            self.use_os_keyring = not (in_pytest or disabled)

    def _read_fallback(self) -> dict[str, str]:
        if not self.fallback_file.exists():
            return {}
        try:
            data = json.loads(self.fallback_file.read_text(encoding="utf-8"))
            if isinstance(data, dict):
                return {str(k): str(v) for k, v in data.items() if isinstance(v, str)}
        except Exception:
            pass
        return {}

    def _write_fallback(self, data: dict[str, str]) -> None:
        payload = json.dumps(data, indent=2, ensure_ascii=False) + "\n"
        write_private_text(self.fallback_file, payload)

    def _os_get(self, key: str) -> Optional[str]:
        if not self.use_os_keyring:
            return None
        try:
            import keyring  # type: ignore[import-not-found]

            val = keyring.get_password(self.service_name, key)
            return val if val is not None else ""
        except Exception:
            pass

        if sys.platform == "darwin" and Path("/usr/bin/security").exists():
            try:
                res = subprocess.run(
                    ["/usr/bin/security", "find-generic-password", "-s", self.service_name, "-a", key, "-w"],
                    stdin=subprocess.DEVNULL,
                    capture_output=True,
                    text=True,
                    timeout=5,
                )
                if res.returncode == 0:
                    return res.stdout.rstrip("\r\n")
                if res.returncode == 44:  # errSecItemNotFound
                    return ""
            except Exception:
                pass

        if sys.platform.startswith("linux") and shutil.which("secret-tool"):
            try:
                res = subprocess.run(
                    ["secret-tool", "lookup", "service", self.service_name, "account", key],
                    stdin=subprocess.DEVNULL,
                    capture_output=True,
                    text=True,
                    timeout=5,
                )
                if res.returncode == 0:
                    return res.stdout.rstrip("\r\n")
            except Exception:
                pass

        return None

    def _os_set(self, key: str, value: str) -> bool:
        if not self.use_os_keyring:
            return False
        try:
            import keyring  # type: ignore[import-not-found]

            keyring.set_password(self.service_name, key, value)
            return True
        except Exception:
            pass

        if sys.platform == "darwin" and Path("/usr/bin/security").exists():
            try:
                # Interactive `-i` reads the command from stdin so the secret never appears in argv (`ps`).
                interactive_cmd = " ".join(
                    [
                        "add-generic-password",
                        "-U",
                        "-s",
                        shlex.quote(self.service_name),
                        "-a",
                        shlex.quote(key),
                        "-w",
                        shlex.quote(value),
                    ]
                )
                res = subprocess.run(
                    ["/usr/bin/security", "-i"],
                    input=interactive_cmd + "\n",
                    capture_output=True,
                    text=True,
                    timeout=5,
                )
                if res.returncode == 0:
                    return True
            except Exception:
                pass

        if sys.platform.startswith("linux") and shutil.which("secret-tool"):
            try:
                res = subprocess.run(
                    [
                        "secret-tool",
                        "store",
                        f"--label={self.service_name}:{key}",
                        "service",
                        self.service_name,
                        "account",
                        key,
                    ],
                    input=value,
                    capture_output=True,
                    text=True,
                    timeout=5,
                )
                if res.returncode == 0:
                    return True
            except Exception:
                pass

        return False

    def _os_delete(self, key: str) -> None:
        if not self.use_os_keyring:
            return
        try:
            import keyring  # type: ignore[import-not-found]

            keyring.delete_password(self.service_name, key)
        except Exception:
            pass
        if sys.platform == "darwin" and Path("/usr/bin/security").exists():
            try:
                subprocess.run(
                    ["/usr/bin/security", "delete-generic-password", "-s", self.service_name, "-a", key],
                    stdin=subprocess.DEVNULL,
                    capture_output=True,
                    timeout=5,
                )
            except Exception:
                pass
        if sys.platform.startswith("linux") and shutil.which("secret-tool"):
            try:
                subprocess.run(
                    ["secret-tool", "clear", "service", self.service_name, "account", key],
                    stdin=subprocess.DEVNULL,
                    capture_output=True,
                    timeout=5,
                )
            except Exception:
                pass

    def get_secret(self, key: str) -> str:
        with self._lock:
            os_val = self._os_get(key)
            if os_val:
                return os_val
            return self._read_fallback().get(key, "")

    def set_secret(self, key: str, value: str) -> None:
        clean = (value or "").strip()
        if not clean:
            self.delete_secret(key)
            return
        with self._lock:
            stored_os = self._os_set(key, clean)
            data = self._read_fallback()
            if stored_os:
                if key in data:
                    data.pop(key, None)
                    self._write_fallback(data)
            else:
                # Clear any older OS keyring entry so it cannot shadow the fallback secret on read.
                self._os_delete(key)
                data[key] = clean
                self._write_fallback(data)

    def delete_secret(self, key: str) -> None:
        with self._lock:
            self._os_delete(key)
            data = self._read_fallback()
            if key in data:
                data.pop(key, None)
                self._write_fallback(data)
