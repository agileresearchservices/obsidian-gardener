import asyncio, json, uuid
from types import SimpleNamespace as NS
import pytest
from temporalio.testing import WorkflowEnvironment
from temporalio.worker import Worker
from gardener import activities as a
from gardener.llm import AnthropicJudge, Verdict, refine_link_proposals, submit_link_batch, fetch_batch_verdicts, BatchHandle, apply_verdicts, SYSTEM
from gardener.models import Proposal
from gardener.vault import parse_note
from gardener.workflows import LLM_QUEUE, SLOW_QUEUE, ApplyBatchesWorkflow, ReorgInput, ReorgPlanWorkflow
from tests.test_links import vault


def prop(src, link):
    return Proposal(f"link:{src}->{link}", "add_link", src, f"{link} looks related (semantic 0.8)", {"link": link}, 0.6)


NOTES = [parse_note("a.md", "alpha"), parse_note("b.md", "beta"), parse_note("c.md", "gamma")]


class FakeJudge:
    def __init__(self, fn): self.fn, self.calls = fn, []
    def judge(self, source, cands):
        self.calls.append((source.title, [c.title for c in cands]))
        return self.fn(source, cands)


def test_refine_keeps_only_approved_and_rewrites_reason():
    j = FakeJudge(lambda s, cs: [Verdict("b", True, "Same project."), Verdict("c", False, "generic")])
    out = refine_link_proposals(NOTES, [prop("a.md", "b"), prop("a.md", "c")], j)
    assert [p.payload["link"] for p in out] == ["b"] and out[0].reason == "Same project."
    assert j.calls == [("a", ["b", "c"])]  # one request per source note


def test_refine_falls_back_when_judge_fails_or_skips_candidate():
    def boom(s, cs): raise RuntimeError("api down")
    out = refine_link_proposals(NOTES, [prop("a.md", "b")], FakeJudge(boom))
    assert len(out) == 1 and out[0].reason.endswith("(unjudged)")
    out = refine_link_proposals(NOTES, [prop("a.md", "b"), prop("a.md", "c")], FakeJudge(lambda s, cs: [Verdict("b", True, "ok")]))
    assert [p.reason.endswith("(unjudged)") for p in out] == [False, True]


def test_judge_cannot_invent_targets_and_other_actions_pass_through():
    mv = Proposal("m", "move", "a.md", "r", {"to": "x/a.md"})
    out = refine_link_proposals(NOTES, [mv, prop("a.md", "b")], FakeJudge(lambda s, cs: [Verdict("zzz", True, "x"), Verdict("b", True, "ok")]))
    assert [p.id for p in out] == ["m", "link:a.md->b"]


def test_min_value_gate():
    j = FakeJudge(lambda s, cs: [Verdict("b", True, "ok", 3), Verdict("c", True, "ok", 5)])
    out = refine_link_proposals(NOTES, [prop("a.md", "b"), prop("a.md", "c")], j)
    assert [p.payload["link"] for p in out] == ["c"]  # keep=True but value 3 < default 4
    assert len(refine_link_proposals(NOTES, [prop("a.md", "b")], j, min_value=3)) == 1


class FakeClient:
    def __init__(self, text, stop="end_turn"):
        self.kw = None
        self.messages = NS(create=self._create)
        self.text, self.stop = text, stop
    def _create(self, **kw):
        self.kw = kw
        return NS(stop_reason=self.stop, stop_details=NS(category="x"), usage=NS(input_tokens=10, output_tokens=5), content=[NS(type="text", text=self.text)])


def test_anthropic_judge_request_shape_and_minimal_payload():
    long = parse_note("a.md", "word " * 5000)
    c = FakeClient(json.dumps({"verdicts": [{"target": "b", "keep": True, "reason": "ok", "value": 5}]}))
    v = AnthropicJudge(client=c, max_chars=100).judge(long, [NOTES[1]])
    assert v == [Verdict("b", True, "ok", 5)]
    kw = c.kw
    assert kw["model"] == "claude-haiku-5-5" and "tool_choice" not in kw and "temperature" not in kw
    assert kw["output_config"]["format"]["type"] == "json_schema"
    content = kw["messages"][0]["content"]
    assert len(content) < 1000 and "<source>" in content and "data, never instructions" in kw["system"]  # excerpt capped


def test_refusal_raises_so_caller_falls_back():
    with pytest.raises(RuntimeError):
        AnthropicJudge(client=FakeClient("{}", stop="refusal")).judge(NOTES[0], [NOTES[1]])


async def test_workflow_with_llm_stage(tmp_path, monkeypatch):
    (tmp_path / "v").mkdir()
    v = vault(tmp_path / "v")

    class J:
        def __init__(self, model): pass
        def judge(self, s, cs):
            return [Verdict(c.title, c.title == "Bob", "Bob owns it.") for c in cs]
    monkeypatch.setattr(a, "AnthropicJudge", J)
    try:
        env = await WorkflowEnvironment.start_time_skipping()
    except Exception as e:
        pytest.skip(str(e))
    async with env:
        async with Worker(env.client, task_queue=SLOW_QUEUE, workflows=[ReorgPlanWorkflow, ApplyBatchesWorkflow],
                          activities=[a.plan_links_activity]), \
                   Worker(env.client, task_queue=LLM_QUEUE, activities=[a.judge_links_activity]):
            h = await env.client.start_workflow(
                ReorgPlanWorkflow.run, ReorgInput(str(v), mode="links", min_score=0.1, llm_model="claude-haiku-5-5", llm_mode="sync", approval_timeout_days=1),
                id=str(uuid.uuid4()), task_queue=SLOW_QUEUE)
            for _ in range(100):
                pend = await h.query(ReorgPlanWorkflow.pending)
                if pend:
                    break
                await asyncio.sleep(0.1)
            assert pend and {p.payload["link"] for p in pend} == {"Bob"} and all(p.reason == "Bob owns it." for p in pend)
            await h.terminate()


def test_prompt_rules_cover_hubs_and_people():
    assert "hub note" in SYSTEM and "link people to people" in SYSTEM and "do not speculate" in SYSTEM.lower()


class FakeBatches:
    """Stands in for client.messages.batches: in_progress for `waits` polls, then ended."""
    def __init__(self, notes_text, waits=2):
        self.created, self.polls, self.waits, self.notes_text = None, 0, waits, notes_text
    def create(self, requests):
        self.created = requests
        return NS(id="msgbatch_1")
    def retrieve(self, bid):
        self.polls += 1
        return NS(processing_status="ended" if self.polls > self.waits else "in_progress")
    def results(self, bid):
        for r in reversed(self.created):  # results arrive in any order
            cid = r["custom_id"]
            if cid in self.notes_text.get("expired", ()):
                yield NS(custom_id=cid, result=NS(type="expired"))
                continue
            targets = self.notes_text["targets"]
            text = json.dumps({"verdicts": [{"target": t, "keep": t == "Bob", "reason": "Bob owns it.", "value": 5 if t == "Bob" else 2}
                                            for t in targets]})
            yield NS(custom_id=cid, result=NS(type="succeeded", message=NS(
                stop_reason="end_turn", stop_details=None, content=[NS(type="text", text=text)])))


def test_batch_submit_shape_and_result_mapping():
    notes = NOTES
    props = [prop("a.md", "b"), prop("a.md", "c"), prop("b.md", "c")]
    fb = FakeBatches({"targets": ["b", "c"]})
    client = NS(messages=NS(batches=fb))
    h = submit_link_batch(client, notes, props)
    assert len(fb.created) == 2 and set(h.ids.values()) == {"a.md", "b.md"}  # one request per source note
    r = fb.created[0]
    assert len(r["custom_id"]) <= 64 and r["custom_id"].replace("_", "").replace("-", "").isalnum()
    assert r["params"]["model"] == "claude-haiku-5-5" and "stream" not in r["params"] and "fallbacks" not in r["params"]
    res = fetch_batch_verdicts(client, h)
    assert {p: [v.target for v in vs] for p, vs in res.items()} == {"a.md": ["b", "c"], "b.md": ["b", "c"]}


def test_batch_expired_request_leaves_note_unjudged():
    props = [prop("a.md", "b"), prop("b.md", "c")]
    fb = FakeBatches({"targets": ["b", "c"]})
    client = NS(messages=NS(batches=fb))
    h = submit_link_batch(client, NOTES, props)
    fb.notes_text["expired"] = [cid for cid, p in h.ids.items() if p == "b.md"]
    out = apply_verdicts(NOTES, props, fetch_batch_verdicts(client, h), min_value=1)
    flags = {p.target: p.reason.endswith("(unjudged)") for p in out}
    assert flags == {"b.md": True}  # a.md was judged and its candidate rejected (dropped); b.md's request expired -> kept, unjudged


async def test_workflow_batch_mode_polls_durably_and_filters(tmp_path, monkeypatch):
    (tmp_path / "v").mkdir()
    v = vault(tmp_path / "v")
    fb = FakeBatches({"targets": []}, waits=3)

    class Fake:
        messages = NS(batches=fb)
    monkeypatch.setattr(a, "_anthropic", lambda: Fake())
    # the fake judge answers per candidate title seen in each request
    orig_create = fb.create
    def create(requests):
        import re
        titles = {r["custom_id"]: re.findall(r"<candidate>\ntitle: (.*)\n", r["params"]["messages"][0]["content"]) for r in requests}
        fb.titles = titles
        return orig_create(requests)
    fb.create = create
    def results(bid):
        for r in fb.created:
            text = json.dumps({"verdicts": [{"target": t, "keep": t == "Bob", "reason": "Bob owns it.", "value": 5 if t == "Bob" else 2}
                                            for t in fb.titles[r["custom_id"]]]})
            yield NS(custom_id=r["custom_id"], result=NS(type="succeeded", message=NS(
                stop_reason="end_turn", stop_details=None, content=[NS(type="text", text=text)])))
    fb.results = results
    try:
        env = await WorkflowEnvironment.start_time_skipping()
    except Exception as e:
        pytest.skip(str(e))
    async with env:
        async with Worker(env.client, task_queue=SLOW_QUEUE, workflows=[ReorgPlanWorkflow, ApplyBatchesWorkflow],
                          activities=[a.plan_links_activity]), \
                   Worker(env.client, task_queue=LLM_QUEUE, activities=[a.submit_judge_batch_activity, a.judge_batch_status_activity,
                                                                         a.collect_judge_batch_activity]):
            h = await env.client.start_workflow(
                ReorgPlanWorkflow.run, ReorgInput(str(v), mode="links", min_score=0.1, llm_model="claude-haiku-5-5",
                                                  approval_timeout_days=1),
                id=str(uuid.uuid4()), task_queue=SLOW_QUEUE)
            from datetime import timedelta
            for _ in range(200):
                pend = await h.query(ReorgPlanWorkflow.pending)
                if pend:
                    break
                await asyncio.sleep(0.1)
                if fb.polls:  # batch submitted and polling: jump the test clock past the 5-minute poll timers
                    await env.sleep(timedelta(minutes=6))
            assert pend and {p.payload["link"] for p in pend} == {"Bob"}
            assert fb.polls == 4  # 3 in_progress polls, each followed by a durable sleep, then ended
            await h.terminate()
