"""Step 1 hardening: never-send folders, debounce + cap, apply-time staleness check."""
import os, time
from gardener import activities as a
from gardener.models import DriftConfig, Proposal
from gardener.privacy import is_private, sendable_links
from gardener.propagate import Impact, apply_add_addendum, plan_propagation
from gardener.search import Candidate, make_searcher
from gardener.vault import parse_note

CFG = DriftConfig(no_llm_folders=["Payroll and Tax", "Offer and Agreements/"])


def test_is_private_matches_folders_and_paths_not_prefix_lookalikes():
    assert is_private("Payroll and Tax/W-4.md", CFG) and is_private("offer and agreements/x/y.md", CFG)
    assert not is_private("Payroll and Taxes/x.md", CFG) and not is_private("Notes/Payroll and Tax.md", CFG)
    assert not is_private("anything.md", DriftConfig())


def test_link_proposals_touching_private_notes_are_not_sent():
    notes = [parse_note("Payroll and Tax/Form W-4.md", "x"), parse_note("People/A.md", "x"), parse_note("People/B.md", "x")]
    props = [Proposal("1", "add_link", "People/A.md", "r", {"link": "Form W-4"}),
             Proposal("2", "add_link", "Payroll and Tax/Form W-4.md", "r", {"link": "A"}),
             Proposal("3", "add_link", "People/A.md", "r", {"link": "B"})]
    assert [p.id for p in sendable_links(notes, props, CFG)] == ["3"]
    assert sendable_links(notes, props, DriftConfig()) == props


class _Srch:
    def related(self, n, limit): return [Candidate(t, 0.9, {}) for t in ("Form W-4", "Ops Process")]


class _Judge:
    def __init__(self): self.seen = []
    def judge(self, src, cands):
        self.seen.append((src.title, [c.title for c in cands]))
        return ["d"], [Impact(c.title, "updates", "x.", "r") for c in cands]


def test_propagation_never_sends_private_source_or_candidates():
    ns = [parse_note("Payroll and Tax/Form W-4.md", "x"), parse_note("Processes/Ops Process.md", "x"), parse_note("Meetings/Src.md", "new"),
          parse_note("Offer and Agreements/Offer.md", "secret decision")]
    j = _Judge()
    props, done = plan_propagation(ns, ["Meetings/Src.md", "Offer and Agreements/Offer.md"], _Srch(), j, "d", 0.1,
                                   private=lambda p: is_private(p, CFG))
    assert j.seen == [("Src", ["Ops Process"])]  # private candidate excluded; private source never judged
    assert [p.target for p in props] == ["Processes/Ops Process.md"]
    assert set(done) == {"Meetings/Src.md", "Offer and Agreements/Offer.md"}  # private source is marked handled, not retried


async def test_debounce_and_cap(tmp_path):
    v = tmp_path / "v"; v.mkdir()
    state = str(tmp_path / "s.db")
    for i in range(5):
        (v / f"n{i}.md").write_text("base")
    assert await a.detect_changes_activity(str(v), DriftConfig(), state) == []  # baseline
    now = time.time()
    for i, age_min in enumerate([60, 50, 40, 30, 1]):  # n4 edited 1 minute ago
        (v / f"n{i}.md").write_text(f"edited {i}")
        os.utime(v / f"n{i}.md", (now - age_min * 60,) * 2)
    got = await a.detect_changes_activity(str(v), DriftConfig(), state, False, 10, 3)
    assert got == ["n0.md", "n1.md", "n2.md"]  # oldest first, capped at 3, the freshly edited n4 waits
    assert "n4.md" not in await a.detect_changes_activity(str(v), DriftConfig(), state, False, 10, 20)


def test_addendum_skipped_when_target_edited_after_planning(tmp_path):
    from gardener.propagate import change_hash
    old = "---\ntitle: T\n---\nApprovals by Alice.\n"
    note = parse_note("n.md", old)
    p = Proposal("x", "add_addendum", "n.md", "r", {"source": "S", "date": "2026-12-10", "text": "Moved.", "marker": "abc123def456",
                                                   "section": "", "target_hash": change_hash(note), "frontmatter": None})
    (tmp_path / "n.md").write_text(old)
    assert apply_add_addendum(str(tmp_path), p) == "applied"  # unchanged since planning
    (tmp_path / "m.md").write_text(old.replace("Alice", "Bob"))
    q = Proposal("y", "add_addendum", "m.md", "r", dict(p.payload, marker="fff111222333", target_hash=change_hash(note)))
    assert apply_add_addendum(str(tmp_path), q) == "skipped:changed_since_plan"
    assert "[!update]" not in (tmp_path / "m.md").read_text()


def test_make_searcher_has_no_opensearch():
    import pytest
    with pytest.raises(ValueError):
        make_searcher("opensearch", [])
