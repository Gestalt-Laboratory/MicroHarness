"""The project of each chat reaches OmniLLm's router (`X-OmniLLm-Project`, for its usage ledger) and nothing else."""
from __future__ import annotations

import asyncio
import json
from pathlib import Path
from typing import Any

import httpx
import pytest

from micro_harness import EndpointInfo
from micro_harness.ck_hub import SessionProjects, project_for_workspace, write_selection
from micro_harness.context_kernel import PROJECT_HEADER, with_project_header

from test_nda_integration_fixes import PACKAGE, harness_with_engine, scripted_client

ROUTER = EndpointInfo(base_url="http://127.0.0.1:7870/v1", model="m", ready=True)
CLOUD = EndpointInfo(base_url="https://api.deepseek.com/v1", model="deepseek-chat", ready=True)


def test_the_header_only_goes_to_omnillm_routers() -> None:
    assert with_project_header(ROUTER, "vc-platform").extra_headers == {PROJECT_HEADER: "vc-platform"}
    assert not ROUTER.extra_headers  # a copy
    assert with_project_header(CLOUD, "vc-platform") is CLOUD  # a third-party API never learns it
    assert with_project_header(EndpointInfo(base_url="http://127.0.0.1:1234/v1"), "x").extra_headers == {}
    assert with_project_header(ROUTER, "  ") is ROUTER


def test_project_for_workspace_takes_the_deepest_repo(tmp_path: Path) -> None:
    outer, inner, sibling = tmp_path / "a", tmp_path / "a" / "modulo", tmp_path / "a-otro"
    for d in (inner / "src", sibling):
        d.mkdir(parents=True)
    projects = [
        {"project_id": "exterior", "repo_path": str(outer)},
        {"project_id": "interior", "repo_path": str(inner)},
        {"project_id": "hermano", "repo_path": str(sibling)},
        {"project_id": "../malo", "repo_path": str(tmp_path)},
    ]
    assert project_for_workspace(str(inner / "src"), projects) == "interior"
    assert project_for_workspace(str(outer), projects) == "exterior"
    assert project_for_workspace(str(sibling), projects) == "hermano"  # `a` is not a prefix of `a-otro`
    assert project_for_workspace(str(tmp_path), projects) == ""
    assert project_for_workspace("", projects) == ""


class FakeHub:
    def __init__(self, items: list[dict[str, Any]] | None, fail: bool = False) -> None:
        self.items, self.fail, self.calls = items, fail, 0

    def registry_files(self) -> list[Path]:
        return []

    def client(self, timeout: float = 0):
        hub = self

        class C:
            async def __aenter__(self):
                return self

            async def __aexit__(self, *a):
                return False

            async def get(self, path: str):
                hub.calls += 1
                if hub.fail:
                    raise httpx.ConnectError("caído")
                return httpx.Response(200, json={"items": hub.items})

        return C()


@pytest.mark.anyio
async def test_the_chat_choice_wins_then_the_workspace(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    repo.mkdir()
    hub = FakeHub([{"project_id": "del-repo", "repo_path": str(repo)}])
    selections = tmp_path / "chat-projects.json"
    sp = SessionProjects(hub, lambda: str(selections))
    assert await sp.resolve("s1", str(repo)) == "del-repo"
    write_selection(str(selections), "s1", ["elegido"])
    assert await sp.resolve("s1", str(repo)) == "elegido"
    write_selection(str(selections), "s1", ["uno", "otro"])  # several: the workspace decides
    assert await sp.resolve("s1", str(repo)) == "del-repo"
    assert hub.calls == 1  # the hub's list is cached


@pytest.mark.anyio
async def test_without_hub_there_is_no_project(tmp_path: Path) -> None:
    sp = SessionProjects(FakeHub(None, fail=True), lambda: str(tmp_path / "sel.json"))
    assert await sp.resolve("s1", str(tmp_path)) == ""


@pytest.mark.anyio
async def test_a_turn_tells_the_router_its_project_and_not_a_cloud_api(tmp_path: Path, monkeypatch) -> None:
    h, ws, _ = harness_with_engine(tmp_path, monkeypatch, (True, json.dumps(PACKAGE)))
    seen: list[dict[str, Any]] = []
    monkeypatch.setattr(httpx, "AsyncClient", scripted_client(["hola"], seen))

    async def resolver(session_id: str, workspace: str) -> str:
        assert workspace == str(ws)
        return "vc-platform"

    h.project_resolver = resolver
    sess = h.sessions.create_session("normal", str(ws))
    [ev async for ev in h.run_turn(sess.id, "hola", ROUTER)]
    assert seen[-1]["headers"].get(PROJECT_HEADER) == "vc-platform"
    [ev async for ev in h.run_turn(sess.id, "hola", CLOUD)]
    assert PROJECT_HEADER not in seen[-1]["headers"]


@pytest.mark.anyio
async def test_a_slow_or_broken_resolver_never_blocks_a_turn(tmp_path: Path, monkeypatch) -> None:
    h, ws, _ = harness_with_engine(tmp_path, monkeypatch, (True, json.dumps(PACKAGE)))

    async def broken(session_id: str, workspace: str) -> str:
        raise RuntimeError("hub roto")

    h.project_resolver = broken
    assert await h.session_project("s", str(ws)) == ""

    async def slow(session_id: str, workspace: str) -> str:
        await asyncio.sleep(10)
        return "tarde"

    h.project_resolver = slow
    monkeypatch.setattr(asyncio, "wait_for", _fast_wait_for(asyncio.wait_for))
    assert await h.session_project("s", str(ws)) == ""


def _fast_wait_for(real):
    async def wait_for(aw, timeout):
        return await real(aw, 0.05)

    return wait_for
