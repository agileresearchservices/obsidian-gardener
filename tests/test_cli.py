import importlib, json, os
import pytest
from gardener import cli, paths


@pytest.fixture
def home(tmp_path, monkeypatch):
    monkeypatch.setenv("GARDENER_HOME", str(tmp_path / "gh"))
    monkeypatch.delenv("GARDENER_VAULT", raising=False)
    importlib.reload(paths)
    yield tmp_path / "gh"
    monkeypatch.undo()
    importlib.reload(paths)


def _vault(tmp_path):
    v = tmp_path / "vault"
    (v / "Projects").mkdir(parents=True); (v / "Taxes").mkdir(); (v / ".obsidian").mkdir()
    (v / "Projects/a.md").write_text("hello\n")
    return v


def _snapshot(v):
    return {str(p.relative_to(v)): p.read_bytes() for p in v.rglob("*") if p.is_file()}


def test_init_writes_config_and_leaves_the_vault_untouched(tmp_path, home, capsys):
    v = _vault(tmp_path)
    before = _snapshot(v)
    assert cli.main(["init", "--vault", str(v), "--private", "Taxes"]) == 0
    conf = json.loads((home / "config.json").read_text())
    assert conf == {"vault": str(v.resolve()), "no_llm_folders": ["Taxes"]}
    assert _snapshot(v) == before
    assert "Folder Rules.md" in capsys.readouterr().out


def test_init_keeps_existing_settings_and_merges_private_folders(tmp_path, home):
    v = _vault(tmp_path)
    home.mkdir(); (home / "config.json").write_text(json.dumps({"slack_channel": "C1", "no_llm_folders": ["Medical"]}))
    cli.main(["init", "--vault", str(v), "--private", "Taxes"])
    conf = json.loads((home / "config.json").read_text())
    assert conf["slack_channel"] == "C1" and conf["no_llm_folders"] == ["Medical", "Taxes"]


def test_create_rules_is_the_only_vault_write_and_lists_folders(tmp_path, home):
    v = _vault(tmp_path)
    cli.main(["init", "--vault", str(v), "--create-rules"])
    text = (v / "Folder Rules.md").read_text()
    assert "- Projects" in text and "- Taxes" in text and ".obsidian" not in text
    (v / "Folder Rules.md").write_text("mine\n")
    cli.main(["init", "--vault", str(v), "--create-rules"])
    assert (v / "Folder Rules.md").read_text() == "mine\n"                      # never overwritten


def test_init_rejects_a_missing_vault(tmp_path, home, capsys):
    assert cli.main(["init", "--vault", str(tmp_path / "nope")]) == 1 and not (home / "config.json").exists()


def test_help_and_unknown_command(capsys):
    assert cli.main([]) == 0 and "gardener init" in capsys.readouterr().out
    assert cli.main(["bogus"]) == 2


def test_the_vault_is_remembered_after_init(tmp_path, home):
    v = _vault(tmp_path)
    cli.main(["init", "--vault", str(v)])
    assert paths.vault_default() == str(v.resolve())
