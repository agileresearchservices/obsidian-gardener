import asyncio, uuid
from pathlib import Path
import pytest
import yaml
from temporalio.testing import WorkflowEnvironment
from temporalio.worker import Worker
from gardener import activities as a
from gardener.frontmatter import apply_set_frontmatter, normalize_tag, plan_frontmatter
from gardener.models import DriftConfig, Proposal
from gardener.vault import parse_note, scan_vault
from gardener.workflows import (SLOW_QUEUE, WRITE_QUEUE, ApplyBatchesWorkflow, Decision, ReorgInput, ReorgPlanWorkflow)
from gardener.workflows import ApprovalWorkflow
from tests.helpers import start_plan


def prop(path, setv, expect):
    return Proposal(f"fm:{path}", "set_frontmatter", path, "r", {"set": setv, "expect": expect})


def write(tmp, rel, text):
    p = tmp / rel
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(text, encoding="utf-8")
    return p


def test_normalize_tag():
    assert [normalize_tag(t) for t in ["#Project X", "Home_Lab", "area/Ops", " --Weird!! ", "ok"]] == \
        ["project-x", "home-lab", "area/ops", "weird", "ok"]


def test_planner_defaults_and_tag_cleanup():
    cfg = DriftConfig(frontmatter_defaults={"status": "current"})
    notes = [parse_note("a.md", "body"),                                              # no frontmatter -> status
             parse_note("b.md", "---\nstatus: current\ntags: [Project X, project-x, Ops]\n---\nbody"),  # dup + case
             parse_note("c.md", "---\nstatus: current\ntags: alpha, beta\n---\nbody"),                  # string -> list
             parse_note("d.md", "---\nstatus: current\ntags: [alpha]\n---\nbody"),                      # clean: nothing
             parse_note("todo.md", "x")]
    got = {p.target: p for p in plan_frontmatter(notes, cfg)}
    assert set(got) == {"a.md", "b.md", "c.md"}
    assert got["a.md"].payload == {"set": {"status": "current"}, "expect": {"status": None}}
    assert got["b.md"].payload["set"]["tags"] == ["project-x", "ops"] and "normalize tags" in got["b.md"].reason
    assert got["c.md"].payload["set"]["tags"] == ["alpha", "beta"]


def test_apply_preserves_everything_else(tmp_path):
    src = "---\n# keep me\ntitle: Hello\ntags:\n  - Project X\n  - Ops\nowner: kb   # trailing comment\n---\n\nBody text\n- list\n"
    p = write(tmp_path, "n.md", src)
    r = apply_set_frontmatter(str(tmp_path), prop("n.md", {"tags": ["project-x", "ops"], "status": "current"},
                                                  {"tags": ["Project X", "Ops"], "status": None}))
    assert r == "applied"
    out = p.read_text()
    assert out.startswith("---\n# keep me\ntitle: Hello\ntags: [project-x, ops]\nowner: kb   # trailing comment\nstatus: current\n---\n")
    assert out.endswith("\n\nBody text\n- list\n")
    fm = yaml.safe_load(out.split("---\n")[1])
    assert fm["tags"] == ["project-x", "ops"] and fm["status"] == "current" and fm["title"] == "Hello"
    assert apply_set_frontmatter(str(tmp_path), prop("n.md", {"tags": ["project-x", "ops"], "status": "current"},
                                                     {"tags": ["Project X", "Ops"], "status": None})) == "already_applied"
    assert p.read_text() == out


def test_apply_creates_block_when_missing(tmp_path):
    p = write(tmp_path, "n.md", "Just a body\n")
    assert apply_set_frontmatter(str(tmp_path), prop("n.md", {"status": "current"}, {"status": None})) == "applied"
    assert p.read_text() == "---\nstatus: current\n---\nJust a body\n"


def test_apply_refuses_when_unsafe(tmp_path):
    write(tmp_path, "changed.md", "---\nstatus: draft\n---\nb\n")
    assert apply_set_frontmatter(str(tmp_path), prop("changed.md", {"status": "current"}, {"status": None})) == "skipped:changed_since_plan"
    write(tmp_path, "bad.md", "---\nkey: [unclosed\n---\nb\n")
    assert apply_set_frontmatter(str(tmp_path), prop("bad.md", {"status": "current"}, {"status": None})) == "skipped:invalid_frontmatter"
    unterminated = write(tmp_path, "open.md", "---\nstatus: x\nbody without closing fence\n")
    before = unterminated.read_bytes()
    assert apply_set_frontmatter(str(tmp_path), prop("open.md", {"tags": ["a"]}, {"tags": None})) == "skipped:unsupported_frontmatter"
    assert unterminated.read_bytes() == before  # no second block stacked on top
    assert apply_set_frontmatter(str(tmp_path), prop("nope.md", {"status": "x"}, {})) == "skipped:source_missing"


def test_value_needing_quotes_roundtrips(tmp_path):
    p = write(tmp_path, "n.md", "body\n")
    assert apply_set_frontmatter(str(tmp_path), prop("n.md", {"status": "yes", "tags": ["a: b", "c"]}, {"status": None, "tags": None})) == "applied"
    fm = yaml.safe_load(p.read_text().split("---\n")[1])
    assert fm == {"status": "yes", "tags": ["a: b", "c"]}  # "yes" stays a string, colon-tag stays one tag


async def test_frontmatter_workflow_end_to_end(tmp_path):
    v = tmp_path / "v"
    write(v, "a.md", "no frontmatter\n")
    write(v, "b.md", "---\nstatus: current\ntags: [Big Idea]\n---\nbody\n")
    try:
        env = await WorkflowEnvironment.start_time_skipping()
    except Exception as e:
        pytest.skip(str(e))
    async with env:
        async with Worker(env.client, task_queue=SLOW_QUEUE, workflows=[ReorgPlanWorkflow, ApprovalWorkflow, ApplyBatchesWorkflow],
                          activities=[a.plan_frontmatter_activity]), \
                   Worker(env.client, task_queue=WRITE_QUEUE, activities=[a.snapshot_activity, a.conflicts_activity,
                                                                         a.apply_batch_activity, a.settle_activity]):
            h = await start_plan(env, ReorgInput(str(v), mode="frontmatter", config=DriftConfig(frontmatter_defaults={"status": "current"}), git_dir=str(tmp_path / "s.git"), batch_size=10))
            for _ in range(50):
                pend = await h.query(ApprovalWorkflow.pending)
                if pend:
                    break
                await asyncio.sleep(0.1)
            assert {p.id for p in pend} == {"fm:a.md", "fm:b.md"}
            await h.signal(ApprovalWorkflow.decide, Decision(["fm:b.md"], True))
            await h.signal(ApprovalWorkflow.decide, Decision(["fm:a.md"], False))
            res = await h.result()
    assert [p.id for p in res] == ["fm:b.md"]
    assert (v / "b.md").read_text() == "---\nstatus: current\ntags: [big-idea]\n---\nbody\n"
    assert (v / "a.md").read_text() == "no frontmatter\n"  # rejected: untouched


def test_applier_preserves_crlf_line_endings(tmp_path):
    from gardener.applier import apply_add_link, apply_move
    p = write(tmp_path, "n.md", "---\r\nstatus: x\r\n---\r\nbody\r\n")
    q = write(tmp_path, "m.md", "see [[inbox/mv]]\r\nmore\r\n")
    (tmp_path / "inbox").mkdir()
    (tmp_path / "inbox/mv.md").write_bytes(b"x\r\n")
    assert apply_add_link(str(tmp_path), Proposal("l", "add_link", "n.md", "r", {"link": "Bob"})) == "applied"
    assert p.read_bytes() == b"---\r\nstatus: x\r\n---\r\nbody\r\n\r\n## Related\r\n- [[Bob]]\r\n"
    assert apply_move(str(tmp_path), Proposal("m", "move", "inbox/mv.md", "r", {"to": "notes/mv.md"})) == "applied"
    assert q.read_bytes() == b"see [[notes/mv]]\r\nmore\r\n"  # link rewritten, CRLF kept


def test_gardeners_own_notes_are_never_proposed_for_frontmatter():
    from gardener.frontmatter import plan_frontmatter
    from gardener.models import DriftConfig, Note
    cfg = DriftConfig(frontmatter_defaults={"status": "current"})
    notes = [Note("Folder Rules.md", "Folder Rules"), Note("Tag Taxonomy.md", "Tag Taxonomy"), Note("Projects/A.md", "A")]
    assert [p.id for p in plan_frontmatter(notes, cfg)] == ["fm:Projects/A.md"]
    from gardener.settings import drift_config
    assert "Reading List.md" in drift_config({"system_notes": ["Reading List.md"]}).system_notes
