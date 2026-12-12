"""A batch that hits trouble part-way still ends in a state the user can see, retry and undo."""
import asyncio

from temporalio.testing import ActivityEnvironment

from gardener import activities as a
from gardener import applier
from gardener.applier import apply_add_link, apply_move
from gardener.models import Proposal
from gardener.slack_notify import build_result_message
from gardener.propagate import change_hash
from gardener.vault import scan_vault


def move(src, dst):
    return Proposal(f"move:{src}", "move", src, "r", {"to": dst}, status="approved")


def link(target, to, **extra):
    return Proposal(f"link:{target}->{to}", "add_link", target, "r", {"link": to, **extra}, status="approved")


def linked_vault(t):
    (t / "inbox").mkdir(); (t / "projects").mkdir()
    (t / "inbox/n1.md").write_text("moving\n")
    for i in range(4):
        (t / f"ref{i}.md").write_text(f"see [[inbox/n1]] ({i})\n")


def refs(t):
    return [(t / f"ref{i}.md").read_text() for i in range(4)]


def flaky(monkeypatch, fail_on: int):
    real, calls = applier.save, {"n": 0}

    def save(path, tf, text):
        calls["n"] += 1
        if calls["n"] == fail_on:
            raise OSError("disk full")
        return real(path, tf, text)

    monkeypatch.setattr(applier, "save", save)


def test_one_unwritable_note_does_not_stop_the_link_rewrite(tmp_path, monkeypatch):
    linked_vault(tmp_path)
    flaky(monkeypatch, 2)
    assert apply_move(str(tmp_path), move("inbox/n1.md", "projects/n1.md")) == "applied+skipped:links_not_rewritten:1"
    assert sum("[[projects/n1]]" in r for r in refs(tmp_path)) == 3


def test_retried_move_finishes_the_link_rewrite(tmp_path):
    """The worker died after the rename: the retry must not just say already_applied and leave the links broken."""
    linked_vault(tmp_path)
    (tmp_path / "inbox/n1.md").rename(tmp_path / "projects/n1.md")
    assert apply_move(str(tmp_path), move("inbox/n1.md", "projects/n1.md")) == "already_applied"
    assert all("[[projects/n1]]" in r for r in refs(tmp_path))


def test_one_failing_proposal_does_not_stop_the_batch(tmp_path, monkeypatch):
    (tmp_path / "bad.md").write_text("b\n"); (tmp_path / "ok.md").write_text("o\n")
    real = a.apply_add_link

    def apply(vault, p):
        if p.target == "bad.md":
            raise PermissionError(f"{vault}/bad.md")
        return real(vault, p)

    monkeypatch.setattr(a, "apply_add_link", apply)
    ps = [link("bad.md", "x"), link("ok.md", "x")]
    out = asyncio.run(ActivityEnvironment().run(a.apply_batch_activity, str(tmp_path), ps))
    assert out == {"link:bad.md->x": "skipped:error:PermissionError", "link:ok.md->x": "applied"}


def test_partly_applied_is_not_reported_as_skipped():
    text, _ = build_result_message("wf", {"move:a.md": "applied+skipped:links_not_rewritten:1"}, "")
    assert "1 partly applied" in text


def test_add_link_knows_the_note_under_any_alias_heading_or_folder(tmp_path):
    for body in ("[[Bob|Robert]]", "[[people/Bob#Role]]", "![[bob.md]]", "| [[Bob\\|R]] |"):
        (tmp_path / "n.md").write_text(body + "\n")
        assert apply_add_link(str(tmp_path), link("n.md", "Bob")) == "already_applied", body
        assert (tmp_path / "n.md").read_text() == body + "\n"


def test_add_link_stays_inside_the_related_section(tmp_path):
    (tmp_path / "n.md").write_text("# N\n\n## Related\n- [[A]]\n\n## Later\ntext\n")
    assert apply_add_link(str(tmp_path), link("n.md", "B")) == "applied"
    assert (tmp_path / "n.md").read_text() == "# N\n\n## Related\n- [[A]]\n- [[B]]\n\n## Later\ntext\n"
    (tmp_path / "bare.md").write_text("x\n\n## Related")
    assert apply_add_link(str(tmp_path), link("bare.md", "B")) == "applied"
    assert (tmp_path / "bare.md").read_text() == "x\n\n## Related\n- [[B]]\n"


def test_add_link_refuses_a_note_rewritten_since_the_plan(tmp_path):
    (tmp_path / "n.md").write_bytes(b"\xef\xbb\xbf# N\r\nbody\r\n")
    (tmp_path / "Alpha.md").write_text("alpha\n"); (tmp_path / "Beta.md").write_text("beta\n")
    h = change_hash(next(n for n in scan_vault(str(tmp_path), []) if n.path == "n.md"))
    # two links to one note in one batch must not trip each other
    assert apply_add_link(str(tmp_path), link("n.md", "Alpha", target_hash=h)) == "applied"
    assert apply_add_link(str(tmp_path), link("n.md", "Beta", target_hash=h)) == "applied"
    (tmp_path / "n.md").write_text("# N\nsomething else now\n")
    assert apply_add_link(str(tmp_path), link("n.md", "Alpha", target_hash=h)) == "skipped:changed_since_plan"
