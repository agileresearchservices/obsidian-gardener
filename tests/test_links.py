import uuid
from pathlib import Path
from temporalio.testing import WorkflowEnvironment
from temporalio.worker import Worker
import pytest
from gardener import activities as a
from gardener.applier import apply_add_link
from gardener.models import Proposal
from gardener.planner import plan_links
from gardener.search import LocalSearcher
from gardener.vault import parse_note, scan_vault
from gardener.workflows import (SLOW_QUEUE, WRITE_QUEUE, Decision, ApplyBatchesWorkflow, DriftDetectorWorkflow,
                                ReorgInput, ReorgPlanWorkflow)

NOTES = {
    "projects/Opensearch Tuning.md": "Tuning opensearch relevance with BM25 boosts and analyzers for hybrid vector search.",
    "projects/Hybrid Search.md": "Hybrid search blends BM25 lexical scoring with vector embeddings; see opensearch relevance tuning.",
    "people/Bob.md": "Bob works on Kubernetes cluster autoscaling and EKS node groups.",
    "projects/EKS Autoscaling.md": "Kubernetes autoscaling for EKS node groups, cluster autoscaler settings, Bob owns this.",
    "projects/Lonely.md": "Gardening tomatoes and watering schedules.",
}


def vault(tmp: Path) -> Path:
    for rel, body in NOTES.items():
        (tmp / rel).parent.mkdir(parents=True, exist_ok=True)
        (tmp / rel).write_text(f"---\nstatus: current\n---\n{body}\n")
    return tmp


def test_plan_links(tmp_path):
    notes = scan_vault(str(vault(tmp_path)), [])
    props = plan_links(notes, LocalSearcher(notes), min_score=0.2)
    ids = {p.id for p in props}
    assert "link:projects/Hybrid Search.md->Opensearch Tuning" in ids
    assert "link:projects/EKS Autoscaling.md->Bob" in ids  # lexical: exact name mention
    assert not any(p.target == "projects/Lonely.md" for p in props)
    assert all(p.reason and p.confidence >= 0.2 for p in props)


def test_guardrails(tmp_path):
    notes = scan_vault(str(vault(tmp_path)), [])
    assert len([p for p in plan_links(notes, LocalSearcher(notes), 0.0, max_per_note=1) if p.target == notes[0].path]) <= 1
    n = next(x for x in notes if x.title == "Hybrid Search")
    n.links.append("opensearch tuning")  # already linked -> not re-proposed
    props = plan_links([n] + [x for x in notes if x is not n], LocalSearcher(notes), 0.0)
    assert not any(p.id == "link:projects/Hybrid Search.md->Opensearch Tuning" for p in props)


def test_apply_add_link(tmp_path):
    v = vault(tmp_path)
    p = Proposal("l", "add_link", "people/Bob.md", "r", {"link": "EKS Autoscaling"})
    assert apply_add_link(str(v), p) == "applied"
    t = (v / "people/Bob.md").read_text()
    assert t.endswith("## Related\n- [[EKS Autoscaling]]\n")
    assert apply_add_link(str(v), p) == "already_applied"
    p2 = Proposal("l2", "add_link", "people/Bob.md", "r", {"link": "Hybrid Search"})
    assert apply_add_link(str(v), p2) == "applied"
    assert (v / "people/Bob.md").read_text().count("## Related") == 1
    assert apply_add_link(str(v), Proposal("x", "add_link", "nope.md", "r", {"link": "a"})) == "skipped:source_missing"


async def test_links_workflow_end_to_end(tmp_path):
    (tmp_path / "v").mkdir(); v = vault(tmp_path / "v")
    try:
        env = await WorkflowEnvironment.start_time_skipping()
    except Exception as e:
        pytest.skip(str(e))
    async with env:
        async with Worker(env.client, task_queue=SLOW_QUEUE, workflows=[ReorgPlanWorkflow, ApplyBatchesWorkflow],
                          activities=[a.plan_links_activity]), \
                   Worker(env.client, task_queue=WRITE_QUEUE, activities=[a.snapshot_activity, a.conflicts_activity,
                                                                         a.apply_batch_activity, a.settle_activity]):
            h = await env.client.start_workflow(
                ReorgPlanWorkflow.run,
                ReorgInput(str(v), mode="links", min_score=0.2, git_dir=str(tmp_path / "s.git"), batch_size=10),
                id=str(uuid.uuid4()), task_queue=SLOW_QUEUE)
            import asyncio
            for _ in range(50):
                pend = await h.query(ReorgPlanWorkflow.pending)
                if pend:
                    break
                await asyncio.sleep(0.1)
            keep = "link:projects/EKS Autoscaling.md->Bob"
            await h.signal(ReorgPlanWorkflow.decide, Decision([keep], True))
            await h.signal(ReorgPlanWorkflow.decide, Decision([p.id for p in pend if p.id != keep], False))
            res = await h.result()
    assert [p.id for p in res] == [keep]
    assert "[[Bob]]" in (v / "projects/EKS Autoscaling.md").read_text()
    assert "[[Bob]]" not in (v / "projects/Hybrid Search.md").read_text()


def test_opensearch_searcher_with_fake_cluster(tmp_path):
    from gardener.search import OpenSearchSearcher
    notes = scan_vault(str(vault(tmp_path)), [])
    calls = []

    def fake(path, body):
        calls.append(path)
        q = body["query"]
        if "term" in q and path == "obsidian_notes/_search":
            return {"hits": {"hits": [{"_source": {"embedding": [1.0, 0.0]}}, {"_source": {"embedding": [0.0, 1.0]}}]}}
        if "knn" in q:
            assert q["knn"]["embedding"]["vector"] == [0.5, 0.5]
            return {"hits": {"hits": [
                {"_score": 0.9, "_source": {"file_path": "projects/Opensearch Tuning.md"}},
                {"_score": 0.8, "_source": {"file_path": "projects/Opensearch Tuning.md"}},
                {"_score": 0.4, "_source": {"file_path": "gone/Deleted.md"}}]}}
        if "term" in q:  # parent record
            return {"hits": {"hits": [{"_source": {"title": "Hybrid Search", "topics": ["bm25"], "entities": []}}]}}
        return {"hits": {"hits": [{"_score": 5.0, "_source": {"file_path": "projects/Opensearch Tuning.md"}},
                                  {"_score": 2.5, "_source": {"file_path": "people/Bob.md"}}]}}

    s = OpenSearchSearcher("http://x", "obsidian_notes", notes, post=fake)
    hs = next(n for n in notes if n.title == "Hybrid Search")
    got = {c.target: c for c in s.related(hs)}
    assert set(got) == {"Opensearch Tuning", "Bob"}, "stale index entry dropped"
    assert got["Opensearch Tuning"].signals["semantic"] == 0.9 and got["Opensearch Tuning"].signals["topical"] == 1.0
    assert got["Opensearch Tuning"].score > got["Bob"].score
    assert "obsidian_notes_docs/_search" in calls
