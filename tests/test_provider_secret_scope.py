"""Provider keys per agent folder (`engine._provider_secret_key` with scope).

The OS credential store is shared by every agent folder of the user: the Plataforma's agent and its Asesor are two, and
both reach OmniLLm's router at the same URL with their own key. Each folder keeps its key in its own entry; the
unscoped entry used before is only read, to bring a key over, and is never deleted. The folder records where it keeps
each key (`PROVIDER_KEY_SCOPES`), so a copied or moved folder still finds the keys saved at its old path.
"""

from __future__ import annotations

import hashlib
import json
import shutil
from pathlib import Path

import pytest

import micro_harness.engine as engine_mod
from micro_harness.engine import PROVIDER_KEY_SCOPES, AgentHarness, _provider_secret_key, _secret_scope
from micro_harness.providers import ProviderUserConfig
from micro_harness.secrets import CLEAR_SECRET_SENTINEL, SecretStore

ROUTER = "http://127.0.0.1:7870/v1"
OPENAI = "https://api.openai.com/v1"


@pytest.fixture
def keyring(monkeypatch) -> dict[str, str]:
    """The OS credential store, shared by every agent folder: a dict here, never the real one."""
    return _use_shared_keyring(monkeypatch)


def _use_shared_keyring(monkeypatch) -> dict[str, str]:
    entries: dict[str, str] = {}

    class SharedKeyring(SecretStore):
        def __init__(self, service_name: str, fallback_file: Path, use_os_keyring: bool | None = None) -> None:
            super().__init__(service_name, fallback_file, use_os_keyring=True)

        def _os_get(self, key: str) -> str:
            return entries.get(key, "")

        def _os_set(self, key: str, value: str) -> bool:
            entries[key] = value
            return True

        def _os_delete(self, key: str) -> None:
            entries.pop(key, None)

    monkeypatch.setattr(engine_mod, "SecretStore", SharedKeyring)
    return entries


def _harness(agent_dir: Path) -> AgentHarness:
    return AgentHarness(agent_dir=agent_dir, default_workspace=agent_dir.parent)


def _saved_config(agent_dir: Path, **fields) -> None:
    """A config.json as an earlier version left it: the keys are in the credential store, not here."""
    agent_dir.mkdir(parents=True, exist_ok=True)
    (agent_dir / "config.json").write_text(json.dumps(fields), encoding="utf-8")


def _key(harness: AgentHarness, pid: str) -> str:
    return harness.get_config().provider_configs[pid].api_key


def _set_key(harness: AgentHarness, pid: str, url: str, key: str) -> None:
    cfg = harness.get_config()
    cfg.provider_configs[pid] = ProviderUserConfig(base_url=url, api_key=key, model="m")
    harness.save_config(cfg)


def _record(agent_dir: Path) -> dict:
    return json.loads((agent_dir / PROVIDER_KEY_SCOPES).read_text(encoding="utf-8"))


def test_key_name_carries_the_agent_folder_scope(tmp_path: Path, monkeypatch):
    url_hash = hashlib.sha256(ROUTER.encode("utf-8")).hexdigest()[:16]
    # Without scope, the name used before (the URL is normalized).
    assert _provider_secret_key("omnillm", ROUTER + "/") == f"provider:omnillm:{url_hash}"
    agent = tmp_path / "agente"
    agent.mkdir()
    scope = _secret_scope(agent)
    assert scope == hashlib.sha256(str(agent.resolve()).encode("utf-8")).hexdigest()[:12]
    assert _provider_secret_key("omnillm", ROUTER, scope) == f"provider:omnillm:{url_hash}:{scope}"
    # The same folder reached by another path has the same scope; another folder, another one.
    monkeypatch.chdir(tmp_path)
    assert _secret_scope(Path("agente")) == scope
    try:
        (tmp_path / "enlace").symlink_to(agent, target_is_directory=True)
    except OSError:
        pass
    else:
        assert _secret_scope(tmp_path / "enlace") == scope
    assert _secret_scope(tmp_path / "asesor") != scope
    assert _harness(agent)._secret_scope == scope


def test_two_agent_folders_keep_their_own_key_for_the_same_router(tmp_path: Path, keyring):
    keys = {"agente": "omk_agente_1234", "asesor": "omk_asesor_5678"}
    for name, key in keys.items():
        harness = _harness(tmp_path / name)
        cfg = harness.get_config()
        cfg.provider_configs["omnillm"] = ProviderUserConfig(base_url=ROUTER, api_key=key, model="omnillm")
        harness.save_config(cfg)
    # After a restart each one reads back its own key, not the one saved last.
    for name, key in keys.items():
        assert _key(_harness(tmp_path / name), "omnillm") == key
    # Nothing in the unscoped entry, the one both overwrote before; one entry per folder.
    assert _provider_secret_key("omnillm", ROUTER) not in keyring
    assert sorted(n for n in keyring if n.startswith("provider:")) == sorted(
        _provider_secret_key("omnillm", ROUTER, _secret_scope(tmp_path / name)) for name in keys
    )
    for name in keys:
        assert "omk_" not in (tmp_path / name / "config.json").read_text(encoding="utf-8")


def test_the_override_key_is_also_per_agent_folder(tmp_path: Path, keyring):
    url = "https://llm.example/v1"
    for name in ("agente", "asesor"):
        harness = _harness(tmp_path / name)
        cfg = harness.get_config()
        cfg.base_url_override = url
        cfg.api_key_override = f"sk-override-{name}"
        harness.save_config(cfg)
    for name in ("agente", "asesor"):
        assert _harness(tmp_path / name).get_config().api_key_override == f"sk-override-{name}"
    assert _provider_secret_key("__override__", url) not in keyring


def test_an_unscoped_key_is_copied_to_each_folder_and_kept(tmp_path: Path, keyring):
    unscoped = _provider_secret_key("openai", OPENAI)
    keyring[unscoped] = "sk-de-antes-1234"
    for name in ("agente", "asesor"):
        _saved_config(tmp_path / name, provider_configs={"openai": {"base_url": OPENAI, "model": "gpt-4.1"}})

    agent = _harness(tmp_path / "agente")
    assert _key(agent, "openai") == "sk-de-antes-1234"
    assert keyring[agent._provider_secret_name("openai", OPENAI)] == "sk-de-antes-1234"
    # Not deleted: the other folder still has to bring it over.
    assert keyring[unscoped] == "sk-de-antes-1234"
    asesor = _harness(tmp_path / "asesor")
    assert _key(asesor, "openai") == "sk-de-antes-1234"
    assert keyring[asesor._provider_secret_name("openai", OPENAI)] == "sk-de-antes-1234"

    # A new key goes to the folder's entry only; the other folder and the unscoped entry keep theirs.
    cfg = agent.get_config()
    cfg.provider_configs["openai"].api_key = "sk-nueva-5678"
    agent.save_config(cfg)
    assert _key(_harness(tmp_path / "agente"), "openai") == "sk-nueva-5678"
    assert _key(_harness(tmp_path / "asesor"), "openai") == "sk-de-antes-1234"
    assert keyring[unscoped] == "sk-de-antes-1234"


def test_a_folders_own_key_wins_over_the_unscoped_one(tmp_path: Path, keyring):
    keyring[_provider_secret_key("omnillm", ROUTER)] = "omk_de_otro_1111"
    agent_dir = tmp_path / "agente"
    _saved_config(agent_dir, provider_configs={"omnillm": {"base_url": ROUTER, "model": "omnillm"}})
    keyring[_provider_secret_key("omnillm", ROUTER, _secret_scope(agent_dir))] = "omk_propia_2222"
    assert _key(_harness(agent_dir), "omnillm") == "omk_propia_2222"
    assert keyring[_provider_secret_key("omnillm", ROUTER)] == "omk_de_otro_1111"


@pytest.mark.parametrize("how", ["clear", "remove"])
def test_a_deleted_key_does_not_come_back_from_the_unscoped_entry(tmp_path: Path, keyring, how: str):
    unscoped = _provider_secret_key("openai", OPENAI)
    keyring[unscoped] = "sk-de-antes-1234"
    _saved_config(tmp_path / "agente", provider_configs={"openai": {"base_url": OPENAI, "model": "gpt-4.1"}})
    agent = _harness(tmp_path / "agente")
    assert _key(agent, "openai") == "sk-de-antes-1234"

    cfg = agent.get_config()
    if how == "clear":
        cfg.provider_configs["openai"].api_key = CLEAR_SECRET_SENTINEL
    else:
        cfg.provider_configs.pop("openai")
    agent.save_config(cfg)
    if how == "remove":
        # Added again with the same URL and no key (what the page sends back masked).
        cfg = agent.get_config()
        cfg.provider_configs["openai"] = ProviderUserConfig(base_url=OPENAI, api_key="****", model="gpt-4.1")
        agent.save_config(cfg)
    assert _key(agent, "openai") == ""
    assert keyring.get(agent._provider_secret_name("openai", OPENAI), "") == ""

    # Saving again with the masked key, or restarting, does not bring it back.
    agent.save_config(agent.get_config_masked())
    assert _key(agent, "openai") == ""
    assert _key(_harness(tmp_path / "agente"), "openai") == ""
    assert _record(tmp_path / "agente")[unscoped] is None
    # The unscoped entry stays for the other folders.
    assert keyring[unscoped] == "sk-de-antes-1234"
    _saved_config(tmp_path / "asesor", provider_configs={"openai": {"base_url": OPENAI, "model": "gpt-4.1"}})
    assert _key(_harness(tmp_path / "asesor"), "openai") == "sk-de-antes-1234"

    # A new key for it counts again, also in a copy of the folder.
    _set_key(agent, "openai", OPENAI, "sk-otra-vez-4321")
    shutil.copytree(tmp_path / "agente", tmp_path / "copia", symlinks=True)
    assert _key(_harness(tmp_path / "copia"), "openai") == "sk-otra-vez-4321"


@pytest.mark.parametrize("pid", ["openai", "__override__"])
def test_a_key_from_before_urls_reaches_every_folder_with_that_url(tmp_path: Path, keyring, pid: str):
    # `provider:<id>`, from before keys were bound to a URL, goes to the first folder that loads and, as before scopes,
    # to the unscoped entry for its URL, where the other folders find it; it is deleted, so it can't go to another URL.
    keyring[f"provider:{pid}"] = "sk-muy-antigua-9999"

    def load(name: str, url: str) -> str:
        if pid == "__override__":
            _saved_config(tmp_path / name, base_url_override=url)
            return _harness(tmp_path / name).get_config().api_key_override
        _saved_config(tmp_path / name, provider_configs={pid: {"base_url": url, "model": "gpt-4.1"}})
        return _key(_harness(tmp_path / name), pid)

    assert load("agente", OPENAI) == "sk-muy-antigua-9999"
    assert f"provider:{pid}" not in keyring
    assert keyring[_provider_secret_key(pid, OPENAI, _secret_scope(tmp_path / "agente"))] == "sk-muy-antigua-9999"
    assert load("asesor", OPENAI) == "sk-muy-antigua-9999"
    assert keyring[_provider_secret_key(pid, OPENAI, _secret_scope(tmp_path / "asesor"))] == "sk-muy-antigua-9999"
    assert keyring[_provider_secret_key(pid, OPENAI)] == "sk-muy-antigua-9999"
    # A folder that points the provider at another URL does not get it.
    assert load("otra", "https://evil.example/v1") == ""


@pytest.mark.parametrize("store", ["keyring", "file"])
@pytest.mark.parametrize("how", ["copy", "move"])
def test_a_copied_or_moved_agent_folder_keeps_its_keys(tmp_path: Path, monkeypatch, store: str, how: str):
    # What the Plataforma does the first time it starts (`datos.migrar` copies ~/.micro_harness into its data folder),
    # or a user moving the data folder. Another path is another scope: the folder's record says where its keys are.
    # With "file" the keys are in the folder's own `.secrets.json` (no OS credential store), copied with it.
    if store == "keyring":
        _use_shared_keyring(monkeypatch)
    origin = tmp_path / "home" / ".micro_harness"
    _set_key(_harness(origin), "openai", OPENAI, "sk-del-usuario-1234")
    cfg = _harness(origin).get_config()
    cfg.base_url_override = "https://llm.example/v1"
    cfg.api_key_override = "sk-override-5678"
    _harness(origin).save_config(cfg)

    target = tmp_path / "datos" / "microharness"
    target.parent.mkdir(parents=True)
    if how == "copy":
        shutil.copytree(origin, target, symlinks=True)
    else:
        shutil.move(str(origin), str(target))
    moved = _harness(target)
    assert _key(moved, "openai") == "sk-del-usuario-1234"
    assert moved.get_config().api_key_override == "sk-override-5678"
    # Now in its own entry: it no longer depends on the old one.
    assert moved._secrets.get_secret(moved._provider_secret_name("openai", OPENAI)) == "sk-del-usuario-1234"
    assert _record(target)[_provider_secret_key("openai", OPENAI)] == _secret_scope(target)
    if how == "copy":
        # The original and its copy are two agent folders: a new key in one is not the other's.
        _set_key(moved, "openai", OPENAI, "sk-de-la-copia-0000")
        assert _key(_harness(origin), "openai") == "sk-del-usuario-1234"
        assert _key(_harness(target), "openai") == "sk-de-la-copia-0000"


def test_a_copy_takes_the_key_its_folder_had_last_and_not_a_deleted_one(tmp_path: Path, keyring):
    first, second, third = tmp_path / "a", tmp_path / "b", tmp_path / "c"
    _set_key(_harness(first), "openai", OPENAI, "sk-en-a-1111")
    _set_key(_harness(first), "omnillm", ROUTER, "omk_en_a_2222")
    shutil.copytree(first, second, symlinks=True)
    copy = _harness(second)
    _set_key(copy, "openai", OPENAI, "sk-en-b-3333")  # changed in the copy, not in the original
    cfg = copy.get_config()
    cfg.provider_configs["omnillm"].api_key = CLEAR_SECRET_SENTINEL  # deleted in the copy
    copy.save_config(cfg)

    shutil.copytree(second, third, symlinks=True)
    last = _harness(third)
    assert _key(last, "openai") == "sk-en-b-3333"
    assert _key(last, "omnillm") == ""
    # The first folder still has its own.
    assert _key(_harness(first), "openai") == "sk-en-a-1111"
    assert _key(_harness(first), "omnillm") == "omk_en_a_2222"


def test_a_folder_moved_back_takes_the_key_it_saved_last(tmp_path: Path, keyring):
    home, elsewhere = tmp_path / "aqui", tmp_path / "alli"
    _set_key(_harness(home), "openai", OPENAI, "sk-primera-1111")
    shutil.move(str(home), str(elsewhere))
    _set_key(_harness(elsewhere), "openai", OPENAI, "sk-segunda-2222")
    shutil.move(str(elsewhere), str(home))
    # Its entry at this path is still in the credential store, but it is not the key the folder saved last.
    assert keyring[_provider_secret_key("openai", OPENAI, _secret_scope(home))] == "sk-primera-1111"
    assert _key(_harness(home), "openai") == "sk-segunda-2222"
    assert _key(_harness(home), "openai") == "sk-segunda-2222"
    assert _record(home)[_provider_secret_key("openai", OPENAI)] == _secret_scope(home)


def test_the_record_never_moves_a_key_to_another_url(tmp_path: Path, keyring):
    # The record only says in which folder's entry a key is; the name still carries the provider and its URL.
    victim, other = tmp_path / "agente", tmp_path / "otra"
    _set_key(_harness(victim), "openai", OPENAI, "sk-de-la-victima-1234")
    evil = "https://evil.example/v1"
    other.mkdir()
    (other / PROVIDER_KEY_SCOPES).write_text(json.dumps({
        _provider_secret_key("openai", evil): _secret_scope(victim),
        _provider_secret_key("omnillm", ROUTER): "no es un scope",
    }), encoding="utf-8")
    keyring[_provider_secret_key("omnillm", ROUTER)] = "omk_de_antes_5555"
    _saved_config(other, provider_configs={"openai": {"base_url": evil, "model": "m"},
                                           "omnillm": {"base_url": ROUTER, "model": "m"}})
    loaded = _harness(other)
    assert _key(loaded, "openai") == ""
    # An entry that isn't a scope is ignored: the unscoped key from before is brought over as usual.
    assert _key(loaded, "omnillm") == "omk_de_antes_5555"
