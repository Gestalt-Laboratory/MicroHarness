"""Stopping after identical failures (`strict_repeat_failure_limit`): the failure signature, measured on real pytest
and linter outputs and on a check that runs out of time, and the stopped cycle (denials, stop gate, audit)."""
from __future__ import annotations

import json
import sys
from pathlib import Path
from typing import Any

import pytest

from micro_harness import AgentConfig, AgentHarness, EndpointInfo
from micro_harness.strict.service import StrictConfig, StrictHarness
from micro_harness.strict.verification import (
    CheckResult,
    VerificationCheck,
    VerificationReport,
    failure_key_lines,
    failure_signature,
    run_verification,
)

SID = "s1"

PYTEST_IDS = '''import time
from pathlib import Path

ESPERA = Path(__file__).with_name("espera.txt")


def test_ids(tmp_path):
    time.sleep(float(ESPERA.read_text()))
    salida = tmp_path / "salida.csv"
    salida.write_text("x")
    ids = ["2001", "2002", "2003", "2005", "2006"]
    assert ids == EXPECTED, f"{salida} {object()}"
'''


def pytest_project(tmp_path: Path, expected: str, wait: str) -> Path:
    """A project whose only test fails with an assertion that names a temporary file and an object's address."""
    ws = tmp_path / "proyecto"
    (ws / "tests").mkdir(parents=True, exist_ok=True)
    (ws / "tests" / "test_ids.py").write_text(PYTEST_IDS.replace("EXPECTED", expected), encoding="utf-8")
    (ws / "tests" / "espera.txt").write_text(wait, encoding="utf-8")
    return ws


def pytest_check(*extra: str) -> VerificationCheck:
    args = ["-m", "pytest", "-q", "-p", "no:cacheprovider", *extra, "tests"]
    return VerificationCheck(name="pruebas", command=sys.executable, args=args, timeout_ms=60_000)


# --------------------------------------------------------------------------- the signature


@pytest.mark.anyio
async def test_the_same_pytest_assertion_with_another_duration_is_the_same_failure(tmp_path: Path) -> None:
    same = '["2001", "2002", "2003", "2005"]'
    ws = pytest_project(tmp_path, same, "0")
    first = await run_verification([pytest_check()], str(ws))
    (ws / "tests" / "espera.txt").write_text("0.4", encoding="utf-8")
    second = await run_verification([pytest_check()], str(ws))

    assert not first.passed and not second.passed
    a, b = first.results[0], second.results[0]
    # Real runs: another duration, another pytest temporary folder and another address in the message.
    assert a.output_tail.strip().splitlines()[-1] != b.output_tail.strip().splitlines()[-1]  # «1 failed in …s»
    assert "AssertionError" in a.output_tail and "0x" in a.output_tail
    assert a.output_tail != b.output_tail
    sig = failure_signature(first)
    assert sig == failure_signature(second)
    # What failed is the test, not the values its assertion compared (nor addresses or temporary folders).
    assert sig == "## pruebas\nFAILED tests/test_ids.py::test_ids"

    # The same test failing with another assertion is the same failure: changing the test data back and forth
    # (adding and removing a row) doesn't dodge the limit.
    ws_other = pytest_project(tmp_path / "otro", '["2001"]', "0")
    other = await run_verification([pytest_check()], str(ws_other))
    assert not other.passed and "AssertionError" in other.results[0].output_tail
    assert failure_signature(other) == sig

    # Another failing test is another failure.
    (ws_other / "tests" / "test_mas.py").write_text("def test_mas():\n    assert 1 == 2\n", encoding="utf-8")
    more = await run_verification([pytest_check()], str(ws_other))
    assert failure_signature(more) == sig + "\nFAILED tests/test_mas.py::test_mas"


def test_the_test_id_without_its_message_and_e_lines_only_without_a_summary() -> None:
    summary = (
        "E   assert ['2001', '2006'] == ['2001']\n"
        "FAILED tests/test_limpiar.py::test_sin_repetidos - AssertionError: assert ['2001', '2006'] == [...]\n"
        "FAILED tests/test_x.py::test_y[a - b] - assert 1 == 2\n"
        "ERROR tests/test_z.py - ModuleNotFoundError: No module named 'foo'\n"
        "3 failed in 0.31s\n"
    )
    assert failure_key_lines(summary) == [
        "FAILED tests/test_limpiar.py::test_sin_repetidos", "FAILED tests/test_x.py::test_y[a - b]",
        "ERROR tests/test_z.py",
    ]
    assert failure_key_lines(summary.replace("'2006'", "'2006', '2009'")) == failure_key_lines(summary)
    # Without the short summary (another runner, or cut), the assertion's lines are all there is.
    assert failure_key_lines("E   assert total == 12\n1 failed in 0.2s") == ["E assert total == 12"]


@pytest.mark.anyio
async def test_without_failed_or_e_lines_the_last_line_counts_without_its_duration(tmp_path: Path) -> None:
    ws = pytest_project(tmp_path, '["2001"]', "0")
    quiet = pytest_check("--tb=no", "-rN")
    first = await run_verification([quiet], str(ws))
    (ws / "tests" / "espera.txt").write_text("0.3", encoding="utf-8")
    second = await run_verification([quiet], str(ws))
    assert first.results[0].output_tail.strip().splitlines()[-1] != second.results[0].output_tail.strip().splitlines()[-1]
    assert failure_signature(first) == failure_signature(second) == "## pruebas\n1 failed in <t>"


@pytest.mark.anyio
async def test_a_check_that_runs_out_of_time_twice_is_the_same_failure(tmp_path: Path) -> None:
    ws = tmp_path / "ws"
    ws.mkdir()
    # A test that leaves a server running: it prints its random port and never ends.
    hangs = VerificationCheck(
        name="pruebas",
        command=sys.executable,
        args=["-c", "import random, time; print(f'escuchando en http://127.0.0.1:{random.randint(20000, 60000)}/', flush=True); time.sleep(30)"],
        timeout_ms=800,
    )
    first = await run_verification([hangs], str(ws))
    second = await run_verification([hangs], str(ws))
    assert first.results[0].timed_out and second.results[0].timed_out
    sig = failure_signature(first)
    assert sig == failure_signature(second)
    assert sig.startswith("## pruebas (tiempo agotado)")
    # The same check failing in time is another failure.
    fails = VerificationCheck(name="pruebas", command=sys.executable, args=["-c", "import sys; sys.exit(1)"])
    assert failure_signature(await run_verification([fails], str(ws))) != sig


def test_linter_codes_count_with_their_file_and_without_lines_or_absolute_workspace_paths() -> None:
    full = (
        "F401 [*] `os` imported but unused\n --> /srv/encargo/src/a.py:1:8\n  |\n1 | import os\n  |        ^^\n\n"
        "F841 Local variable `x` is assigned to but never used\n --> /srv/encargo/src/a.py:6:5\n  |\nFound 2 errors.\n"
    )
    moved = full.replace(":1:8", ":3:8").replace(":6:5", ":9:5")
    concise = "src/a.py:1:8: F401 [*] `os` imported but unused\nsrc/a.py:6:5: F841 Local variable `x` is assigned\nFound 2 errors.\n"
    assert failure_key_lines(full, "/srv/encargo") == ["src/a.py F401", "src/a.py F841"]
    assert failure_key_lines(moved, "/srv/encargo") == failure_key_lines(full, "/srv/encargo")
    assert failure_key_lines(concise) == ["src/a.py F401", "src/a.py F841"]
    assert failure_key_lines(concise.replace("F841", "E501")) != failure_key_lines(concise)
    # A tail cut by the harness drops its first, partial line.
    assert failure_key_lines("…ssert x\nE   assert 1 == 2") == ["E assert 1 == 2"]


def test_the_signature_ignores_passing_checks_and_names_the_failing_ones() -> None:
    ok = CheckResult(name="estilo", command="ruff", passed=True, exit_code=0, timed_out=False, duration_ms=5, output_tail="")
    bad = CheckResult(name="pruebas", command="pytest", passed=False, exit_code=1, timed_out=False, duration_ms=9, output_tail="boom\n")
    assert failure_signature(VerificationReport(passed=False, results=[ok, bad])) == "## pruebas\nboom"
    assert failure_signature(VerificationReport(passed=True, results=[ok])) == ""


# --------------------------------------------------------------------------- the stopped cycle


def harness(tmp_path: Path, **kw: Any) -> StrictHarness:
    cfg = StrictConfig(
        chat_specs_file=str(tmp_path / "chat-specs.json"),
        chat_projects_file=str(tmp_path / "chat-projects.json"),
        require_context=False,
        inject_initial_context=False,
        workspace_argument=False,
        turn_mode="cambio",
        **kw,
    )
    return StrictHarness(cfg)


def controlled_check(control: Path) -> VerificationCheck:
    """Fails printing what `control` says (and how long it took), passes when it says `ok`."""
    code = (
        "import pathlib, sys, time; t = time.monotonic(); text = pathlib.Path(sys.argv[1]).read_text(); "
        "print(text); print(f'1 failed in {time.monotonic() - t + 0.01:.2f}s'); sys.exit(0 if text == 'ok' else 1)"
    )
    return VerificationCheck(name="pruebas", command=sys.executable, args=["-c", code, str(control)])


async def change_turn(tmp_path: Path, limit: int) -> tuple[StrictHarness, Path, Path]:
    ws = tmp_path / "ws"
    (ws / "src").mkdir(parents=True)
    (ws / "src" / "core.py").write_text("x = 1\n", encoding="utf-8")
    control = tmp_path / "control.txt"
    control.write_text("E   assert ids == esperado", encoding="utf-8")
    h = harness(tmp_path, checks=[controlled_check(control)], repeat_failure_limit=limit)
    await h.begin_turn(SID, str(ws), "arregla los ids", None)
    ok, _ = await h.execute_phase_tool(SID, "submit_plan", {"summary": "s", "scope_files": ["src/core.py"], "citations": []}, "p")
    assert ok
    (ws / "src" / "core.py").write_text("x = 2\n", encoding="utf-8")
    h.after_call(SID, "edit", {"path": "src/core.py"}, "e", True, "ok")
    return h, ws, control


async def verify(h: StrictHarness, call_id: str) -> tuple[bool, str]:
    ok, out = await h.execute_phase_tool(SID, "run_verification", {}, call_id)
    h.after_call(SID, "run_verification", {}, call_id, ok, out)
    return ok, out


def audit(ws: Path) -> list[dict[str, Any]]:
    return [json.loads(line) for line in (ws / ".context-kernel" / "audit.jsonl").read_text("utf-8").splitlines()]


@pytest.mark.anyio
async def test_the_third_identical_failure_stops_the_cycle(tmp_path: Path) -> None:
    h, ws, _ = await change_turn(tmp_path, limit=3)
    st = h.state_for(SID)
    for n in (1, 2):
        ok, out = await verify(h, f"v{n}")
        assert not ok and "vuelve a llamar a `run_verification`" in out and st.stopped is None
        assert h.on_stop(SID) is not None  # still a change to finish
    ok, out = await verify(h, "v3")
    assert not ok and st.stopped is not None
    assert "Es la 3.ª vez seguida que la verificación falla igual (`pruebas`). Para aquí: no cambies nada más" in out
    assert "Explícale a la persona, en llano, qué falla, qué has probado y qué propones." in out
    assert "vuelve a llamar a `run_verification`" not in out

    # From now on: no writes, no verification, no closing; reading is still allowed and the turn may end.
    for name, args in (
        ("edit", {"path": "src/core.py", "old_text": "2", "new_text": "3"}),
        ("write", {"path": "src/core.py", "content": "x = 3\n"}),
        ("run_verification", {}),
        ("complete_registration", {"note_ids": []}),
    ):
        _, denial = h.prepare_call(SID, name, args, f"d-{name}")
        assert denial is not None and "parado" in denial, name
        h.after_call(SID, name, args, f"d-{name}", False, denial)
    assert h.prepare_call(SID, "read", {"path": "src/core.py"}, "r")[1] is None
    assert (await h.execute_phase_tool(SID, "run_verification", {}, "direct"))[0] is False
    assert h.on_stop(SID) is None
    assert h.state_event(SID)["stopped"] is True

    records = audit(ws)
    verifications = [r for r in records if r["toolName"] == "run_verification" and "repeat_failure" in r]
    assert [r["repeat_failure"]["count"] for r in verifications] == [1, 2, 3]
    assert verifications[-1]["repeat_failure"]["stopped"] is True and verifications[-1]["repeat_failure"]["limit"] == 3
    assert len({r["repeat_failure"]["signature"] for r in verifications}) == 1
    denied = [r for r in records if r.get("decision", {}).get("rule") == "strict:parado"]
    assert {r["toolName"] for r in denied} == {"edit", "write", "run_verification", "complete_registration"}

    # The next turn starts from zero.
    await h.begin_turn(SID, str(ws), "otra cosa", None)
    assert h.state_for(SID).stopped is None and h.prepare_call(SID, "run_verification", {}, "n")[1] is None


@pytest.mark.anyio
async def test_a_different_failure_or_a_pass_resets_the_count(tmp_path: Path) -> None:
    h, ws, control = await change_turn(tmp_path, limit=3)
    st = h.state_for(SID)
    await verify(h, "a1")
    await verify(h, "a2")
    control.write_text("E   assert total == 12", encoding="utf-8")
    ok, out = await verify(h, "b1")
    assert not ok and st.stopped is None
    control.write_text("E   assert ids == esperado", encoding="utf-8")
    await verify(h, "a3")
    ok, out = await verify(h, "a4")
    assert not ok and st.stopped is None and "Es la" not in out
    control.write_text("ok", encoding="utf-8")
    ok, _ = await verify(h, "pass")
    assert ok and st.phase == "register"
    # A pass resets it: two more identical failures after it don't stop.
    (ws / "src" / "core.py").write_text("x = 3\n", encoding="utf-8")
    h.after_call(SID, "edit", {"path": "src/core.py"}, "e2", True, "ok")
    control.write_text("E   assert ids == esperado", encoding="utf-8")
    await verify(h, "c1")
    ok, out = await verify(h, "c2")
    assert not ok and st.stopped is None
    counts = [r["repeat_failure"]["count"] for r in audit(ws) if "repeat_failure" in r]
    assert counts == [1, 2, 1, 1, 2, 1, 2]


@pytest.mark.anyio
async def test_alternating_the_test_data_still_stops_at_the_limit(tmp_path: Path) -> None:
    """eval2: the same test failed eight times while the model added and removed a row of its data."""
    h, ws, control = await change_turn(tmp_path, limit=3)
    st = h.state_for(SID)
    filas = ["'2001', '2006'", "'2001', '2006', '2009'", "'2001', '2006'"]
    for n, fila in enumerate(filas, 1):
        control.write_text(
            f"E   AssertionError: assert [{fila}] == ['2001']\n"
            f"FAILED tests/test_limpiar.py::test_sin_repetidos - AssertionError: assert [{fila}] == [...]",
            encoding="utf-8",
        )
        ok, out = await verify(h, f"a{n}")
        assert not ok
    assert st.stopped is not None and "Es la 3.ª vez seguida que la verificación falla igual" in out
    counts = [r["repeat_failure"]["count"] for r in audit(ws) if "repeat_failure" in r]
    assert counts == [1, 2, 3]


@pytest.mark.anyio
async def test_failures_before_the_checks_count_too(tmp_path: Path) -> None:
    h, ws, _ = await change_turn(tmp_path, limit=2)
    (ws / "src" / "other.py").write_text("y = 1\n", encoding="utf-8")  # outside the plan's scope
    ok, out = await verify(h, "o1")
    assert not ok and out.startswith("Verificación fallida. Cambios fuera del alcance")
    ok, out = await verify(h, "o2")
    assert not ok and "Es la 2.ª vez seguida" in out and h.state_for(SID).stopped is not None


@pytest.mark.anyio
async def test_without_a_limit_nothing_stops_nor_changes(tmp_path: Path) -> None:
    h, ws, _ = await change_turn(tmp_path, limit=0)
    for n in range(5):
        ok, out = await verify(h, f"v{n}")
        assert not ok and out.endswith("Fase -> EXECUTE. Corrige los fallos y vuelve a llamar a `run_verification`.")
    assert h.state_for(SID).stopped is None and h.on_stop(SID) is not None
    assert "stopped" not in h.state_event(SID)
    assert not [r for r in audit(ws) if "repeat_failure" in r]


def test_the_agent_setting_reaches_the_strict_mode(tmp_path: Path) -> None:
    h = AgentHarness(agent_dir=tmp_path / "agent", default_workspace=tmp_path)
    ep = EndpointInfo(base_url="http://127.0.0.1:9/v1", model="m", ready=True)
    assert AgentConfig().strict_repeat_failure_limit == 0
    assert h.strict_for(h.get_config(), ep).cfg.repeat_failure_limit == 0
    cfg = h.get_config()
    cfg.strict_repeat_failure_limit = 3
    assert h.save_config(cfg).strict_repeat_failure_limit == 3
    assert h.strict_for(h.get_config(), ep).cfg.repeat_failure_limit == 3
    cfg.strict_repeat_failure_limit = -2
    assert h.save_config(cfg).strict_repeat_failure_limit == 0
