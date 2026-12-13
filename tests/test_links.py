from pathlib import Path
from gardener.applier import apply_add_link
from gardener.models import Proposal
from gardener.planner import plan_links
from gardener.search import LocalSearcher
from gardener.vault import scan_vault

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
