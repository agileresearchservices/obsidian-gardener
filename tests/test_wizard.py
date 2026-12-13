"""Guided setup and uninstall. Everything that would touch the machine (services, installs, sign-ins, Temporal) is faked."""
import builtins, json, sqlite3
from pathlib import Path

import pytest

from gardener import paths, plugins, preflight, service, wizard


@pytest.fixture
def machine(tmp_path, monkeypatch):
    """A made-up computer: an empty home and vault, and a record of what setup would have done."""
    home, vault = tmp_path / ".gardener", tmp_path / "Vault"
    for folder in ("Notes", "Taxes"):
        (vault / folder).mkdir(parents=True)
    done: list = []
    monkeypatch.setattr(paths, "HOME", str(home))
    monkeypatch.setattr(Path, "home", classmethod(lambda cls: tmp_path))
    monkeypatch.setattr(wizard.sys, "platform", "darwin")
    monkeypatch.setattr(wizard.sys.stdin, "isatty", lambda: True, raising=False)
    monkeypatch.setattr(wizard, "_run", lambda cmd, quiet=False: done.append(cmd) or True)
    monkeypatch.setattr(wizard, "_listening", lambda port: False)
    monkeypatch.setattr(wizard, "_wait", lambda port, seconds=30: True)
    monkeypatch.setattr(wizard.time, "sleep", lambda s: None)
    monkeypatch.setattr(wizard.shutil, "which", lambda name: f"/bin/{name}")
    monkeypatch.setattr(service, "managed", lambda: [])
    monkeypatch.setattr(service, "install", lambda names, *a, **k: done.append(["install", *names]) or 0)
    monkeypatch.setattr(service, "uninstall", lambda names: done.append(["uninstall", *names]) or 0)
    monkeypatch.setattr(preflight, "check_anthropic", lambda model: preflight.Check("anthropic", preflight.FAIL, "no sign-in"))
    monkeypatch.setattr(preflight, "check_ollama", lambda url, model: preflight.Check("ollama", preflight.FAIL, "missing"))
    monkeypatch.setattr(plugins, "configured", lambda home=None: [])
    monkeypatch.setattr("gardener.cli.doctor", lambda argv: 0)
    return type("Machine", (), {"home": home, "vault": vault, "done": done})


def answers(monkeypatch, *replies):
    queue = list(replies)
    monkeypatch.setattr(builtins, "input", lambda prompt="": queue.pop(0))
    return queue


def config(machine) -> dict:
    return json.loads((machine.home / "config.json").read_text())


def test_the_shortest_path_needs_only_the_vault_and_installs_the_required_parts(machine, monkeypatch):
    # vault, private: Taxes, no optional parts, apply automatically, default jobs
    answers(monkeypatch, str(machine.vault), "2", "n", "", "")
    assert wizard.setup([]) == 0
    assert config(machine) == {"vault": str(machine.vault.resolve()), "no_llm_folders": ["Taxes"]}
    assert ["ollama", "pull", "nomic-embed-text"] in machine.done
    assert ["install", "ollama"] in machine.done and ["install", "temporal", "worker"] in machine.done
    assert not any("login" in c or "inject" in c for c in machine.done)


def test_setup_stops_without_the_search_model(machine, monkeypatch, capsys):
    monkeypatch.setattr(wizard.shutil, "which", lambda name: None)
    answers(monkeypatch, str(machine.vault), "")
    assert wizard.setup([]) == 1
    assert "install Ollama" in capsys.readouterr().err
    assert not any(c[0] == "install" for c in machine.done)


def test_a_vault_obsidian_knows_is_offered_so_enter_is_enough(machine, monkeypatch):
    folder = machine.vault.parent / "Library/Application Support/obsidian"
    folder.mkdir(parents=True)
    (folder / "obsidian.json").write_text(json.dumps({"vaults": {"a": {"path": str(machine.vault)}}}))
    answers(monkeypatch, "")
    assert wizard._vault(wizard.Ask()) == machine.vault.resolve()


def test_without_a_terminal_it_does_nothing(machine, monkeypatch):
    monkeypatch.setattr(wizard.sys.stdin, "isatty", lambda: False, raising=False)
    assert wizard.setup([]) == 2 and wizard.uninstall([]) == 2 and not machine.done


def test_a_pasted_key_is_saved_for_the_owner_only(machine, monkeypatch):
    replies = iter([preflight.FAIL, preflight.OK])
    monkeypatch.setattr(preflight, "check_anthropic", lambda model: preflight.Check("anthropic", next(replies), ""))
    monkeypatch.setattr(wizard.getpass, "getpass", lambda prompt: "test-key")
    answers(monkeypatch, "2")
    assert wizard._claude(wizard.Ask()) is True
    f = machine.home / "anthropic_api_key"
    assert f.read_text() == "test-key\n" and f.stat().st_mode & 0o777 == 0o600


def installed_home(machine) -> Path:
    machine.home.mkdir()
    (machine.home / "config.json").write_text(json.dumps({"vault": str(machine.vault)}))
    (machine.home / "anthropic_api_key").write_text("test-key")
    db = sqlite3.connect(machine.home / "state.db")
    db.execute("create table imports(source, source_id, path, ts)")
    db.execute("insert into imports values ('s', '1', 'Notes/meeting.md', 0)")
    db.commit()
    db.close()
    note = machine.vault / "Notes" / "meeting.md"
    note.write_text("met")
    return note


def test_uninstall_by_enter_backs_up_data_drops_sign_ins_and_keeps_notes(machine, monkeypatch):
    note = installed_home(machine)
    answers(monkeypatch, "", "", "")   # remove, keep a backup, leave notes (the program is not from pipx here)
    assert wizard.uninstall([]) == 0
    backup = next((machine.home.parent / "gardener-backups").iterdir())
    assert not machine.home.exists() and note.exists()
    assert (backup / "gardener-home" / "config.json").exists()
    assert not (backup / "gardener-home" / "anthropic_api_key").exists()


def test_uninstall_can_move_imported_notes_and_delete_the_data(machine, monkeypatch):
    note = installed_home(machine)
    answers(monkeypatch, "y", "n", "delete", "y")
    assert wizard.uninstall([]) == 0
    assert not machine.home.exists() and not note.exists() and machine.vault.is_dir()
    assert next((machine.home.parent / "gardener-backups").iterdir()).joinpath("notes", "Notes", "meeting.md").exists()


@pytest.mark.parametrize("replies", [["n"], ["y", "n", "no"]])
def test_uninstall_changes_nothing_without_confirming(machine, monkeypatch, replies):
    note = installed_home(machine)
    answers(monkeypatch, *replies)
    assert wizard.uninstall([]) == 1
    assert machine.home.exists() and note.exists() and not machine.done
