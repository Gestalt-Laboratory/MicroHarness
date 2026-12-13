from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from micro_harness.__main__ import build_standalone_app

LOCAL = "http://127.0.0.1:8787"


@pytest.fixture
def spa(tmp_path: Path):
    dist = tmp_path / "app" / "frontend" / "dist"
    (dist / "assets").mkdir(parents=True)
    (dist / "index.html").write_text("<html>index</html>", encoding="utf-8")
    (dist / "logo.png").write_bytes(b"png")
    secret = tmp_path / "secret.txt"
    secret.write_text("OUTSIDE-DIST", encoding="utf-8")
    app = build_standalone_app(agent_dir=tmp_path / "agent", workspace=tmp_path, frontend_dist=dist)
    with TestClient(app, base_url=LOCAL) as client:
        yield client, secret


def test_spa_serves_its_own_files(spa):
    client, _ = spa
    assert client.get("/logo.png").content == b"png"
    assert "index" in client.get("/sessions/abc").text


@pytest.mark.parametrize(
    "path",
    [
        "/%2e%2e/%2e%2e/%2e%2e/secret.txt",
        "/..%2f..%2f..%2fsecret.txt",
        "ABSOLUTE",
        "ABSOLUTE_ENCODED",
    ],
)
def test_spa_never_serves_files_outside_dist(spa, path: str):
    client, secret = spa
    if path == "ABSOLUTE":
        path = "//" + secret.as_posix().lstrip("/")
    elif path == "ABSOLUTE_ENCODED":
        path = "/" + secret.as_posix().replace("/", "%2f")
    r = client.get(LOCAL + path)
    assert "OUTSIDE-DIST" not in r.text
