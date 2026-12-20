"""Per-turn request kind for ``read_only: 'auto'`` (port of ``phase-machine/src/request-kind.ts``).

A question runs read-only (context, free reads, a direct answer, no edits and no verify/register cycle), a change
runs the full strict cycle.

Deterministic and lexical (ES/EN), so it costs nothing and is auditable. An explicit prefix wins (``/consulta``,
``/pregunta``, ``/question``, ``/ask`` vs ``/cambio``, ``/change``). Otherwise a request counts as a change when a
sentence opens with an action verb («Renombra…», «Fix…»), or the user asks for one («quiero que añadas», «¿puedes
cambiar…?», «can you add…»). Anything else is a question: the safe default, since a read-only turn cannot edit —
a change misread as a question costs one retry with ``/cambio``, a question misread as a change would force the
model through a plan, verification and registration it has nothing to do with.

JS regex notes: the TS patterns without the ``u`` flag use an ASCII ``\\b``; here it is spelled as explicit ASCII
look-arounds so that Python's Unicode ``\\b`` doesn't change which words match. ``\\p{L}`` is ``str.isalpha()``.
"""

from __future__ import annotations

import re
import unicodedata
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from typing import Any, Literal

RequestKind = Literal['question', 'change']

INJECTED_SOURCES: frozenset[str] = frozenset({'kag-context', 'strict-phase', 'token-budget', 'ck-hub'})
"""Sources of messages injected by plugins: never part of the user's request."""
MAX_QUERY_CHARS = 1500


def _field(value: Any, key: str) -> Any:
    if isinstance(value, Mapping):
        return value.get(key)
    return getattr(value, key, None)


def user_request_text(messages: Sequence[Any]) -> str:
    """The user's own words in a step's admitted messages (plugin injections excluded).

    Messages and blocks may be mappings (``{'source': {'kind': ...}, 'content': [{'type': 'text', 'text': ...}]}``)
    or objects with the same attributes.
    """
    parts: list[str] = []
    for message in messages:
        kind = _field(_field(message, 'source'), 'kind')
        if kind and kind in INJECTED_SOURCES:
            continue
        for block in _field(message, 'content') or ():
            text = _field(block, 'text')
            if _field(block, 'type') == 'text' and isinstance(text, str) and text.strip():
                parts.append(text.strip())
    return '\n'.join(parts)[:MAX_QUERY_CHARS]


@dataclass(frozen=True)
class RequestClassification:
    kind: RequestKind
    reason: str


_B_START = r'(?<![A-Za-z0-9_])'
_B_END = r'(?![A-Za-z0-9_])'

_QUESTION_PREFIX = re.compile(r'^\s*/(consulta|pregunta|question|ask)' + _B_END, re.IGNORECASE)
_CHANGE_PREFIX = re.compile(r'^\s*/(cambio|cambia|change)' + _B_END, re.IGNORECASE)

# Spanish stems (compared without accents, so «añádelo» or «cámbialo» match) cover imperatives, infinitives and
# enclitic pronouns; English base forms are exact. Nouns and participles sharing a stem («actualización»,
# «cambiado») are excluded by their endings.
_ES_STEMS = (
    'cambi', 'modific', 'anad', 'agreg', 'implement', 'corrig', 'arregl', 'renombr', 'elimin', 'borr', 'quit', 'crea',
    'refactoriz', 'actualiz', 'escrib', 'sustitu', 'reemplaz', 'muev', 'mover', 'extra', 'migr', 'aplic', 'integr',
    'configur', 'ajust', 'optimiz', 'incluy', 'incluir', 'separ', 'divid', 'conviert', 'convert', 'traduc', 'document',
    'testea', 'anade', 'pon', 'sube', 'subir', 'genera', 'aument', 'reduc', 'increment', 'disminu', 'ampli', 'establec',
    'fij', 'activ', 'desactiv', 'habilit', 'deshabilit', 'limit', 'restring', 'permit', 'constru', 'desarroll',
)
# Noun, participle and gerund endings (not -ente: «implemente» is an imperative); a plural («cambios», «ajustes»)
# is a noun too, unless it ends in an enclitic pronoun («cámbialos», «añádelas»).
_ES_NOT_VERB = re.compile(
    r'(?:cion|ciones|miento|mientos|dor|dores|dora|doras|ble|bles|ado|ados|ada|adas|ido|idos|ida|idas|ivo|ivos|iva'
    r'|ivas|ando|iendo|endo|dad|dades|cto|ctos)$'
)
_ES_ENCLITIC_PLURAL = re.compile(r'(?:los|las|nos|les)$')
_EN_VERB = re.compile(
    r'^(?:increase|decrease|raise|lower|reduce|enable|disable|limit|restrict|allow|change|modify|add|implement|fix'
    r'|rename|remove|delete|create|refactor|update|write|replace|move|extract|migrate|apply|integrate|configure'
    r'|adjust|optimi[sz]e|include|split|merge|convert|translate|document|bump|make|set|drop|introduce|wire|hook)$',
    re.IGNORECASE,
)
# Spanish words that share a stem with an action verb but don't ask for one.
_NOT_ACTION = frozenset({'creas', 'pone', 'pones', 'ponen', 'extrano', 'extra', 'extras', 'subes', 'fijo'})

_ASK_FOR_ACTION = re.compile(
    _B_START
    + r"(?:quiero que|necesito que|me gustar[ií]a que|haz que|puedes|podr[ií]as|pod[eé]is|can you|could you"
    r"|would you|please|por favor|i want you to|i need you to|let'?s)"
    + _B_END,
    re.IGNORECASE,
)
_WANT_INFINITIVE = re.compile(
    _B_START
    + r"(?:quiero|necesito|hay que|vamos a|tienes que|debes|deber[ií]as|i want to|we need to|need to|let'?s)"
    + _B_END
    + r'\s+(?:\S+\s+){0,2}?(\S+)',
    re.IGNORECASE,
)

# Words between «¿puedes…?» and its verb that don't change what is asked.
_FILLERS = frozenset({'me', 'te', 'nos', 'le', 'les', 'lo', 'la', 'tu', 'tú', 'usted', 'you', 'please', 'por',
                      'favor', 'just', 'also', 'tambien', 'también', 'ahora', 'now', 'ya', 'kindly'})

_LEADING_PUNCT = re.compile(r'^[¿¡"\'«(\-*\s]+')
_SENTENCE_SPLIT = re.compile(r'(?<=[.!?\n])\s+|\n+')


def _fold(word: str) -> str:
    decomposed = unicodedata.normalize('NFD', word)
    return ''.join(ch for ch in decomposed if not unicodedata.category(ch).startswith('M')).lower()


def _letters_only(word: str) -> str:
    return ''.join(ch for ch in word if ch.isalpha())


def _first_word(sentence: str) -> str:
    rest = _LEADING_PUNCT.sub('', sentence.strip(), count=1)
    end = 0
    while end < len(rest) and rest[end].isalpha():
        end += 1
    return rest[:end]


def _is_action_verb(word: str) -> bool:
    if not word:
        return False
    if _EN_VERB.search(word):
        return True
    folded = _fold(word)
    if folded in _NOT_ACTION or len(folded) < 3 or _ES_NOT_VERB.search(folded):
        return False
    if folded.endswith('s') and not _ES_ENCLITIC_PLURAL.search(folded):
        return False
    return any(folded.startswith(stem) for stem in _ES_STEMS)


def has_question_prefix(text: str) -> bool:
    """Whether the user marked the request as a query (``/consulta``, ``/pregunta``, ``/question``, ``/ask``)."""
    return bool(_QUESTION_PREFIX.search(text))


def classify_request(text: str) -> RequestClassification:
    if _QUESTION_PREFIX.search(text):
        return RequestClassification('question', 'prefijo de consulta')
    if _CHANGE_PREFIX.search(text):
        return RequestClassification('change', 'prefijo de cambio')

    sentences = [s for s in _SENTENCE_SPLIT.split(text) if s.strip()]
    # An action verb opening a sentence or a clause («En packages/core, renombra …»), outside questions: Spanish
    # asks starting with the verb («¿Cambia el comportamiento si…?»); a request phrased as a question
    # («¿puedes cambiar…?») is caught below.
    for sentence in sentences:
        if re.search(r'[?¿]', sentence):
            continue
        for clause in re.split(r'[,;:]', sentence):
            word = _first_word(clause)
            if _is_action_verb(word):
                return RequestClassification('change', f'«{word}» abre una frase')
    if _ASK_FOR_ACTION.search(text):
        for sentence in sentences:
            match = _ASK_FOR_ACTION.search(sentence)
            if not match:
                continue
            # Only the verb asked for counts: «¿puedes explicar cómo se cambia…?» asks to explain.
            after = [_letters_only(w) for w in re.split(r'\s+', sentence[match.end():])]
            verb = next((w for w in after if w and _fold(w) not in _FILLERS), None)
            if verb and _is_action_verb(verb):
                return RequestClassification('change', f'petición de acción («{match.group(0).strip()} … {verb}»)')
    for match in _WANT_INFINITIVE.finditer(text):
        verb = _letters_only(match.group(1) or '')
        if _is_action_verb(verb):
            return RequestClassification('change', f'petición de acción («{match.group(0).strip()}»)')
    return RequestClassification('question', 'sin verbo de cambio: consulta')
