"""Ported from context-kernel harness/tests/harness.test.ts (request kind).

The labeled prompts come from context-kernel bench/agent_eval/{tasks,holdout,validation_v2,hard,renames}.jsonl,
copied (id, kind, prompt) into fixtures/request_kind_labels.jsonl.
"""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from micro_harness.strict.request_kind import classify_request, user_request_text

FIXTURE = Path(__file__).parent / 'fixtures' / 'request_kind_labels.jsonl'


def kind(text: str) -> str:
    return classify_request(text).kind


def test_request_kind_questions_by_default_action_verbs_and_explicit_prefixes_make_a_change():
    assert kind('¿Cómo se calcula el redondeo de la factura?') == 'question'
    assert kind('Explica cómo funciona la compactación') == 'question'
    assert kind('Dime qué archivos usan isUnreachable') == 'question'
    assert kind('¿Cómo puedo añadir un proveedor?') == 'question'  # asks how, not to do it
    assert kind('Actualización de dependencias: ¿qué cambió?') == 'question'  # noun, not imperative
    assert kind('¿Cómo funciona X, crea un hilo?') == 'question'  # clauses inside a question don't count
    assert kind('Renombra isUnreachable a isNetworkUnreachable') == 'change'
    assert kind('En packages/core, renombra `fffLayer` a `fffLayerV2`.') == 'change'
    assert kind('Añádelo al test') == 'change'  # accents and enclitics
    assert kind('Implemente la validación') == 'change'
    assert kind('¿Puedes cambiar el límite de líneas a 4000?') == 'change'
    assert kind('Hay que eliminar el código muerto') == 'change'
    assert kind('Fix the retry policy') == 'change'
    assert kind('Can you add a test for this?') == 'change'
    assert kind('/cambio el README tiene una errata') == 'change'
    assert kind('/consulta renombra esto') == 'question'
    # Plugin injections are not the user's words.
    assert user_request_text([
        {'source': {'kind': 'kag-context'}, 'content': [{'type': 'text', 'text': 'Renombra todo'}]},
        {'content': [{'type': 'text', 'text': '¿Qué hace esto?'}]},
    ]) == '¿Qué hace esto?'

    # Every labeled prompt of the agent eval (questions and changes, ES).
    wrong: list[str] = []
    tasks = [json.loads(line) for line in FIXTURE.read_text(encoding='utf-8').splitlines() if line.strip()]
    assert len(tasks) == 25
    for task in tasks:
        if kind(task['prompt']) != ('question' if task['kind'] == 'question' else 'change'):
            wrong.append(task['id'])
    assert wrong == []


@pytest.mark.parametrize('question', [
    'Cambios recientes: ¿qué ha cambiado?',  # plural noun, not «cambia»
    'Ajustes del motor: ¿qué hacen?',
    'Actividad reciente: ¿qué muestra?',  # -dad noun
    '¿Cambia el comportamiento si quito la caché?',  # Spanish asks starting with the verb
    '¿Añade el motor las notas de test?',
    '¿Puedes explicar cómo se cambia el límite?',  # the verb asked for is «explicar»
    'Can you explain how the retry changes?',
])
def test_request_kind_verb_first_questions_plural_nouns_and_puedes_explicar_are_questions(question: str):
    assert kind(question) == 'question', question


@pytest.mark.parametrize('change', [
    'Genera un informe de cobertura',
    '¿Me puedes cambiar el límite?',  # fillers before the verb
    '¿Podrías por favor añadir un test?',
    'Cámbialos todos a minúsculas',  # enclitic plural pronoun, still an imperative
    'Elimínalas del índice',
])
def test_request_kind_verb_first_changes_with_fillers_and_enclitics(change: str):
    assert kind(change) == 'change', change


def test_request_kind_reasons_and_word_boundaries_with_accents():
    assert classify_request('Renombra x').reason == '«Renombra» abre una frase'
    assert classify_request('/pregunta algo').reason == 'prefijo de consulta'
    assert classify_request('Quiero que elimine esto').reason == 'petición de acción («Quiero que … elimine»)'
    assert classify_request('vamos a añadir un test').reason == 'petición de acción («vamos a añadir»)'
    # JS \b is ASCII: «á» before «puedes» is a boundary, a letter is not.
    assert classify_request('/consultas x').reason == 'sin verbo de cambio: consulta'  # not the prefix
    assert kind('¿Túpuedes cambiar esto?') == 'change'  # «ú» is no ASCII word char, so «puedes» starts a word
    assert kind('¿Qué tal si quieres? No.') == 'question'
    assert classify_request('¿Qué hace?').reason == 'sin verbo de cambio: consulta'
    assert len(user_request_text([{'content': [{'type': 'text', 'text': 'x' * 3000}]}])) == 1500


def test_construir_y_desarrollar_son_cambios_sus_sustantivos_no() -> None:
    from micro_harness.strict.request_kind import classify_request

    for texto in ("Ficha aprobada. Construye la herramienta según la ficha.", "Desarrolla el informe", "Construyelo"):
        assert classify_request(texto).kind == "change", texto
    for texto in ("¿Qué construcción tiene la casa?", "¿Cómo se desarrolló el proyecto?"):
        assert classify_request(texto).kind == "question", texto
