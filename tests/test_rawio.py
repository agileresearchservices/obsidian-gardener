"""Byte-exactness guarantees for everything that writes to the vault."""
import os, subprocess
import pytest
from gardener.applier import apply_add_link, apply_move
from gardener.frontmatter import apply_set_frontmatter
from gardener.models import Proposal
from gardener.rawio import SkipFile, decode, encode, load, save, write_atomic, write_new
from gardener.snapshot import snapshot
from gardener.vault import scan_vault

SAMPLES = [b"", b"x", b"a\n", b"a\nb", b"a\r\nb\r\n", b"a\r\nb", b"\xef\xbb\xbfa\nb\n", b"\xef\xbb\xbf---\r\nk: v\r\n---\r\nbody\r\n",
           "héllo ✓\r\n日本語\r\n".encode(), b"\n\n\n", b"\r\n\r\n"]


@pytest.mark.parametrize("data", SAMPLES)
def test_decode_encode_is_identity(data):
    tf = decode(data)
    assert "\r" not in tf.text
    assert encode(tf, tf.text) == data


@pytest.mark.parametrize("data,reason", [(b"a\r\nb\nc", "mixed_line_endings"), (b"a\rb", "unsupported_line_endings"),
                                         (b"ok\n\xff\xfe bad", "not_utf8"), (b"a\r\nb\rc", "unsupported_line_endings")])
def test_unroundtrippable_files_are_refused(data, reason):
    with pytest.raises(SkipFile) as e:
        decode(data)
    assert e.value.reason == reason


def test_save_is_atomic_preserves_mode_and_leaves_no_temp(tmp_path, monkeypatch):
    p = tmp_path / "n.md"
    p.write_bytes(b"one\r\ntwo\r\n")
    os.chmod(p, 0o640)
    tf = load(p)
    save(p, tf, "one\nTWO\n")
    assert p.read_bytes() == b"one\r\nTWO\r\n" and (p.stat().st_mode & 0o777) == 0o640
    assert [x.name for x in tmp_path.iterdir()] == ["n.md"]
    monkeypatch.setattr(os, "replace", lambda *a: (_ for _ in ()).throw(OSError("disk full")))
    with pytest.raises(OSError):
        save(p, tf, "never written\n")
    assert p.read_bytes() == b"one\r\nTWO\r\n" and [x.name for x in tmp_path.iterdir()] == ["n.md"]  # original intact, temp cleaned


def fm(path, setv, expect):
    return Proposal(f"fm:{path}", "set_frontmatter", path, "r", {"set": setv, "expect": expect})


def test_frontmatter_edit_on_crlf_note_keeps_crlf_everywhere(tmp_path):
    p = tmp_path / "n.md"
    p.write_bytes(b"---\r\ntitle: T\r\n---\r\nline one\r\nline two\r\n")
    assert apply_set_frontmatter(str(tmp_path), fm("n.md", {"status": "current"}, {"status": None})) == "applied"
    assert p.read_bytes() == b"---\r\ntitle: T\r\nstatus: current\r\n---\r\nline one\r\nline two\r\n"


def test_bom_notes_keep_their_bom_and_are_not_double_fronted(tmp_path):
    p = tmp_path / "n.md"
    p.write_bytes(b"\xef\xbb\xbf---\ntitle: T\n---\nbody\n")
    assert apply_set_frontmatter(str(tmp_path), fm("n.md", {"status": "current"}, {"status": None})) == "applied"
    assert p.read_bytes() == b"\xef\xbb\xbf---\ntitle: T\nstatus: current\n---\nbody\n"
    q = tmp_path / "m.md"
    q.write_bytes(b"\xef\xbb\xbfplain body\n")
    assert apply_set_frontmatter(str(tmp_path), fm("m.md", {"status": "current"}, {"status": None})) == "applied"
    assert q.read_bytes() == b"\xef\xbb\xbf---\nstatus: current\n---\nplain body\n"


def test_scan_vault_sees_frontmatter_behind_a_bom(tmp_path):
    (tmp_path / "n.md").write_bytes(b"\xef\xbb\xbf---\nstatus: current\n---\nbody\n")
    (n,) = scan_vault(str(tmp_path), [])
    assert n.frontmatter == {"status": "current"}


@pytest.mark.parametrize("data", [b"a\r\nb\nc\n", b"x\n\xff\xfe\n", b"old\rmac\r"])
def test_every_applier_skips_unsafe_files_without_touching_them(tmp_path, data):
    p = tmp_path / "n.md"
    p.write_bytes(data)
    assert apply_add_link(str(tmp_path), Proposal("l", "add_link", "n.md", "r", {"link": "B"})).startswith("skipped:")
    assert apply_set_frontmatter(str(tmp_path), fm("n.md", {"status": "x"}, {"status": None})).startswith("skipped:")
    assert p.read_bytes() == data


def test_move_rewrites_links_but_never_corrupts_other_notes(tmp_path):
    (tmp_path / "inbox").mkdir()
    (tmp_path / "inbox/mv.md").write_bytes(b"x\n")
    crlf = tmp_path / "a.md"; crlf.write_bytes(b"\xef\xbb\xbfsee [[inbox/mv]]\r\nmore\r\n")
    bad = tmp_path / "b.md"; bad.write_bytes(b"[[inbox/mv]] \xff\xfe not utf8\n")
    mixed = tmp_path / "c.md"; mixed.write_bytes(b"[[inbox/mv]]\r\nx\ny\n")
    assert apply_move(str(tmp_path), Proposal("m", "move", "inbox/mv.md", "r", {"to": "notes/mv.md"})) == "applied+skipped:links_not_rewritten:2"
    assert crlf.read_bytes() == b"\xef\xbb\xbfsee [[notes/mv]]\r\nmore\r\n"
    assert bad.read_bytes() == b"[[inbox/mv]] \xff\xfe not utf8\n" and mixed.read_bytes() == b"[[inbox/mv]]\r\nx\ny\n"  # skipped, untouched


def test_snapshots_are_byte_exact_despite_hostile_git_config(tmp_path, monkeypatch):
    gitcfg = tmp_path / "gitconfig"
    gitcfg.write_text("[core]\n\tautocrlf = true\n\teol = lf\n[filter \"x\"]\n\tclean = tr a-z A-Z\n")
    monkeypatch.setenv("GIT_CONFIG_GLOBAL", str(gitcfg))
    monkeypatch.setenv("GIT_CONFIG_SYSTEM", os.devnull)
    v = tmp_path / "v"; v.mkdir()
    (v / ".gitattributes").write_text("* text=auto eol=lf filter=x\n")
    payload = {"crlf.md": b"a\r\nb\r\n", "bom.md": b"\xef\xbb\xbf---\r\nk: v\r\n---\r\n", "mixed.md": b"a\r\nb\nc\r\n", "lower.md": b"keep me lower\n"}
    for n, d in payload.items():
        (v / n).write_bytes(d)
    gd = str(tmp_path / "s.git")
    sha = snapshot(gd, str(v), "before")
    for n, d in payload.items():
        got = subprocess.run(["git", "--git-dir", gd, "show", f"{sha}:{n}"], capture_output=True, check=True).stdout
        assert got == d, n


@pytest.mark.parametrize("write", [write_atomic, write_new])
def test_a_planted_temp_symlink_is_not_written_through(tmp_path, write):
    other = tmp_path / "other.txt"
    other.write_text("mine")
    (tmp_path / ".note.md.gardener-tmp").symlink_to(other)
    write(tmp_path / "note.md", b"new")
    assert other.read_text() == "mine" and (tmp_path / "note.md").read_bytes() == b"new"
    assert sorted(p.name for p in tmp_path.iterdir()) == ["note.md", "other.txt"]
