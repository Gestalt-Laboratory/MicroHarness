"""Hard token budget and tool output truncation of the strict mode.

Port of ``token-budget/src/index.ts``. The context cap alone never stops a model looping on a small context, so a
turn also has caps on its steps and on the tokens it processes (the sum of every step's request size).
"""
from __future__ import annotations

from dataclasses import dataclass
from typing import Literal, Optional

TRUNCATION_NOTICE = "\n...[truncado por token-budget; usa read_note o get_context con menor granularidad]"

LAST_STEP_NOTICE = (
    "Presupuesto agotado ({reason}): este es tu último paso. No llames a más herramientas; responde ya al usuario con "
    "la respuesta más completa posible con lo que sabes e indica qué ha quedado sin verificar."
)


def warn_notice(used: int, cap: int) -> str:
    return (
        f"Aviso de presupuesto: {used}/{cap} tokens consumidos. Ve terminando: al llegar al límite tendrás un único "
        "paso para responder."
    )


def truncate_text(text: str, max_chars: int) -> tuple[str, bool]:
    """``text`` cut to ``max_chars`` with a notice, and whether it was cut."""
    if max_chars <= 0 or len(text) <= max_chars:
        return text, False
    return f"{text[:max_chars]}{TRUNCATION_NOTICE}", True


@dataclass
class TurnUsage:
    steps: int = 0
    tokens: int = 0


def turn_budget_exceeded(usage: TurnUsage, max_steps: int, max_tokens: int) -> Optional[str]:
    """Why the next step must not start, or None. ``usage`` already counts the step being admitted."""
    if usage.steps > max_steps:
        return f"pasos {usage.steps}/{max_steps}"
    if usage.tokens > max_tokens:
        return f"tokens procesados {usage.tokens}/{max_tokens}"
    return None


def budget_action(exceeded: Optional[str], grace_used: bool) -> Literal["ok", "last", "stop"]:
    """``last`` admits one final step with an instruction to answer; ``stop`` rejects the step."""
    if not exceeded:
        return "ok"
    return "stop" if grace_used else "last"
