from gardener.models import DriftConfig, Note
from gardener.planner import parse_never_move, parse_rules, plan_reorg

ALLOWED = ["Projects", "People", "Payroll and Tax"]


def note(path, links=(), tags=()):
    return Note(path=path, title=path.rsplit("/", 1)[-1][:-3], links=[l.lower() for l in links], tags=list(tags))


def vault_notes(*extra):
    return [note("Projects/a.md"), note("Projects/b.md"), note("People/bob.md"), note("Payroll and Tax/w2.md"), *extra]


def test_rules_note_accepts_descriptions_and_never_move():
    t = "## Folders\n- Projects: active work\n- People - who\n\n## Never move\n- Payroll and Tax: private\n"
    assert parse_rules(t) == ["Projects", "People"] and parse_never_move(t) == ["Payroll and Tax"]


def test_loose_root_note_is_triaged_but_a_hub_stays_put():
    notes = vault_notes(note("Loose.md", links=["a", "b"]), note("Hub.md", links=["a"]),
                        *[note(f"People/p{i}.md", links=["hub"]) for i in range(3)])
    ids = {p.id: p for p in plan_reorg(notes, DriftConfig(), ALLOWED)}
    assert ids["move:Loose.md"].payload["to"] == "Projects/Loose.md"
    assert "move:Hub.md" not in ids


def test_similar_notes_vote_and_decide_without_any_links():
    n = note("Loose.md")
    neighbors = lambda path: {"People/bob.md": 0.9, "Projects/a.md": 0.3}
    (p,) = plan_reorg(vault_notes(n), DriftConfig(), ALLOWED, neighbors=neighbors)
    assert p.payload["to"] == "People/Loose.md" and p.confidence == 0.75


def test_ambiguous_or_thin_evidence_proposes_nothing():
    split = note("Split.md", links=["a", "bob"])                     # 50/50
    thin = note("Thin.md")
    neighbors = lambda path: {"Projects/a.md": 0.4} if path == "Thin.md" else {}
    assert plan_reorg(vault_notes(split, thin), DriftConfig(), ALLOWED, neighbors=neighbors) == []


def test_private_and_never_move_folders_are_never_source_or_destination():
    cfg = DriftConfig(no_llm_folders=["Payroll and Tax"])
    notes = vault_notes(note("Loose.md", links=["w2", "w2"]), note("Payroll and Tax/x.md", links=["a"]),
                        note("People/bob2.md"), note("Loose2.md", links=["bob"]))
    ps = {p.id: p for p in plan_reorg(notes, cfg, ALLOWED)}
    assert "move:Loose.md" not in ps and "move:Payroll and Tax/x.md" not in ps       # private destination / private source
    assert ps["move:Loose2.md"].payload["to"] == "People/Loose2.md"
    assert plan_reorg(notes, DriftConfig(), ALLOWED, never_move=["People"]) == [
        p for p in plan_reorg(notes, DriftConfig(), ALLOWED, never_move=["People"]) if not p.payload["to"].startswith("People/")]


def test_cap_orders_by_confidence_and_skip_paths_and_same_folder():
    notes = vault_notes(note("Folder Rules.md", links=["a"]), note("Loose.md", links=["a"]), note("Mixed.md", links=["a", "a", "bob"]),
                        note("Projects/inbox-ish.md"))
    cfg = DriftConfig(reorg_max_moves=1)
    (p,) = plan_reorg(notes, cfg, ALLOWED, skip_paths=("Folder Rules.md",))
    assert p.id == "move:Loose.md"                                      # 100% beats Mixed at 67%
    assert plan_reorg([note("Projects/x.md", links=["a"])], DriftConfig(inbox_folders=["projects"]), ALLOWED) == []
