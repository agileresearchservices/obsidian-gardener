"""Candidate search for related-note linking. Three signals, one score:
lexical (exact names), semantic (related ideas), backlinks. Pluggable behind `Searcher`.
LocalSearcher is a dependency-free stand-in (TF-IDF cosine for 'semantic'); SqliteSearcher (FTS5 + sqlite-vec, embeddings via local Ollama) is the real backend."""
from __future__ import annotations
import math, os, re
from collections import Counter
from dataclasses import dataclass
from typing import Protocol
from .frontmatter import normalize_tag
from .models import Note

W_TAGS = 0.15  # shared tags add at most this to a pair's score (a boost, so untagged notes score exactly as before)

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


class ExactSignals:
    """The two cheap pairwise signals every searcher shares: exact title mention and existing backlink. No TF-IDF, no index."""

    def __init__(self, notes: list[Note]) -> None:
        self.inbound: dict[str, set[str]] = {}
        for n in notes:
            for t in n.links:
                self.inbound.setdefault(t, set()).add(n.title.lower())
        self.tagset = {n.path: {t for t in map(normalize_tag, n.tags) if t} for n in notes}
        df = Counter(t for ts in self.tagset.values() for t in ts)
        self.tag_idf = {t: math.log(len(notes) / c) for t, c in df.items()}  # a tag on every note says nothing; a rare one a lot

    def exact_signals(self, note: Note, other: Note) -> tuple[float, float]:
        """(lexical, backlink) for one pair: does `other`'s title appear verbatim in `note`, and does `other` already link to `note`."""
        lex = 1.0 if len(other.title) >= 4 and re.search(rf"(?<!\w){re.escape(other.title.lower())}(?!\w)", note.body.lower()) else 0.0
        back = 1.0 if other.title.lower() in self.inbound.get(note.title.lower(), set()) else 0.0
        return lex, back


    def tag_overlap(self, note: Note, other: Note) -> float:
        """0-1: tag overlap weighted by rarity (IDF-weighted Jaccard), so two notes sharing a rare tag count for much more
        than two sharing #meeting."""
        a, b = self.tagset.get(note.path, set()), self.tagset.get(other.path, set())
        union = sum(self.tag_idf.get(t, 0.0) for t in a | b)
        return sum(self.tag_idf.get(t, 0.0) for t in a & b) / union if union else 0.0


class LocalSearcher(ExactSignals):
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
        ExactSignals.__init__(self, notes)

    @staticmethod
    def _norm(v: dict[str, float]) -> dict[str, float]:
        z = math.sqrt(sum(x * x for x in v.values())) or 1.0
        return {k: x / z for k, x in v.items()}

    def related(self, note: Note, limit: int = 10) -> list[Candidate]:
        a = self.vec[note.path]
        out: list[Candidate] = []
        for other in self.notes:
            if other.path == note.path:
                continue
            b = self.vec[other.path]
            sem = sum(w * b.get(t, 0.0) for t, w in a.items())
            lex, back = self.exact_signals(note, other)
            tg = self.tag_overlap(note, other)
            score = min(1.0, self.W_SEM * sem + self.W_LEX * lex + self.W_BACK * back + W_TAGS * tg)
            if score > 0:
                out.append(Candidate(other.title, round(score, 3), {"semantic": round(sem, 3), "lexical": lex, "backlink": back, "tags": round(tg, 3)}))
        return sorted(out, key=lambda c: -c.score)[:limit]


class SqliteSearcher:
    """Related-note candidates from the self-built SQLite index (FTS5 + optional sqlite-vec). Same signals and
    Candidate shape (shared by all searchers): semantic (chunk kNN), topical (BM25 of title/tags/key terms),
    lexical (title mentioned verbatim), backlink. Without vectors the semantic weight is redistributed."""
    W_SEM, W_TOP, W_LEX, W_BACK = 0.45, 0.20, 0.25, 0.10
    default_min_score = 0.45  # tuned for rescaled semantic scores (see calibrate)

    def __init__(self, index, notes: list[Note], sem_floor: float | None = None, sem_ceil: float | None = None) -> None:
        self.index = index
        self.by_path = {n.path: n for n in notes}
        self.local = ExactSignals(notes)  # exact-name + backlink signals (not a full TF-IDF model)
        # Embedding cosines sit in a narrow band (nomic: ~0.4-0.85), so raw values overstate weak matches. Stretch
        # [floor, ceil] onto [0, 1]; by default taken from this vault's own score distribution (p10 / p95).
        if (sem_floor is None or sem_ceil is None) and index.vectors_enabled:
            f, c = self._calibration(notes)
            sem_floor, sem_ceil = f if sem_floor is None else sem_floor, c if sem_ceil is None else sem_ceil
        self.sem_floor, self.sem_ceil = sem_floor or 0.0, sem_ceil if sem_ceil is not None else 1.0

    def _calibration(self, notes: list[Note]) -> tuple[float, float]:
        """calibrate(), cached in the index and recomputed only when the index changed or the note set differs: it costs one
        vector query per note, which a propagate run for one edited note should not pay every 30 minutes."""
        key = f"{self.index.generation()}:{len(notes)}"
        hit = self.index.cached_calibration(key)
        if hit is not None:
            return hit
        fc = self.calibrate(notes)
        self.index.store_calibration(key, *fc)
        return fc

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
            tg = self.local.tag_overlap(note, other)
            sg = {"semantic": round(sem.get(path, 0.0), 3), "topical": round(top.get(path, 0.0), 3), "lexical": lex, "backlink": back,
                  "tags": round(tg, 3)}
            score = w_sem * sg["semantic"] + scale * (self.W_TOP * sg["topical"] + self.W_LEX * lex + self.W_BACK * back) + W_TAGS * tg
            out.append(Candidate(other.title, round(min(1.0, score), 3), sg))
        return sorted(out, key=lambda c: -c.score)[:limit]


BACKENDS = ("sqlite", "local")  # local = test double only


def make_searcher(backend: str, notes: list[Note], *, sqlite_path: str = "", embed=None) -> Searcher:
    """SQLite is the search backend. 'local' (in-memory TF-IDF) exists only as a dependency-free test double."""
    backend = backend or "sqlite"
    if backend == "local":
        return LocalSearcher(notes)
    if backend == "sqlite":
        if not sqlite_path:
            raise ValueError("search_backend='sqlite' needs sqlite_path")
        from .sqlite_index import SqliteIndex
        return SqliteSearcher(SqliteIndex(os.path.expanduser(sqlite_path), embed), notes)
    raise ValueError(f"unknown search_backend {backend!r}; expected one of {BACKENDS}")
