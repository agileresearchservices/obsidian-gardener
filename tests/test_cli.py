import importlib, json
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
    assert cli.main(["init", "--vault", str(v)]) == 0
    conf = json.loads((home / "config.json").read_text())
    assert conf == {"vault": str(v.resolve())}
    assert _snapshot(v) == before
    assert "Folder Rules.md" in capsys.readouterr().out


def test_init_keeps_existing_settings(tmp_path, home):
    v = _vault(tmp_path)
    home.mkdir(); (home / "config.json").write_text(json.dumps({"sync_check": False, "claude": True}))
    cli.main(["init", "--vault", str(v)])
    conf = json.loads((home / "config.json").read_text())
    assert conf["sync_check"] is False and conf["claude"] is True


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


def test_status_lines_are_readable():
    from types import SimpleNamespace as NS
    from datetime import datetime, timezone
    assert cli.schedules_line({}) == "none installed (`gardener schedule install`)"
    assert cli.schedules_line({"gardener-links": False, "gardener-tags": True}) == "on: links; paused: tags"
    assert cli.last_run_line(None, 0).startswith("no planning run yet")
    wf = NS(id="gardener-tags-ab12", start_time=datetime.fromtimestamp(1000, timezone.utc), status=NS(name="COMPLETED"))
    assert cli.last_run_line(wf, 1000 + 7200) == "gardener-tags-ab12 2h ago (completed)"
    assert cli._ago(30) == "30s ago" and cli._ago(600) == "10m ago" and cli._ago(86400 * 3) == "3d ago"


async def test_status_shows_what_changed_and_what_went_wrong(tmp_path, monkeypatch, capsys):
    from temporalio.client import Client
    from gardener import preflight, schedule
    from gardener.decisions import DecisionStore
    from gardener.models import Proposal

    class Fake:
        def list_workflows(self, *a, **k):
            async def none():
                for x in ():
                    yield x
            return none()

    async def connect(*a, **k): return Fake()
    async def workers(*a, **k): return [preflight.Check("worker:gardener-slow", preflight.OK, "")]
    async def states(client): return {"gardener-tags": False}
    monkeypatch.setattr(Client, "connect", connect)
    monkeypatch.setattr(preflight, "check_temporal", workers)
    monkeypatch.setattr(schedule, "schedule_states", states)
    monkeypatch.setattr(paths, "STATE", str(tmp_path / "state.db"))
    assert await cli.status([]) == 0
    assert "Problems" not in capsys.readouterr().out
    st = DecisionStore(str(tmp_path / "state.db"))
    p = Proposal("tag:a.md#x", "add_tag", "a.md", "r", {"tag": "x"}, 0.9, status="applied")
    st.record([p]); st.add_event("applying stopped: conflict copies after batch 1"); st.close()
    assert await cli.status([]) == 0
    out = capsys.readouterr().out
    assert "applied 1 (1 add_tag)" in out and "Problems:   1" in out and "applying stopped" in out and "Waiting" not in out


async def test_status_stops_reporting_missing_embeddings_once_they_are_there(tmp_path, monkeypatch, capsys):
    import sqlite3
    from temporalio.client import Client
    from gardener import preflight, schedule
    from gardener.decisions import DecisionStore

    class Fake:
        def list_workflows(self, *a, **k):
            async def none():
                for x in ():
                    yield x
            return none()

    async def connect(*a, **k): return Fake()
    async def workers(*a, **k): return [preflight.Check("worker:gardener-slow", preflight.OK, "")]
    async def states(client): return {"gardener-tags": False}
    monkeypatch.setattr(Client, "connect", connect)
    monkeypatch.setattr(preflight, "check_temporal", workers)
    monkeypatch.setattr(schedule, "schedule_states", states)
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setattr(paths, "STATE", "~/state.db")   # as in real use: the tilde is not expanded until a file is opened
    st = DecisionStore("~/state.db")
    st.add_event("1 note(s) were indexed without embeddings. Is Ollama running?"); st.add_event("applying stopped: conflict copies"); st.close()
    idx = sqlite3.connect(tmp_path / "index.db")
    idx.execute("create table notes(path text primary key, title text, hash text)")
    idx.execute("insert into notes values ('a.md','a','')")   # still waiting for its embedding
    idx.commit()
    assert await cli.status([]) == 0
    out = capsys.readouterr().out
    assert "Problems:   2" in out and "indexed without embeddings" in out
    idx.execute("update notes set hash='abc'"); idx.commit(); idx.close()   # the next run embedded it
    assert await cli.status([]) == 0
    out = capsys.readouterr().out
    assert "Problems:   1" in out and "indexed without embeddings" not in out and "applying stopped" in out


def test_the_quickstart_in_the_readme_matches_the_one_the_commands_print():
    from pathlib import Path
    readme = (Path(__file__).parent.parent / "README.md").read_text()
    for line in cli.QUICKSTART.splitlines()[1:]:
        assert line.strip() in readme, f"README is missing the quickstart line: {line.strip()}"


def test_init_can_install_the_schedules(tmp_path, home, monkeypatch, capsys):
    v = _vault(tmp_path)
    calls = []
    from gardener import schedule
    async def fake_install(vault, home_dir, rules_note="Folder Rules.md"): calls.append(vault)
    monkeypatch.setattr(schedule, "install", fake_install)
    cli.main(["init", "--vault", str(v), "--schedules"])
    out = capsys.readouterr().out
    assert calls == [str(v.resolve())] and "schedules installed" in out and "gardener setup" in out
