import asyncio, json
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


def test_digest_has_titles_and_reasons_but_never_proposed_text():
    props = [fm(f"People/n{i}.md") for i in range(7)] + [add("Hub.md", "Meetings/IT sync.md")]
    text, blocks = sn.build_digest_message(props, CFG)
    dump = json.dumps(blocks, ensure_ascii=False)
    assert text == "Gardener: 8 proposals waiting for review"
    assert "n0" in dump and "n6" in dump and "add status: current" in dump and "more" not in dump  # whole group visible
    big = [fm(f"People/long-note-name-{i:04d}.md") for i in range(400)]
    assert "…and" in json.dumps(sn.build_digest_message(big, CFG)[1], ensure_ascii=False)
    assert all(len(b["text"]["text"]) <= 3000 for b in sn.build_digest_message(big, CFG)[1] if b["type"] == "section")
    assert "salary" not in dump and "$250,000" not in dump and SECRET not in dump  # addendum text never leaves the machine
    buttons = [e for b in blocks if b["type"] == "actions" for e in b["elements"]]
    assert {e["action_id"] for e in buttons} == {"gardener_approve", "gardener_reject", "gardener_details"}
    assert all("k" in json.loads(e["value"]) and "wf" not in json.loads(e["value"]) for e in buttons)  # a key, never a workflow id
    assert len(json.dumps(blocks)) < 40000 and len(blocks) <= 50
    assert sn.build_digest_message([], CFG)[0] == "Gardener: nothing waiting for review"


def link(src, dst, conf): return Proposal(f"link:{src}->{dst}", "add_link", src, f"{dst} looks related (semantic 0.8)", {"link": dst, "judged": True}, conf)
def tag(path, t, conf, new=False): return Proposal(f"tag:{path}#{t}", "add_tag", path, "folder 80%", {"tag": t, "new": new}, conf)


def test_digest_groups_by_kind_not_by_note_and_offers_one_high_confidence_button():
    props = [link(f"A/n{i % 7}.md", f"T{i}", 0.9) for i in range(18)] + [link("A/x.md", "Y", 0.5)] + [tag("A/t.md", "temporal", 0.95), tag("A/t.md", "foo", 0.9, new=True)]
    props += [Proposal("move:i/a.md", "move", "i/a.md", "r", {"to": "Projects/a.md"}, 0.9)]
    _, blocks = sn.build_digest_message(props, CFG)
    sections = [b["text"]["text"] for b in blocks if b["type"] == "section"]
    assert sum(t.startswith("*Links* (18 across 7 notes)") for t in sections) == 1       # one row for 18 links, not 18 rows
    assert any(t.startswith("*Links (needs a look)* (1") for t in sections) and any(t.startswith("*Tags* (1") for t in sections)
    assert any(t.startswith("*New tag #foo* (1") for t in sections)                       # a new tag gets its own named row, never bulk-high
    assert any("*#temporal* (1 note)" in t for t in sections) and any("→ Projects/" in t for t in sections)   # rows name the value being decided
    assert any(t.startswith("*Moves* (1)") for t in sections)                             # moves get a bulk row too, outside the top button
    assert len(sections) == 5
    top = blocks[1]["elements"][0]
    assert top["text"]["text"] == "Approve all high-confidence (19)" and json.loads(top["value"]) == {"k": "all:high"}
    assert "Approve all high-confidence" not in json.dumps(sn.build_digest_message(props[:18], CFG)[1])   # one kind: its own button is enough


def test_remember_digest_supersedes_the_previous_message(tmp_path):
    calls = []
    client = NS(chat_update=lambda **kw: calls.append(kw))
    f = str(tmp_path / "digest.json")
    sn.remember_digest(client, "C1", "1.0", f)
    assert calls == [] and json.loads((tmp_path / "digest.json").read_text()) == {"channel": "C1", "ts": "1.0", "shown": {}, "opened": []}
    sn.remember_digest(client, "C1", "2.0", f)
    assert len(calls) == 1 and calls[0]["ts"] == "1.0" and "superseded" in calls[0]["text"].lower()
    assert json.loads((tmp_path / "digest.json").read_text())["ts"] == "2.0"
    sn.remember_digest(NS(chat_update=lambda **kw: (_ for _ in ()).throw(RuntimeError("message_not_found"))), "C1", "3.0", f)  # never raises


def test_details_show_every_proposal_but_never_addendum_text():
    props = [fm(f"People/n{i}.md") for i in range(40)] + [add("Hub.md", "Meetings/IT sync.md")]
    posts = sn.build_details_messages("g", props)
    dump = json.dumps(posts, ensure_ascii=False)
    assert all(len(b["text"]["text"]) <= 3000 for _, bl in posts for b in bl)
    assert "People/n0.md" in dump and "People/n39.md" in dump and "set status=current" in dump and "Hub.md" in dump
    assert SECRET not in dump and "text not shown in Slack" in dump
    _, blocks = sn.build_digest_message(props, CFG)
    assert {"gardener_approve", "gardener_reject", "gardener_details"} <= {e["action_id"] for b in blocks if b["type"] == "actions" for e in b["elements"]}


def test_private_folder_proposals_are_summarised_not_named_and_have_no_buttons():
    props = [fm("Payroll and Tax/Form W-4.md"), add("Hub.md", "Payroll and Tax/Secret.md"), fm("People/Ann.md"),
             Proposal("link:a->b", "add_link", "People/Ann.md", "r", {"link": "Form W-4", "link_path": "Payroll and Tax/Form W-4.md"})]
    text, blocks = sn.build_digest_message(props, CFG)
    dump = json.dumps(blocks, ensure_ascii=False)
    assert "W-4" not in dump and "Secret" not in dump and "Hub" not in dump
    assert "3 proposal(s) touch private folders" in dump and "Ann" in dump


def test_caps_groups_and_result_message():
    props = [Proposal(f"x:{i}", f"custom{i}", f"inbox/n{i}.md", "r", {}) for i in range(25)]   # 25 groups with distinct labels (risky: all get rows up to the cap)
    _, blocks = sn.build_digest_message(props, DriftConfig())
    assert sum(1 for b in blocks if b["type"] == "actions") == sn.MAX_ROWS and "more group(s)" in json.dumps(blocks) and len(blocks) <= 50
    many = [link(f"A/n{i}.md", f"T{i}", 0.9) for i in range(3)] + [tag(f"A/t{i}.md", f"t{i}", 0.9) for i in range(3)] + [fm("A/f.md")]
    moves = [Proposal("move:i/a.md", "move", "i/a.md", "r", {"to": "Projects/a.md"}, 0.9)]
    groups, rows, _, _ = sn.digest_layout(many + moves, DriftConfig())
    assert "moves:high" in rows                                                                  # a risky row is never pushed off by ordinary ones
    t, b = sn.build_result_message("wf-4", {"a": "applied", "b": "applied", "c": "skipped:changed_since_plan"}, "")
    assert "2 applied" in t and "1 skipped" in t
    t, b = sn.build_result_message("wf-4", {"tag:a.md#x": "applied", "tag:b.md#x": "applied", "rename:c.md#a->b": "applied", "link:d->e": "skipped:x"}, "")
    assert "(2 tags, 1 tag renames)" in json.dumps(b) or "(1 tag renames, 2 tags)" in json.dumps(b)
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
    async def query(self, q, **kw): return self.pending
    async def signal(self, s, d): self.signals.append(d)


class FakeTemporal:
    """Just enough of a Temporal client: the running approval workflows and their handles."""
    def __init__(self, wfs): self.wfs = wfs
    def list_workflows(self, query):
        async def gen():
            for wf_id in self.wfs: yield NS(id=wf_id)
        return gen()
    def get_workflow_handle(self, wf_id): return self.wfs[wf_id]


async def test_one_click_decides_the_kind_in_every_open_workflow_and_skips_private_ones():
    w1 = FakeHandle([link("People/a.md", "B", 0.9), link("People/b.md", "C", 0.9), link("Payroll and Tax/w4.md", "D", 0.9), add("Hub.md", "m.md")])
    w2 = FakeHandle([link("People/c.md", "E", 0.9), link("People/d.md", "F", 0.4), tag("People/e.md", "temporal", 0.9)])
    t = FakeTemporal({"wf1": w1, "wf2": w2})
    every = w1.pending + w2.pending
    shown = sn.digest_shown(every, CFG)                                                          # what the posted digest displayed
    decided, unseen = await bot.decide(t, "links:high", True, CFG, shown["links:high"])
    assert unseen == 0
    assert sorted(decided) == ["link:People/a.md->B", "link:People/b.md->C", "link:People/c.md->E"]      # private one untouched, low tier untouched
    assert w1.signals[0].ids == ["link:People/a.md->B", "link:People/b.md->C"] and w2.signals[0].ids == ["link:People/c.md->E"]
    assert w1.signals[0].approve is True
    w1.signals.clear(); w2.signals.clear()
    assert sorted((await bot.decide(t, "all:high", False, CFG, shown["all:high"]))[0]) == sorted(
        ["link:People/a.md->B", "link:People/b.md->C", "link:People/c.md->E", "tag:People/e.md#temporal"])  # all bulk kinds, never the addendum
    assert not any(i.startswith("addendum") for h in (w1, w2) for s in h.signals for i in s.ids) and w2.signals[0].approve is False
    assert await bot.decide(FakeTemporal({}), "links:high", True, CFG, shown["links:high"]) == ([], 0)


async def test_a_click_decides_only_what_the_digest_showed():
    w1 = FakeHandle([link("People/a.md", "B", 0.9), link("People/b.md", "C", 0.9)])
    t = FakeTemporal({"wf1": w1})
    shown = sn.digest_shown(w1.pending, CFG)["links:high"]
    w1.pending.append(link("People/late.md", "Z", 0.9))                                           # arrived after the digest was posted
    decided, unseen = await bot.decide(t, "links:high", True, CFG, shown)
    assert sorted(decided) == ["link:People/a.md->B", "link:People/b.md->C"] and unseen == 1
    assert "link:People/late.md->Z" not in w1.signals[0].ids


async def test_digest_after_a_click_leaves_out_what_was_just_decided():
    w1 = FakeHandle([link("People/a.md", "B", 0.9), tag("People/e.md", "temporal", 0.9)])
    text, blocks, shown = await bot.current_digest(FakeTemporal({"wf1": w1}), CFG, {"link:People/a.md->B"}, "Approved 1")
    assert "link:People/a.md->B" not in json.dumps(shown)
    dump = json.dumps(blocks)
    assert text == "Gardener: 1 proposal waiting for review" and "Approved 1" in dump and "People/a.md" not in dump and "a" in dump
    assert "Tags" in dump and "Links" not in dump


def test_button_values_are_keys_and_old_messages_are_recognised():
    assert bot.parse_key(json.dumps({"k": "links:high"})) == "links:high"
    assert bot.parse_key(json.dumps({"wf": "w", "g": "set status=current"})) == ""                  # a message from before the digest


async def test_notify_digest_merges_other_open_workflows_and_dedupes(monkeypatch, tmp_path):
    sent = {}
    fake = NS(chat_postMessage=lambda **kw: sent.update(kw) or {"channel": "C1", "ts": "9.0"}, chat_update=lambda **kw: None, conversations_open=None)
    monkeypatch.setattr(sn, "make_client", lambda env=None: fake)
    monkeypatch.setattr(sn, "DIGEST_FILE", str(tmp_path / "d.json"))
    monkeypatch.setattr(a.activity, "client", lambda: object())

    async def others(client, skip=""):
        assert skip == "wf-now"
        return {"wf-other": [link("People/z.md", "Z", 0.9), tag("People/e.md", "temporal", 0.9)]}
    monkeypatch.setattr(a.digest, "pending_by_wf", others)
    assert await a.notify_proposals_activity(DriftConfig(), "C1", "wf-now", [link("People/a.md", "B", 0.9), tag("People/e.md", "temporal", 0.9)]) is True
    dump = json.dumps(sent["blocks"])
    assert sent["text"] == "Gardener: 3 proposals waiting for review"            # a, z and one tag: the duplicate tag proposal counts once
    assert "*Links* (2" in dump and "*Tags* (1" in dump
    st = json.loads((tmp_path / "d.json").read_text())
    assert st["channel"] == "C1" and st["ts"] == "9.0" and sorted(st["shown"]["links:high"]) == ["link:People/a.md->B", "link:People/z.md->Z"]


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
                   Worker(env.client, task_queue=WRITE_QUEUE, activities=[a.snapshot_activity, a.conflicts_activity, a.apply_batch_activity, a.apply_snapshotted_batch_activity, fake_settle]):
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
                   Worker(env.client, task_queue=WRITE_QUEUE, activities=[a.snapshot_activity, a.conflicts_activity, a.apply_batch_activity, a.apply_snapshotted_batch_activity, a.settle_activity]):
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
            assert sorted(p.id for p in await h.query(ApprovalWorkflow.pending)) == ["fm:a.md"]   # the private note is never even proposed


async def test_without_slack_private_notes_are_never_proposed_and_approval_completes(tmp_path):
    """CLI-only use: nothing flips a private proposal to rejected, so the planners must not create one (it would hold the approval open)."""
    from gardener.workflows import Decision
    v = tmp_path / "v"; (v / "Payroll and Tax").mkdir(parents=True)
    (v / "a.md").write_text("---\ntitle: A\n---\nbody\n")
    private = v / "Payroll and Tax" / "w4.md"
    private.write_text("---\ntitle: W4\n---\nbody\n")
    before = private.read_bytes()
    try:
        env = await WorkflowEnvironment.start_time_skipping()
    except Exception as e:
        pytest.skip(str(e))
    inp = ReorgInput(str(v), mode="frontmatter", sync_check=False, git_dir=str(tmp_path / "s.git"), batch_size=1, approval_timeout_days=1,
                     config=DriftConfig(frontmatter_defaults={"status": "current"}, no_llm_folders=["Payroll and Tax"]))
    async with env:
        async with Worker(env.client, task_queue=SLOW_QUEUE, workflows=[ReorgPlanWorkflow, ApprovalWorkflow, ApplyBatchesWorkflow],
                          activities=[a.plan_frontmatter_activity, a.filter_rejected_activity, a.filter_pending_activity, a.register_pending_activity, a.clear_pending_activity, a.record_decisions_activity]), \
                   Worker(env.client, task_queue=WRITE_QUEUE, activities=[a.snapshot_activity, a.conflicts_activity, a.apply_batch_activity, a.apply_snapshotted_batch_activity, a.settle_activity]):
            h = await start_plan(env, inp)
            pend = await h.query(ApprovalWorkflow.pending)
            assert [p.id for p in pend] == ["fm:a.md"]
            await h.signal(ApprovalWorkflow.decide, Decision(["fm:a.md"], True))
            approved = await asyncio.wait_for(h.result(), 30)     # completes: nothing private is left pending
    assert [p.id for p in approved] == ["fm:a.md"] and "status: current" in (v / "a.md").read_text()
    assert private.read_bytes() == before


def test_links_never_touch_private_notes():
    from gardener.planner import plan_links
    from gardener.models import Note
    cfg = DriftConfig(no_llm_folders=["Private"])
    notes = [Note("A.md", "A", tags=["x"]), Note("B.md", "B", tags=["x"]), Note("Private/S.md", "S", tags=["x"])]

    class S:
        def related(self, n, limit=10):
            from types import SimpleNamespace as NS
            return [NS(target=t.title, score=0.9, signals={"tags": 1}) for t in notes if t.title != n.title]
    out = plan_links(notes, S(), cfg=cfg)
    assert {p.id for p in out} == {"link:A.md->B", "link:B.md->A"}          # no link from or to the private note


async def test_approve_without_an_id_works_across_every_open_approval():
    from gardener import approve
    w1 = FakeHandle([link("People/a.md", "B", 0.9), tag("People/b.md", "ai", 0.9)])
    w2 = FakeHandle([link("People/c.md", "E", 0.9)])
    t = FakeTemporal({"a-approve": w1, "b-approve": w2})
    out = await approve.decide_cli(t, ["list"])
    assert "== a-approve" in out and "== b-approve" in out                       # both approvals, labelled
    assert (await approve.decide_cli(t, ["yes"])).startswith("say what to approve")  # never decides blindly
    out = await approve.decide_cli(t, ["yes", "link:*"])
    assert out.startswith("sent yes for 2 proposal(s) across 2 approvals")
    assert "applying now" in out and "1 still waiting in a-approve" in out and "in b-approve" not in out
    assert [d.approve for d in w1.signals + w2.signals] == [True, True] and len(w1.signals[0].ids) == 1
    assert await approve.decide_cli(t, ["no", "--all"]) == "sent no for 3 proposal(s) across 2 approvals"
    assert await approve.decide_cli(t, ["yes", "nothing:*"]) == "nothing matched; `gardener approve list` shows what is waiting"


async def test_approve_with_an_id_only_touches_that_approval():
    from gardener import approve
    w1, w2 = FakeHandle([link("People/a.md", "B", 0.9)]), FakeHandle([link("People/c.md", "E", 0.9)])
    t = FakeTemporal({"a-approve": w1, "b-approve": w2})
    assert (await approve.decide_cli(t, ["yes", "b-approve", "--all"])).startswith("sent yes for 1 proposal(s)\napplying")
    assert not w1.signals and len(w2.signals) == 1
    assert (await approve.decide_cli(t, ["list", "zzz-approve"])).startswith("cannot read zzz-approve")
