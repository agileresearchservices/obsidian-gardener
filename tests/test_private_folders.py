"""Regressions from the pre-release security review: a private folder that fails to match, or a path that goes round it, protects nothing."""
import json, unicodedata
from pathlib import Path
import pytest
from gardener import cli, paths, preflight
from gardener.applier import apply_add_link, apply_move
from gardener.models import DriftConfig, Proposal
from gardener.planner import parse_rules, plan_reorg
from gardener.privacy import find_entry, is_private
from gardener.settings import load_settings
from gardener.vault import scan_vault

NFC, NFD = unicodedata.normalize("NFC", "Médical"), unicodedata.normalize("NFD", "Médical")


def write(root, rel, text="x\n"):
    (root / rel).parent.mkdir(parents=True, exist_ok=True)
    (root / rel).write_text(text)


@pytest.mark.parametrize("entry", ["Taxes", "taxes", "./Taxes", "Taxes ", "/Taxes/", " Taxes/", ".\\Taxes"])
def test_spellings_of_a_private_folder_all_protect_it(entry):
    assert is_private("Taxes/Return.md", DriftConfig(no_llm_folders=[entry]))
    assert not is_private("Taxes 2/Return.md", DriftConfig(no_llm_folders=[entry]))


@pytest.mark.parametrize("folder,entry", [(NFD, NFC), (NFC, NFD)])
def test_unicode_form_does_not_matter(folder, entry):
    assert is_private(f"{folder}/Scan.md", DriftConfig(no_llm_folders=[entry]))


def test_absolute_paths_in_config_are_made_relative_to_the_vault(tmp_path):
    vault, home = tmp_path / "v", tmp_path / "h"
    write(vault, "Personal/Taxes/Return.md"); home.mkdir()
    (home / "config.json").write_text(json.dumps({"vault": str(vault), "no_llm_folders": [str(vault / "Personal/Taxes")]}))
    assert load_settings(home)["no_llm_folders"] == ["Personal/Taxes"]
    assert find_entry(str(vault), "personal/taxes") == "Personal/Taxes" and find_entry(str(vault), "Medcal") is None


def test_init_refuses_a_folder_that_is_not_there_and_writes_nothing(tmp_path, monkeypatch, capsys):
    vault, home = tmp_path / "v", tmp_path / "h"
    write(vault, "Taxes/Return.md")
    monkeypatch.setattr(paths, "HOME", str(home))   # paths reads the variable at import, so patch the value itself
    assert cli.main(["init", "--vault", str(vault), "--private", "Taxse"]) == 1
    assert "no such folder" in capsys.readouterr().err and not (home / "config.json").exists()
    assert cli.main(["init", "--vault", str(vault), "--private", str(vault / "taxes")]) == 0
    assert json.loads((home / "config.json").read_text())["no_llm_folders"] == ["Taxes"]


def test_preflight_fails_on_a_private_folder_that_matches_nothing(tmp_path):
    write(tmp_path, "Taxes/Return.md")
    assert preflight.check_private(str(tmp_path), ["Taxes"]).level == preflight.OK
    assert preflight.check_private(str(tmp_path), ["Medical"]).level == preflight.FAIL


def test_a_symlink_to_a_private_note_is_neither_read_nor_written(tmp_path):
    write(tmp_path, "Taxes/Return.md", "SECRET\n"); (tmp_path / "Work").mkdir()
    (tmp_path / "Work/Copy.md").symlink_to(tmp_path / "Taxes/Return.md")
    (tmp_path / "Shortcut").symlink_to(tmp_path / "Taxes", target_is_directory=True)
    assert [n.path for n in scan_vault(str(tmp_path), [])] == ["Taxes/Return.md"]
    for target in ("Work/Copy.md", "Shortcut/Return.md"):
        assert apply_add_link(str(tmp_path), Proposal("link:x", "add_link", target, "r", {"link": "A"})) == "skipped:outside_vault"
    assert (tmp_path / "Work/Copy.md").is_symlink() and (tmp_path / "Taxes/Return.md").read_text() == "SECRET\n"


def test_proposals_cannot_leave_the_vault(tmp_path):
    vault = tmp_path / "v"
    write(vault, "inbox/n.md"); write(tmp_path, "outside.md")
    assert apply_move(str(vault), Proposal("move:inbox/n.md", "move", "inbox/n.md", "r", {"to": "../n.md"})) == "skipped:outside_vault"
    assert apply_add_link(str(vault), Proposal("link:x", "add_link", "../outside.md", "r", {"link": "A"})) == "skipped:outside_vault"
    assert (vault / "inbox/n.md").exists() and (tmp_path / "outside.md").read_text() == "x\n"
    assert parse_rules("## Folders\n- ..\n- .\n- People\n") == ["People"]


def test_a_note_a_private_note_links_to_by_path_is_not_moved(tmp_path):
    cfg = DriftConfig(no_llm_folders=["Taxes"])
    write(tmp_path, "inbox/Loose.md", "[[People/Ann]] [[People/Bob]]\n")
    write(tmp_path, "People/Ann.md"); write(tmp_path, "People/Bob.md")
    plan = lambda: [p.target for p in plan_reorg(scan_vault(str(tmp_path), []), cfg, ["People"])]
    assert plan() == ["inbox/Loose.md"]
    write(tmp_path, "Taxes/Return.md", "see [[inbox/Loose|that note]]\n")
    assert plan() == []


def test_tests_cannot_reach_the_real_gardener_home():
    assert paths.home() != Path.home() / ".gardener"


def test_links_never_touch_private_notes():
    from types import SimpleNamespace as NS
    from gardener.models import Note
    from gardener.planner import plan_links
    cfg = DriftConfig(no_llm_folders=["Private"])
    notes = [Note("A.md", "A", tags=["x"]), Note("B.md", "B", tags=["x"]), Note("Private/S.md", "S", tags=["x"])]

    class S:
        def related(self, n, limit=10):
            return [NS(target=t.title, score=0.9, signals={"tags": 1}) for t in notes if t.title != n.title]
    out = plan_links(notes, S(), cfg=cfg)
    assert {p.id for p in out} == {"link:A.md->B", "link:B.md->A"}          # no link from or to the private note
