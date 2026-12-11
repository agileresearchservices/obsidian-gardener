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


def test_status_lines_are_counts_only_and_readable():
    from types import SimpleNamespace as NS
    from datetime import datetime, timezone
    from gardener.models import Proposal
    p = lambda a: Proposal(f"{a}:x", a, "Secret Note.md", "r", {}, 0.9)
    assert cli.waiting_line({}) == "nothing waiting for you"
    line = cli.waiting_line({"w1": [p("add_tag"), p("add_tag")], "w2": [p("move")]})
    assert line == "3 waiting: 2 add_tag, 1 move" and "Secret" not in line
    assert cli.schedules_line({}) == "none installed (`gardener schedule install`)"
    assert cli.schedules_line({"gardener-links": False, "gardener-tags": True}) == "on: links; paused: tags"
    assert cli.last_run_line(None, 0).startswith("no planning run yet")
    wf = NS(id="gardener-tags-ab12-approve", start_time=datetime.fromtimestamp(1000, timezone.utc), status=NS(name="COMPLETED"))
    assert cli.last_run_line(wf, 1000 + 7200) == "gardener-tags-ab12 2h ago (completed)"
    assert cli._ago(30) == "30s ago" and cli._ago(600) == "10m ago" and cli._ago(86400 * 3) == "3d ago"


def test_the_quickstart_in_the_readme_matches_the_one_the_commands_print():
    from pathlib import Path
    readme = (Path(__file__).parent.parent / "README.md").read_text()
    for line in cli.QUICKSTART.splitlines()[1:]:
        assert line.strip() in readme, f"README is missing the quickstart line: {line.strip()}"


def test_init_can_install_the_paused_schedules(tmp_path, home, monkeypatch, capsys):
    v = _vault(tmp_path)
    calls = []
    from gardener import schedule
    async def fake_install(vault, home_dir, rules_note="Folder Rules.md"): calls.append(vault)
    monkeypatch.setattr(schedule, "install", fake_install)
    cli.main(["init", "--vault", str(v), "--schedules"])
    out = capsys.readouterr().out
    assert calls == [str(v.resolve())] and "all paused" in out and "gardener approve list" in out
