"""Ask the local index a free-text question:  python -m gardener.query "tax form 2025" [--limit 10] [--tag t]... [--json]

Hybrid: BM25 (FTS5) and, when Ollama is reachable and the index holds vectors, nearest chunks (sqlite-vec), merged by
reciprocal-rank fusion. If the query cannot be embedded it falls back to keyword-only and says so on stderr.
"""
from __future__ import annotations
import argparse, json, re, sys
from dataclasses import asdict, dataclass
from pathlib import Path
from .frontmatter import normalize_tag
from .sqlite_index import SqliteIndex, _fts_quote, ollama_embedder
from .paths import HOME

RRF_K = 60
STOPWORDS = frozenset("""a about above after again all also am an and any are as at be because been before being below between both but
by can could did do does doing down during each few for from further had has have having he her here hers him his how i if in into
is it its me more most my no nor not of off on once only or other our out over own same she should so some such than that the their
them then there these they this those through to too under until up us very was we were what when where which while who whom why
will with would you your""".split())


@dataclass
class Hit:
    path: str
    title: str
    score: float
    via: str          # "keyword", "semantic" or "both"
    snippet: str = ""   # what to show: the matching words in context, or for a meaning-only hit the start of the matching passage
    passage: str = ""   # the passage (about 800 characters) that matched by meaning; "" for a keyword-only hit or an index without passages


def _terms(query: str) -> list[str]:
    """Words of the query without stop words ("how do I onboard a new hire" -> onboard, new, hire). A query made only of
    stop words keeps them, so searching for "to be or not to be" still works."""
    words = re.findall(r"\w+", query.lower())
    return [w for w in words if w not in STOPWORDS] or words


def tagged_paths(index: SqliteIndex, tags: list[str]) -> set[str] | None:
    """Paths of the notes carrying every tag in `tags` (None when no tag was asked for)."""
    want = [w for w in map(normalize_tag, tags) if w]
    if not want:
        return None
    out: set[str] = set()
    for path, raw in index.db.execute("select path, tags from fts"):
        have = {normalize_tag(t) for t in raw.split()}
        if all(w in have or any(h.startswith(w + "/") for h in have) for w in want):
            out.add(path)
    return out


def folder_paths(index: SqliteIndex, folder: str) -> set[str] | None:
    """Paths of the notes in top-level `folder` ("." = the vault root), or None when no folder was asked for."""
    if not folder:
        return None
    return {p for (p,) in index.db.execute("select path from notes")
            if (folder == "." and "/" not in p) or p.split("/", 1)[0] == folder and "/" in p}


def keyword_hits(index: SqliteIndex, query: str, k: int, allowed: set[str] | None = None,
                 marks: tuple[str, str] = ("[", "]")) -> list[tuple[str, str]]:
    """(path, snippet) best first. Terms are ORed; BM25 puts notes matching more of them on top. `marks` go around matches."""
    terms = _terms(query)
    if not terms:
        return []
    q = " OR ".join(_fts_quote(t) for t in terms)
    rows = index.db.execute(
        "select path, snippet(fts, 3, ?, ?, '…', 14) from fts where fts match ?"
        + (" and path in (select value from json_each(?))" if allowed is not None else "") + " order by bm25(fts, 0, 4.0, 2.0, 1.0) limit ?",
        (*marks, q, *([json.dumps(sorted(allowed))] if allowed is not None else []), k)).fetchall()
    return [(p, s.replace("\n", " ")) for p, s in rows]


def semantic_passages(index: SqliteIndex, vec: list[float], k: int, allowed: set[str] | None = None) -> list[tuple[str, int]]:
    """(path, id of its nearest chunk) for the notes owning the nearest chunks, best first, one entry per note. With `allowed`,
    look much further down the nearest chunks first, since the filter removes most of them."""
    import sqlite_vec
    rows = index.db.execute(
        "select c.path, c.id from chunk_vec v join chunks c on c.id=v.rowid where v.embedding match ? and k=? order by v.distance",
        (sqlite_vec.serialize_float32(vec), k * (40 if allowed is not None else 4))).fetchall()
    best: dict[str, int] = {}
    for path, chunk in rows:
        if (allowed is None or path in allowed) and path not in best:
            best[path] = chunk
    return list(best.items())[:k]


def semantic_hits(index: SqliteIndex, vec: list[float], k: int, allowed: set[str] | None = None) -> list[str]:
    """Paths of the notes owning the nearest chunks, best first, one entry per note."""
    return [p for p, _ in semantic_passages(index, vec, k, allowed)]


def _brief(text: str, n: int = 240) -> str:
    text = " ".join(text.split())
    return text if len(text) <= n else text[:n].rstrip() + "…"


def browse(index: SqliteIndex, tags: list[str] = (), folder: str = "") -> list[Hit]:
    """Every note that passes the filters, in path order: what there is to show without a query."""
    tagged, in_folder = tagged_paths(index, list(tags)), folder_paths(index, folder)
    rows = index.db.execute("select path, title from notes").fetchall()
    return [Hit(p, t, 0.0, "") for p, t in sorted(rows, key=lambda r: r[0].casefold())
            if (tagged is None or p in tagged) and (in_folder is None or p in in_folder)]


def search(index: SqliteIndex, query: str, limit: int = 10, embed=None, tags: list[str] = (), folder: str = "",
           marks: tuple[str, str] = ("[", "]")) -> tuple[list[Hit], str]:
    """(hits, mode). mode is "hybrid", or "keyword: <why it fell back>". `tags`: only notes carrying all of them;
    `folder`: only notes in that top-level folder ("." = the vault root)."""
    pool = limit * 2
    allowed = tagged_paths(index, list(tags))
    in_folder = folder_paths(index, folder)
    if in_folder is not None:
        allowed = in_folder if allowed is None else allowed & in_folder
    kw = keyword_hits(index, query, pool, allowed, marks)
    sem: list[tuple[str, int]] = []
    mode = "keyword: index has no vectors" if not index.vectors_enabled else "keyword: no embedder"
    if index.vectors_enabled and embed:
        try:
            sem = semantic_passages(index, embed([query])[0], pool, allowed)
            mode = "hybrid"
        except Exception as e:
            mode = f"keyword: could not embed the query ({type(e).__name__})"
    score: dict[str, float] = {}
    via: dict[str, set[str]] = {}
    for rank, (p, _) in enumerate(kw):
        score[p] = score.get(p, 0.0) + 1 / (RRF_K + rank)
        via.setdefault(p, set()).add("keyword")
    for rank, (p, _) in enumerate(sem):
        score[p] = score.get(p, 0.0) + 1 / (RRF_K + rank)
        via.setdefault(p, set()).add("semantic")
    snippets, chunk_of = dict(kw), dict(sem)
    ranked = sorted(score, key=lambda p: -score[p])
    passages = {p: index.passage_text(chunk_of[p])[:1200] for p in ranked[:limit] if p in chunk_of}
    titles = dict(index.db.execute("select path, title from notes"))
    top = max(score.values(), default=1.0)
    hits = [Hit(p, titles.get(p, p), round(score[p] / top, 3), "both" if len(via[p]) == 2 else next(iter(via[p])),
                snippets.get(p) or _brief(passages.get(p, "")), passages.get(p, "")) for p in ranked[:limit]]
    return hits, mode


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(prog="gardener.query", description="Search the local vault index (hybrid, keyword fallback).")
    ap.add_argument("query", nargs="+")
    ap.add_argument("--limit", type=int, default=10)
    ap.add_argument("--tag", action="append", default=[], metavar="TAG", help="only notes with this tag (repeatable: all must match)")
    ap.add_argument("--json", action="store_true")
    ap.add_argument("--home", default=HOME)
    ap.add_argument("--ollama-url", default="http://localhost:11434")
    ap.add_argument("--embed-model", default="nomic-embed-text")
    a = ap.parse_args(argv)
    home = Path(a.home).expanduser()
    db = home / "index.db"
    if not db.exists():
        print(f"no index at {db}; run a gardener job first so the vault gets indexed", file=sys.stderr)
        return 2
    index = SqliteIndex(str(db))
    hits, mode = search(index, " ".join(a.query), a.limit, ollama_embedder(a.ollama_url, a.embed_model, timeout=15), a.tag)
    if mode != "hybrid":
        print(f"[{mode}]", file=sys.stderr)
    if a.json:
        print(json.dumps({"mode": mode, "hits": [asdict(h) for h in hits]}, ensure_ascii=False, indent=1))
        return 0
    for h in hits:
        print(f"{h.score:5.2f}  {h.path}  ({h.via})" + (f"\n       {h.snippet}" if h.snippet else ""))
    if not hits:
        print("no matches")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
