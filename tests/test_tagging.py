import pytest
from temporalio.testing import WorkflowEnvironment
from temporalio.worker import Worker
from gardener.activities import plan_tags_activity
from gardener.decisions import DecisionStore, drop_rejected, group_label
from gardener.models import DriftConfig, Note, Proposal
from gardener.tagging import apply_add_tag, plan_tags
from gardener.vault import parse_note
from gardener.workflows import SLOW_QUEUE, ApprovalWorkflow, ReorgInput, ReorgPlanWorkflow
from tests.helpers import start_plan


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


def test_new_tag_from_recurring_title_word():
    ns = [note(f"Notes/Kubernetes {i}.md", body="x") for i in range(4)] + [note(f"Notes/Other {i}.md", body="x") for i in range(30)]
    props = plan_tags(ns, DriftConfig())
    new = [p for p in props if p.payload.get("new")]
    assert {p.payload["tag"] for p in new} == {"kubernetes"} and len(new) == 4
    assert group_label(new[0]) == "add new tag #kubernetes"
    few = [note(f"Notes/Kubernetes {i}.md", body="x") for i in range(2)] + [note(f"Notes/Other {i}.md", body="x") for i in range(30)]
    assert plan_tags(few, DriftConfig()) == []                                   # below the recurrence threshold


def test_rejected_tag_is_not_proposed_again(tmp_path):
    props = plan_tags(corpus(), DriftConfig())
    store = DecisionStore(str(tmp_path / "s.db"))
    props[0].status = "rejected"
    store.record([props[0]])
    left = drop_rejected(plan_tags(corpus(), DriftConfig()), store.rejected())
    assert props[0].id not in {p.id for p in left} and len(left) == len(props) - 1


def prop(path, tag, new=False):
    return Proposal(f"tag:{path}#{tag}", "add_tag", path, "why", {"tag": tag, "new": new})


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
    try:
        env = await WorkflowEnvironment.start_time_skipping()
    except Exception as e:
        pytest.skip(str(e))
    async with env:
        async with Worker(env.client, task_queue=SLOW_QUEUE, workflows=[ReorgPlanWorkflow, ApprovalWorkflow], activities=[plan_tags_activity]):
            h = await start_plan(env, ReorgInput(str(tmp_path), mode="tags", approval_timeout_days=3, search_backend="local"))
            pending = await h.query(ApprovalWorkflow.pending)
            assert {(p.target, p.payload["tag"]) for p in pending} == {("Cust/new.md", "acme")}
            await h.terminate()
