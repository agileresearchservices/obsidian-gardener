"""Audit log, summary, undo, the automation switch and the per-run cap."""
import subprocess, time, pytest
from gardener import history, undo
from gardener.decisions import DecisionStore, summary_text
from gardener.models import DriftConfig, Proposal, ReorgInput
from gardener.settings import apply_settings
from tests.helpers import gardening


def _p(action, target, conf=0.9, **payload):
    return Proposal(f"{action}:{target}", action, target, "r", payload, conf)


def test_the_config_switch_and_cap_override_schedule_flags():
    inp = apply_settings(ReorgInput("/v", automation="on", auto_max_per_run=20), {"automation": "off", "auto_max_per_run": 5})
    assert inp.automation == "off" and inp.auto_max_per_run == 5
    assert apply_settings(ReorgInput("/v"), {}).automation == "on"


def test_audit_summary_and_dry_run_rows(tmp_path):
    st = DecisionStore(str(tmp_path / "s.db"))
    ok = _p("add_tag", "A/x.md", 0.9, tag="x"); ok.status = "applied"
    st.record([ok])
    st.record_would_auto([_p("rename_tag", "A/y.md", 0.95, old="a", new="b")])
    assert st.record_would_auto([_p("rename_tag", "A/y.md", 0.95, old="a", new="b")]) == 0          # once per proposal
    st.record_suppressed([(_p("move", "A/z.md", 0.4, to="B/z.md"), "confidence 0.4 below 0.65")], "would_suppress")
    rows = st.audit(time.time() - 60)
    assert {(r[1], r[2]) for r in rows} == {("auto", "add_tag"), ("would_auto", "rename_tag")}
    assert "would apply (nothing written) 1 (1 rename_tag)" in summary_text(st.summary(time.time() - 60))
    assert summary_text({}) == ""


def test_cli_log_and_summary(tmp_path, capsys):
    path = str(tmp_path / "s.db")
    st = DecisionStore(path)
    p = _p("add_link", "A/x.md", 0.85, link="B"); p.status = "applied"
    st.record([p])
    st.record_suppressed([(_p("move", "A/z.md", 0.4, to="B/z.md"), "weak evidence for a move")]); st.close()
    history.main(["log", "--state", path])
    out = capsys.readouterr().out
    assert "applied" in out and "add_link" in out and "0.85" in out and "A/x.md" in out and "1 item(s)" in out and "A/z.md" not in out
    history.main(["log", "--all", "--state", path])
    out = capsys.readouterr().out
    assert "skipped" in out and "A/z.md" in out and "2 item(s)" in out
    history.main(["summary", "--since", "1d", "--state", path])
    assert "applied 1 (1 add_link)" in capsys.readouterr().out


def _repo(tmp_path):
    vault, git = tmp_path / "v", str(tmp_path / "snap.git")
    vault.mkdir()
    from gardener.snapshot import snapshot
    (vault / "a.md").write_text("old a\n"); (vault / "gone.md").write_text("bye\n"); (vault / "keep.md").write_text("k\n")
    snapshot(git, str(vault), "before batch 1")
    (vault / "a.md").write_text("new a\n"); (vault / "gone.md").unlink(); (vault / "new.md").write_text("n\n")
    after = snapshot(git, str(vault), "after batch 1")
    return str(vault), git, after


def test_undo_reverses_a_batch_and_leaves_files_edited_since(tmp_path):
    vault, git, after = _repo(tmp_path)
    assert [b[0] for b in undo.batches(git)] == [after]
    dry = undo.undo(vault, git, after)
    assert sorted(dry) == ["delete new.md", "restore a.md", "restore gone.md"]
    assert open(f"{vault}/a.md").read() == "new a\n"                                            # dry run changes nothing
    (tmp_path / "v" / "new.md").write_text("edited since\n")                                     # the user touched one
    lines = undo.undo(vault, git, after, apply=True)
    assert "skip new.md: changed since the batch (left alone)" in lines
    assert open(f"{vault}/a.md").read() == "old a\n" and open(f"{vault}/gone.md").read() == "bye\n"
    assert open(f"{vault}/new.md").read() == "edited since\n"
    again = undo.undo(vault, git, after)                                                         # already undone: nothing left to reverse
    assert not [l for l in again if l.startswith(("restore", "delete"))]
    with pytest.raises(ValueError):
        undo.undo(vault, git, subprocess.run(["git", "--git-dir", git, "rev-parse", after + "^"], capture_output=True, text=True).stdout.strip())


async def _run(tmp_path, **kw):
    """One frontmatter run over three notes that all need `status`. Returns (proposals, state db, vault)."""
    state, v = str(tmp_path / "state.db"), tmp_path / "v"
    v.mkdir(parents=True, exist_ok=True)
    for i in range(3):
        (v / f"n{i}.md").write_text("---\ntitle: T\n---\nbody\n")
    kw.setdefault("git_dir", str(tmp_path / "s.git"))
    inp = ReorgInput(str(v), mode="frontmatter", state_path=state, sync_check=False,
                     config=DriftConfig(frontmatter_defaults={"status": "current"}), **kw)
    async with gardening() as run:
        props = await run(inp)
    return props, state, v


def _written(v):
    return sum("status: current" in f.read_text() for f in v.glob("*.md"))


async def test_the_per_run_cap_leaves_the_rest_for_a_later_run(tmp_path):
    props, _, v = await _run(tmp_path, auto_max_per_run=2)
    assert sorted(p.status for p in props) == ["applied", "applied", "deferred"] and _written(v) == 2
    again, state, v = await _run_again(tmp_path, v, auto_max_per_run=2)
    assert [p.status for p in again] == ["applied"] and _written(v) == 3


async def _run_again(tmp_path, v, **kw):
    state = str(tmp_path / "state.db")
    inp = ReorgInput(str(v), mode="frontmatter", state_path=state, sync_check=False, git_dir=str(tmp_path / "s.git"),
                     config=DriftConfig(frontmatter_defaults={"status": "current"}), **kw)
    async with gardening() as run:
        return await run(inp), state, v


@pytest.mark.parametrize("kw", [{"automation": "off"}, {"automation": "dry-run"}, {"git_dir": ""}], ids=["off", "other-value", "preview"])
async def test_off_and_preview_write_nothing_and_log_what_would_have_been(tmp_path, kw):
    props, state, v = await _run(tmp_path, **kw)
    assert [p.status for p in props] == ["would_apply"] * 3 and _written(v) == 0
    assert not (tmp_path / "s.git").exists()
    store = DecisionStore(state)
    assert len(store.audit(0, ("would_auto",))) == 3 and store.stats()[0][1] == 0
    store.close()


def test_why_shows_evidence(tmp_path, capsys):
    path = str(tmp_path / "s.db")
    st = DecisionStore(path)
    p = Proposal("link:A/x.md->B", "add_link", "A/x.md", "B looks related", {"link": "B"}, 0.7,
                 evidence={"signals": {"semantic": 0.6, "lexical": 0.25}, "score": 0.7, "min_score": 0.45})
    p.status = "applied"
    st.record([p]); st.close()
    history.main(["why", "link:A/x.md", "--state", path])
    out = capsys.readouterr().out
    assert "auto" in out and "conf 0.70" in out and '"semantic": 0.6' in out and "add_link|link:b" in out
    history.main(["why", "A/x.md", "--state", path])                                        # by note path too
    assert "link:A/x.md->B" in capsys.readouterr().out
    history.main(["why", "nothing", "--state", path])
    assert "nothing recorded" in capsys.readouterr().out


def test_planners_record_their_evidence():
    from gardener.frontmatter import plan_frontmatter
    from gardener.tagging import plan_tags
    from tests.test_tagging import corpus
    fm = plan_frontmatter([__import__("gardener.vault", fromlist=["parse_note"]).parse_note("a.md", "---\ntitle: A\n---\nx\n")], DriftConfig(frontmatter_defaults={"status": "current"}))
    assert fm[0].evidence == {"rule": ["status"]}
    tag = next(p for p in plan_tags(corpus(), DriftConfig()) if p.action == "add_tag")
    assert tag.evidence and set(tag.evidence) <= {"folder", "lexical", "cooccur", "similar"}


def test_a_link_to_a_private_note_is_not_move_evidence():
    from gardener.planner import plan_reorg
    cfg = DriftConfig(no_llm_folders=["Payroll"], inbox_folders=["inbox"], reorg_min_evidence=1)
    from gardener.models import Note
    notes = [Note("inbox/Q.md", "Q", links=["w-4", "ann"]), Note("Payroll/W-4.md", "W-4"), Note("People/Ann.md", "Ann")]
    (p,) = plan_reorg(notes, cfg, ["People", "Payroll"])
    assert p.evidence["links"] == 1 and p.payload["to"].startswith("People/")
