from pathlib import Path
from gardener.drift import detect_drift, render_report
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


def test_scan_and_drift(tmp_path):
    root = make_vault(tmp_path)
    notes = scan_vault(str(root), DriftConfig().ignore_dirs)
    assert {n.path for n in notes} == {"projects/a.md", "projects/b.md", "projects/c.md", "projects/lonely.md",
                                       "inbox/n0.md", "inbox/n1.md", "inbox/n2.md", "TODO.md"}
    a = next(n for n in notes if n.title == "a")
    assert a.links == ["b", "c"] and "temporal" in a.tags
    rep = detect_drift(notes, DriftConfig(max_inbox_notes=2))
    kinds = {(f.kind, f.path) for f in rep.findings}
    assert ("orphan", "projects/lonely.md") in kinds
    assert ("missing_frontmatter", "projects/c.md") in kinds
    assert ("inbox_dump", "inbox") in kinds
    assert ("orphan", "TODO.md") not in kinds
    assert "## orphan" in render_report(rep)


def test_oversized_folder(tmp_path):
    (tmp_path / "big").mkdir()
    for i in range(5):
        (tmp_path / f"big/{i}.md").write_text(f"---\nstatus: x\n---\n[[{(i+1)%5}]]")
    rep = detect_drift(scan_vault(str(tmp_path), []), DriftConfig(max_folder_notes=3))
    assert [f.kind for f in rep.findings] == ["oversized_folder"]
