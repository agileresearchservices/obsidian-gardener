import asyncio, json, uuid
from types import SimpleNamespace as NS
import pytest
from temporalio import activity
from temporalio.testing import WorkflowEnvironment
from temporalio.worker import Worker
from gardener import activities as a
from gardener import preflight as pf
from gardener import slack_bot as bot
from gardener import slack_notify as sn
from gardener.models import DriftConfig, Proposal
from gardener.workflows import (SLOW_QUEUE, WRITE_QUEUE, ApplyBatchesWorkflow, ReorgInput, ReorgPlanWorkflow)
from gardener.workflows import ApprovalWorkflow
from tests.helpers import start_plan

CFG = DriftConfig(no_llm_folders=["Payroll and Tax"])
SECRET = "Laptop ships Fri Dec 11, salary $250,000"


def fm(path): return Proposal(f"fm:{path}", "set_frontmatter", path, "add status: current", {"set": {"status": "current"}, "expect": {}})
def add(target, src, text=SECRET):
    return Proposal(f"addendum:{target}<-{src}:abc", "add_addendum", target, "The hub states the old ship date, which the source changes.",
                    {"source": "IT sync", "text": text, "impact": "updates", "section": ""})


def test_message_has_titles_and_reasons_but_never_proposed_text():
    props = [fm(f"People/n{i}.md") for i in range(7)] + [add("Hub.md", "Meetings/IT sync.md")]
    text, blocks = sn.build_proposals_message("wf-1", props, CFG)
    dump = json.dumps(blocks, ensure_ascii=False)
    assert text == "Gardener: 8 proposals waiting for review"
    assert "n0" in dump and "n6" in dump and "add status: current" in dump and "more" not in dump  # whole group visible
    big = [fm(f"People/long-note-name-{i:04d}.md") for i in range(400)]
    assert "…and" in json.dumps(sn.build_proposals_message("w", big, CFG)[1], ensure_ascii=False)
    assert all(len(b["text"]["text"]) <= 3000 for b in sn.build_proposals_message("w", big, CFG)[1] if b["type"] == "section")
    assert "salary" not in dump and "$250,000" not in dump and SECRET not in dump  # addendum text never leaves the machine
    buttons = [e for b in blocks if b["type"] == "actions" for e in b["elements"]]
    assert {e["action_id"] for e in buttons} == {"gardener_approve", "gardener_reject", "gardener_details"}
    assert all(json.loads(e["value"])["wf"] == "wf-1" for e in buttons)
    assert len(json.dumps(blocks)) < 40000 and len(blocks) <= 50


def test_details_show_every_proposal_but_never_addendum_text():
    props = [fm(f"People/n{i}.md") for i in range(40)] + [add("Hub.md", "Meetings/IT sync.md")]
    posts = sn.build_details_messages("g", props)
    dump = json.dumps(posts, ensure_ascii=False)
    assert all(len(b["text"]["text"]) <= 3000 for _, bl in posts for b in bl)
    assert "People/n0.md" in dump and "People/n39.md" in dump and "set status=current" in dump and "Hub.md" in dump
    assert SECRET not in dump and "text not shown in Slack" in dump
    _, blocks = sn.build_proposals_message("wf-1", props, CFG)
    assert {"gardener_approve", "gardener_reject", "gardener_details"} <= {e["action_id"] for b in blocks if b["type"] == "actions" for e in b["elements"]}


def test_private_folder_proposals_are_summarised_not_named_and_have_no_buttons():
    props = [fm("Payroll and Tax/Form W-4.md"), add("Hub.md", "Payroll and Tax/Secret.md"), fm("People/Ann.md"),
             Proposal("link:a->b", "add_link", "People/Ann.md", "r", {"link": "Form W-4", "link_path": "Payroll and Tax/Form W-4.md"})]
    text, blocks = sn.build_proposals_message("wf-2", props, CFG)
    dump = json.dumps(blocks, ensure_ascii=False)
    assert "W-4" not in dump and "Secret" not in dump and "Hub" not in dump
    assert "3 proposal(s) touch private folders" in dump and "Ann" in dump


def test_caps_groups_and_result_message():
    props = [Proposal(f"move:{i}", "move", f"inbox/n{i}.md", "r", {"to": f"Folder{i}/n{i}.md"}) for i in range(12)]
    _, blocks = sn.build_proposals_message("wf-3", props, DriftConfig())
    assert sum(1 for b in blocks if b["type"] == "actions") == sn.MAX_GROUPS and "more group(s)" in json.dumps(blocks)
    t, b = sn.build_result_message("wf-4", {"a": "applied", "b": "applied", "c": "skipped:changed_since_plan"}, "")
    assert "2 applied" in t and "1 skipped" in t
    t, b = sn.build_result_message("wf-4", {"a": "applied"}, "conflict copies after batch 1: ['x (conflicted copy).md']")
    assert t.startswith("Gardener HALTED") and "snapshot" in json.dumps(b)


def test_env_file_and_environment_precedence(tmp_path, monkeypatch):
    f = tmp_path / "slack.env"
    f.write_text("# comment\nSLACK_BOT_TOKEN=xoxb-file\nSLACK_ALLOWED_USER='U123'\n")
    monkeypatch.setenv("SLACK_BOT_TOKEN", "xoxb-env")
    env = sn.slack_env(str(f))
    assert env["SLACK_BOT_TOKEN"] == "xoxb-env" and env["SLACK_ALLOWED_USER"] == "U123"


def test_dm_channel_is_opened_for_member_ids():
    calls = []
    c = NS(conversations_open=lambda users: calls.append(users) or {"channel": {"id": "D999"}})
    assert sn.resolve_channel(c, "U123") == "D999" and calls == [["U123"]]
    assert sn.resolve_channel(c, "C555") == "C555"


async def test_notify_activity_never_raises(monkeypatch):
    monkeypatch.setattr(sn, "make_client", lambda env=None: (_ for _ in ()).throw(RuntimeError("no token")))
    assert await a.notify_proposals_activity(DriftConfig(), "C1", "wf", [fm("a.md")]) is False
    sent = {}
    fake = NS(chat_postMessage=lambda **kw: sent.update(kw), conversations_open=None)
    monkeypatch.setattr(sn, "make_client", lambda env=None: fake)
    assert await a.notify_proposals_activity(DriftConfig(), "C1", "wf", [fm("a.md")]) is True
    assert sent["channel"] == "C1" and sent["blocks"]


def test_only_the_allowed_user_may_decide():
    assert bot.authorized("U1", {"SLACK_ALLOWED_USER": "U1"})
    assert not bot.authorized("U2", {"SLACK_ALLOWED_USER": "U1"}) and not bot.authorized("U1", {})


class FakeHandle:
    def __init__(self, pending): self.pending, self.signals = pending, []
    async def query(self, q): return self.pending
    async def signal(self, s, d): self.signals.append(d)


async def test_button_decides_only_visible_proposals_of_its_group():
    pend = [fm("People/a.md"), fm("People/b.md"), fm("Payroll and Tax/w4.md"), add("Hub.md", "m.md")]
    h = FakeHandle(pend)
    n = await bot.decide(h, "set status=current", True, CFG)
    assert n == 2 and h.signals[0].ids == ["fm:People/a.md", "fm:People/b.md"] and h.signals[0].approve is True  # private one untouched
    h2 = FakeHandle([])
    assert await bot.decide(h2, "set status=current", False, CFG) == 0 and h2.signals == []


def test_resolved_blocks_replaces_only_the_clicked_row():
    _, blocks = sn.build_proposals_message("wf", [fm("People/a.md"), add("Hub.md", "m.md")], DriftConfig())
    value = next(e["value"] for b in blocks if b["type"] == "actions" for e in b["elements"])
    out = bot.resolved_blocks(blocks, value, "Approved 1")
    assert sum(1 for b in out if b["type"] == "actions") == 1 and "Approved 1" in json.dumps(out)
    assert bot.parse_value(value)[0] == "wf"


def test_slack_preflight_states():
    assert "slack.env" in pf.check_slack({})[0].detail
    env = {"SLACK_BOT_TOKEN": "b", "SLACK_APP_TOKEN": "a", "SLACK_ALLOWED_USER": "U1"}
    ok = lambda tok: NS(auth_test=lambda: {"user": "gardener", "team": "me"}, apps_connections_open=lambda app_token=None: {"ok": True})
    assert [c.level for c in pf.check_slack(env, ok)] == [pf.OK, pf.OK]
    def bad(tok):
        def boom(*a, **k): raise RuntimeError("invalid_auth")
        return NS(auth_test=boom, apps_connections_open=boom)
    assert [c.level for c in pf.check_slack(env, bad)] == [pf.FAIL, pf.FAIL]


async def test_workflow_notifies_when_proposals_wait_and_after_apply(tmp_path):
    seen = []

    @activity.defn(name="notify_proposals_activity")
    async def fake_prop(cfg: DriftConfig, channel: str, wf_id: str, proposals: list[Proposal]) -> bool:  # type hints: the data converter needs them to rebuild dataclasses
        seen.append(("proposals", channel, [p.id for p in proposals]))
        return True

    @activity.defn(name="notify_result_activity")
    async def fake_result(channel: str, wf_id: str, results: dict[str, str], halted: str) -> bool:
        seen.append(("result", channel, sorted(results.values()), halted))
        return True

    @activity.defn(name="settle_activity")  # real one compares file mtimes to wall-clock, which time-skipping doesn't advance
    async def fake_settle(vault_path: str, baseline: list[str], quiet_seconds: float) -> list[str]:
        return ["settled"]

    v = tmp_path / "v"; v.mkdir()
    (v / "a.md").write_text("---\ntitle: A\n---\nbody\n")
    try:
        env = await WorkflowEnvironment.start_time_skipping()
    except Exception as e:
        pytest.skip(str(e))
    inp = ReorgInput(str(v), mode="frontmatter", config=DriftConfig(frontmatter_defaults={"status": "current"}), slack_channel="C1",
                     git_dir=str(tmp_path / "s.git"), batch_size=5, approval_timeout_days=1)
    from gardener.workflows import Decision
    async with env:
        async with Worker(env.client, task_queue=SLOW_QUEUE, workflows=[ReorgPlanWorkflow, ApprovalWorkflow, ApplyBatchesWorkflow],
                          activities=[a.plan_frontmatter_activity, a.filter_rejected_activity, a.filter_pending_activity, a.register_pending_activity, a.clear_pending_activity, a.record_decisions_activity, fake_prop, fake_result]), \
                   Worker(env.client, task_queue=WRITE_QUEUE, activities=[a.snapshot_activity, a.conflicts_activity, a.apply_batch_activity, fake_settle]):
            h = await start_plan(env, inp)
            async def wait_pending():
                while not await h.query(ApprovalWorkflow.pending): await asyncio.sleep(0.05)
            await asyncio.wait_for(wait_pending(), timeout=30)
            await h.signal(ApprovalWorkflow.decide, Decision(["fm:a.md"], True))
            await asyncio.wait_for(h.result(), timeout=30)
    assert seen == [("proposals", "C1", ["fm:a.md"]), ("result", "C1", ["applied"], "")]


async def test_hidden_proposals_are_auto_rejected_and_sync_check_off_skips_the_wait(tmp_path):
    from gardener.workflows import Decision
    notified = []

    @activity.defn(name="notify_proposals_activity")
    async def fake_prop(cfg: DriftConfig, channel: str, wf_id: str, proposals: list[Proposal]) -> bool:
        notified.append([p.id for p in proposals]); return True

    @activity.defn(name="notify_result_activity")
    async def fake_result(channel: str, wf_id: str, results: dict, halted: str) -> bool:
        notified.append(("result", halted)); return True

    v = tmp_path / "v"; (v / "Payroll and Tax").mkdir(parents=True)
    (v / "a.md").write_text("---\ntitle: A\n---\nbody\n")
    (v / "Payroll and Tax" / "w4.md").write_text("---\ntitle: W4\n---\nbody\n")
    try:
        env = await WorkflowEnvironment.start_time_skipping()
    except Exception as e:
        pytest.skip(str(e))
    inp = ReorgInput(str(v), mode="frontmatter", slack_channel="C1", sync_check=False, git_dir=str(tmp_path / "s.git"), batch_size=1,
                     approval_timeout_days=1, config=DriftConfig(frontmatter_defaults={"status": "current"}, no_llm_folders=["Payroll and Tax"]))
    async with env:
        async with Worker(env.client, task_queue=SLOW_QUEUE, workflows=[ReorgPlanWorkflow, ApprovalWorkflow, ApplyBatchesWorkflow],
                          activities=[a.plan_frontmatter_activity, a.filter_rejected_activity, a.filter_pending_activity, a.register_pending_activity, a.clear_pending_activity, a.record_decisions_activity, fake_prop, fake_result]), \
                   Worker(env.client, task_queue=WRITE_QUEUE, activities=[a.snapshot_activity, a.conflicts_activity, a.apply_batch_activity, a.settle_activity]):
            h = await start_plan(env, inp)
            async def wait_pending():
                while not await h.query(ApprovalWorkflow.pending): await asyncio.sleep(0.1)
            await asyncio.wait_for(wait_pending(), 30)
            pend = [p.id for p in await h.query(ApprovalWorkflow.pending)]
            assert pend == ["fm:a.md"]  # the never-send one was rejected as soon as the post went out
            await h.signal(ApprovalWorkflow.decide, Decision(["fm:a.md"], True))
            approved = await asyncio.wait_for(h.result(), 30)
    assert [p.id for p in approved] == ["fm:a.md"] and notified[-1] == ("result", "")
    assert "status: current" in (v / "a.md").read_text() and "status" not in (v / "Payroll and Tax" / "w4.md").read_text()


async def test_failed_slack_post_leaves_hidden_proposals_pending(tmp_path):
    @activity.defn(name="notify_proposals_activity")
    async def down(cfg: DriftConfig, channel: str, wf_id: str, proposals: list[Proposal]) -> bool:
        return False  # Slack outage

    v = tmp_path / "v"; (v / "Payroll and Tax").mkdir(parents=True)
    (v / "a.md").write_text("---\ntitle: A\n---\nbody\n")
    (v / "Payroll and Tax" / "w4.md").write_text("---\ntitle: W4\n---\nbody\n")
    try:
        env = await WorkflowEnvironment.start_time_skipping()
    except Exception as e:
        pytest.skip(str(e))
    inp = ReorgInput(str(v), mode="frontmatter", slack_channel="C1", approval_timeout_days=1,
                     config=DriftConfig(frontmatter_defaults={"status": "current"}, no_llm_folders=["Payroll and Tax"]))
    async with env:
        async with Worker(env.client, task_queue=SLOW_QUEUE, workflows=[ReorgPlanWorkflow, ApprovalWorkflow, ApplyBatchesWorkflow],
                          activities=[a.plan_frontmatter_activity, a.filter_rejected_activity, a.filter_pending_activity, a.register_pending_activity, a.clear_pending_activity, a.record_decisions_activity, down]):
            h = await start_plan(env, inp)
            async def wait_pending():
                while not await h.query(ApprovalWorkflow.pending): await asyncio.sleep(0.1)
            await asyncio.wait_for(wait_pending(), 30)
            await asyncio.sleep(0.5)
            assert sorted(p.id for p in await h.query(ApprovalWorkflow.pending)) == ["fm:Payroll and Tax/w4.md", "fm:a.md"]
