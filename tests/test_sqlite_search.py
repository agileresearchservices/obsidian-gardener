import asyncio, hashlib
from pathlib import Path
import pytest
from gardener.search import SqliteSearcher, make_searcher
from gardener.sqlite_index import SqliteIndex, chunk_text
from gardener.vault import parse_note, scan_vault
from gardener import activities as a
from gardener.workflows import ReorgInput
from tests.helpers import gardening, requires_vec
from tests.test_links import vault

sqlite_vec = pytest.importorskip("sqlite_vec")


def fake_embed(texts):
    """Deterministic bag-of-words hashing embedder, dim 64: shared words => similar vectors."""
    out = []
    for t in texts:
        v = [0.0] * 64
        for w in t.lower().split():
            v[int(hashlib.md5(w.encode()).hexdigest(), 16) % 64] += 1.0
        out.append(v)
    return out


def notes_of(v: Path):
    return scan_vault(str(v), [])


def test_chunking_prefixes_title_and_splits():
    n = parse_note("a/T.md", "\n\n".join(["x" * 500, "y" * 500, "z" * 100]))
    ch = chunk_text(n)
    assert len(ch) == 2 and all(c.startswith("T\n\n") for c in ch)


@requires_vec
def test_incremental_index_and_delete(tmp_path):
    v = vault(tmp_path)
    idx = SqliteIndex(str(tmp_path / "i.db"), fake_embed)
    assert idx.index_notes(notes_of(v)) == {"indexed": 5, "unchanged": 0, "deleted": 0}
    assert idx.index_notes(notes_of(v)) == {"indexed": 0, "unchanged": 5, "deleted": 0}
    (v / "people/Bob.md").write_text("Bob now works on gardening.\n")
    (v / "projects/Lonely.md").unlink()
    assert idx.index_notes(notes_of(v)) == {"indexed": 1, "unchanged": 3, "deleted": 1}
    assert idx.db.execute("select count(*) from chunks where path='projects/Lonely.md'").fetchone()[0] == 0
    assert idx.db.execute("select count(*) from chunk_vec").fetchone()[0] == idx.db.execute("select count(*) from chunks").fetchone()[0]


@requires_vec
def test_semantic_and_topical_find_related(tmp_path):
    v = vault(tmp_path)
    notes = notes_of(v)
    idx = SqliteIndex(str(tmp_path / "i.db"), fake_embed)
    idx.index_notes(notes)
    s = SqliteSearcher(idx, notes)
    me = next(n for n in notes if n.title == "EKS Autoscaling")
    got = {c.target: c for c in s.related(me, 5)}
    ranked = sorted(got, key=lambda t: -got[t].score)
    assert ranked[0] == "Bob"  # kNN returns neighbours regardless of distance; min_score in plan_links drops weak ones
    assert got["Bob"].score > 3 * got.get("Lonely", got["Bob"]).score
    assert got["Bob"].signals["semantic"] > 0 and got["Bob"].signals["topical"] > 0
    assert set(got["Bob"].signals) == {"semantic", "topical", "lexical", "backlink", "tags"}


def test_fts_only_without_embedder(tmp_path):
    v = vault(tmp_path)
    notes = notes_of(v)
    idx = SqliteIndex(str(tmp_path / "i.db"), None)
    idx.index_notes(notes)
    assert not idx.vectors_enabled
    me = next(n for n in notes if n.title == "EKS Autoscaling")
    got = {c.target: c for c in SqliteSearcher(idx, notes).related(me, 5)}
    assert "Bob" in got and got["Bob"].signals["semantic"] == 0.0 and got["Bob"].score > 0


def test_hostile_terms_do_not_break_fts(tmp_path):
    notes = [parse_note("a.md", 'AND OR NOT "quoted" (paren) * ^ tokens foo-bar'), parse_note("b.md", "foo bar tokens")]
    idx = SqliteIndex(str(tmp_path / "i.db"), None)
    idx.index_notes(notes)
    SqliteSearcher(idx, notes).related(notes[0], 5)  # must not raise


def test_factory(tmp_path):
    with pytest.raises(ValueError):
        make_searcher("sqlite", [])
    with pytest.raises(ValueError):
        make_searcher("nope", [])
    assert isinstance(make_searcher("sqlite", [], sqlite_path=str(tmp_path / "i.db")), SqliteSearcher)


async def test_workflow_with_sqlite_backend(tmp_path):
    (tmp_path / "v").mkdir()
    v = vault(tmp_path / "v")
    async with gardening() as run:
        props = await run(ReorgInput(str(v), mode="links", min_score=0.1, search_backend="sqlite", sqlite_path=str(tmp_path / "i.db")))
    assert any(p.id == "link:projects/EKS Autoscaling.md->Bob" for p in props)


def test_semantic_rescale_stretches_narrow_band(tmp_path):
    v = vault(tmp_path)
    notes = notes_of(v)
    idx = SqliteIndex(str(tmp_path / "i.db"), fake_embed)
    idx.index_notes(notes)
    me = next(n for n in notes if n.title == "EKS Autoscaling")
    raw = {c.target: c.signals["semantic"] for c in SqliteSearcher(idx, notes, 0.0, 1.0).related(me, 5)}
    scaled = {c.target: c.signals["semantic"] for c in SqliteSearcher(idx, notes, 0.2, 0.8).related(me, 5)}
    assert scaled["Bob"] == pytest.approx(min(1.0, max(0.0, (raw["Bob"] - 0.2) / 0.6)), abs=0.002)
    assert all(0.0 <= x <= 1.0 for x in scaled.values())


def test_calibrate_leaves_tiny_vaults_raw(tmp_path):
    notes = notes_of(vault(tmp_path))
    idx = SqliteIndex(str(tmp_path / "i.db"), fake_embed)
    idx.index_notes(notes)
    assert SqliteSearcher(idx, notes).calibrate(notes[:3]) == (0.0, 1.0)  # 3 notes x 4 neighbours < 20 samples


def test_topical_is_relative_to_own_score(tmp_path):
    notes = [parse_note("a.md", "kubernetes autoscaling eks nodes cluster"), parse_note("b.md", "kubernetes autoscaling eks nodes cluster"),
             parse_note("c.md", "garden tomatoes kubernetes")]
    idx = SqliteIndex(str(tmp_path / "i.db"), None)
    idx.index_notes(notes)
    t = idx.bm25("a.md", ["kubernetes", "autoscaling", "eks", "nodes", "cluster"], 5)
    assert t["b.md"] > 0.9 and t["c.md"] < 0.5  # a weak lone hit is no longer inflated to 1.0


def test_min_score_default_comes_from_backend(tmp_path):
    from gardener.search import LocalSearcher
    notes = notes_of(vault(tmp_path))
    idx = SqliteIndex(str(tmp_path / "i.db"), None)
    assert SqliteSearcher(idx, notes).default_min_score == 0.45 and LocalSearcher(notes).default_min_score == 0.25


@requires_vec
def test_failed_embedding_is_retried_on_the_next_index_run(tmp_path):
    notes = notes_of(vault(tmp_path))
    calls = {"fail": True}
    def flaky(texts):
        if calls["fail"]:
            raise ConnectionError("ollama down")
        return fake_embed(texts)
    idx = SqliteIndex(str(tmp_path / "i.db"), flaky)
    assert idx.index_notes(notes)["indexed"] == 5 and not idx.vectors_enabled
    calls["fail"] = False
    assert idx.index_notes(notes) == {"indexed": 5, "unchanged": 0, "deleted": 0}  # all retried, not skipped as unchanged
    assert idx.vectors_enabled and idx.index_notes(notes)["unchanged"] == 5


class Crash(BaseException):  # not an Exception: the indexer's own embedding handler must not swallow it
    pass


@requires_vec
def test_index_uses_wal_commits_per_note_reports_progress_and_counts_failed_embeddings(tmp_path):
    notes = notes_of(vault(tmp_path))
    db = str(tmp_path / "i.db")
    idx = SqliteIndex(db, fake_embed)
    assert idx.db.execute("pragma journal_mode").fetchone()[0] == "wal"
    ticks = []
    idx.index_notes(notes, on_progress=lambda: ticks.append(1))
    assert len(ticks) == 5 and idx.embed_failed == 0
    # a crash part-way keeps every note that was already committed
    n = {"calls": 0}
    def dies_on_third(texts):
        n["calls"] += 1
        if n["calls"] == 3:
            raise Crash
        return fake_embed(texts)
    db2 = str(tmp_path / "j.db")
    with pytest.raises(Crash):
        SqliteIndex(db2, dies_on_third).index_notes(notes)
    kept = SqliteIndex(db2, fake_embed).db.execute("select count(*) from notes").fetchone()[0]
    assert kept == 2
    # embedding failures are counted
    def down(texts):
        raise ConnectionError("ollama down")
    bad = SqliteIndex(str(tmp_path / "k.db"), down)
    bad.index_notes(notes)
    assert bad.embed_failed == 5


def test_archived_notes_are_indexed_and_searchable_but_never_proposed(tmp_path):
    from gardener.models import DriftConfig
    from gardener.planner import plan_links
    v = vault(tmp_path)
    (v / "archive").mkdir()
    (v / "archive/Old Plan.md").write_text("The gardening migration plan for the old project.\n")
    (v / ".git").mkdir()
    (v / ".git/x.md").write_text("system file\n")
    db = str(tmp_path / "i.db")
    asyncio.run(a.index_vault_activity(str(v), DriftConfig(), db, "", ""))
    idx = SqliteIndex(db, None)
    paths = {r[0] for r in idx.db.execute("select path from notes")}
    assert "archive/Old Plan.md" in paths and ".git/x.md" not in paths
    assert idx.db.execute("select count(*) from fts where fts match 'migration'").fetchone()[0] >= 1   # searchable
    planned = scan_vault(str(v), DriftConfig().ignore_dirs)                                           # planners skip archive
    assert all(not n.path.startswith("archive") for n in planned)
    props = plan_links(planned, SqliteSearcher(idx, planned), 0.0, 5)
    assert all("archive" not in p.target and "Old Plan" not in str(p.payload) for p in props)


@requires_vec
def test_calibration_is_cached_until_the_index_changes(tmp_path, monkeypatch):
    v = vault(tmp_path)
    notes = notes_of(v)
    idx = SqliteIndex(str(tmp_path / "i.db"), fake_embed)
    idx.index_notes(notes)
    runs = []
    real = SqliteSearcher.calibrate
    monkeypatch.setattr(SqliteSearcher, "calibrate", lambda self, n, k=10: (runs.append(1), real(self, n, k))[1])
    SqliteSearcher(idx, notes)
    SqliteSearcher(idx, notes)
    assert len(runs) == 1                                   # second searcher reuses the stored floor and ceiling
    idx.index_notes(notes)                                  # nothing changed: still cached
    SqliteSearcher(idx, notes)
    assert len(runs) == 1
    (v / "people/Bob.md").write_text("Bob now works on gardening.\n")
    idx.index_notes(notes_of(v))                            # the index changed: recalibrate once
    SqliteSearcher(idx, notes_of(v))
    SqliteSearcher(idx, notes_of(v))
    assert len(runs) == 2


# --- free-text query (gardener.query) ---

def _qindex(tmp_path, embed=fake_embed):
    v = tmp_path / "v"
    (v / "Payroll and Tax").mkdir(parents=True)
    (v / "Projects").mkdir()
    (v / "Payroll and Tax" / "W2.md").write_text("# W2\nTax form for 2025 wages\n")
    (v / "Projects" / "Taxes.md").write_text("# Taxes\nPlanning notes about the 2025 tax return\n")
    (v / "Projects" / "Garden.md").write_text("# Garden\nTomatoes and basil\n")
    ix = SqliteIndex(str(tmp_path / "i.db"), embed)
    ix.index_notes(notes_of(v))
    return ix


@requires_vec
def test_query_hybrid_finds_notes(tmp_path):
    from gardener.query import search
    ix = _qindex(tmp_path)
    hits, mode = search(ix, "tax 2025", 5, embed=fake_embed)
    assert mode == "hybrid" and {h.path for h in hits} >= {"Payroll and Tax/W2.md", "Projects/Taxes.md"}


def test_query_falls_back_to_keyword_when_embedding_fails(tmp_path):
    from gardener.query import search
    ix = _qindex(tmp_path)
    def down(_):
        raise ConnectionError("ollama down")
    hits, mode = search(ix, "tomatoes", 5, embed=down)
    assert mode.startswith("keyword") and hits[0].path == "Projects/Garden.md" and "[" in hits[0].snippet


def test_query_without_vectors_is_keyword_only(tmp_path):
    from gardener.query import search
    ix = _qindex(tmp_path, embed=None)
    hits, mode = search(ix, "basil", 5)
    assert mode.startswith("keyword") and [h.path for h in hits] == ["Projects/Garden.md"]
    assert search(ix, "!!!", 5)[0] == []   # punctuation-only query must not crash FTS


def test_query_ignores_stop_words_but_keeps_all_stopword_queries(tmp_path):
    from gardener.query import _terms, search
    assert _terms("How do I onboard a new hire") == ["onboard", "new", "hire"]
    assert _terms("to be or not to be") == ["to", "be", "or", "not", "to", "be"]
    ix = _qindex(tmp_path, embed=None)
    assert [h.path for h in search(ix, "what about the basil", 5)[0]] == ["Projects/Garden.md"]


def _tagged(path, tags, body):
    return parse_note(path, f"---\ntags: [{', '.join(tags)}]\n---\n{body}")


def test_shared_rare_tags_boost_relatedness_and_common_ones_barely_do():
    from gardener.search import W_TAGS, LocalSearcher
    ns = [_tagged("a.md", ["meeting", "zeta-project"], "alpha"), _tagged("b.md", ["meeting", "zeta-project"], "beta"),
          _tagged("c.md", ["meeting"], "gamma")] + [_tagged(f"m{i}.md", ["meeting"], f"filler{i}") for i in range(10)]
    s = LocalSearcher(ns)
    a, b, c = ns[0], ns[1], ns[2]
    assert s.tag_overlap(a, b) > 0.9 and s.tag_overlap(a, c) == 0.0       # #meeting is on every note: worth nothing
    assert s.tag_overlap(a, parse_note("z.md", "no tags")) == 0.0
    cand = {x.target: x for x in s.related(a, 20)}
    assert cand["b"].signals["tags"] > 0.9 and 0 < cand["b"].score <= W_TAGS + 0.01


def test_untagged_notes_score_exactly_as_before(tmp_path):
    from gardener.search import LocalSearcher
    ns = [parse_note("a.md", "alpha beta gamma"), parse_note("b.md", "alpha beta delta")]
    c = LocalSearcher(ns).related(ns[0], 5)[0]
    assert c.signals["tags"] == 0.0 and c.score == round(min(1.0, LocalSearcher.W_SEM * c.signals["semantic"]), 3)


def test_query_tag_filters_keyword_and_semantic_and_nested(tmp_path):
    from gardener.query import search
    v = tmp_path
    (v / "A").mkdir()
    (v / "A/one.md").write_text("---\ntags: [project/alpha, ops]\n---\nrenewal contract details")
    (v / "A/two.md").write_text("---\ntags: [personal]\n---\nrenewal contract details too")
    (v / "A/three.md").write_text("renewal contract details without tags")
    ix = SqliteIndex(str(tmp_path / "i.db"), fake_embed)
    ix.index_notes(notes_of(v))
    for embed in (fake_embed, None):
        assert {h.path for h in search(ix, "renewal contract", 10, embed=embed)[0]} == {"A/one.md", "A/two.md", "A/three.md"}
        assert [h.path for h in search(ix, "renewal contract", 10, embed=embed, tags=["#Personal"])[0]] == ["A/two.md"]
        assert [h.path for h in search(ix, "renewal contract", 10, embed=embed, tags=["project"])[0]] == ["A/one.md"]   # nested
        assert [h.path for h in search(ix, "renewal contract", 10, embed=embed, tags=["ops", "project/alpha"])[0]] == ["A/one.md"]
        assert search(ix, "renewal contract", 10, embed=embed, tags=["ops", "personal"])[0] == []                       # all must match


# ---------------------------------------------------------------- passages: every hit shows the part that matched

LONG = "\n\n".join([f"Paragraph {i} " + "word " * 150 for i in range(5)])


def test_chunk_spans_agree_with_chunk_text_and_point_into_the_body():
    from gardener.sqlite_index import chunk_spans
    n = parse_note("a/Long.md", LONG)
    spans = chunk_spans(n.body)
    assert [f"Long\n\n{t}" for _, _, t in spans] == chunk_text(n) and len(spans) > 1
    for start, end, text in spans:
        assert n.body[start:end] == text           # blank-line separators only, so the chunk is a slice of the body
    assert chunk_spans("") == [] and chunk_spans("\n\n  \n\n") == []


def test_passages_are_stored_with_each_chunk_and_leave_with_the_note(tmp_path):
    v = tmp_path / "v"
    v.mkdir()
    (v / "Long.md").write_text(LONG)
    (v / "Empty.md").write_text("")
    ix = SqliteIndex(str(tmp_path / "i.db"), None)
    ix.index_notes(notes_of(v))
    n_chunks = ix.db.execute("select count(*) from chunks where path='Long.md'").fetchone()[0]
    assert n_chunks > 1 and ix.db.execute("select count(*) from passages where path='Long.md'").fetchone()[0] == n_chunks
    first = ix.db.execute("select id from chunks where path='Long.md' order by id").fetchone()[0]
    assert ix.passage_text(first).startswith("Paragraph 0")
    empty = ix.db.execute("select id from chunks where path='Empty.md'").fetchone()[0]
    assert ix.passage_text(empty) == "Empty"        # a note with no body is its title, as chunk_text has it
    (v / "Long.md").unlink()
    ix.index_notes(notes_of(v))
    assert ix.db.execute("select count(*) from passages where path='Long.md'").fetchone()[0] == 0


@requires_vec
def test_a_meaning_only_hit_shows_the_passage_that_matched(tmp_path, monkeypatch):
    from gardener import query
    ix = _qindex(tmp_path)
    monkeypatch.setattr(query, "keyword_hits", lambda *a, **k: [])        # nothing matches by word: only meaning is left
    hits, mode = query.search(ix, "tax 2025", 5, embed=fake_embed)
    assert mode == "hybrid" and hits and all(h.via == "semantic" for h in hits)
    top = next(h for h in hits if h.path == "Projects/Taxes.md")
    assert "2025 tax return" in top.passage and top.snippet and top.snippet in " ".join(top.passage.split())


@requires_vec
def test_a_hit_by_both_keeps_the_highlighted_words_and_adds_the_passage(tmp_path):
    from gardener.query import search
    hits, _ = search(_qindex(tmp_path), "tax 2025", 5, embed=fake_embed)
    both = next(h for h in hits if h.via == "both")
    assert "[" in both.snippet and both.passage


def test_an_old_index_still_searches_read_only_and_gets_its_passages_from_the_next_writer(tmp_path):
    from gardener.query import search
    ix = _qindex(tmp_path, embed=None)
    ix.db.execute("drop table passages")
    ix.db.execute("delete from meta where k='passages_v'")                # what an index made before passages looks like
    ix.db.commit()
    ix.db.close()
    old = SqliteIndex(str(tmp_path / "i.db"), readonly=True)               # a read-only opener cannot upgrade it, and must not break
    assert not old.passages_enabled
    hits, _ = search(old, "basil", 5)
    assert [h.path for h in hits] == ["Projects/Garden.md"] and hits[0].passage == ""
    old.db.close()
    new = SqliteIndex(str(tmp_path / "i.db"), None)                        # the next writer fills them in, without re-indexing notes
    assert new.db.execute("select count(*) from passages").fetchone()[0] == new.db.execute("select count(*) from chunks").fetchone()[0] > 0
    assert new.db.execute("select v from meta where k='passages_v'").fetchone()[0] == "1"
    first = new.db.execute("select id from chunks where path='Projects/Garden.md'").fetchone()[0]
    assert "Tomatoes and basil" in new.passage_text(first)


# ---------------------------------------------------------------- fresh after a write

def test_index_paths_updates_only_what_it_is_given(tmp_path):
    v = tmp_path / "v"
    v.mkdir()
    for name in ("A", "B", "C"):
        (v / f"{name}.md").write_text(f"{name} original text\n")
    ix = SqliteIndex(str(tmp_path / "i.db"), None)
    ix.index_notes(notes_of(v))
    (v / "A.md").write_text("A changed text\n")
    (v / "B.md").write_text("B also changed but nobody told the index\n")
    (v / "C.md").unlink()
    stats = ix.index_paths([n for n in notes_of(v) if n.path == "A.md"], ["C.md", "Never There.md"])
    assert stats == {"indexed": 1, "unchanged": 0, "deleted": 1}
    assert ix.db.execute("select count(*) from fts where fts match 'changed' and path='A.md'").fetchone()[0] == 1
    assert ix.db.execute("select count(*) from notes where path='C.md'").fetchone()[0] == 0
    assert ix.db.execute("select count(*) from fts where fts match 'nobody'").fetchone()[0] == 0     # B was not looked at


def test_reindex_paths_activity_adds_changes_and_drops_what_is_gone_or_not_allowed(tmp_path):
    from gardener.models import DriftConfig
    v = tmp_path / "v"
    (v / "archive").mkdir(parents=True)
    (v / ".obsidian").mkdir()
    (v / "Keep.md").write_text("Keep this note\n")
    (v / "Gone.md").write_text("About to be deleted\n")
    (v / "Outside.md").symlink_to(tmp_path / "elsewhere.md")
    (tmp_path / "elsewhere.md").write_text("not in the vault\n")
    db = str(tmp_path / "i.db")
    asyncio.run(a.index_vault_activity(str(v), DriftConfig(), db, "", ""))
    (v / "Keep.md").write_text("Keep this note, now with rhubarb\n")
    (v / "Gone.md").unlink()
    (v / "New.md").write_text("A new note about quinces\n")
    (v / ".obsidian/x.md").write_text("never indexed\n")
    got = asyncio.run(a.reindex_paths_activity(str(v), DriftConfig(), db, "", "",
                                               ["Keep.md", "Gone.md", "New.md", ".obsidian/x.md", "Outside.md", "../evil.md", "notes.txt"]))
    assert got["indexed"] == 2 and got["deleted"] == 1
    idx = SqliteIndex(db, None)
    assert {r[0] for r in idx.db.execute("select path from notes")} == {"Keep.md", "New.md"}
    assert idx.db.execute("select count(*) from fts where fts match 'rhubarb' or fts match 'quinces'").fetchone()[0] == 2
