from gardener.settle import find_conflicts


def test_a_year_in_a_note_name_is_not_a_sync_conflict(tmp_path):
    for n in ("Return.md", "Return 2025.md", "Return 1.md", "Return 2.md", "Return 13.md"):
        (tmp_path / n).write_text("x\n")
    assert find_conflicts(str(tmp_path)) == ["Return 13.md", "Return 2.md"]
