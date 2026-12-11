import asyncio, hashlib, uuid
from pathlib import Path
import pytest
from temporalio.testing import WorkflowEnvironment
from temporalio.worker import Worker
from gardener import activities as a
from gardener.search import SqliteSearcher, make_searcher
from gardener.sqlite_index import SqliteIndex, chunk_text
from gardener.vault import parse_note, scan_vault
from gardener.workflows import SLOW_QUEUE, ApplyBatchesWorkflow, ReorgInput, ReorgPlanWorkflow
from gardener.workflows import ApprovalWorkflow
from tests.helpers import start_plan
from tests.test_links import NOTES, vault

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
    try:
        env = await WorkflowEnvironment.start_time_skipping()
    except Exception as e:
        pytest.skip(str(e))
    async with env:
        async with Worker(env.client, task_queue=SLOW_QUEUE, workflows=[ReorgPlanWorkflow, ApprovalWorkflow, ApplyBatchesWorkflow],
                          activities=[a.plan_links_activity, a.index_vault_activity]):
            h = await start_plan(env, ReorgInput(str(v), mode="links", min_score=0.1, search_backend="sqlite", sqlite_path=str(tmp_path / "i.db"),
                           approval_timeout_days=1))
            for _ in range(100):
                pend = await h.query(ApprovalWorkflow.pending)
                if pend:
                    break
                await asyncio.sleep(0.1)
            assert any(p.id == "link:projects/EKS Autoscaling.md->Bob" for p in pend)
            await h.terminate()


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
    stats = asyncio.run(a.index_vault_activity(str(v), DriftConfig(), db, "", ""))
    idx = SqliteIndex(db, None)
    paths = {r[0] for r in idx.db.execute("select path from notes")}
    assert "archive/Old Plan.md" in paths and ".git/x.md" not in paths
    assert idx.db.execute("select count(*) from fts where fts match 'migration'").fetchone()[0] >= 1   # searchable
    planned = scan_vault(str(v), DriftConfig().ignore_dirs)                                           # planners skip archive
    assert all(not n.path.startswith("archive") for n in planned)
    props = plan_links(planned, SqliteSearcher(idx, planned), 0.0, 5)
    assert all("archive" not in p.target and "Old Plan" not in str(p.payload) for p in props)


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
    from gardener.models import DriftConfig
    v = tmp_path / "v"
    (v / "Payroll and Tax").mkdir(parents=True)
    (v / "Projects").mkdir()
    (v / "Payroll and Tax" / "W2.md").write_text("# W2\nTax form for 2025 wages\n")
    (v / "Projects" / "Taxes.md").write_text("# Taxes\nPlanning notes about the 2025 tax return\n")
    (v / "Projects" / "Garden.md").write_text("# Garden\nTomatoes and basil\n")
    ix = SqliteIndex(str(tmp_path / "i.db"), embed)
    ix.index_notes(notes_of(v))
    return ix, DriftConfig(no_llm_folders=["Payroll and Tax"])


def test_query_hybrid_finds_notes_and_redact_hides_private(tmp_path):
    from gardener.query import search
    ix, cfg = _qindex(tmp_path)
    hits, mode, withheld = search(ix, "tax 2025", 5, cfg, embed=fake_embed)
    assert mode == "hybrid" and {h.path for h in hits} >= {"Payroll and Tax/W2.md", "Projects/Taxes.md"}
    hits, _, withheld = search(ix, "tax 2025", 5, cfg, redact=True, embed=fake_embed)
    assert all("Payroll" not in h.path and "W2" not in h.title for h in hits) and withheld >= 1


def test_query_falls_back_to_keyword_when_embedding_fails(tmp_path):
    from gardener.query import search
    ix, cfg = _qindex(tmp_path)
    def down(_):
        raise ConnectionError("ollama down")
    hits, mode, _ = search(ix, "tomatoes", 5, cfg, embed=down)
    assert mode.startswith("keyword") and hits[0].path == "Projects/Garden.md" and "[" in hits[0].snippet


def test_query_without_vectors_is_keyword_only(tmp_path):
    from gardener.query import search
    ix, cfg = _qindex(tmp_path, embed=None)
    hits, mode, _ = search(ix, "basil", 5, cfg)
    assert mode.startswith("keyword") and [h.path for h in hits] == ["Projects/Garden.md"]
    assert search(ix, "!!!", 5, cfg)[0] == []   # punctuation-only query must not crash FTS


def test_query_ignores_stop_words_but_keeps_all_stopword_queries(tmp_path):
    from gardener.query import _terms, search
    assert _terms("How do I onboard a new hire") == ["onboard", "new", "hire"]
    assert _terms("to be or not to be") == ["to", "be", "or", "not", "to", "be"]
    ix, cfg = _qindex(tmp_path, embed=None)
    assert [h.path for h in search(ix, "what about the basil", 5, cfg)[0]] == ["Projects/Garden.md"]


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
    assert cand["c"].signals["tags"] == 0.0                                  # sharing only the ubiquitous tag adds nothing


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
        assert {h.path for h in search(ix, "renewal contract", 10, None, embed=embed)[0]} == {"A/one.md", "A/two.md", "A/three.md"}
        assert [h.path for h in search(ix, "renewal contract", 10, None, embed=embed, tags=["#Personal"])[0]] == ["A/two.md"]
        assert [h.path for h in search(ix, "renewal contract", 10, None, embed=embed, tags=["project"])[0]] == ["A/one.md"]   # nested
        assert [h.path for h in search(ix, "renewal contract", 10, None, embed=embed, tags=["ops", "project/alpha"])[0]] == ["A/one.md"]
        assert search(ix, "renewal contract", 10, None, embed=embed, tags=["ops", "personal"])[0] == []                       # all must match
