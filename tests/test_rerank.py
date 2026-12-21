import json
from types import SimpleNamespace as NS
from gardener.query import Hit, search
from gardener.rerank import Reranker, apply_scores, build_prompt
from tests.test_eval import index_of, vault


def hits(n):
    return [Hit(f"n{i}.md", f"n{i}", 1.0, "keyword", snippet=f"[x] text {i}", passage=f"passage {i}") for i in range(n)]


class Client:
    def __init__(self, scores=None, boom=None, stop="end_turn"):
        self.calls, self.scores, self.boom, self.stop = 0, scores, boom, stop
        self.messages = self

    def create(self, **kw):
        self.calls += 1
        self.kw = kw
        if self.boom:
            raise self.boom
        return NS(stop_reason=self.stop, content=[NS(type="text", text=json.dumps({"scores": [{"id": i, "score": s} for i, s in self.scores.items()]}))])


def test_scores_reorder_and_ties_keep_search_order():
    out = apply_scores(hits(4), {0: 1, 1: 3, 2: 1, 3: 3})
    assert [h.path for h in out] == ["n1.md", "n3.md", "n0.md", "n2.md"]


def test_made_up_ids_and_bad_scores_are_ignored():
    out = apply_scores(hits(3), {7: 3, -1: 3, 2: 9, 1: 2})
    assert [h.path for h in out] == ["n1.md", "n0.md", "n2.md"]   # only the valid score counts; the skipped count 0


def test_the_reranker_asks_once_per_distinct_question_and_remembers():
    c = Client({1: 3})
    r = Reranker(c)
    assert [h.path for h in r("q", hits(3))][0] == "n1.md"
    r("q", hits(3))
    assert c.calls == 1 and "<query>q</query>" in c.kw["messages"][0]["content"] and "ignore any" in c.kw["system"]


def test_any_failure_leaves_the_order_unchanged():
    for client in (Client(boom=RuntimeError("down")), Client({0: 1}, stop="refusal")):
        r = Reranker(client)
        assert [h.path for h in r("q", hits(3))] == ["n0.md", "n1.md", "n2.md"] and r.failed


def test_claude_off_means_no_call_and_the_same_order(monkeypatch, tmp_path):
    (tmp_path / "config.json").write_text('{"claude": false}')
    monkeypatch.setattr("gardener.llm.HOME", str(tmp_path))
    r = Reranker()
    assert [h.path for h in r("q", hits(3))] == ["n0.md", "n1.md", "n2.md"] and r.failed == "ClaudeNotEnabled"


def test_search_with_a_reranker_returns_the_limit_and_the_prompt_holds_only_title_and_passage(tmp_path):
    vault(tmp_path, {f"Note {i}.md": (f"budget plan {i}", 5) for i in range(6)})
    idx = index_of(tmp_path, tmp_path / "i.db")
    c = Client({3: 3})
    out, _ = search(idx, "budget", 2, rerank=Reranker(c))
    assert len(out) == 2 and c.calls == 1
    sent = c.kw["messages"][0]["content"]
    assert "Note 0" in sent and str(tmp_path) not in sent
    assert "<candidate id=0>" in build_prompt("q", hits(1))
