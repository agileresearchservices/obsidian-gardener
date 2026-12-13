from collections import Counter
from gardener.decisions import DecisionStore, drop_rejected
from gardener.models import DriftConfig, Proposal
from gardener.tagging import (apply_add_tag, apply_rename_tag, learn_aliases, parse_taxonomy, plan_tags,
                              Taxonomy)
from gardener.vault import parse_note
from gardener.workflows import ReorgInput
from tests.helpers import gardening


def note(path, tags=(), body="text"):
    fm = f"---\ntags: [{', '.join(tags)}]\n---\n" if tags else ""
    return parse_note(path, fm + body)


def corpus():
    """Eight tagged notes in Cust/ (all #customer, most #acme), plus untagged candidates."""
    ns = [note(f"Cust/n{i}.md", ["customer", "acme"] if i < 6 else ["customer"], f"call {i}") for i in range(8)]
    ns += [note("Cust/new1.md", body="plain"), note("Cust/new2.md", body="Acme renewal. Acme contract."),
           note("Other/x.md", body="nothing relevant")]
    return ns


def by_note(props):
    out = {}
    for p in props:
        out.setdefault(p.target, []).append(p.payload["tag"])
    return out


def test_two_signals_are_required_and_folder_alone_is_not_enough():
    got = by_note(plan_tags(corpus(), DriftConfig()))
    assert got["Cust/new2.md"] == ["acme"]                       # folder + named in the text; #customer has the folder only
    assert "Cust/new1.md" not in got                             # the folder prior alone never proposes
    assert "Other/x.md" not in got


def test_cooccurrence_adds_a_second_signal():
    ns = corpus() + [note("Cust/half.md", ["customer"], "x")]
    got = by_note(plan_tags(ns, DriftConfig(tag_min_tags=2)))
    assert "acme" in got["Cust/half.md"]                          # folder 66% + 75% of #customer notes have acme


def test_caps_blocklist_and_private_notes():
    cfg = DriftConfig(tag_blocklist=["Acme"])
    assert all(p.payload["tag"] != "acme" for p in plan_tags(corpus(), cfg))
    assert len(plan_tags(corpus(), DriftConfig(tag_max_notes=1))) <= 3
    private = DriftConfig(no_llm_folders=["Cust"])
    assert plan_tags(corpus(), private) == []                     # private notes are neither sources nor targets


def test_neighbour_tags_count_as_a_signal():
    ns = [note(f"A/t{i}.md", ["sql"]) for i in range(3)] + [note("B/u.md", body="x")]
    near = lambda path: {f"A/t{i}.md": 0.9 for i in range(3)}
    assert by_note(plan_tags(ns, DriftConfig(), neighbors=near)) == {}           # one signal only
    ns2 = ns + [note("B/sql.md", body="x")]
    got = by_note(plan_tags(ns2, DriftConfig(), neighbors=near))
    assert got.get("B/sql.md") == ["sql"]                                        # named in the title + neighbours


def test_only_tags_already_in_use_are_suggested():
    ns = [note(f"Notes/Kubernetes {i}.md", body="x") for i in range(4)] + [note(f"Notes/Other {i}.md", body="x") for i in range(30)]
    assert plan_tags(ns, DriftConfig()) == []                                    # a word in many titles is not turned into a tag
    many = [note(f"A/n{i}.md", [f"tag{i % 6}", "common"], "x") for i in range(18)]
    assert {p.action for p in plan_tags(many, DriftConfig())} <= {"add_tag", "rename_tag"}   # and no taxonomy note is offered


def test_an_undone_tag_is_not_proposed_again(tmp_path):
    props = plan_tags(corpus(), DriftConfig())
    store = DecisionStore(str(tmp_path / "s.db"))
    store.record_applying("b", [props[0]])
    store.record_undone("b", [props[0].target])
    left = drop_rejected(plan_tags(corpus(), DriftConfig()), store.rejected())
    assert props[0].id not in {p.id for p in left} and len(left) == len(props) - 1


def prop(path, tag):
    return Proposal(f"tag:{path}#{tag}", "add_tag", path, "why", {"tag": tag})


def test_apply_add_tag_variants(tmp_path):
    (tmp_path / "list.md").write_text("---\ntitle: T # keep\ntags: [a, b]\n---\nBody\n")
    (tmp_path / "blank.md").write_text("---\ntags:\n---\nBody\n")
    (tmp_path / "str.md").write_text("---\ntags: a, b\n---\nBody\n")
    (tmp_path / "none.md").write_text("---\ntitle: T\n---\nBody\n")
    (tmp_path / "nofm.md").write_text("Body\n")
    (tmp_path / "scalar.md").write_text("---\ntags: 5\n---\nBody\n")
    for f in ("list", "blank", "str", "none", "nofm"):
        assert apply_add_tag(str(tmp_path), prop(f"{f}.md", "x")) == "applied", f
        assert apply_add_tag(str(tmp_path), prop(f"{f}.md", "x")) == "already_applied", f
    assert (tmp_path / "list.md").read_text() == "---\ntitle: T # keep\ntags: [a, b, x]\n---\nBody\n"
    assert (tmp_path / "blank.md").read_text() == "---\ntags: [x]\n---\nBody\n"
    assert (tmp_path / "none.md").read_text() == "---\ntitle: T\ntags: [x]\n---\nBody\n"
    assert (tmp_path / "nofm.md").read_text() == "---\ntags: [x]\n---\nBody\n"
    assert apply_add_tag(str(tmp_path), prop("scalar.md", "x")).startswith("skipped:")
    assert apply_add_tag(str(tmp_path), prop("gone.md", "x")) == "skipped:source_missing"


def test_two_tags_on_one_note_both_land(tmp_path):
    (tmp_path / "n.md").write_text("---\ntags: [a]\n---\nBody\n")
    assert apply_add_tag(str(tmp_path), prop("n.md", "x")) == "applied" and apply_add_tag(str(tmp_path), prop("n.md", "y")) == "applied"
    assert (tmp_path / "n.md").read_text() == "---\ntags: [a, x, y]\n---\nBody\n"


async def test_tags_mode_end_to_end(tmp_path):
    for i in range(8):
        (tmp_path / "Cust").mkdir(exist_ok=True)
        (tmp_path / f"Cust/n{i}.md").write_text("---\ntags: [customer, acme]\n---\ncall\n")
    (tmp_path / "Cust/new.md").write_text("Acme renewal. Acme contract.\n")
    async with gardening() as run:
        props = await run(ReorgInput(str(tmp_path), mode="tags", search_backend="local", git_dir=str(tmp_path.parent / f"{tmp_path.name}.git"),
                                     sync_check=False, min_confidence={"add_tag": 0.0}))
    assert {(p.target, p.payload["tag"], p.status) for p in props} == {("Cust/new.md", "acme", "applied")}
    assert "acme" in (tmp_path / "Cust/new.md").read_text()


TAXONOMY = """# Tag Taxonomy

## Tags
- kubernetes (k8s, kube): container orchestration
- #postgres
- meeting-notes (meetings)

## Never use
- misc
- todo: too vague
"""


def test_parse_taxonomy():
    t = parse_taxonomy(TAXONOMY)
    assert t.canonical == {"kubernetes", "postgres", "meeting-notes"}
    assert t.aliases == {"k8s": "kubernetes", "kube": "kubernetes", "meetings": "meeting-notes"}
    assert t.never == {"misc", "todo"}
    assert parse_taxonomy("nothing here") == Taxonomy()


def test_learned_aliases_merge_variants_into_the_most_used():
    uses = Counter({"meeting": 5, "meetings": 2, "machine-learning": 3, "machinelearning": 1, "solo": 9, "ab": 1, "abs": 1})
    al = learn_aliases(uses, Taxonomy(), 3)
    assert al == {"meetings": "meeting", "machinelearning": "machine-learning"}   # ab/abs: too little use to merge
    tax = Taxonomy(canonical={"meetings"})
    assert learn_aliases(uses, tax, 3)["meeting"] == "meetings"                    # the taxonomy picks the canonical
    two = Taxonomy(canonical={"meeting", "meetings"})
    assert "meetings" not in learn_aliases(uses, two, 3)                           # both listed: kept apart on purpose


def alias_vault():
    ns = [note(f"A/m{i}.md", ["meeting", "team"], "x") for i in range(4)]
    ns += [note("A/v1.md", ["meetings", "team"], "x"), note("A/v2.md", ["Meetings"], "x"), note("A/inline.md", body="#meetings here")]
    return ns


def test_rename_proposals_for_variants_in_frontmatter_only():
    props = [p for p in plan_tags(alias_vault(), DriftConfig()) if p.action == "rename_tag"]
    assert {(p.target, p.payload["old"], p.payload["new"]) for p in props} == {
        ("A/v1.md", "meetings", "meeting"), ("A/v2.md", "meetings", "meeting")}     # the inline #meetings is left alone
    assert all(p.action != "add_tag" or p.payload["tag"] != "meetings" for p in plan_tags(alias_vault(), DriftConfig()))


def test_taxonomy_aliases_never_use_and_vocabulary():
    ns = [note("A/k.md", ["k8s", "x1"], "x"), note("A/p.md", body="we run postgres in postgres")]
    props = plan_tags(ns, DriftConfig(), taxonomy=parse_taxonomy(TAXONOMY))
    assert [(p.action, p.payload) for p in props if p.target == "A/k.md"] == [("rename_tag", {"old": "k8s", "new": "kubernetes", "was": ["k8s", "x1"]})]
    # listed tags are vocabulary even when unused; with only one signal (text) nothing is added
    assert not [p for p in props if p.action == "add_tag"]
    ns2 = [note("A/misc.md", body="misc misc misc")]
    assert plan_tags(ns2, DriftConfig(), taxonomy=Taxonomy(canonical={"misc"}, never={"misc"})) == []


def test_a_note_whose_tags_yaml_would_coerce_is_skipped_not_rewritten(tmp_path):
    from gardener.models import Proposal
    for raw in ("[yes, ai]", "[no, ai]", "[null, ai]", "[007, ai]"):
        (tmp_path / "n.md").write_text(f"---\ntags: {raw}\n---\nbody\n")
        r = apply_add_tag(str(tmp_path), Proposal("t", "add_tag", "n.md", "r", {"tag": "kubernetes"}))
        assert r == "skipped:non_string_tag" and (tmp_path / "n.md").read_text() == f"---\ntags: {raw}\n---\nbody\n"


def test_apply_rename_tag(tmp_path):
    (tmp_path / "a.md").write_text("---\ntitle: T\ntags: [x, Meetings, y]\n---\nBody #meetings\n")
    (tmp_path / "b.md").write_text("---\ntags: [meeting, meetings]\n---\nBody\n")
    (tmp_path / "c.md").write_text("---\ntags: [x]\n---\nBody\n")
    r = lambda f: Proposal(f"r:{f}", "rename_tag", f, "why", {"old": "meetings", "new": "meeting"})
    assert apply_rename_tag(str(tmp_path), r("a.md")) == "applied"
    assert (tmp_path / "a.md").read_text() == "---\ntitle: T\ntags: [x, meeting, y]\n---\nBody #meetings\n"
    assert apply_rename_tag(str(tmp_path), r("b.md")) == "applied"
    assert (tmp_path / "b.md").read_text() == "---\ntags: [meeting]\n---\nBody\n"      # no duplicate
    assert apply_rename_tag(str(tmp_path), r("a.md")) == "already_applied"
    assert apply_rename_tag(str(tmp_path), r("c.md")) == "already_applied"
    assert apply_rename_tag(str(tmp_path), r("gone.md")) == "skipped:source_missing"


def test_useless_vocabulary_tags_are_not_proposed_unless_the_taxonomy_lists_them():
    ns = [note(f"A/n{i}.md", ["misc", "alpha"], "x") for i in range(6)] + [note("A/new.md", body="alpha misc alpha misc")]
    assert "misc" not in {p.payload["tag"] for p in plan_tags(ns, DriftConfig()) if p.action == "add_tag"}
    assert "alpha" in {p.payload["tag"] for p in plan_tags(ns, DriftConfig()) if p.action == "add_tag"}
    tax = parse_taxonomy("## Tags\n- misc\n")
    assert "misc" in {p.payload["tag"] for p in plan_tags(ns, DriftConfig(), taxonomy=tax) if p.action == "add_tag"}


def test_undone_proposals_do_not_hold_the_per_run_cap(tmp_path):
    ns = corpus() + [note("Cust/new3.md", body="Acme renewal. Acme contract.")]
    cfg = DriftConfig(tag_max_notes=1)                                  # one note per run
    seen: list[str] = []
    for _ in range(6):
        got = [p for p in plan_tags(ns, cfg, skip=set(seen)) if p.action == "add_tag"]
        if not got:
            break
        assert got[0].id not in seen                                    # an undone proposal never takes the slot again
        seen.append(got[0].id)
    assert len(seen) >= 2 and not [p for p in plan_tags(ns, cfg, skip=set(seen)) if p.action == "add_tag"]   # the backlog drained


def test_plural_merges_are_guesses_that_never_reach_the_floor_hyphen_ones_do():
    ns = [note(f"A/n{i}.md", ["rails", "x"], "t") for i in range(4)] + [note("A/r.md", ["rail", "x"], "t")]
    ns += [note(f"B/n{i}.md", ["meeting-notes"], "t") for i in range(3)] + [note("B/m.md", ["meetingnotes"], "t")]
    renames = {(p.payload["old"], p.payload["new"]): p for p in plan_tags(ns, DriftConfig()) if p.action == "rename_tag"}
    plural = next(p for (o, n), p in renames.items() if {o, n} == {"rails", "rail"})
    assert plural.confidence < 0.9 and "guess" in plural.reason                    # skipped: the same-tag claim is only a guess
    assert renames[("meetingnotes", "meeting-notes")].confidence == 0.9


def test_short_tags_come_from_the_taxonomy_and_accented_tags_survive():
    ns = [note(f"A/n{i}.md", ["ai", "x"], "t") for i in range(6)] + [note("A/new.md", body="notes on ai and ai again")]
    assert "ai" not in {p.payload["tag"] for p in plan_tags(ns, DriftConfig()) if p.action == "add_tag"}
    tax = parse_taxonomy("## Tags\n- ai: artificial intelligence\n")
    assert "ai" in {p.payload["tag"] for p in plan_tags(ns, DriftConfig(), taxonomy=tax) if p.action == "add_tag"}
    from gardener.frontmatter import normalize_tag
    assert normalize_tag("Café") == "café" and normalize_tag("My Tag_1") == "my-tag-1"


def test_tags_edited_after_planning_or_carrying_comments_are_not_rewritten(tmp_path):
    (tmp_path / "n.md").write_text("---\ntags: [ai, ml]\n---\nbody\n")
    p = Proposal("t", "add_tag", "n.md", "r", {"tag": "kubernetes", "was": ["ai", "ml"]})
    assert apply_add_tag(str(tmp_path), p) == "applied"
    (tmp_path / "n.md").write_text("---\ntags: [ai]\n---\nbody\n")                  # the user removed #ml after planning
    p2 = Proposal("t2", "add_tag", "n.md", "r", {"tag": "docker", "was": ["ai", "ml"]})
    assert apply_add_tag(str(tmp_path), p2) == "skipped:changed_since_plan"
    sibling = Proposal("t3", "add_tag", "n.md", "r", {"tag": "docker", "was": ["ai"]})
    (tmp_path / "n.md").write_text("---\ntags: [ai, kubernetes]\n---\nbody\n")      # a sibling proposal added a tag: still fine
    assert apply_add_tag(str(tmp_path), sibling) == "applied"
    for raw in ("tags: [ai] # keep", "tags:\n  - ai # first\n  - ml"):
        (tmp_path / "n.md").write_text(f"---\n{raw}\n---\nbody\n")
        assert apply_add_tag(str(tmp_path), Proposal("t4", "add_tag", "n.md", "r", {"tag": "x1y"})) == "skipped:tags_have_comments"
    (tmp_path / "n.md").write_text("---\ntags: [ai]\ntitle: C # not on the tags line\n---\nbody\n")
    assert apply_add_tag(str(tmp_path), Proposal("t5", "add_tag", "n.md", "r", {"tag": "x1y"})) == "applied"   # a comment on another key is fine
