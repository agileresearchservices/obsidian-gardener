import asyncio, hashlib

from temporalio.testing import ActivityEnvironment

from gardener import activities as a
from gardener import importing
from gardener.decisions import DecisionStore
from gardener.models import Proposal


def test_a_note_already_imported_is_found_wherever_it_is(tmp_path):
    (tmp_path / "Projects").mkdir()
    (tmp_path / "Projects" / "m.md").write_text("---\nsource: Wispr Flow\nwispr_id: abc\n---\nx\n")
    (tmp_path / "own.md").write_text("---\nnote_id: def\n---\nmy own note\n")
    assert importing.in_vault(str(tmp_path), {"abc", "def", "ghi"}) == {"abc": "Projects/m.md"}


def test_the_names_status_prints_can_be_paused(monkeypatch):
    from gardener import schedule
    done = []

    async def set_paused(names, paused):
        done.extend(names)
    monkeypatch.setattr(schedule, "set_paused", set_paused)
    schedule.main(["disable", "tags", "gardener-links", "import-wispr"])
    assert done == ["gardener-tags", "gardener-links", "gardener-import-wispr"]


def test_the_mark_in_the_file_name_is_enough(tmp_path):
    mark = importing._short("abc")
    (tmp_path / f"2026-01-02 Sync ({mark}).md").write_text("properties removed\n")
    assert importing.in_vault(str(tmp_path), {"abc"}) == {"abc": f"2026-01-02 Sync ({mark}).md"}


def test_a_second_note_for_one_item_is_never_written(tmp_path):
    vault, home = tmp_path / "vault", tmp_path / "home"
    (vault / "Recruiting").mkdir(parents=True)
    (vault / "Recruiting" / "kept.md").write_text("---\nsource: Wispr Flow\nwispr_id: abc\n---\nx\n")
    staged = home / "imports" / "wispr" / "abc.md"
    staged.parent.mkdir(parents=True)
    staged.write_text("new copy\n")
    p = Proposal("create:wispr:abc", "create_note", "Meetings/copy.md", "r", status="approved", payload={
        "staged": str(staged), "hash": hashlib.sha256(b"new copy\n").hexdigest(), "source": "wispr", "source_id": "abc", "bulk": False})
    state = str(tmp_path / "state.db")
    out = asyncio.run(ActivityEnvironment().run(a.apply_snapshotted_batch_activity, str(tmp_path / "s.git"), str(vault), 1, [p], state))
    assert out == {p.id: "skipped:already_imported"} and not (vault / "Meetings").exists()
    store = DecisionStore(state)
    assert store.imported("wispr") == {"abc"}
    store.close()
