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

    def related(self, note: Note, limit: int = 10) -> list[Candidate]:
        a = self.vec[note.path]
        text = note.body.lower()
        out: list[Candidate] = []
        for other in self.notes:
            if other.path == note.path:
                continue
            b = self.vec[other.path]
            sem = sum(w * b.get(t, 0.0) for t, w in a.items())
            lex = 1.0 if len(other.title) >= 4 and re.search(rf"(?<!\w){re.escape(other.title.lower())}(?!\w)", text) else 0.0
            back = 1.0 if other.title.lower() in self.inbound.get(note.title.lower(), set()) else 0.0
            score = min(1.0, self.W_SEM * sem + self.W_LEX * lex + self.W_BACK * back)
            if score > 0:
                out.append(Candidate(other.title, round(score, 3), {"semantic": round(sem, 3), "lexical": lex, "backlink": back}))
        return sorted(out, key=lambda c: -c.score)[:limit]


class OpenSearchSearcher:
    """Hybrid query against an existing index (fields: title, body). NOT yet verified against the real index."""

    def __init__(self, url: str, index: str, notes: list[Note]) -> None:
        self.url, self.index, self.by_title = url.rstrip("/"), index, {n.title.lower() for n in notes}

    def related(self, note: Note, limit: int = 10) -> list[Candidate]:
        q = {"size": limit + 1, "_source": ["title"], "query": {"more_like_this": {
            "fields": ["title", "body"], "like": note.title + "\n" + note.body[:4000], "min_term_freq": 1, "min_doc_freq": 1}}}
        req = urllib.request.Request(f"{self.url}/{self.index}/_search", json.dumps(q).encode(), {"Content-Type": "application/json"})
        hits = json.load(urllib.request.urlopen(req, timeout=30))["hits"]["hits"]
        top = max((h["_score"] for h in hits), default=1.0) or 1.0
        return [Candidate(h["_source"]["title"], round(h["_score"] / top, 3), {"semantic": h["_score"]})
                for h in hits if h["_source"].get("title", "").lower() in self.by_title and h["_source"]["title"] != note.title][:limit]
