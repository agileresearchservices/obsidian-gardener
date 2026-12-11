import importlib, json, sys
import pytest


@pytest.fixture(autouse=True)
def _restore_paths(monkeypatch):
    yield
    monkeypatch.undo()                       # the environment first, then reload so later tests see the real defaults
    import gardener.paths as p
    importlib.reload(p)


def _fresh(monkeypatch, home, vault_env=None):
    monkeypatch.setenv("GARDENER_HOME", str(home))
    monkeypatch.delenv("GARDENER_VAULT", raising=False)
    if vault_env:
        monkeypatch.setenv("GARDENER_VAULT", vault_env)
    import gardener.paths as p
    return importlib.reload(p)


def test_home_follows_the_environment(tmp_path, monkeypatch):
    p = _fresh(monkeypatch, tmp_path / "gh")
    assert p.home() == tmp_path / "gh" and p.STATE == f"{tmp_path / 'gh'}/state.db"


def test_vault_comes_from_env_then_config_then_nothing(tmp_path, monkeypatch):
    p = _fresh(monkeypatch, tmp_path)
    assert p.vault_default() is None
    (tmp_path / "config.json").write_text(json.dumps({"vault": "/v/config"}))
    assert p.vault_default() == "/v/config"
    assert _fresh(monkeypatch, tmp_path, "/v/env").vault_default() == "/v/env"


def test_a_command_without_a_known_vault_says_how_to_set_one(tmp_path, monkeypatch, capsys):
    p = _fresh(monkeypatch, tmp_path)
    import argparse
    ap = argparse.ArgumentParser()
    p.vault_arg(ap)
    with pytest.raises(SystemExit):
        ap.parse_args([])
    assert "--vault" in capsys.readouterr().err
    (tmp_path / "config.json").write_text(json.dumps({"vault": "/v/x"}))
    ap2 = argparse.ArgumentParser(); _fresh(monkeypatch, tmp_path).vault_arg(ap2)
    assert ap2.parse_args([]).vault == "/v/x"
