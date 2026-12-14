"""Moves that never replace a file, and model text that adds nothing to the vault's links, tags or properties."""
import os

import pytest

from gardener import applier
from gardener.applier import apply_move
from gardener.models import Proposal
from gardener.propagate import safe_addendum


def move(tmp_path) -> Proposal:
    (tmp_path / "Note.md").write_text("mine")
    (tmp_path / "Folder").mkdir()
    return Proposal(id="move:Note.md", action="move", target="Note.md", payload={"to": "Folder/Note.md"}, confidence=1.0, reason="")


def test_a_file_that_appears_as_a_note_is_moved_is_not_replaced(tmp_path, monkeypatch):
    p = move(tmp_path)
    real = applier._notes

    def someone_writes_it_first(root, ignore):   # after the destination was checked, before the move
        found = real(root, ignore)
        (tmp_path / "Folder/Note.md").write_text("theirs")
        return found
    monkeypatch.setattr(applier, "_notes", someone_writes_it_first)
    assert apply_move(str(tmp_path), p) == "skipped:destination_exists"
    assert (tmp_path / "Note.md").read_text() == "mine" and (tmp_path / "Folder/Note.md").read_text() == "theirs"


def test_a_move_stopped_half_way_is_finished_and_leaves_one_note(tmp_path):
    p = move(tmp_path)
    os.link(tmp_path / "Note.md", tmp_path / "Folder/Note.md")
    assert apply_move(str(tmp_path), p) == "already_applied"
    assert not (tmp_path / "Note.md").exists() and (tmp_path / "Folder/Note.md").read_text() == "mine"


def test_a_move_on_a_file_system_without_hard_links(tmp_path, monkeypatch):
    p = move(tmp_path)

    def refuses(*a):
        raise PermissionError("no hard links here")
    monkeypatch.setattr(os, "link", refuses)
    assert apply_move(str(tmp_path), p) == "applied" and (tmp_path / "Folder/Note.md").read_text() == "mine"


@pytest.mark.parametrize("said,written", [
    ("see [[Payroll]] and [[HR/Pay|the pay note]]", "see Payroll and the pay note"),
    ("[[[[x]]", "[x"),
    ("#urgent (#a/b) \\\\#c and #2026q1", "\\#urgent (\\#a/b) \\#c and \\#2026q1"),
    ("item #42, C# and A#B stay", "item #42, C# and A#B stay"),
    ("status:: done, a:::b", "status: : done, a: : :b"),
])
def test_an_addendum_adds_no_link_tag_or_property(said, written):
    assert safe_addendum(said) == written and safe_addendum(written) == written
