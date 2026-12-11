import os
from gardener.watch import due, loose_notes

IGN = (".obsidian", ".git", ".trash", "archive")


def make(tmp, rel, age=1000.0):
    p = tmp / rel
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text("x")
    t = 1_000_000 - age
    os.utime(p, (t, t))


def test_loose_notes_are_root_and_inbox_only_without_the_rules_note(tmp_path):
    for rel in ["Loose.md", "Folder Rules.md", "Projects/a.md", "inbox/n.md", "Misc/sub/m.md", ".obsidian/x.md", "archive/old.md"]:
        make(tmp_path, rel)
    assert set(loose_notes(str(tmp_path), ["inbox", "misc"], IGN)) == {"Loose.md", "inbox/n.md", "Misc/sub/m.md"}


def test_due_waits_for_quiet_forgets_departed_notes_and_ignores_seen():
    cur = {"Old.md": 0.0, "New.md": 999_000.0, "Typing.md": 999_990.0}
    ready, seen = due(cur, {"Old.md", "Gone.md"}, now=1_000_000.0, quiet_seconds=120)
    assert ready == ["New.md"]                                  # Typing.md was edited 10 s ago: not yet
    assert seen == {"Old.md", "New.md"}                         # Gone.md forgotten, Typing.md still unseen
    assert due(cur, seen, 1_000_200.0, 120)[0] == ["Typing.md"]
