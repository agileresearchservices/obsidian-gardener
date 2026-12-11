import os
import asyncio, json
from pathlib import Path
from gardener import watch
from gardener.watch import backoff, due, loose_notes, save_state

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


def test_loose_notes_prunes_ignored_dirs_and_survives_a_vanished_file(tmp_path, monkeypatch):
    for rel in ["a.md", ".git/deep/x.md", "inbox/.git/y.md", "inbox/ok.md", "Projects/deep/z.md"]:
        make(tmp_path, rel)
    seen_dirs = []
    real_walk = os.walk
    monkeypatch.setattr(os, "walk", lambda r: (seen_dirs.append(d) or (d, dn, f) for d, dn, f in real_walk(r)))
    assert set(loose_notes(str(tmp_path), ["inbox"], IGN)) == {"a.md", "inbox/ok.md"}
    assert not any(".git" in d or "Projects" in d for d in seen_dirs)          # never entered
    real_stat = os.stat
    monkeypatch.setattr(Path, "stat",
                        lambda self, **k: (_ for _ in ()).throw(FileNotFoundError()) if self.name == "a.md" else real_stat(self, **k))
    assert set(loose_notes(str(tmp_path), ["inbox"], IGN)) == {"inbox/ok.md"}


def test_save_state_creates_the_directory_and_replaces_atomically(tmp_path):
    f = tmp_path / "new" / "watch.json"
    save_state(f, {"b.md", "a.md"})
    save_state(f, {"c.md"})
    assert json.loads(f.read_text()) == {"seen": ["c.md"]} and [p.name for p in f.parent.iterdir()] == ["watch.json"]


def test_backoff_doubles_and_caps():
    assert [backoff(30, n) for n in (0, 1, 2, 3, 10)] == [30, 30, 60, 120, 600]


def _run(tmp_path, monkeypatch, vault, triggers, fail=False):
    home = tmp_path / "home"
    (home).mkdir(exist_ok=True)

    async def fake_trigger(address):
        triggers.append(1)
        if fail:
            raise ConnectionError("temporal down")

    class Stop(Exception):
        pass

    async def fake_sleep(s):
        fake_sleep.n += 1
        if fake_sleep.n >= 3:
            raise Stop
    fake_sleep.n = 0
    monkeypatch.setattr(watch, "trigger", fake_trigger)
    monkeypatch.setattr(watch.asyncio, "sleep", fake_sleep)
    try:
        asyncio.run(watch.main(["--vault", str(vault), "--home", str(home), "--quiet", "0", "--poll", "1"]))
    except Stop:
        pass
    return home / "watch.json"


def test_missing_vault_is_not_baselined(tmp_path, monkeypatch):
    state = _run(tmp_path, monkeypatch, tmp_path / "nope", [])
    assert not state.exists()


def test_failed_trigger_leaves_the_note_unseen_so_it_is_retried(tmp_path, monkeypatch):
    vault = tmp_path / "v"
    make(vault, "Old.md")
    home = tmp_path / "home"
    home.mkdir()
    (home / "watch.json").write_text(json.dumps({"seen": ["Old.md"]}))
    make(vault, "New.md")
    triggers: list = []
    state = _run(tmp_path, monkeypatch, vault, triggers, fail=True)
    assert len(triggers) >= 2 and json.loads(state.read_text())["seen"] == ["Old.md"]     # retried, never marked seen
    triggers.clear()
    state = _run(tmp_path, monkeypatch, vault, triggers)
    assert len(triggers) == 1 and json.loads(state.read_text())["seen"] == ["New.md", "Old.md"]
