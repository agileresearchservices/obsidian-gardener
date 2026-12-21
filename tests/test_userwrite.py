"""Changes a person directs from the chat: exact diff approved, checked again under the lock, snapshotted, undoable."""
import asyncio, hashlib
import pytest
from temporalio.testing import ActivityEnvironment
from gardener import activities as a
from gardener import undo
from gardener.decisions import DecisionStore
from gardener.userwrite import RefusedChange, UserChange, approve, apply_user_change, check_batch, check_path, stage_change

SHA = lambda b: hashlib.sha256(b).hexdigest()


@pytest.fixture
def setup(tmp_path):
    v = tmp_path / "vault"
    v.mkdir()
    (v / "Plan.md").write_text("# Plan\none\ntwo\n")
    (v / "Crlf.md").write_bytes(b"\xef\xbb\xbfline one\r\nline two\r\n")
    (v / "Other").mkdir()
    (v / "Other" / "Keep.md").write_text("keep\n")
    return v, tmp_path / "home", str(tmp_path / "snapshots.git")


def stage(setup, op, path, text=None):
    v, home, _ = setup
    return stage_change(home, str(v), op, path, text)


def run(setup, changes, n=1, label="chat-c1"):
    v, home, g = setup
    return asyncio.run(ActivityEnvironment().run(a.apply_user_changes_activity, g, str(v), label, n, changes))


def test_replace_needs_the_approval_of_exactly_what_was_shown(setup):
    v, _, _ = setup
    ch, diff = stage(setup, "replace", "Plan.md", "# Plan\none\nthree\n")
    assert "-two" in diff and "+three" in diff
    assert apply_user_change(str(v), ch) == "skipped:not_approved"                       # nothing approved yet
    assert (v / "Plan.md").read_text() == "# Plan\none\ntwo\n"
    other, _ = stage(setup, "replace", "Plan.md", "# Plan\nsomething else\n")
    tampered = UserChange(ch.op, ch.path, other.staged, other.new_hash, ch.base_hash, approve(ch).approval)
    assert apply_user_change(str(v), tampered) == "skipped:not_approved"                # approval of another text
    assert apply_user_change(str(v), approve(ch)) == "applied"
    assert (v / "Plan.md").read_text() == "# Plan\none\nthree\n"
    assert apply_user_change(str(v), approve(ch)) == "already_applied"                  # a retry changes nothing more


def test_a_note_edited_since_the_proposal_is_refused_not_merged(setup):
    v, _, _ = setup
    ch, _ = stage(setup, "replace", "Plan.md", "# Plan\nnew\n")
    (v / "Plan.md").write_text("# Plan\nedited in Obsidian meanwhile\n")
    assert apply_user_change(str(v), approve(ch)) == "skipped:changed_since_proposal"
    assert (v / "Plan.md").read_text() == "# Plan\nedited in Obsidian meanwhile\n"
    d, _ = stage(setup, "delete", "Plan.md")
    (v / "Plan.md").write_text("changed again\n")
    assert apply_user_change(str(v), approve(d)) == "skipped:changed_since_proposal" and (v / "Plan.md").exists()


def test_line_endings_and_bom_survive_a_replace(setup):
    v, _, _ = setup
    ch, diff = stage(setup, "replace", "Crlf.md", "line one\nline TWO\n")
    assert apply_user_change(str(v), approve(ch)) == "applied"
    assert (v / "Crlf.md").read_bytes() == b"\xef\xbb\xbfline one\r\nline TWO\r\n"


def test_create_never_replaces_and_keeps_stems_unique(setup):
    v, _, _ = setup
    ch, _ = stage(setup, "create", "Ideas/New idea.md", "fresh\n")
    assert apply_user_change(str(v), approve(ch)) == "applied" and (v / "Ideas" / "New idea.md").read_text() == "fresh\n"
    with pytest.raises(RefusedChange):
        stage(setup, "create", "Plan.md", "x")                                           # exists: replace instead
    clash, _ = stage(setup, "create", "Elsewhere/Plan2.md", "x")
    (v / "Elsewhere").mkdir(exist_ok=True)
    (v / "Elsewhere" / "Plan2.md").write_text("someone made it meanwhile")
    assert apply_user_change(str(v), approve(clash)) == "skipped:destination_exists"
    dup, _ = stage(setup, "create", "More/Keep.md", "same stem as Other/Keep.md")
    assert apply_user_change(str(v), approve(dup)) == "skipped:stem_collision" and not (v / "More").exists()


def test_delete_goes_to_the_trash_and_a_retry_is_quiet(setup):
    v, _, _ = setup
    ch, diff = stage(setup, "delete", "Plan.md")
    assert "-one" in diff
    assert apply_user_change(str(v), approve(ch)) == "applied"
    assert not (v / "Plan.md").exists() and (v / ".trash" / "Plan.md").read_text() == "# Plan\none\ntwo\n"
    assert apply_user_change(str(v), approve(ch)) == "already_applied"


@pytest.mark.parametrize("path", ["../x.md", "/etc/x.md", ".obsidian/x.md", "Other/.hidden/x.md", "a.txt", "Other/../../x.md"])
def test_paths_outside_the_vault_or_not_notes_are_refused(setup, path):
    with pytest.raises(RefusedChange):
        stage(setup, "create", path, "x")


def test_symlinks_and_odd_files_are_refused(setup, tmp_path):
    v, _, _ = setup
    (tmp_path / "secret.md").write_text("outside")
    (v / "Link.md").symlink_to(tmp_path / "secret.md")
    with pytest.raises(RefusedChange):
        stage(setup, "replace", "Link.md", "x")
    (v / "Mixed.md").write_bytes(b"a\r\nb\nc\n")
    with pytest.raises(RefusedChange):
        stage(setup, "replace", "Mixed.md", "x")
    assert check_path(str(v), "Other/Keep.md")
    for text in ("", "  ", "a\x00b", "x" * 200_001):
        with pytest.raises(RefusedChange):
            stage(setup, "replace", "Plan.md", text)


def test_a_staged_file_must_be_the_one_that_was_approved(setup):
    v, home, _ = setup
    ch, _ = stage(setup, "replace", "Plan.md", "# Plan\nnew\n")
    ok = approve(ch)
    open(ch.staged, "wb").write(b"swapped after approval\n")
    assert apply_user_change(str(v), ok) == "skipped:staged_changed"
    outside = v.parent / "elsewhere.md"
    outside.write_text("x")
    bad = UserChange("replace", "Plan.md", str(outside), SHA(b"x"), ok.base_hash)
    assert apply_user_change(str(v), approve(bad)) == "skipped:not_staged"


def test_the_batch_is_snapshotted_and_undoes_byte_for_byte(setup):
    v, home, g = setup
    before = {p.name: p.read_bytes() for p in v.rglob("*.md")}
    changes = [approve(stage(setup, "replace", "Crlf.md", "line one\nchanged\n")[0]), approve(stage(setup, "delete", "Plan.md")[0]),
               approve(stage(setup, "create", "Ideas/New.md", "fresh\n")[0])]
    out = run(setup, changes)
    assert set(out.values()) == {"applied"}
    done = undo.batches(g)
    assert len(done) == 1 and "[chat-c1]" in done[0][2]
    state = str(home / "state.db")
    lines = undo.undo(str(v), g, done[0][0], apply=True, state_path=state)
    assert not any("no record" in line for line in lines)
    assert {p.name: p.read_bytes() for p in v.rglob("*.md")} == before


def test_undoing_a_chat_change_never_suppresses_an_automatic_proposal(setup):
    v, home, g = setup
    state = str(home / "state.db")
    run(setup, [approve(stage(setup, "replace", "Plan.md", "# Plan\nnew\n")[0])])
    undo.undo(str(v), g, undo.batches(g)[0][0], apply=True, state_path=state)
    store = DecisionStore(state)
    assert store.rejected() == set()      # nothing was recorded as "undone", so the planner may still propose changes to Plan.md
    store.close()


def test_a_delete_and_a_create_of_the_same_name_do_not_share_a_batch(setup):
    d, c = approve(stage(setup, "delete", "Other/Keep.md")[0]), approve(stage(setup, "create", "New/Keep.md", "x\n")[0])
    assert check_batch([d, c]) == {"New/Keep.md": "skipped:delete_and_create_same_name"}
    out = run(setup, [d, c])
    assert out["Other/Keep.md"] == "applied" and out["New/Keep.md"].startswith("skipped")
    assert check_batch([d, d]) == {"Other/Keep.md": "skipped:duplicate_path"}


def test_one_failing_change_does_not_stop_the_others(setup, monkeypatch):
    real = a.apply_user_change
    def flaky(vault, ch):
        if ch.path == "Plan.md":
            raise OSError("disk")
        return real(vault, ch)
    monkeypatch.setattr(a, "apply_user_change", flaky)
    out = run(setup, [approve(stage(setup, "replace", "Plan.md", "a\n")[0]), approve(stage(setup, "replace", "Crlf.md", "b\n")[0])])
    assert out == {"Plan.md": "skipped:error:OSError", "Crlf.md": "applied"} and len(undo.batches(setup[2])) == 1
