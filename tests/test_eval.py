import json, os
import pytest
from gardener import evalset
from gardener.evalset import Case, load_cases, metrics, split
from gardener.query import Weights, search
from gardener.sqlite_index import SqliteIndex, note_dated
from gardener.vault import parse_note, scan_vault
from tests.test_sqlite_search import fake_embed

DAY = 86400.0
NOW = 1_800_000_000.0


def vault(tmp_path, files: dict[str, tuple[str, float]]):
    for rel, (text, age_days) in files.items():
        f = tmp_path / rel
        f.parent.mkdir(parents=True, exist_ok=True)
        f.write_text(text)
        os.utime(f, (NOW - age_days * DAY,) * 2)
    return tmp_path


def index_of(tmp_path, db, embed=None):
    idx = SqliteIndex(str(db), embed)
    idx.index_notes(scan_vault(str(tmp_path), []))
    return idx


def test_metrics_math():
    m = metrics(["a", "b", "c"], ["c"])
    assert m["recall@5"] == 1 and m["mrr"] == pytest.approx(1 / 3) and m["ndcg@10"] == pytest.approx(0.5)
    assert metrics(["a"], ["z"]) == {"recall@5": 0, "recall@10": 0, "mrr": 0, "ndcg@10": 0}
    assert metrics(["a", "b"], ["a", "b"])["ndcg@10"] == pytest.approx(1.0)


def test_split_is_stable_and_about_a_quarter():
    cases = [Case(f"q{i}", "x", ["a"], status="confirmed") for i in range(200)]
    dev, held = split(cases)
    assert split(cases) == (dev, held) and len(dev) + len(held) == 200 and 30 < len(held) < 70


def test_load_cases_keeps_only_confirmed_unless_asked(tmp_path):
    f = tmp_path / "q.jsonl"
    f.write_text("\n".join(json.dumps(d) for d in [
        {"id": "a", "query": "x", "expected": ["A.md"], "status": "confirmed"},
        {"id": "b", "query": "y", "expected": ["B.md"]},
        {"id": "c", "query": "z", "expected": [], "status": "confirmed"}]) + "\n")
    assert [c.id for c in load_cases(f)] == ["a"]
    assert [c.id for c in load_cases(f, include_proposed=True)] == ["a", "b"]
    f.write_text("{not json")
    with pytest.raises(SystemExit):
        load_cases(f)


def test_note_dated_prefers_frontmatter_then_mtime():
    n = parse_note("a.md", "---\ndate: 2024-05-01\n---\nbody")
    assert note_dated(n) == 1714521600.0
    n = parse_note("b.md", "---\nupdated: 2024-06-01T12:00:00\n---\nbody")
    assert note_dated(n) > 1714521600.0
    n = parse_note("c.md", "---\ndate: not a date\n---\nbody")
    n.mtime = 123.0
    assert note_dated(n) == 123.0 and note_dated(parse_note("d.md", "x")) == 0.0


def test_recency_boost_prefers_the_newer_of_two_equal_matches(tmp_path):
    vault(tmp_path, {"a old.md": ("budget review notes", 900), "b new.md": ("budget review notes", 5)})
    idx = index_of(tmp_path, tmp_path / "i.db")
    off, _ = search(idx, "budget", 5, weights=Weights(), now=NOW)
    on, _ = search(idx, "budget", 5, weights=Weights(recency=0.4), now=NOW)
    assert [h.path for h in off][0] == "a old.md" and [h.path for h in on][0] == "b new.md"


def test_unknown_dates_get_no_boost_and_no_crash(tmp_path):
    (tmp_path / "x.md").write_text("budget")
    idx = SqliteIndex(str(tmp_path / "i.db"))
    idx.index_notes([parse_note("x.md", "budget")])    # mtime unknown
    hits, _ = search(idx, "budget", weights=Weights(recency=0.4, link=0.2), now=NOW)
    assert [h.path for h in hits] == ["x.md"]


def test_link_boost_lifts_a_note_linked_from_the_best_hit(tmp_path):
    vault(tmp_path, {
        "Hub.md": ("quarterly quarterly quarterly plan see [[Detail]]", 10),
        "A other.md": ("quarterly mention only", 10),
        "Detail.md": ("quarterly mention only, then a good many other words that make this note longer and so match less strongly", 10)})
    idx = index_of(tmp_path, tmp_path / "i.db")
    off, _ = search(idx, "quarterly", 5, weights=Weights())
    on, _ = search(idx, "quarterly", 5, weights=Weights(link=0.3))
    assert off[0].path == "Hub.md" and [h.path for h in off].index("A other.md") < [h.path for h in off].index("Detail.md")
    assert [h.path for h in on].index("Detail.md") < [h.path for h in on].index("A other.md")


def test_old_index_without_dates_still_searches_read_only(tmp_path):
    import sqlite3
    idx = index_of(tmp_path, tmp_path / "i.db")   # empty vault is fine; build an old-shaped index by hand
    idx.db.close()
    db = sqlite3.connect(tmp_path / "old.db")
    db.executescript("create table notes(path text primary key, title text, hash text); create table links(src text, dst text);"
                     "create table chunks(id integer primary key, path text); create table meta(k text primary key, v text);"
                     "create virtual table fts using fts5(path unindexed, title, tags, body);"
                     "insert into notes values ('n.md','n','h'); insert into fts values ('n.md','n','','budget');")
    db.commit(); db.close()
    old = SqliteIndex(str(tmp_path / "old.db"), readonly=True)
    assert not old.dated_enabled and old.dates() == {}
    assert [h.path for h in search(old, "budget", weights=Weights(recency=0.4, link=0.2))[0]] == ["n.md"]


def test_writer_upgrades_an_old_index_and_fills_dates_without_reembedding(tmp_path):
    vault(tmp_path, {"n.md": ("budget", 3)})
    idx = index_of(tmp_path, tmp_path / "i.db", fake_embed)
    idx.db.execute("update notes set dated=0")
    idx.db.commit()
    calls = []
    idx.embed = lambda texts: calls.append(texts) or fake_embed(texts)
    gen = idx.generation()
    stats = idx.index_notes(scan_vault(str(tmp_path), []))
    assert stats["unchanged"] == 1 and not calls and idx.generation() == gen
    assert idx.dates()["n.md"] == pytest.approx(NOW - 3 * DAY, abs=1)


def test_the_eval_runs_on_a_copy_and_the_sweep_reports_held_out(tmp_path):
    files = {f"Topic {i} old.md": (f"budget topic{i} review", 900) for i in range(8)}
    files |= {f"Topic {i} recent.md": (f"budget topic{i} review", 4) for i in range(8)}
    vault(tmp_path / "v", files)
    home = tmp_path / "home"
    home.mkdir()
    idx = index_of(tmp_path / "v", home / "index.db", fake_embed)
    idx.db.close()
    before = (home / "index.db").read_bytes()
    (home / "eval").mkdir()
    (home / "eval" / "queries.jsonl").write_text("\n".join(json.dumps(
        {"id": f"q{i}", "query": f"budget topic{i}", "expected": [f"Topic {i} recent.md"], "status": "confirmed"}) for i in range(8)))
    cases = load_cases(home / "eval" / "queries.jsonl")
    copy = tmp_path / "copy.db"
    evalset.copy_index(home / "index.db", copy)
    c = SqliteIndex(str(copy), readonly=True)
    dev, held = split(cases)
    s = evalset.sweep(c, dev, held, fake_embed, now=NOW)
    assert s["dev"]["best"]["ndcg@10"] >= s["dev"]["off"]["ndcg@10"] and s["best"]["recency"] > 0 and s["held_out"]["best"]["n"] == len(held)
    c.db.close()
    assert (home / "index.db").read_bytes() == before     # the real index is untouched


def test_the_eval_command_prints_scores_and_no_note_text(tmp_path, capsys, monkeypatch):
    vault(tmp_path / "v", {"Secret plan.md": ("the launch codes are swordfish", 3)})
    home = tmp_path / "home"
    (home / "eval").mkdir(parents=True)
    index_of(tmp_path / "v", home / "index.db").db.close()
    (home / "eval" / "queries.jsonl").write_text(json.dumps({"id": "q", "query": "launch codes", "expected": ["Secret plan.md"], "status": "confirmed"}))
    def down(texts):
        raise OSError("no ollama")
    monkeypatch.setattr(evalset, "ollama_embedder", lambda *a, **k: down)
    assert evalset.main(["--home", str(home)]) == 0
    out = capsys.readouterr().out
    assert "recall@5 1.000" in out and "swordfish" not in out and "keyword" in out


def test_a_question_keeps_its_answer_when_the_note_is_moved(tmp_path):
    vault(tmp_path, {"Archive/Budget plan.md": ("quarterly budget plan", 5)})
    idx = index_of(tmp_path, tmp_path / "i.db")
    r = evalset.evaluate(idx, [Case("q", "budget plan", ["Articles/Budget plan.md"], status="confirmed")], None)
    assert r["recall@5"] == 1 and not r["missed"]
