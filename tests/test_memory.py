import datetime, json
import pytest
from gardener.memory import MemoryError, build_memory_note, is_memory_path, memory_info
from gardener.models import DriftConfig
from gardener.sqlite_index import SqliteIndex
from gardener.vault import parse_note, scan_vault
from gardener.vault_tools import Vault

DAY = datetime.date(2026, 12, 21)


def test_a_memory_note_has_frontmatter_and_inert_text():
    path, text = build_memory_note("preference", "Meeting times", "Prefers mornings. See [[Secret]] #todo ![x](http://evil.test/a.png) `rm`", "chat 2026-12-21", today=DAY)
    assert path == "Memory/Meeting times.md"
    note = parse_note(path, text)
    assert note.frontmatter == {"type": "memory", "kind": "preference", "provenance": "user", "updated": "2026-12-21", "source": "chat 2026-12-21"}
    assert note.links == [] and "evil.test/a.png" in text and "![" not in text and "`rm`" not in text.replace("`http", "")
    assert memory_info(note) == {"kind": "preference", "provenance": "user", "updated": "2026-12-21"}


def test_untrusted_provenance_is_visible_in_the_note():
    _, text = build_memory_note("fact", "Vendor", "Uses Acme.", provenance="untrusted", today=DAY)
    note = parse_note("Memory/Vendor.md", text)
    assert note.frontmatter["provenance"] == "untrusted" and "[!warning]" in note.body


@pytest.mark.parametrize("args", [("nope", "T", "x"), ("fact", "", "x"), ("fact", "T", "  "), ("fact", "!!!", "x")])
def test_bad_input_is_refused(args):
    with pytest.raises(MemoryError):
        build_memory_note(*args)
    with pytest.raises(MemoryError):
        build_memory_note("fact", "T", "x", provenance="trusted")


def test_the_title_cannot_leave_the_memory_folder():
    for title in ("../../etc/passwd", "a/b\\c", "..", ".hidden", "x\n---\nkind: y"):
        try:
            path, _ = build_memory_note("fact", title, "x", today=DAY)
        except MemoryError:
            continue
        assert path.startswith("Memory/") and path.count("/") == 1 and ".." not in path and not path.split("/")[1].startswith(".")


def test_jobs_skip_memory_but_search_finds_it(tmp_path):
    v = tmp_path / "v"
    (v / "Memory").mkdir(parents=True)
    path, text = build_memory_note("preference", "Coffee", "Takes oat milk in coffee.", today=DAY)
    (v / path).write_text(text)
    (v / "Plain.md").write_text("about coffee")
    assert [n.path for n in scan_vault(str(v), DriftConfig().ignore_dirs)] == ["Plain.md"]      # reorg, links, frontmatter, propagate
    home = tmp_path / "home"
    home.mkdir()
    (home / "config.json").write_text(json.dumps({"vault": str(v)}))
    idx = SqliteIndex(str(home / "index.db"))
    idx.index_notes(scan_vault(str(v), DriftConfig().index_ignore_dirs))
    idx.db.close()
    vault = Vault(home)
    vault.rerank = lambda q, hits: hits    # no Claude in tests
    hits = {h["path"]: h for h in vault.search_notes("coffee")["hits"]}
    assert hits["Memory/Coffee.md"]["memory"] is True and hits["Plain.md"]["memory"] is False
    assert is_memory_path("Memory/Coffee.md") and not is_memory_path("Memory.md") and not is_memory_path("Other/Memory/x.md")
