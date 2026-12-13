"""Gardener runs itself: a second full cycle with nobody editing changes nothing, and what you undo stays undone."""
import subprocess

from gardener import activities as a, demo, undo
from gardener.decisions import DecisionStore
from gardener.models import DriftConfig, Proposal, ReorgInput
from gardener.propagate import Impact
from tests.helpers import gardening

JOBS = ("frontmatter", "tags", "reorg", "links", "propagate")


def files(v):
    return {str(f.relative_to(v)): f.read_bytes() for f in v.rglob("*") if f.is_file()}


class Quiet:
    def __init__(self, model): pass
    def judge(self, src, cands):
        return [], [Impact(c.title, "none", "", "") for c in cands]


def setup(tmp_path, monkeypatch):
    monkeypatch.setattr(a, "PropagationJudge", Quiet)
    v = tmp_path / "v"; v.mkdir()
    demo.build_sample(v)
    cfg = DriftConfig(no_llm_folders=["Private"], frontmatter_defaults={"status": "current"})

    def inp(mode, **kw):
        kw = {"search_backend": "local", "state_path": str(tmp_path / "state.db"), "git_dir": str(tmp_path / "s.git"),
              "sync_check": False, "propagate_quiet_minutes": 0, "config": cfg, **kw}
        return ReorgInput(str(v), mode=mode, **kw)

    return v, inp


async def test_a_second_full_cycle_with_no_edits_changes_nothing(tmp_path, monkeypatch):
    v, inp = setup(tmp_path, monkeypatch)
    private = (v / "Private/Salary.md").read_bytes()
    async with gardening() as run:
        first = [p for mode in JOBS for p in await run(inp(mode))]
        after_first = files(v)
        second = [p for mode in JOBS for p in await run(inp(mode))]
        third = [p for mode in JOBS for p in await run(inp(mode))]
    assert any(p.status == "applied" for p in first)
    assert not [p for p in second + third if p.status in ("applied", "would_apply", "deferred")], [(p.id, p.status) for p in second + third]
    assert files(v) == after_first
    assert (v / "Private/Salary.md").read_bytes() == private
    assert not [p for p in first + second if "Private/" in p.id]


async def test_what_is_undone_is_not_redone_move_included(tmp_path, monkeypatch):
    v, inp = setup(tmp_path, monkeypatch)
    (v / "inbox/Apollo Notes.md").write_text("#projects\n[[Apollo Plan 0]] [[Apollo Plan 1]]\n")    # two kinds of evidence
    git, state = str(tmp_path / "s.git"), str(tmp_path / "state.db")
    original = files(v)
    async with gardening() as run:
        first = await run(inp("reorg")) + await run(inp("frontmatter"))
        moved = [p for p in first if p.action == "move" and p.status == "applied"]
        assert [p.target for p in moved] == ["inbox/Apollo Notes.md"] and (v / "Projects/Apollo Notes.md").exists()
        for sha, _, _ in undo.batches(git, 50):                              # newest first
            undo.undo(str(v), git, sha, apply=True, state_path=state)
        assert files(v) == original
        again = await run(inp("reorg")) + await run(inp("frontmatter"))
    assert not [p for p in again if p.status == "applied"], [p.id for p in again if p.status == "applied"]
    assert files(v) == original
    st = DecisionStore(state)
    applied = [p for p in first if p.status == "applied" and p.action == "set_frontmatter"]
    assert st.summary(0)["undone"]["move"] == 1 and st.summary(0)["undone"]["set_frontmatter"] >= len(applied) > 0
    st.close()


def test_an_undo_made_while_a_run_was_waiting_wins(tmp_path):
    """The run planned before the undo; the apply checks again under the vault lock."""
    import asyncio
    from temporalio.testing import ActivityEnvironment
    v = tmp_path / "v"; v.mkdir(); (v / "n.md").write_text("note\n")
    git, state = str(tmp_path / "s.git"), str(tmp_path / "state.db")
    p = Proposal("tag:n.md#ai", "add_tag", "n.md", "r", {"tag": "ai"}, status="approved")
    env = ActivityEnvironment()
    apply = lambda n: asyncio.run(env.run(a.apply_snapshotted_batch_activity, git, str(v), n, [p], state))
    assert apply(1) == {p.id: "applied"}
    undo.undo(str(v), git, undo.batches(git)[0][0], apply=True, state_path=state)
    assert apply(2) == {p.id: "skipped:undone"} and (v / "n.md").read_text() == "note\n"
    log = subprocess.run(["git", "--git-dir", git, "log", "--format=%s"], capture_output=True, text=True).stdout
    assert log.count("batch 2") == 2                                        # snapshotted as ever


def test_the_undo_command_remembers_what_it_reversed(tmp_path, capsys):
    import asyncio
    from temporalio.testing import ActivityEnvironment
    home, v = tmp_path / "home", tmp_path / "v"
    home.mkdir(); v.mkdir(); (v / "n.md").write_text("note\n")
    p = Proposal("tag:n.md#ai", "add_tag", "n.md", "r", {"tag": "ai"}, status="approved")
    asyncio.run(ActivityEnvironment().run(a.apply_snapshotted_batch_activity, str(home / "snapshots.git"), str(v), 1, [p], str(home / "state.db")))
    sha = undo.batches(str(home / "snapshots.git"))[0][0]
    undo.main([sha, "--vault", str(v), "--home", str(home)])                  # a dry run remembers nothing
    st = DecisionStore(str(home / "state.db"))
    assert st.rejected() == set()
    undo.main([sha, "--apply", "--vault", str(v), "--home", str(home)])
    assert st.rejected() == {p.id}
    st.close()


def test_an_undone_change_stays_undone_under_the_notes_other_path(tmp_path):
    """Undone first, moved by Gardener later (or the other way round): the same note, so still not redone."""
    st = DecisionStore(str(tmp_path / "s.db"))
    tag = Proposal("tag:inbox/a.md#ai", "add_tag", "inbox/a.md", "r", {"tag": "ai"})
    st.record_applying("b1", [tag]); st.record_undone("b1", ["inbox/a.md"])
    st.record_applying("b2", [Proposal("move:inbox/a.md", "move", "inbox/a.md", "r", {"to": "P/a.md"})])
    assert {"tag:inbox/a.md#ai", "tag:P/a.md#ai"} <= st.rejected()
    assert not [k for k in st.rejected() if k.startswith("move:")]          # the move itself was never undone
    other = Proposal("tag:inbox/a.md.bak#ai", "add_tag", "inbox/a.md.bak", "r", {"tag": "ai"})
    st.record_applying("b3", [other]); st.record_undone("b3", ["inbox/a.md.bak"])
    assert "tag:P/a.md.bak#ai" not in st.rejected()
    st.close()
