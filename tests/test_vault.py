from pathlib import Path
from gardener.models import DriftConfig
from gardener.vault import scan_vault


def make_vault(tmp: Path) -> Path:
    (tmp / "projects").mkdir(); (tmp / "inbox").mkdir(); (tmp / ".obsidian").mkdir(); (tmp / "archive").mkdir()
    (tmp / "projects/a.md").write_text("---\nstatus: current\n---\nSee [[b]] and [[projects/c|C]] #temporal\n")
    (tmp / "projects/b.md").write_text("---\nstatus: current\n---\nback to [[a]]\n")
    (tmp / "projects/c.md").write_text("no frontmatter, linked from a\n")
    (tmp / "projects/lonely.md").write_text("---\nstatus: current\n---\nnothing links here\n")
    for i in range(3):
        (tmp / f"inbox/n{i}.md").write_text(f"---\nstatus: x\n---\n[[a]] {i}\n")
    (tmp / ".obsidian/x.md").write_text("ignored")
    (tmp / "archive/old.md").write_text("ignored")
    (tmp / "TODO.md").write_text("todo")
    return tmp


def test_scan_vault_skips_ignored_dirs_and_parses_links_and_tags(tmp_path):
    root = make_vault(tmp_path)
    notes = scan_vault(str(root), DriftConfig().ignore_dirs)
    assert {n.path for n in notes} == {"projects/a.md", "projects/b.md", "projects/c.md", "projects/lonely.md",
                                       "inbox/n0.md", "inbox/n1.md", "inbox/n2.md", "TODO.md"}
    a = next(n for n in notes if n.title == "a")
    assert a.links == ["b", "c"] and "temporal" in a.tags
