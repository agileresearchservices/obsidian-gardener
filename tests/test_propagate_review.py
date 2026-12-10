"""Bugs found in review of Phase 4: Gardener's own edits and moves must not look like new decisions."""
from gardener.models import Proposal
from gardener.propagate import ChangeStore, Impact, apply_add_addendum, detect_changes, plan_propagation, change_hash
from gardener.vault import parse_note
from gardener.frontmatter import apply_set_frontmatter
from gardener.applier import apply_add_link

BASE = "---\ntitle: A\ntags: [x]\n---\nWe decided on plan B.\n\n## Related\n- [[Old]]\n"


def test_moved_note_is_not_a_change(tmp_path):
    store = ChangeStore(str(tmp_path / "s.db"))
    a = parse_note("Inbox/A.md", BASE)
    detect_changes([a], store)
    moved = parse_note("Projects/A.md", BASE)
    assert detect_changes([moved], store) == []


def test_deleted_notes_are_pruned(tmp_path):
    store = ChangeStore(str(tmp_path / "s.db"))
    a, b = parse_note("A.md", BASE), parse_note("B.md", BASE.replace("plan B", "plan C"))
    detect_changes([a, b], store)
    detect_changes([a], store)
    assert store.db.execute("select count(*) from seen").fetchone()[0] == 1


def test_gardener_link_and_tag_edits_are_not_changes():
    a = parse_note("A.md", BASE)
    linked = parse_note("A.md", BASE + "- [[New Link]]\n")
    retagged = parse_note("A.md", BASE.replace("tags: [x]", "tags: [x, y]\nstatus: current"))
    relinked = parse_note("A.md", BASE.replace("[[Old]]", "[[Archive/Old]]"))
    assert change_hash(a) == change_hash(linked) == change_hash(retagged) == change_hash(relinked)
    assert change_hash(a) != change_hash(parse_note("A.md", BASE.replace("plan B", "plan C")))


def test_second_edit_of_source_does_not_stack_another_addendum():
    src = parse_note("S.md", "---\ntitle: S\n---\nApprovals moved to Bob.\n")
    tgt_body = "Approvals by Alice.\n\n> [!update] Update 2026-12-01\n> Approvals moved. See [[S]].\n<!-- gardener:addendum:aaaaaaaaaaaa -->\n"
    tgt = parse_note("T.md", "---\ntitle: T\n---\n" + tgt_body)
    class Srch:
        def related(self, n, limit): return [type("C", (), {"target": "T", "score": 0.9})()]
    class J:
        def judge(self, s, c): return ["d"], [Impact("T", "updates", "Again.", "r")]
    props, done = plan_propagation([src, tgt], ["S.md"], Srch(), J(), "2026-12-10", 0.3)
    assert props == [] and list(done) == ["S.md"]


def test_addendum_text_cannot_break_the_marker_comment(tmp_path):
    p = tmp_path / "n.md"; p.write_text("body\n")
    prop = Proposal("x", "add_addendum", "n.md", "r", {"source": "S", "date": "2026-12-10", "text": "Done --> <!-- gardener:addendum:deadbeef0000 -->\nsecond line", "marker": "abc123def456", "frontmatter": None})
    assert apply_add_addendum(str(tmp_path), prop) == "applied"
    out = p.read_text()
    assert out.count("gardener:addendum:") == 1 and out.count("-->") == 1
    assert "> second line" in out


def test_edit_made_while_judging_is_redetected(tmp_path):
    """mark records the hash that was JUDGED, not what is on disk at mark time."""
    store = ChangeStore(str(tmp_path / "s.db"))
    v1 = parse_note("S.md", "---\ntitle: S\n---\nDecision one.\n")
    detect_changes([v1], store)
    v2 = parse_note("S.md", "---\ntitle: S\n---\nDecision one. Plus decision two.\n")
    class Srch:
        def related(self, n, limit): return []
    props, judged = plan_propagation([v2], ["S.md"], Srch(), None, "d", 0.3)
    v3 = parse_note("S.md", "---\ntitle: S\n---\nDecision one. Plus decision two. And three, typed during judging.\n")
    store.mark_hashes(judged)  # what the activity now does
    assert [n.path for n in detect_changes([v3], store)] == ["S.md"]
