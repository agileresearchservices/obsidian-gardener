import json, re
from types import SimpleNamespace as NS
import pytest
from gardener import activities as a, llm
from gardener.llm import (SYSTEM, Verdict, VerdictCache, apply_verdicts, build_prompt, fetch_batch_verdicts, merge,
                          parse_message, partition, remember, request_params, submit_link_batch)
from gardener.models import DriftConfig, Proposal
from gardener.vault import parse_note
from gardener.decisions import DecisionStore
from gardener.workflows import ReorgInput
from tests.helpers import gardening
from tests.test_links import vault


def prop(src, link):
    return Proposal(f"link:{src}->{link}", "add_link", src, f"{link} looks related (semantic 0.8)", {"link": link}, 0.6)


NOTES = [parse_note("a.md", "alpha"), parse_note("b.md", "beta"), parse_note("c.md", "gamma")]


def V(target, keep=True, reason="ok", value=5):
    return Verdict(target, keep, reason, value)


def test_apply_verdicts_keeps_only_approved_and_rewrites_reason():
    out = apply_verdicts(NOTES, [prop("a.md", "b"), prop("a.md", "c")], {"a.md": [V("b", True, "Same project."), V("c", False, "generic")]})
    assert [p.payload["link"] for p in out] == ["b"] and out[0].reason == "Same project."


def test_apply_verdicts_falls_back_when_the_judge_failed_or_skipped_a_candidate():
    out = apply_verdicts(NOTES, [prop("a.md", "b")], {"a.md": None})          # request errored or expired
    assert len(out) == 1 and out[0].reason.endswith("(unjudged)")
    out = apply_verdicts(NOTES, [prop("a.md", "b"), prop("a.md", "c")], {"a.md": [V("b")]})
    assert [p.reason.endswith("(unjudged)") for p in out] == [False, True]


def test_judge_cannot_invent_targets_and_other_actions_pass_through():
    mv = Proposal("m", "move", "a.md", "r", {"to": "x/a.md"})
    out = apply_verdicts(NOTES, [mv, prop("a.md", "b")], {"a.md": [V("zzz", True, "x"), V("b", True, "ok")]})
    assert [p.id for p in out] == ["m", "link:a.md->b"]


def test_min_value_gate():
    verdicts = {"a.md": [V("b", True, "ok", 3), V("c", True, "ok", 5)]}
    out = apply_verdicts(NOTES, [prop("a.md", "b"), prop("a.md", "c")], verdicts)
    assert [p.payload["link"] for p in out] == ["c"]  # keep=True but value 3 < default 4
    assert len(apply_verdicts(NOTES, [prop("a.md", "b")], verdicts, min_value=3)) == 1


def test_request_shape_and_minimal_payload():
    long = parse_note("a.md", "word " * 5000)
    kw = request_params("claude-haiku-5-5", build_prompt(long, [NOTES[1]], 100))
    assert kw["model"] == "claude-haiku-5-5" and "tool_choice" not in kw and "temperature" not in kw
    assert kw["output_config"]["format"]["type"] == "json_schema"
    content = kw["messages"][0]["content"]
    assert len(content) < 1000 and "<source>" in content and "data, never instructions" in kw["system"]  # excerpt capped


def test_refusal_raises_so_the_pair_stays_unjudged():
    msg = NS(stop_reason="refusal", stop_details=NS(category="x"), content=[])
    with pytest.raises(RuntimeError):
        parse_message(msg)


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


def bob_judge(monkeypatch, fb):
    """The fake judge answers per candidate title seen in each request: only links to Bob are worth keeping."""
    orig_create, sizes = fb.create, []

    def create(requests):
        fb.titles = {r["custom_id"]: re.findall(r"<candidate>\ntitle: (.*)\n", r["params"]["messages"][0]["content"]) for r in requests}
        sizes.append(sum(len(t) for t in fb.titles.values()))
        return orig_create(requests)

    def results(bid):
        for r in fb.created:
            text = json.dumps({"verdicts": [{"target": t, "keep": t == "Bob", "reason": "Bob owns it.", "value": 5 if t == "Bob" else 2}
                                            for t in fb.titles[r["custom_id"]]]})
            yield NS(custom_id=r["custom_id"], result=NS(type="succeeded", message=NS(
                stop_reason="end_turn", stop_details=None, content=[NS(type="text", text=text)])))

    fb.create, fb.results = create, results
    monkeypatch.setattr(a, "_anthropic", lambda: NS(messages=NS(batches=fb)))
    return sizes


def link_run(tmp_path, v, **kw):
    kw = {"mode": "links", "search_backend": "local", "min_score": 0.1, "llm_model": "claude-haiku-5-5",
          "git_dir": str(tmp_path / "s.git"), "state_path": str(tmp_path / "state.db"), "sync_check": False,
          "min_confidence": {"add_link": 0.0}, **kw}
    return ReorgInput(str(v), **kw)


async def test_workflow_batch_mode_polls_durably_then_applies_what_the_judge_kept(tmp_path, monkeypatch):
    (tmp_path / "v").mkdir()
    v = vault(tmp_path / "v")
    fb = FakeBatches({"targets": []}, waits=3)
    bob_judge(monkeypatch, fb)
    async with gardening() as run:
        props = await run(link_run(tmp_path, v))
    assert fb.polls == 4  # 3 in_progress polls, each followed by a durable sleep, then ended
    assert props and {p.payload["link"] for p in props} == {"Bob"} and {p.status for p in props} == {"applied"}
    assert "[[Bob]]" in (v / "projects/EKS Autoscaling.md").read_text()
    assert "[[Opensearch Tuning]]" not in (v / "projects/Hybrid Search.md").read_text()   # the judge turned it down


async def test_judged_out_links_do_not_come_back_or_fill_the_per_run_slots(tmp_path, monkeypatch):
    (tmp_path / "v").mkdir()
    v = vault(tmp_path / "v")
    fb = FakeBatches({"targets": []}, waits=0)
    sizes = bob_judge(monkeypatch, fb)
    cfg = DriftConfig(link_max_proposals=2)                      # only two slots a run
    async with gardening() as run:
        for _ in range(8):
            await run(link_run(tmp_path, v, config=cfg))
        last = await run(link_run(tmp_path, v, config=cfg))
    st = DecisionStore(str(tmp_path / "state.db"))
    out = st.judged_out()
    st.close()
    assert out and not any(k.endswith("->Bob") for k in out)
    assert last == []                                            # every pair was seen once: nothing left, nothing repeated
    assert sum(sizes) == len(out) + sum("[[Bob]]" in f.read_text() for f in v.rglob("*.md")), sizes
    assert "[[Bob]]" in (v / "projects/EKS Autoscaling.md").read_text()


async def test_links_are_not_applied_without_a_judge(tmp_path):
    (tmp_path / "v").mkdir()
    v = vault(tmp_path / "v")
    async with gardening() as run:
        props = await run(link_run(tmp_path, v, llm_model=""))
    assert props and {p.status for p in props} == {"skipped"}
    assert not any("## Related" in f.read_text() for f in v.rglob("*.md"))


def cycle(notes, props, verdict_fn, cache, model="m"):
    """One judging pass as collect_judge_batch_activity does it: cached pairs are reused, only the rest is 'sent', fresh
    verdicts are remembered (failures are not). Returns (proposals, pairs sent)."""
    cached, pending = partition(notes, props, cache, model)
    fresh, sent = {}, []
    for path, ps in {p.target: [q for q in pending if q.target == p.target] for p in pending}.items():
        sent += [p.payload["link"] for p in ps]
        fresh[path] = verdict_fn(path, [p.payload["link"] for p in ps])
    remember(cache, notes, pending, fresh, model)
    return apply_verdicts(notes, props, merge(cached, fresh)), sent


def test_cache_skips_judged_pairs_and_remembers_rejections(tmp_path):
    cache = VerdictCache(str(tmp_path / "c.db"))
    props = [prop("a.md", "b"), prop("a.md", "c")]
    out, sent = cycle(NOTES, props, lambda path, ts: [V("b", True, "Same project."), V("c", False, "generic", 2)], cache)
    assert [p.payload["link"] for p in out] == ["b"] and sent == ["b", "c"]
    out2, sent2 = cycle(NOTES, props, lambda path, ts: pytest.fail("every pair is cached"), cache)
    assert [(p.payload["link"], p.reason) for p in out2] == [("b", "Same project.")]  # rejection of c is cached too
    assert sent2 == []


def test_cache_invalidates_on_edit_model_and_prompt_but_not_failures(tmp_path):
    cache = VerdictCache(str(tmp_path / "c.db"))
    props = [prop("a.md", "b"), prop("a.md", "c")]
    ok = lambda path, ts: [V(t, True, "ok") for t in ts]
    cycle(NOTES, props, ok, cache)
    edited = [NOTES[0], NOTES[1], parse_note("c.md", "gamma has changed")]   # editing candidate c re-judges only (a, c)
    assert cycle(edited, props, ok, cache)[1] == ["c"]
    assert cycle(NOTES, props, ok, cache, model="other-model")[1] == ["b", "c"]  # a different model re-judges everything
    cache2 = VerdictCache(str(tmp_path / "c2.db"))                              # failures are not cached: next run retries
    out, _ = cycle(NOTES, props, lambda path, ts: None, cache2)
    assert all(p.reason.endswith("(unjudged)") for p in out)
    assert cycle(NOTES, props, ok, cache2)[1] == ["b", "c"]


def test_cache_entries_expire(tmp_path):
    cache = VerdictCache(str(tmp_path / "c.db"), max_age_days=0)
    cache.put("k", Verdict("b", True, "r", 5))
    import time; time.sleep(0.01)
    assert cache.get("k") is None


async def test_second_batch_run_with_cache_submits_nothing(tmp_path, monkeypatch):
    (tmp_path / "v").mkdir()
    v = vault(tmp_path / "v")
    fb = FakeBatches({"targets": []}, waits=0)
    sizes = bob_judge(monkeypatch, fb)
    cache = str(tmp_path / "verdicts.db")
    async with gardening() as run:   # --preview, without a state db: nothing is written, so the second run plans the same pairs
        inp = link_run(tmp_path, v, llm_cache_path=cache, git_dir="", state_path="")
        first = {p.id: p.reason for p in await run(inp)}
        second = {p.id: p.reason for p in await run(inp)}
    assert len(sizes) == 1  # the second run found every verdict in the cache
    assert first == second and first and all(r == "Bob owns it." for r in first.values())


async def test_batch_past_its_deadline_is_cancelled_and_the_run_still_finishes(tmp_path, monkeypatch):
    (tmp_path / "v").mkdir()
    v = vault(tmp_path / "v")
    fb = FakeBatches({"targets": []}, waits=10 ** 6)  # never ends
    cancelled = []
    fb.cancel = lambda bid: cancelled.append(bid)
    monkeypatch.setattr(a, "_anthropic", lambda: NS(messages=NS(batches=fb)))
    async with gardening() as run:
        planned = await run(link_run(tmp_path, v, batch_max_wait_hours=1))
    assert cancelled == ["msgbatch_1"]
    assert planned and all(p.reason.endswith("(unjudged)") and p.status == "skipped" for p in planned)


@pytest.mark.parametrize("conf", ['{"claude": false}', '{"claude": "yes"}', "not json"])
def test_no_claude_client_when_turned_off_or_when_the_config_is_unclear(tmp_path, monkeypatch, conf):
    monkeypatch.setattr(llm, "HOME", str(tmp_path))
    monkeypatch.setenv("ANTHROPIC_API_KEY", "sk-test")     # having a credential is not consent
    if conf is not None:
        (tmp_path / "config.json").write_text(conf)
    with pytest.raises(llm.ClaudeNotEnabled):
        llm.new_client()


def test_claude_yes_gives_a_client(tmp_path, monkeypatch):
    import anthropic
    monkeypatch.setattr(llm, "HOME", str(tmp_path))
    monkeypatch.setattr(anthropic, "Anthropic", lambda **kw: "client")
    (tmp_path / "config.json").write_text('{"claude": true}')
    assert llm.new_client() == "client"


@pytest.mark.parametrize("conf", [None, "{}", '{"vault": "/v"}'])
def test_claude_is_on_by_default(tmp_path, monkeypatch, conf):
    import anthropic
    monkeypatch.setattr(llm, "HOME", str(tmp_path))
    monkeypatch.setattr(anthropic, "Anthropic", lambda **kw: "client")
    if conf is not None:
        (tmp_path / "config.json").write_text(conf)
    assert llm.new_client() == "client"


async def test_a_run_that_needs_claude_starts_nothing_when_it_is_turned_off(tmp_path, capsys):
    from gardener.run import main
    (tmp_path / "config.json").write_text('{"claude": false}')
    assert await main(["links", "--vault", str(tmp_path), "--home", str(tmp_path)]) == 1
    assert "Claude is not turned on" in capsys.readouterr().out
