"""How good is search?  gardener eval [--sweep] [--json]

Runs a set of questions with known answers against a COPY of the search index and reports recall@5, recall@10, MRR and nDCG@10. The
set is a file you keep outside the repository, `<home>/eval/queries.jsonl`, one JSON object per line:

  {"id": "q1", "query": "tax form 2025", "expected": ["Finance/Taxes 2025.md"], "status": "confirmed"}

`status` is "proposed" (drafted, not yet checked by you) or "confirmed"; only confirmed rows count unless --include-proposed. Optional
`tags` and `folder` filter like the search page. A quarter of the questions (chosen by a hash of the id, so it never changes) is held
out: --sweep tries the weights of search.Weights on the rest and reports the held-out quarter for the best of them, so a setting that
only fits the questions it was tuned on shows. Nothing is written to the index or the vault, and no note text is printed."""
from __future__ import annotations
import argparse, hashlib, itertools, json, math, sqlite3, sys, tempfile
from dataclasses import asdict, dataclass, field
from pathlib import Path
from .paths import HOME
from .query import DEFAULT_WEIGHTS, Weights, search
from .sqlite_index import SqliteIndex, ollama_embedder

GRID = {"recency": (0.0, 0.1, 0.2, 0.4), "link": (0.0, 0.05, 0.1, 0.2), "half_life_days": (90.0, 180.0, 365.0)}


@dataclass
class Case:
    id: str
    query: str
    expected: list[str]
    tags: list[str] = field(default_factory=list)
    folder: str = ""
    status: str = "proposed"


def load_cases(path: Path, include_proposed: bool = False) -> list[Case]:
    cases = []
    for n, line in enumerate(path.read_text(encoding="utf-8").splitlines(), 1):
        if not line.strip():
            continue
        try:
            d = json.loads(line)
            c = Case(str(d["id"]), str(d["query"]), [str(p) for p in d["expected"]], [str(t) for t in d.get("tags", [])],
                     str(d.get("folder", "")), str(d.get("status", "proposed")))
        except (ValueError, KeyError, TypeError) as e:
            raise SystemExit(f"{path}:{n}: not a valid question ({type(e).__name__}: {e})") from None
        if c.expected and (include_proposed or c.status == "confirmed"):
            cases.append(c)
    return cases


def is_held_out(case: Case) -> bool:
    return int(hashlib.sha256(case.id.encode()).hexdigest(), 16) % 4 == 0


def split(cases: list[Case]) -> tuple[list[Case], list[Case]]:
    """(dev, held out): about 75% and 25%, the same way every time."""
    return [c for c in cases if not is_held_out(c)], [c for c in cases if is_held_out(c)]


def stem(path: str) -> str:
    """The note's file name without folder or .md. Questions are matched on it, because the gardener moves notes between folders on purpose
    and a question must keep its answer when that happens."""
    return path.rsplit("/", 1)[-1].removesuffix(".md").casefold()


def metrics(ranked: list[str], expected: list[str]) -> dict[str, float]:
    want = set(expected)
    first = next((i for i, p in enumerate(ranked, 1) if p in want), 0)
    dcg = sum(1 / math.log2(i + 1) for i, p in enumerate(ranked[:10], 1) if p in want)
    ideal = sum(1 / math.log2(i + 1) for i in range(1, min(len(want), 10) + 1))
    return {"recall@5": len(want & set(ranked[:5])) / len(want), "recall@10": len(want & set(ranked[:10])) / len(want),
            "mrr": 1 / first if first else 0.0, "ndcg@10": dcg / ideal if ideal else 0.0}


class CachedEmbed:
    """Embed each query once across a sweep."""
    def __init__(self, embed) -> None:
        self.embed, self.cache = embed, {}

    def __call__(self, texts: list[str]) -> list[list[float]]:
        for t in texts:
            if t not in self.cache:
                self.cache[t] = self.embed([t])[0]
        return [self.cache[t] for t in texts]


def evaluate(index: SqliteIndex, cases: list[Case], embed, weights: Weights = DEFAULT_WEIGHTS, now: float | None = None, rerank=None) -> dict:
    """Mean of each metric over `cases`, plus the ids of the cases whose expected notes did not all come back in the top 10."""
    rows, missed, modes = [], [], set()
    for c in cases:
        hits, mode = search(index, c.query, 10, embed, c.tags, c.folder, weights=weights, now=now, rerank=rerank)
        modes.add(mode)
        if rerank is not None and getattr(rerank, "failed", ""):
            modes.add(f"rerank fell back ({rerank.failed})")
        m = metrics([stem(h.path) for h in hits], [stem(e) for e in c.expected])
        rows.append(m)
        if m["recall@10"] < 1:
            missed.append(c.id)
    mean = {k: round(sum(r[k] for r in rows) / len(rows), 4) if rows else 0.0 for k in ("recall@5", "recall@10", "mrr", "ndcg@10")}
    return {"n": len(cases), **mean, "missed": missed, "modes": sorted(modes)}


def sweep(index: SqliteIndex, dev: list[Case], held: list[Case], embed, now: float | None = None) -> dict:
    """The weights with the best dev nDCG@10 (ties go to the smaller weights), with dev and held-out numbers for them and for no boosts."""
    grid = [Weights(r, l, h) for r, l, h in itertools.product(*GRID.values())]
    grid = [w for w in grid if (w.recency or w.link) or w.half_life_days == DEFAULT_WEIGHTS.half_life_days]   # the half-life means nothing with recency off
    scored = sorted(((evaluate(index, dev, embed, w, now)["ndcg@10"], w.recency + w.link, i, w) for i, w in enumerate(grid)),
                    key=lambda t: (-t[0], t[1], t[2]))
    best = scored[0][3]
    off = Weights()
    return {"best": asdict(best),
            "dev": {"best": evaluate(index, dev, embed, best, now), "off": evaluate(index, dev, embed, off, now)},
            "held_out": {"best": evaluate(index, held, embed, best, now), "off": evaluate(index, held, embed, off, now)}}


def copy_index(src: Path, dst: Path) -> None:
    """A private copy of the index (SQLite's own backup, from a read-only connection), so an evaluation can never change the real one."""
    source = sqlite3.connect(f"file:{src}?mode=ro", uri=True, timeout=30)
    try:
        target = sqlite3.connect(dst)
        try:
            source.backup(target)
        finally:
            target.close()
    finally:
        source.close()


def _line(label: str, r: dict) -> str:
    return f"{label:<10} n={r['n']:<3} recall@5 {r['recall@5']:.3f}  recall@10 {r['recall@10']:.3f}  mrr {r['mrr']:.3f}  ndcg@10 {r['ndcg@10']:.3f}"


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(prog="gardener eval", description="Score search against your confirmed questions (see the module help).")
    ap.add_argument("--home", default=HOME)
    ap.add_argument("--queries", help="the questions file (default: <home>/eval/queries.jsonl)")
    ap.add_argument("--sweep", action="store_true", help="try recency and link weights on the dev questions, report the held-out ones")
    ap.add_argument("--include-proposed", action="store_true", help="also count questions you have not confirmed yet")
    ap.add_argument("--rerank", action="store_true", help="also score with the Claude reranker (sends each question and its top passages to Claude)")
    ap.add_argument("--json", action="store_true")
    ap.add_argument("--ollama-url", default="http://localhost:11434")
    ap.add_argument("--embed-model", default="nomic-embed-text")
    a = ap.parse_args(argv)
    home = Path(a.home).expanduser()
    queries, db = Path(a.queries).expanduser() if a.queries else home / "eval" / "queries.jsonl", home / "index.db"
    for what, f in (("questions", queries), ("index", db)):
        if not f.exists():
            print(f"no {what} file at {f}", file=sys.stderr)
            return 2
    cases = load_cases(queries, a.include_proposed)
    if not cases:
        print("no confirmed questions (mark a row \"status\": \"confirmed\", or pass --include-proposed)", file=sys.stderr)
        return 2
    dev, held = split(cases)
    with tempfile.TemporaryDirectory() as tmp:
        copy = Path(tmp) / "index.db"
        copy_index(db, copy)
        index = SqliteIndex(str(copy), readonly=True)
        try:
            embed = CachedEmbed(ollama_embedder(a.ollama_url, a.embed_model, timeout=15))
            out = {"now": evaluate(index, cases, embed), "dev": evaluate(index, dev, embed), "held_out": evaluate(index, held, embed)}
            if a.rerank:
                from .rerank import Reranker
                out["reranked"] = evaluate(index, cases, embed, rerank=Reranker())
            if a.sweep:
                out["sweep"] = sweep(index, dev, held, embed)
        finally:
            index.db.close()
    if a.json:
        print(json.dumps(out, indent=1))
        return 0
    for label in ("now", "reranked", "dev", "held_out"):
        if label in out:
            print(_line(label, out[label]))
    if out["now"]["modes"] != ["hybrid"]:
        print("note: " + "; ".join(out["now"]["modes"]) + " (meaning-based search was not used)")
    if out["now"]["missed"]:
        print("not all expected notes in the top 10 for: " + ", ".join(out["now"]["missed"]))
    if a.sweep:
        s = out["sweep"]
        print(f"\nbest weights on dev: {s['best']}")
        for part in ("dev", "held_out"):
            print(_line(f"{part} off", s[part]["off"]))
            print(_line(f"{part} best", s[part]["best"]))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
