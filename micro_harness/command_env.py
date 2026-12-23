"""The environment of the commands the model runs (`bash`, the strict mode's checks): MicroHarness's own minus its
secrets (PLAT-002).

MicroHarness itself needs its internal token, the hub's and maybe provider keys; a command the model chose does not,
and a prompt injection in a file, a note or a tool result could have it print `env` somewhere. So: no variable whose
name says it is a key, token, secret or password, and none of the ecosystem's own (`CK_*`, `MICROHARNESS_*`,
`OMNILLM_*`, `ASESOR_*`, `PLATAFORMA_*`). A build that needs one of them can get it from a file the user controls.
"""

from __future__ import annotations

import ctypes
import os
import re
import sys
from collections.abc import Mapping

_SECRET = re.compile(r"(API_?KEY|ACCESS_?KEY|TOKEN|SECRET|PASSWORD|PASSWD|PASSPHRASE|CREDENTIAL|PRIVATE_?KEY|AUTH"
                     r"|_KEY$|(^|_)PAT$|(^|_)DSN$|(^|_)DATABASE_URL$|_PWD$)", re.IGNORECASE)
_OWN = ("CK_", "MICROHARNESS_", "OMNILLM_", "ASESOR_", "PLATAFORMA_")


def is_withheld(name: str) -> bool:
    upper = name.upper()
    return bool(_SECRET.search(upper)) or upper.startswith(_OWN)


def command_environ(base: Mapping[str, str] | None = None) -> dict[str, str]:
    source = os.environ if base is None else base
    return {k: v for k, v in source.items() if not is_withheld(k)}


def hide_environ() -> None:
    """Linux: blank the secrets in what `/proc/<pid>/environ` shows of this process, or a command would get back from its
    parent the tokens `command_environ` takes away. This program, and whoever inherits its environment, keep them. Not
    with `PR_SET_DUMPABLE`: it also hides `/proc/<pid>/fd`, where the Plataforma sees that a port is its service's."""
    if not sys.platform.startswith("linux"):
        return
    libc = ctypes.CDLL(None)
    libc.getenv.restype = ctypes.c_void_p
    for name in filter(is_withheld, list(os.environ)):
        shown = libc.getenv(os.fsencode(name))
        if not shown:
            continue
        value = ctypes.string_at(shown)
        os.putenv(name, os.fsdecode(value))  # libc keeps a copy of its own, and uses it from now on
        if libc.getenv(os.fsencode(name)) != shown:
            ctypes.memset(shown, 0, len(value))
