"""Snapshots see every note that can be edited, and undo never half-reverses."""
import subprocess

from gardener import undo
from gardener.applier import apply_move
from gardener.models import Proposal
from gardener.snapshot import snapshot


def vault(t):
    v = t / "vault"
    (v / "inbox").mkdir(parents=True); (v / "projects").mkdir()
    (v / "inbox/n1.md").write_text("n1\n")
    (v / "projects/p.md").write_text("p\n")
    (v / "ref.md").write_text("see [[inbox/n1]]\n")
    return v, str(t / "snapshots.git")


def moved(t, run="wf-1"):
    v, g = vault(t)
    snapshot(g, str(v), f"before batch 1 [{run}]")
    assert apply_move(str(v), Proposal("m", "move", "inbox/n1.md", "r", {"to": "projects/n1.md"})) == "applied"
    return v, g, snapshot(g, str(v), f"after batch 1 [{run}]")


def files(v):
    return sorted(str(p.relative_to(v)) for p in v.rglob("*.md"))


def git(g, *args):
    return subprocess.run(["git", "--git-dir", g, *args], check=True, capture_output=True, text=True).stdout.split("\n")


def test_undo_of_a_move_puts_note_and_links_back(tmp_path):
    v, g, sha = moved(tmp_path)
    assert undo.undo(str(v), g, sha, apply=True) == ["move back projects/n1.md -> inbox/n1.md", "restore ref.md"]
    assert files(v) == ["inbox/n1.md", "projects/p.md", "ref.md"] and (v / "ref.md").read_text() == "see [[inbox/n1]]\n"


def test_edited_moved_note_stays_put_and_so_do_the_links(tmp_path):
    v, g, sha = moved(tmp_path)
    (v / "projects/n1.md").write_text("edited after the move\n")
    lines = undo.undo(str(v), g, sha, apply=True)
    assert lines == ["skip move inbox/n1.md -> projects/n1.md: changed since the batch (left alone)"]
    assert files(v) == ["projects/n1.md", "projects/p.md", "ref.md"]          # no second copy at the old place
    assert (v / "ref.md").read_text() == "see [[projects/n1]]\n"


def test_links_in_notes_edited_since_follow_the_note_back(tmp_path):
    v, g, sha = moved(tmp_path)
    (v / "ref.md").write_text("see [[projects/n1]] and more\n")
    (v / "new.md").write_text("[[projects/n1|the note]]\n")
    undo.undo(str(v), g, sha, apply=True)
    assert (v / "ref.md").read_text() == "see [[inbox/n1]] and more\n"
    assert (v / "new.md").read_text() == "[[inbox/n1|the note]]\n"


def test_a_retried_snapshot_does_not_stack_a_duplicate(tmp_path):
    v, g, sha = moved(tmp_path)
    assert snapshot(g, str(v), "after batch 1 [wf-1]") == sha
    (v / "projects/p.md").write_text("typed between the attempts\n")
    later = snapshot(g, str(v), "after batch 1 [wf-1]")          # tree differs: a real second commit
    assert later != sha and [b[0] for b in undo.batches(g)] == [sha]
    assert undo.undo(str(v), g, later) == undo.undo(str(v), g, sha)


def test_undo_refuses_when_another_run_applied_in_between(tmp_path):
    v, g = vault(tmp_path)
    snapshot(g, str(v), "before batch 1 [wf-1]")
    snapshot(g, str(v), "before batch 1 [wf-2]")
    sha = snapshot(g, str(v), "after batch 1 [wf-1]")
    try:
        undo.undo(str(v), g, sha)
    except ValueError as e:
        assert "refusing to guess" in str(e)
    else:
        raise AssertionError("paired another run's snapshot")


def test_notes_ignored_by_the_vault_gitignore_are_still_snapshotted(tmp_path):
    v, g = vault(tmp_path)
    (v / ".gitignore").write_text("Journal/\n")
    (v / "Journal").mkdir(); (v / "Journal/day [1].md").write_text("day\n"); (v / "Journal/photo.bin").write_text("x")
    (v / ".trash").mkdir(); (v / ".trash/old.md").write_text("x")
    snapshot(g, str(v), "before batch 1 [wf-1]")
    tracked = git(g, "ls-tree", "-r", "--name-only", "HEAD")
    assert "Journal/day [1].md" in tracked and "Journal/photo.bin" not in tracked and ".trash/old.md" not in tracked


def test_undo_does_not_write_through_a_symlink(tmp_path):
    v, g = vault(tmp_path)
    snapshot(g, str(v), "before batch 1 [wf-1]")
    (v / "projects/p.md").write_text("changed by the batch\n")
    sha = snapshot(g, str(v), "after batch 1 [wf-1]")
    outside = tmp_path / "outside"; outside.mkdir(); (outside / "p.md").write_text("changed by the batch\n")
    (v / "projects").rename(tmp_path / "gone"); (v / "projects").symlink_to(outside)
    assert undo.undo(str(v), g, sha, apply=True) == ["skip projects/p.md: outside the vault or behind a symlink"]
    assert (outside / "p.md").read_text() == "changed by the batch\n"
