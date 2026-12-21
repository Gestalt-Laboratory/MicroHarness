"""The environment of the commands the model runs (`bash`, the strict mode's checks): MicroHarness's own minus its
secrets (PLAT-002).

MicroHarness itself needs its internal token, the hub's and maybe provider keys; a command the model chose does not,
and a prompt injection in a file, a note or a tool result could have it print `env` somewhere. So: no variable whose
name says it is a key, token, secret or password, and none of the ecosystem's own (`CK_*`, `MICROHARNESS_*`,
`OMNILLM_*`, `ASESOR_*`, `PLATAFORMA_*`). A build that needs one of them can get it from a file the user controls.
"""

from __future__ import annotations

import os
import re
from collections.abc import Mapping

_SECRET = re.compile(r"(API_?KEY|ACCESS_?KEY|TOKEN|SECRET|PASSWORD|PASSWD|CREDENTIAL|PRIVATE_?KEY|AUTH)",
                     re.IGNORECASE)
_OWN = ("CK_", "MICROHARNESS_", "OMNILLM_", "ASESOR_", "PLATAFORMA_")


def is_withheld(name: str) -> bool:
    upper = name.upper()
    return bool(_SECRET.search(upper)) or upper.startswith(_OWN)


def command_environ(base: Mapping[str, str] | None = None) -> dict[str, str]:
    source = os.environ if base is None else base
    return {k: v for k, v in source.items() if not is_withheld(k)}
