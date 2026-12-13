from gardener import importing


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
