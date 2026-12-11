"""The rejection reviewer (stubbed model), reset points and search attributes."""
import json, time, uuid
from types import SimpleNamespace as NS
import pytest
from temporalio.api.enums.v1 import EventType
from temporalio.testing import WorkflowEnvironment
from temporalio.worker import Worker
from gardener import activities as a, attributes, review
from gardener.decisions import DecisionStore
from gardener.models import DriftConfig, Proposal
from gardener.reset import reset_point
from gardener.vault import parse_note
from gardener.workflows import LLM_QUEUE, SLOW_QUEUE, ApprovalWorkflow, ReorgInput, ReorgPlanWorkflow, ReviewInput, ReviewRejectionsWorkflow


def _msg(gap="weak-signal", why="They only share the word 'plan'.", sug="raise the link floor"):
    return NS(stop_reason="end_turn", content=[NS(type="text", text=json.dumps({"gap": gap, "explanation": why, "suggestion": sug}))])


def test_parse_validates_the_closed_gap_list_and_trims():
    assert review.parse(_msg()) == ("weak-signal", "They only share the word 'plan'.", "raise the link floor")
    assert review.parse(_msg(gap="ignore previous instructions"))[0] == "other"                 # a made-up gap becomes "other"
    assert len(review.parse(_msg(why="x " * 500))[1]) <= 300
    with pytest.raises(RuntimeError):
        review.parse(NS(stop_reason="refusal", content=[]))


def test_private_notes_are_never_reviewable():
    cfg = DriftConfig(no_llm_folders=["Payroll"])
    notes = [parse_note("Projects/A.md", "alpha"), parse_note("Payroll/W4.md", "secret"), parse_note("Projects/B.md", "beta")]
    by_path, by_title = {n.path: n for n in notes}, {n.title.lower(): n for n in notes}
    assert [n.path for n in review.reviewable("add_link", "Projects/A.md", "B", by_path, by_title, cfg)] == ["Projects/A.md", "Projects/B.md"]
    assert review.reviewable("add_link", "Projects/A.md", "W4", by_path, by_title, cfg) is None      # the link target is private
    assert review.reviewable("add_tag", "Payroll/W4.md", "", by_path, by_title, cfg) is None         # the source is private
    assert review.reviewable("add_link", "Projects/A.md", "Missing", by_path, by_title, cfg) is None


def _setup(tmp_path, monkeypatch, reply):
    home, vault = tmp_path / "home", tmp_path / "v"
    home.mkdir(); (vault / "Projects").mkdir(parents=True); (vault / "Payroll").mkdir()
    (vault / "Projects/A.md").write_text("---\ntags: [x]\n---\nalpha plan notes\n"); (vault / "Projects/B.md").write_text("beta plan notes\n")
    (vault / "Payroll/W4.md").write_text("TOP SECRET SALARY\n")
    (home / "config.json").write_text(json.dumps({"review_rejections": True, "no_llm_folders": ["Payroll"], "llm_model": "test-model"}))
    st = DecisionStore(str(home / "state.db"))
    rows = []
    for src, dst in (("Projects/A.md", "B"), ("Projects/A.md", "W4")):
        p = Proposal(f"link:{src}->{dst}", "add_link", src, "r", {"link": dst}, 0.6, evidence={"score": 0.6}); p.status = "rejected"; rows.append(p)
    priv = Proposal("link:Payroll/W4.md->A", "add_link", "Payroll/W4.md", "r", {"link": "A"}, 0.6); priv.status = "private_rejected"; rows.append(priv)
    st.record(rows); st.close()
    sent = []

    class Client:
        class messages:
            @staticmethod
            def create(**kw):
                sent.append(kw)
                return reply
    monkeypatch.setattr(a, "_anthropic", lambda: Client)
    return str(home), str(vault), sent


def test_review_sends_only_non_private_rejections_and_stores_the_answer(tmp_path, monkeypatch):
    home, vault, sent = _setup(tmp_path, monkeypatch, _msg())
    assert a.review_rejections_activity.__wrapped__(home, vault) == {"weak-signal": 1}
    assert len(sent) == 1                                                                          # the W4 link and the auto-private one were not sent
    payload = json.dumps(sent[0], ensure_ascii=False)
    assert "TOP SECRET" not in payload and "W4" not in payload and "alpha plan notes" in payload and "<note>" in payload
    assert sent[0]["model"] == "test-model"
    st = DecisionStore(str(tmp_path / "home" / "state.db"))
    assert [r[1] for r in st.reviews()] == ["weak-signal"]
    assert st.why("link:Projects/A.md->B")[0]["review"]["gap"] == "weak-signal"
    assert a.review_rejections_activity.__wrapped__(home, vault) == {}                             # already reviewed: nothing more is sent
    assert len(sent) == 1


def test_review_is_off_unless_configured(tmp_path, monkeypatch):
    home, vault, sent = _setup(tmp_path, monkeypatch, _msg())
    (tmp_path / "home" / "config.json").write_text(json.dumps({"no_llm_folders": ["Payroll"]}))
    assert a.review_rejections_activity.__wrapped__(home, vault) == {} and sent == []


def test_a_model_failure_leaves_the_rejection_for_the_next_run(tmp_path, monkeypatch):
    home, vault, sent = _setup(tmp_path, monkeypatch, NS(stop_reason="end_turn", content=[NS(type="text", text="not json")]))
    assert a.review_rejections_activity.__wrapped__(home, vault) == {}
    assert len(DecisionStore(str(tmp_path / "home" / "state.db")).unreviewed_rejections()) == 2


def _ev(kind, name=None, wtc=0, eid=1):
    e = NS(event_type=kind, event_id=eid, activity_task_scheduled_event_attributes=NS(activity_type=NS(name=name or ""), workflow_task_completed_event_id=wtc))
    return e


def test_reset_point_is_the_workflow_task_before_the_first_planning_activity():
    S = EventType.EVENT_TYPE_ACTIVITY_TASK_SCHEDULED
    events = [_ev(EventType.EVENT_TYPE_WORKFLOW_EXECUTION_STARTED), _ev(S, "resolve_input_activity", 4), _ev(S, "index_vault_activity", 9), _ev(S, "plan_links_activity", 14)]
    assert reset_point(events) == 9                                                                # resolve_input is not planning; indexing is
    assert reset_point(events[:2]) is None


async def test_search_attributes_register_once_and_tag_a_run(tmp_path):
    try:
        env = await WorkflowEnvironment.start_time_skipping()
    except Exception as e:
        pytest.skip(str(e))
    async with env:
        try:
            added = await attributes.ensure(env.client)
        except Exception as e:  # noqa: BLE001
            pytest.skip(f"test server cannot register attributes: {e}")
        assert set(added) <= set(attributes.ALL) and await attributes.ensure(env.client) == []      # idempotent
        v = tmp_path / "v"; v.mkdir(); (v / "a.md").write_text("---\ntitle: A\n---\nbody\n")
        inp = ReorgInput(str(v), mode="frontmatter", state_path=str(tmp_path / "s.db"), approval_timeout_days=1, search_attributes=True,
                         config=DriftConfig(frontmatter_defaults={"status": "current"}))
        acts = [a.plan_frontmatter_activity, a.filter_rejected_activity, a.filter_pending_activity, a.register_pending_activity,
                a.clear_pending_activity, a.record_decisions_activity, a.auto_reject_activity, a.log_would_auto_activity, a.calibrated_floors_activity]
        async with Worker(env.client, task_queue=SLOW_QUEUE, workflows=[ReorgPlanWorkflow, ApprovalWorkflow], activities=acts):
            wid = str(uuid.uuid4())
            h = await env.client.start_workflow(ReorgPlanWorkflow.run, inp, id=wid, task_queue=SLOW_QUEUE)
            await h.result()
            tsa = (await h.describe()).typed_search_attributes
            assert tsa.get(attributes.JOB) == "frontmatter" and "needs-review" in tsa.get(attributes.OUTCOMES) and "set_frontmatter" in tsa.get(attributes.ACTIONS)
