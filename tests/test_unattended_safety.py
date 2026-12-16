"""Nobody reviews a change any more, so these cases must be refused or remembered by the code itself."""
import subprocess
import time
from pathlib import Path

from gardener import history, paths, snapshot, undo
from gardener.applier import apply_add_link, apply_move
from gardener.decisions import DecisionStore, drop_rejected, keys, summary_text
from gardener.frontmatter import apply_set_frontmatter, plan_frontmatter, spare_commented_tags
from gardener.models import DriftConfig, Proposal
from gardener.paths_guard import safe_path
from gardener.planner import parse_rules
from gardener.vault import parse_note, scan_vault


def fm(path, setv, expect=None):
    return Proposal(f"fm:{path}", "set_frontmatter", path, "r", {"set": setv, "expect": expect or {k: None for k in setv}})


def test_a_tag_list_that_cannot_be_cleaned_without_losing_something_is_left_alone():
    note = parse_note("a.md", '---\ntags: ["C++", "C#", "c", "R&D", "node.js", "🔥"]\n---\nx\n')
    assert plan_frontmatter([note], DriftConfig()) == []
    tidy = plan_frontmatter([parse_note("b.md", '---\ntags: ["Foo Bar", "#foo-bar", baz_qux]\n---\nx\n')], DriftConfig())
    assert tidy[0].payload["set"]["tags"] == ["foo-bar", "baz-qux"]        # case, spaces, # and duplicates lose nothing


def test_a_comment_in_the_tags_block_is_never_thrown_away(tmp_path):
    text = "---\ntags:\n  - Foo   # keep me\n---\nx\n"
    (tmp_path / "a.md").write_text(text)
    p = fm("a.md", {"tags": ["foo"]}, {"tags": ["Foo"]})
    assert apply_set_frontmatter(str(tmp_path), p) == "skipped:comment_in_tags" and (tmp_path / "a.md").read_text() == text


def test_a_git_repository_inside_the_vault_is_not_edited_and_does_not_break_snapshots(tmp_path):
    v, g = tmp_path / "v", str(tmp_path / "snap.git")
    (v / "proj").mkdir(parents=True); (v / "proj/n.md").write_text("theirs\n"); (v / "a.md").write_text("mine\n")
    subprocess.run(["git", "init", "-q", str(v / "proj")], check=True)          # no commit yet: `git add` would fail on it
    assert safe_path(str(v), "proj/n.md") is None and [n.path for n in scan_vault(str(v), [])] == ["a.md"]
    assert not snapshot.snapshot_or_zip(g, str(v), "before batch 1").startswith("zip:")


def test_listing_batches_of_a_repo_with_no_commit_is_empty(tmp_path):
    g = tmp_path / "snap.git"
    subprocess.run(["git", "init", "-q", "--bare", str(g)], check=True)
    assert undo.batches(str(g)) == []


def test_what_was_applied_is_not_applied_again_after_a_hand_revert_until_released(tmp_path):
    st = DecisionStore(str(tmp_path / "s.db"))
    done = fm("a.md", {"status": "current"}); done.status = "applied"
    st.record([done])
    assert drop_rejected([fm("a.md", {"status": "current"})], st.rejected()) == []
    later = drop_rejected([fm("a.md", {"status": "current", "tags": ["x"]}, {"status": None, "tags": ["X"]})], st.rejected())
    assert later[0].payload == {"set": {"tags": ["x"]}, "expect": {"tags": ["X"]}}    # only the settled key is held back
    assert st.release("fm:a.md") and drop_rejected([done], st.rejected()) == [done]
    st.close()


def test_an_undone_tag_can_be_released_by_the_documented_scope(tmp_path):
    st = DecisionStore(str(tmp_path / "s.db"))
    p = Proposal("tag:a.md#ai", "add_tag", "a.md", "r", {"tag": "ai"}, status="applied")
    st.record([p]); st.record_applying("b", [p]); st.record_undone("b", ["a.md"])
    assert st.release("add_tag|tag:ai") == 2 and st.rejected() == set() and keys(p) == ["tag:a.md#ai"]
    st.close()


def test_a_note_that_is_gone_does_not_pass_its_history_to_a_new_one_of_the_same_name(tmp_path):
    (tmp_path / "v/inbox").mkdir(parents=True); (tmp_path / "v/P").mkdir()
    st = DecisionStore(str(tmp_path / "s.db"))
    done = fm("inbox/Untitled.md", {"status": "current"}); done.status = "applied"
    st.record([done])
    st.record_applying("b", [Proposal("move:inbox/Untitled.md", "move", "inbox/Untitled.md", "r", {"to": "P/Untitled.md"})])
    (tmp_path / "v/P/Untitled.md").write_text("x")
    st.forget_gone(str(tmp_path / "v"))
    assert drop_rejected([done], st.rejected()) == []                        # moved, not gone
    (tmp_path / "v/P/Untitled.md").rename(tmp_path / "v/P/Real name.md")
    st.forget_gone(str(tmp_path / "v"))
    assert drop_rejected([done], st.rejected()) == [done]
    st.close()


def test_release_works_under_either_path_of_a_moved_note(tmp_path):
    st = DecisionStore(str(tmp_path / "s.db"))
    done = fm("P/x.md", {"status": "current"}); done.status = "applied"
    st.record([done])
    st.record_applying("b", [Proposal("move:inbox/x.md", "move", "inbox/x.md", "r", {"to": "P/x.md"})])
    assert st.release("fm:inbox/x.md", dry_run=True) == 1 and st.release("fm:inbox/x.md") == 1 and st.rejected() == set()
    st.close()


def test_a_comment_in_tags_holds_back_only_the_tags(tmp_path):
    (tmp_path / "a.md").write_text("---\ntags:\n  - Foo   # keep me\n---\nx\n")
    p = spare_commented_tags(str(tmp_path), fm("a.md", {"status": "current", "tags": ["foo"]}, {"status": None, "tags": ["Foo"]}))
    assert p.payload == {"set": {"status": "current"}, "expect": {"status": None}}
    assert apply_set_frontmatter(str(tmp_path), p) == "applied" and "# keep me" in (tmp_path / "a.md").read_text()
    assert spare_commented_tags(str(tmp_path), fm("a.md", {"tags": ["foo"]}, {"tags": ["Foo"]})) is None


def test_history_still_shows_what_was_done_to_a_note_that_is_gone(tmp_path):
    (tmp_path / "v").mkdir()
    st = DecisionStore(str(tmp_path / "s.db"))
    done = fm("a.md", {"status": "current"}); done.status = "applied"
    st.record([done])
    st.forget_gone(str(tmp_path / "v"))
    assert st.rejected() == set() and [r[3] for r in st.audit(0)] == ["a.md"] and st.summary(0)["auto"] == {"set_frontmatter": 1}
    st.record([done])                                        # a new note of that name is changed, and that is settled again
    assert st.rejected() == {"fm:a.md#status"} and len(st.audit(0)) == 2
    st.close()


def test_decisions_made_under_the_approval_workflow_are_counted_and_listed(tmp_path, capsys):
    path = str(tmp_path / "s.db")
    st = DecisionStore(path)
    st.db.executemany("insert into decisions(key, action, decision, ts, target) values (?,?,?,?,?)",
                      [("link:a.md->B", "add_link", "approved", time.time(), "a.md"), ("move:c.md", "move", "rejected", time.time(), "c.md")])
    st.record([Proposal("link:d.md->B", "add_link", "d.md", "r", {"link": "B"}, status="applied")])
    st.db.commit()
    assert summary_text(st.summary(0)) == "last 7 days: applied 2 (2 add_link); rejected by you 1 (1 move)"
    st.close()
    history.main(["log", "--state", path])
    out = capsys.readouterr().out
    assert "a.md" in out and "d.md" in out and "2 item(s)" in out


def test_a_symlink_is_neither_read_nor_written(tmp_path):
    (tmp_path / "Real").mkdir(); (tmp_path / "Work").mkdir(); (tmp_path / "Real/Note.md").write_text("mine\n")
    (tmp_path / "Work/Copy.md").symlink_to(tmp_path / "Real/Note.md")
    (tmp_path / "Shortcut").symlink_to(tmp_path / "Real", target_is_directory=True)
    assert [n.path for n in scan_vault(str(tmp_path), [])] == ["Real/Note.md"]
    for target in ("Work/Copy.md", "Shortcut/Note.md"):
        assert apply_add_link(str(tmp_path), Proposal("link:x", "add_link", target, "r", {"link": "A"})) == "skipped:outside_vault"
    assert (tmp_path / "Work/Copy.md").is_symlink() and (tmp_path / "Real/Note.md").read_text() == "mine\n"


def test_proposals_cannot_leave_the_vault(tmp_path):
    vault = tmp_path / "v"; (vault / "inbox").mkdir(parents=True)
    (vault / "inbox/n.md").write_text("x\n"); (tmp_path / "outside.md").write_text("x\n")
    assert apply_move(str(vault), Proposal("move:inbox/n.md", "move", "inbox/n.md", "r", {"to": "../n.md"})) == "skipped:outside_vault"
    assert apply_add_link(str(vault), Proposal("link:x", "add_link", "../outside.md", "r", {"link": "A"})) == "skipped:outside_vault"
    assert (vault / "inbox/n.md").exists() and (tmp_path / "outside.md").read_text() == "x\n"
    assert parse_rules("## Folders\n- ..\n- .\n- People\n") == ["People"]


def test_tests_cannot_reach_the_real_gardener_home():
    assert paths.home() != Path.home() / ".gardener"


def _rename_setup(tmp_path, text="Real text.\n"):
    v = tmp_path / "v"; v.mkdir()
    (v / "a.md").write_text(text)
    st = DecisionStore(str(tmp_path / "s.db"))
    tag = Proposal("tag:a.md#ai", "add_tag", "a.md", "r", {"tag": "ai"}, status="applied")
    st.record([tag]); st.record_applying("b", [tag]); st.record_undone("b", ["a.md"])
    st.forget_gone(str(v))                                   # the note is seen once under its old name
    return v, st, tag


def test_what_you_undid_follows_a_note_you_rename_by_hand(tmp_path):
    v, st, tag = _rename_setup(tmp_path)
    (v / "a.md").rename(v / "Better name.md")
    st.forget_gone(str(v))
    moved = Proposal("tag:Better name.md#ai", "add_tag", "Better name.md", "r", {"tag": "ai"})
    assert drop_rejected([moved], st.rejected()) == []       # still undone, under the new name
    st.forget_gone(str(v))
    assert drop_rejected([moved], st.rejected()) == []       # and the next run does not lose it
    st.close()


def test_a_rename_is_only_followed_when_exactly_one_note_matches(tmp_path):
    v, st, tag = _rename_setup(tmp_path)
    (v / "a.md").rename(v / "One.md"); (v / "Two.md").write_text("Real text.\n")
    st.forget_gone(str(v))
    assert drop_rejected([Proposal("tag:One.md#ai", "add_tag", "One.md", "r", {"tag": "ai"})], st.rejected()) != []
    st.close()


def test_an_empty_note_is_never_taken_for_a_renamed_one(tmp_path):
    v, st, tag = _rename_setup(tmp_path, text="")
    (v / "a.md").rename(v / "b.md")
    st.forget_gone(str(v))
    assert drop_rejected([Proposal("tag:b.md#ai", "add_tag", "b.md", "r", {"tag": "ai"})], st.rejected()) != []
    st.close()


def test_a_new_note_reusing_the_old_name_after_a_rename_starts_fresh_but_an_undo_still_holds(tmp_path):
    v, st, tag = _rename_setup(tmp_path)
    done = fm("a.md", {"status": "current"}); done.status = "applied"
    st.record([done]); st.forget_gone(str(v))
    (v / "a.md").rename(v / "Better name.md")
    st.forget_gone(str(v))
    (v / "a.md").write_text("Something else.\n")
    st.forget_gone(str(v))
    assert drop_rejected([done], st.rejected()) == [done] and drop_rejected([tag], st.rejected()) == []
    st.close()
