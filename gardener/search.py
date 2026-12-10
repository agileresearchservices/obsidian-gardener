"""Candidate search for related-note linking. Three signals, one score:
lexical (exact names), semantic (related ideas), backlinks. Pluggable behind `Searcher`.
LocalSearcher is a dependency-free stand-in (TF-IDF cosine for 'semantic'); OpenSearchSearcher
talks to the home OpenSearch index once we confirm the file watcher indexes the vault."""
from __future__ import annotations
import json, math, re, urllib.request
from collections import Counter
from dataclasses import dataclass
from typing import Protocol
from .models import Note

_WORD = re.compile(r"[a-z0-9][a-z0-9'-]{2,}")
_STOP = set("the and for with that this from have are was were not but you your our out can will all any has had its into more than then them they their there about which when what who how why".split())


@dataclass
class Candidate:
    target: str  # note title (stem) to link to
    score: float
    signals: dict[str, float]


class Searcher(Protocol):
    def related(self, note: Note, limit: int) -> list[Candidate]: ...


def tokens(text: str) -> list[str]:
    return [w for w in _WORD.findall(text.lower()) if w not in _STOP]


class LocalSearcher:
    default_min_score = 0.25
    W_SEM, W_LEX, W_BACK = 0.55, 0.35, 0.10

    def __init__(self, notes: list[Note]) -> None:
        self.notes = notes
        self.by_title = {n.title.lower(): n for n in notes}
        df: Counter[str] = Counter()
        self.tf: dict[str, Counter[str]] = {}
        for n in notes:
            c = Counter(tokens(n.title + " " + n.body))
            self.tf[n.path] = c
            df.update(c.keys())
        N = max(len(notes), 1)
        self.idf = {t: math.log((1 + N) / (1 + d)) + 1 for t, d in df.items()}
        self.vec = {p: self._norm({t: f * self.idf[t] for t, f in c.items()}) for p, c in self.tf.items()}
        self.inbound: dict[str, set[str]] = {}
        for n in notes:
            for t in n.links:
                self.inbound.setdefault(t, set()).add(n.title.lower())

    @staticmethod
    def _norm(v: dict[str, float]) -> dict[str, float]:
        z = math.sqrt(sum(x * x for x in v.values())) or 1.0
        return {k: x / z for k, x in v.items()}

    def exact_signals(self, note: Note, other: Note) -> tuple[float, float]:
        """(lexical, backlink) for one pair: does `other`'s title appear verbatim in `note`, and does `other` already link to `note`."""
        lex = 1.0 if len(other.title) >= 4 and re.search(rf"(?<!\w){re.escape(other.title.lower())}(?!\w)", note.body.lower()) else 0.0
        back = 1.0 if other.title.lower() in self.inbound.get(note.title.lower(), set()) else 0.0
        return lex, back

    def related(self, note: Note, limit: int = 10) -> list[Candidate]:
        a = self.vec[note.path]
        out: list[Candidate] = []
        for other in self.notes:
            if other.path == note.path:
                continue
            b = self.vec[other.path]
            sem = sum(w * b.get(t, 0.0) for t, w in a.items())
            lex, back = self.exact_signals(note, other)
            score = min(1.0, self.W_SEM * sem + self.W_LEX * lex + self.W_BACK * back)
            if score > 0:
                out.append(Candidate(other.title, round(score, 3), {"semantic": round(sem, 3), "lexical": lex, "backlink": back}))
        return sorted(out, key=lambda c: -c.score)[:limit]


class OpenSearchSearcher:
    default_min_score = 0.25
    """Related-note candidates from the home hybrid-obsidian-mcp index (verified against its mapping, not yet a live cluster).

    Signals (each 0-1), combined with the same exact-name and backlink signals LocalSearcher uses:
      semantic: the note's own chunk embeddings (averaged) -> kNN on the chunk index, best chunk per note
      topical:  BM25 of the note's topics/entities/title over the parent index's summary/topics/entities/title
      lexical:  another note's title appears verbatim in this note (local, exact)
      backlink: the other note already links here (local)
    Index/field names follow hybrid-obsidian-mcp: `obsidian_notes` (chunks, `embedding`, `file_path`) and
    `obsidian_notes_docs` (parent records). `file_path` is vault-relative, so the index must cover the same vault."""
    W_SEM, W_TOP, W_LEX, W_BACK = 0.45, 0.20, 0.25, 0.10

    def __init__(self, url: str, index: str, notes: list[Note], post=None) -> None:
        self.url, self.index = url.rstrip("/"), index
        self.docs_index = f"{index}_docs"
        self.by_path = {n.path: n for n in notes}
        self.local = LocalSearcher(notes)  # for exact-name + backlink signals only
        self._post = post or self._http_post

    def _http_post(self, path: str, body: dict) -> dict:
        req = urllib.request.Request(f"{self.url}/{path}", json.dumps(body).encode(), {"Content-Type": "application/json"})
        return json.load(urllib.request.urlopen(req, timeout=30))

    def _own_embedding(self, path: str) -> list[float] | None:
        hits = self._post(f"{self.index}/_search", {"size": 20, "_source": ["embedding"],
                          "query": {"term": {"file_path": path}}})["hits"]["hits"]
        vecs = [h["_source"]["embedding"] for h in hits if h["_source"].get("embedding")]
        if not vecs:
            return None
        return [sum(c) / len(vecs) for c in zip(*vecs)]

    def _semantic(self, note: Note, k: int) -> dict[str, float]:
        vec = self._own_embedding(note.path)
        if vec is None:
            return {}
        q = {"size": k, "_source": ["file_path"], "query": {"knn": {"embedding": {"vector": vec, "k": k * 3, "filter": {
            "bool": {"must_not": [{"term": {"file_path": note.path}}]}}}}}}
        best: dict[str, float] = {}
        for h in self._post(f"{self.index}/_search", q)["hits"]["hits"]:
            fp = h["_source"]["file_path"]
            best[fp] = max(best.get(fp, 0.0), h["_score"])  # lucene cosinesimil score is already 0-1
        return best

    def _topical(self, note: Note, k: int) -> dict[str, float]:
        parent = self._post(f"{self.docs_index}/_search", {"size": 1, "_source": ["topics", "entities", "title"],
                            "query": {"term": {"file_path": note.path}}})["hits"]["hits"]
        if not parent:
            return {}
        src = parent[0]["_source"]
        text = " ".join([src.get("title", ""), *(src.get("topics") or []), *(src.get("entities") or [])]) \
            if isinstance(src.get("topics", []), list) else note.title
        q = {"size": k, "_source": ["file_path"], "query": {"bool": {
            "must": [{"multi_match": {"query": text, "fields": ["title^2", "topics^2", "entities^2", "summary"]}}],
            "must_not": [{"term": {"file_path": note.path}}]}}}
        hits = self._post(f"{self.docs_index}/_search", q)["hits"]["hits"]
        top = max((h["_score"] for h in hits), default=0.0) or 1.0
        return {h["_source"]["file_path"]: h["_score"] / top for h in hits}

    def related(self, note: Note, limit: int = 10) -> list[Candidate]:
        sem, top = self._semantic(note, limit * 3), self._topical(note, limit * 3)
        out: list[Candidate] = []
        for path in set(sem) | set(top):
            other = self.by_path.get(path)
            if other is None or other.path == note.path:
                continue  # not in this vault (stale index entry) or itself
            lex, back = self.local.exact_signals(note, other)  # only for index candidates, not the whole vault
            sg = {"semantic": round(sem.get(path, 0.0), 3), "topical": round(top.get(path, 0.0), 3), "lexical": lex, "backlink": back}
            score = min(1.0, self.W_SEM * sg["semantic"] + self.W_TOP * sg["topical"] + self.W_LEX * lex + self.W_BACK * back)
            out.append(Candidate(other.title, round(score, 3), sg))
        return sorted(out, key=lambda c: -c.score)[:limit]


class SqliteSearcher:
    """Related-note candidates from the self-built SQLite index (FTS5 + optional sqlite-vec). Same signals and
    Candidate shape as OpenSearchSearcher: semantic (chunk kNN), topical (BM25 of title/tags/key terms),
    lexical (title mentioned verbatim), backlink. Without vectors the semantic weight is redistributed."""
    W_SEM, W_TOP, W_LEX, W_BACK = 0.45, 0.20, 0.25, 0.10
    default_min_score = 0.45  # tuned for rescaled semantic scores (see calibrate)

    def __init__(self, index, notes: list[Note], sem_floor: float | None = None, sem_ceil: float | None = None) -> None:
        self.index = index
        self.by_path = {n.path: n for n in notes}
        self.local = LocalSearcher(notes)  # exact-name + backlink signals
        # Embedding cosines sit in a narrow band (nomic: ~0.4-0.85), so raw values overstate weak matches. Stretch
        # [floor, ceil] onto [0, 1]; by default taken from this vault's own score distribution (p10 / p95).
        if (sem_floor is None or sem_ceil is None) and index.vectors_enabled:
            f, c = self.calibrate(notes)
            sem_floor, sem_ceil = f if sem_floor is None else sem_floor, c if sem_ceil is None else sem_ceil
        self.sem_floor, self.sem_ceil = sem_floor or 0.0, sem_ceil if sem_ceil is not None else 1.0

    def calibrate(self, notes: list[Note], k: int = 10) -> tuple[float, float]:
        """(p10, p95) of each note's top-k raw semantic scores across the vault."""
        vals = sorted(v for n in notes for v in self.index.semantic(n.path, k).values())
        if len(vals) < 20:
            return 0.0, 1.0  # too little data to calibrate; leave raw
        lo, hi = vals[int(0.10 * (len(vals) - 1))], vals[int(0.95 * (len(vals) - 1))]
        return (lo, hi) if hi - lo > 0.05 else (0.0, 1.0)

    def _rescale(self, v: float) -> float:
        return min(1.0, max(0.0, (v - self.sem_floor) / ((self.sem_ceil - self.sem_floor) or 1.0)))

    def _terms(self, note: Note, n: int = 12) -> list[str]:
        freq = Counter(tokens(note.body))
        terms = [*tokens(note.title), *(t.lower() for t in note.tags), *(t for t, _ in freq.most_common(n))]
        return list(dict.fromkeys(terms))

    def related(self, note: Note, limit: int = 10) -> list[Candidate]:
        sem = {p: self._rescale(v) for p, v in self.index.semantic(note.path, limit * 3).items()}
        top = self.index.bm25(note.path, self._terms(note), limit * 3)
        scale = 1.0 if self.index.vectors_enabled else 1.0 / (1.0 - self.W_SEM)
        w_sem = self.W_SEM if self.index.vectors_enabled else 0.0
        out: list[Candidate] = []
        for path in set(sem) | set(top):
            other = self.by_path.get(path)
            if other is None or other.path == note.path:
                continue  # stale index entry or itself
            lex, back = self.local.exact_signals(note, other)
            sg = {"semantic": round(sem.get(path, 0.0), 3), "topical": round(top.get(path, 0.0), 3), "lexical": lex, "backlink": back}
            score = w_sem * sg["semantic"] + scale * (self.W_TOP * sg["topical"] + self.W_LEX * lex + self.W_BACK * back)
            out.append(Candidate(other.title, round(min(1.0, score), 3), sg))
        return sorted(out, key=lambda c: -c.score)[:limit]


BACKENDS = ("local", "opensearch", "sqlite")


def make_searcher(backend: str, notes: list[Note], *, opensearch_url: str = "", opensearch_index: str = "obsidian_notes",
                  sqlite_path: str = "", embed=None) -> Searcher:
    """Pick a search backend. An empty `backend` keeps the old behaviour: OpenSearch if a URL is given, else local."""
    backend = backend or ("opensearch" if opensearch_url else "local")
    if backend == "local":
        return LocalSearcher(notes)
    if backend == "opensearch":
        if not opensearch_url:
            raise ValueError("search_backend='opensearch' needs opensearch_url")
        return OpenSearchSearcher(opensearch_url, opensearch_index, notes)
    if backend == "sqlite":
        if not sqlite_path:
            raise ValueError("search_backend='sqlite' needs sqlite_path")
        from .sqlite_index import SqliteIndex
        return SqliteSearcher(SqliteIndex(sqlite_path, embed), notes)
    raise ValueError(f"unknown search_backend {backend!r}; expected one of {BACKENDS}")
