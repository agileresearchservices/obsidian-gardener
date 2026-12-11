"""Audit log, summary, undo, the automation switch and the per-run cap."""
import subprocess, time, uuid, pytest
from temporalio.testing import WorkflowEnvironment
from temporalio.worker import Worker
from gardener import activities as a, approve, undo
from gardener.decisions import DecisionStore, summary_text
from gardener.models import DriftConfig, Proposal
from gardener.settings import apply_settings
from gardener.workflows import SLOW_QUEUE, ApprovalWorkflow, ReorgInput, ReorgPlanWorkflow


def _p(action, target, conf=0.9, **payload):
    return Proposal(f"{action}:{target}", action, target, "r", payload, conf)


def test_the_config_switch_and_cap_override_schedule_flags():
    inp = apply_settings(ReorgInput("/v", automation="on", auto_max_per_run=20), {"automation": "off", "auto_max_per_run": 5})
    assert inp.automation == "off" and inp.auto_max_per_run == 5
    assert apply_settings(ReorgInput("/v"), {}).automation == "on"


def test_audit_summary_and_dry_run_rows(tmp_path):
    st = DecisionStore(str(tmp_path / "s.db"))
    ok = _p("add_tag", "A/x.md", 0.9, tag="x"); ok.status = "approved"
    st.record([ok], {ok.id})
    st.record_would_auto([_p("rename_tag", "A/y.md", 0.95, old="a", new="b")])
    assert st.record_would_auto([_p("rename_tag", "A/y.md", 0.95, old="a", new="b")]) == 0          # once per proposal
    st.record_suppressed([(_p("move", "A/z.md", 0.4, to="B/z.md"), "confidence 0.4 below 0.65")], "would_suppress")
    rows = st.audit(time.time() - 60)
    assert {(r[1], r[2]) for r in rows} == {("auto", "add_tag"), ("would_auto", "rename_tag")}
    assert "would auto-approve (dry-run) 1 (1 rename_tag)" in summary_text(st.summary(time.time() - 60))
    assert summary_text({}) == ""


async def test_cli_log_and_summary(tmp_path, capsys):
    path = str(tmp_path / "s.db")
    st = DecisionStore(path)
    p = _p("add_link", "A/x.md", 0.85, link="B"); p.status = "approved"
    st.record([p], {p.id}); st.close()
    await approve.main(["log", "--state", path])
    out = capsys.readouterr().out
    assert "auto" in out and "add_link" in out and "0.85" in out and "A/x.md" in out and "1 item(s)" in out
    await approve.main(["summary", "--since", "1d", "--state", path])
    assert "auto-approved 1 (1 add_link)" in capsys.readouterr().out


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


async def _plan(tmp_path, **kw):
    state = kw.pop("state_path_override", None) or str(tmp_path / "state.db")
    v = tmp_path / "v"
    v.mkdir(parents=True, exist_ok=True)
    for i in range(3):
        (v / f"n{i}.md").write_text("---\ntitle: T\n---\nbody\n")
    try:
        env = await WorkflowEnvironment.start_time_skipping()
    except Exception as e:
        pytest.skip(str(e))
    kw.setdefault("auto_spot_check_percent", 0)
    inp = ReorgInput(str(v), mode="frontmatter", state_path=state, approval_timeout_days=1, auto_approve=["set_frontmatter"],
                     config=DriftConfig(frontmatter_defaults={"status": "current"}), **kw)
    acts = [a.plan_frontmatter_activity, a.filter_rejected_activity, a.filter_pending_activity, a.register_pending_activity,
            a.clear_pending_activity, a.record_decisions_activity, a.auto_reject_activity, a.log_would_auto_activity, a.calibrated_floors_activity]
    async with env:
        async with Worker(env.client, task_queue=SLOW_QUEUE, workflows=[ReorgPlanWorkflow, ApprovalWorkflow], activities=acts):
            h = await env.client.start_workflow(ReorgPlanWorkflow.run, inp, id=str(uuid.uuid4()), task_queue=SLOW_QUEUE)
            props = await h.result()
    return props, state


async def test_auto_approve_is_capped_per_run_and_the_rest_wait_for_a_human(tmp_path):
    props, _ = await _plan(tmp_path, auto_max_per_run=2)
    assert sorted(p.status for p in props) == ["approved", "approved", "pending"]


async def test_off_approves_nothing_and_dry_run_logs_what_would_have_been(tmp_path):
    props, _ = await _plan(tmp_path / "a", automation="off")
    assert [p.status for p in props] == ["pending"] * 3
    props, state = await _plan(tmp_path / "b", automation="dry-run")
    assert [p.status for p in props] == ["pending"] * 3
    assert len(DecisionStore(state).audit(0, ("would_auto",))) == 3


def test_wilson_bound_and_spot_check():
    from gardener.decisions import spot_check, wilson_lower
    assert wilson_lower(0, 0) == 0 and wilson_lower(20, 20) > 0.83 and wilson_lower(20, 20) < 1
    assert wilson_lower(100, 100) > 0.96 and wilson_lower(90, 100) < 0.9                          # more evidence, tighter bound
    keys = [f"link:n{i}.md->T" for i in range(1000)]
    share = sum(spot_check(k, 10) for k in keys) / 1000
    assert 0.06 < share < 0.14 and not any(spot_check(k, 0) for k in keys)                       # about 10%, and 0 turns it off
    assert [spot_check(k, 10) for k in keys[:20]] == [spot_check(k, 10) for k in keys[:20]]     # deterministic per proposal


def test_calibration_finds_the_lowest_confidence_you_reliably_approve(tmp_path):
    st = DecisionStore(str(tmp_path / "s.db"))
    batch = []
    for i in range(80):                                                                           # 0.9+ is always approved; 0.6 is a coin flip
        hi = _p("add_link", f"A/h{i}.md", 0.9, link=f"H{i}"); hi.status = "approved"; hi.id = f"h{i}"
        lo = _p("add_link", f"A/l{i}.md", 0.6, link=f"L{i}"); lo.status = "approved" if i % 2 else "rejected"; lo.id = f"l{i}"
        batch += [hi, lo]
    st.record(batch)
    table, best = st.calibration("add_link")
    assert best == 0.9 and [t for t, *_ in table] == [0.6, 0.9]
    assert table[0][1] == 160 and table[0][3] < 0.95 < table[1][3]
    assert st.calibration("move") == ([], None)                                                  # no data: no floor, nothing auto-approves
    assert DecisionStore(str(tmp_path / "t.db")).calibration("add_link", min_n=1)[1] is None


async def test_calibrate_mode_auto_approves_only_proven_actions(tmp_path):
    state = str(tmp_path / "state.db")
    st = DecisionStore(state)
    rows = []
    for i in range(80):                                                                           # you have approved 80 frontmatter changes in a row
        p = _p("set_frontmatter", f"Z/z{i}.md", 0.8, set={"status": "done"}); p.status = "approved"; p.id = f"z{i}"
        rows.append(p)
    st.record(rows); st.close()
    props, _ = await _plan(tmp_path / "proven", auto_calibrate=True, state_path_override=state)
    assert sorted(p.status for p in props) == ["approved"] * 3
    props, _ = await _plan(tmp_path / "unproven", auto_calibrate=True)                             # an empty history proves nothing
    assert [p.status for p in props] == ["pending"] * 3


async def test_why_shows_evidence_and_calibrate_prints_a_table(tmp_path, capsys):
    path = str(tmp_path / "s.db")
    st = DecisionStore(path)
    p = Proposal("link:A/x.md->B", "add_link", "A/x.md", "B looks related", {"link": "B"}, 0.7,
                 evidence={"signals": {"semantic": 0.6, "lexical": 0.25}, "score": 0.7, "min_score": 0.45})
    p.status = "rejected"
    st.record([p]); st.close()
    await approve.main(["why", "link:A/x.md", "--state", path])
    out = capsys.readouterr().out
    assert "rejected" in out and "conf 0.70" in out and '"semantic": 0.6' in out and "add_link|link:b" in out
    await approve.main(["why", "A/x.md", "--state", path])                                   # by note path too
    assert "link:A/x.md->B" in capsys.readouterr().out
    await approve.main(["why", "nothing", "--state", path])
    assert "nothing recorded" in capsys.readouterr().out
    await approve.main(["calibrate", "--state", path])
    assert "add_link: not enough of your decisions yet" in capsys.readouterr().out


def test_planners_record_their_evidence():
    from gardener.frontmatter import plan_frontmatter
    from gardener.tagging import plan_tags
    from tests.test_tagging import corpus
    fm = plan_frontmatter([__import__("gardener.vault", fromlist=["parse_note"]).parse_note("a.md", "---\ntitle: A\n---\nx\n")], DriftConfig(frontmatter_defaults={"status": "current"}))
    assert fm[0].evidence == {"rule": ["status"]}
    tag = next(p for p in plan_tags(corpus(), DriftConfig()) if p.action == "add_tag")
    assert tag.evidence and set(tag.evidence) <= {"folder", "lexical", "cooccur", "similar", "title_notes"} and "text" not in tag.evidence


def test_private_auto_rejections_are_not_counted_as_the_users(tmp_path):
    from gardener.decisions import DecisionStore, summary_text
    st = DecisionStore(str(tmp_path / "s.db"))
    x, y = Proposal("fm:Payroll/a.md", "set_frontmatter", "Payroll/a.md", "r", {}, 0.8), Proposal("fm:N/b.md", "set_frontmatter", "N/b.md", "r", {}, 0.8)
    x.status, y.status = "private_rejected", "rejected"
    st.record([x, y])
    assert st.summary(0) == {"private": {"set_frontmatter": 1}, "rejected": {"set_frontmatter": 1}}
    assert "rejected by you 1" in summary_text(st.summary(0)) and "private-folder" in summary_text(st.summary(0))
    assert st.stats() == [("set_frontmatter", 0, 1, 0)]


def test_digest_header_does_not_count_private_proposals():
    from gardener.slack_notify import build_digest_message
    cfg = DriftConfig(no_llm_folders=["Payroll"])
    priv = Proposal("fm:Payroll/a.md", "set_frontmatter", "Payroll/a.md", "r", {}, 0.8)
    text, _ = build_digest_message([priv], cfg)
    assert text == "Gardener: nothing waiting for review"


def test_a_link_to_a_private_note_is_not_move_evidence():
    from gardener.planner import plan_reorg
    cfg = DriftConfig(no_llm_folders=["Payroll"], inbox_folders=["inbox"], reorg_min_evidence=1)
    from gardener.models import Note
    notes = [Note("inbox/Q.md", "Q", links=["w-4", "ann"]), Note("Payroll/W-4.md", "W-4"), Note("People/Ann.md", "Ann")]
    (p,) = plan_reorg(notes, cfg, ["People", "Payroll"])
    assert p.evidence["links"] == 1 and p.payload["to"].startswith("People/")
