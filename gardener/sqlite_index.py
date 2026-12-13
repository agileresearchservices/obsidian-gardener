"""Self-built search index in one SQLite file (outside the vault): FTS5 for lexical/BM25, sqlite-vec for
chunk embeddings. Incremental: a note is re-indexed only when its content hash changes.
Vectors are optional: without sqlite-vec or an embedder the index is FTS5-only."""
from __future__ import annotations
import hashlib, json, logging, re, sqlite3, struct, urllib.request
from typing import Callable
from .models import Note

log = logging.getLogger(__name__)
Embedder = Callable[[list[str]], list[list[float]]]
CHUNK_CHARS = 800


def chunk_text(note: Note, size: int = CHUNK_CHARS) -> list[str]:
    """Paragraph-packed chunks, each prefixed with the title so it embeds with context."""
    chunks: list[str] = []
    cur = ""
    for para in re.split(r"\n\s*\n", note.body):
        para = para.strip()
        if not para:
            continue
        if cur and len(cur) + len(para) > size:
            chunks.append(cur)
            cur = ""
        cur = f"{cur}\n\n{para}" if cur else para
    if cur:
        chunks.append(cur)
    return [f"{note.title}\n\n{c}" for c in chunks] or [note.title]


def content_hash(note: Note) -> str:
    h = hashlib.sha256()
    h.update("\x00".join([note.title, " ".join(note.tags), " ".join(note.links), note.body]).encode())
    return h.hexdigest()


def ollama_embedder(url: str, model: str, timeout: float = 120) -> Embedder:
    """Batch embeddings from a local Ollama (`/api/embed`)."""
    def embed(texts: list[str]) -> list[list[float]]:
        req = urllib.request.Request(f"{url.rstrip('/')}/api/embed", json.dumps({"model": model, "input": texts}).encode(),
                                     {"Content-Type": "application/json"})
        return json.load(urllib.request.urlopen(req, timeout=timeout))["embeddings"]
    return embed


def _fts_quote(term: str) -> str:
    return '"' + term.replace('"', '""') + '"'


class SqliteIndex:
    def __init__(self, path: str, embed: Embedder | None = None, readonly: bool = False) -> None:
        """`readonly`: open an existing index for queries only (the web UI), never creating or changing anything in it."""
        if readonly:
            self.db = sqlite3.connect(f"file:{path}?mode=ro", uri=True, timeout=30)
        else:
            self.db = sqlite3.connect(path, timeout=30)  # wait for a competing writer instead of failing after the default 5 s
            self.db.execute("pragma journal_mode=wal")      # readers (planners) never block the indexer, or the other way round
        self.embed_failed = 0                           # notes whose embedding failed in this run (Ollama down)
        self.embed = embed
        self.has_vec = self._load_vec()
        self.dim: int | None = None
        if readonly:
            row = self.db.execute("select v from meta where k='dim'").fetchone()
            self.dim = int(row[0]) if row and self.has_vec else None
        else:
            self._init_schema()

    def _load_vec(self) -> bool:
        try:
            import sqlite_vec
            self.db.enable_load_extension(True)
            sqlite_vec.load(self.db)
            self.db.enable_load_extension(False)
            return True
        except Exception as e:  # missing package, or a Python build that blocks extension loading
            log.warning("sqlite-vec unavailable (%s); index is FTS5-only", e)
            return False

    def _init_schema(self) -> None:
        self.db.executescript("""
            create table if not exists notes(path text primary key, title text, hash text);
            create table if not exists links(src text, dst text);
            create index if not exists links_dst on links(dst);
            create table if not exists chunks(id integer primary key, path text);
            create index if not exists chunks_path on chunks(path);
            create table if not exists meta(k text primary key, v text);
            create virtual table if not exists fts using fts5(path unindexed, title, tags, body, tokenize='porter unicode61');
        """)
        row = self.db.execute("select v from meta where k='dim'").fetchone()
        if row and self.has_vec:
            self.dim = int(row[0])
            self._ensure_vec_table()

    def _ensure_vec_table(self) -> None:
        self.db.execute(f"create virtual table if not exists chunk_vec using vec0(embedding float[{self.dim}] distance_metric=cosine)")

    @property
    def vectors_enabled(self) -> bool:
        return self.has_vec and self.dim is not None

    def index_notes(self, notes: list[Note], on_progress=None) -> dict[str, int]:
        """Sync the index to `notes`: add/update changed, delete vanished. Returns counts. Commits per note, so a run that is
        interrupted keeps what it already indexed; `on_progress()` is called after each (the activity heartbeats with it)."""
        known = dict(self.db.execute("select path, hash from notes"))
        current = {n.path: n for n in notes}
        stats = {"indexed": 0, "unchanged": 0, "deleted": 0}
        for path in set(known) - set(current):
            self._delete(path)
            stats["deleted"] += 1
        self.db.commit()
        changed = bool(stats["deleted"])
        for n in notes:
            h = content_hash(n)
            if known.get(n.path) == h:
                stats["unchanged"] += 1
                continue
            self._delete(n.path)
            self._insert(n, h)
            self.db.commit()
            stats["indexed"] += 1
            changed = True
            if on_progress:
                on_progress()
        if changed:
            self.db.execute("insert or replace into meta values ('generation', ?)", (str(self.generation() + 1),))
            self.db.commit()
        return stats

    def generation(self) -> int:
        """Counts index runs that changed something; keys the calibration cache."""
        row = self.db.execute("select v from meta where k='generation'").fetchone()
        return int(row[0]) if row else 0

    def cached_calibration(self, key: str) -> tuple[float, float] | None:
        row = self.db.execute("select v from meta where k='calibration'").fetchone()
        if not row:
            return None
        k, lo, hi = row[0].split("|")
        return (float(lo), float(hi)) if k == key else None

    def store_calibration(self, key: str, lo: float, hi: float) -> None:
        self.db.execute("insert or replace into meta values ('calibration', ?)", (f"{key}|{lo}|{hi}",))
        self.db.commit()

    def _delete(self, path: str) -> None:
        if self.vectors_enabled:
            self.db.execute("delete from chunk_vec where rowid in (select id from chunks where path=?)", (path,))
        self.db.execute("delete from chunks where path=?", (path,))
        self.db.execute("delete from fts where path=?", (path,))
        self.db.execute("delete from links where src=?", (path,))
        self.db.execute("delete from notes where path=?", (path,))

    def _insert(self, n: Note, h: str) -> None:
        self.db.execute("insert into notes values (?,?,?)", (n.path, n.title, h))
        self.db.execute("insert into fts(path,title,tags,body) values (?,?,?,?)", (n.path, n.title, " ".join(n.tags), n.body))
        self.db.executemany("insert into links values (?,?)", [(n.path, t) for t in n.links])
        chunks = chunk_text(n)
        ids = [self.db.execute("insert into chunks(path) values (?)", (n.path,)).lastrowid for _ in chunks]
        if self.embed and self.has_vec:
            try:
                vecs = self.embed(chunks)
            except Exception as e:
                self.embed_failed += 1
                log.warning("embedding failed for %s (%s); note indexed without vectors, will retry next run", n.path, e)
                self.db.execute("update notes set hash='' where path=?", (n.path,))  # forces a re-index once the embedder is back
                return
            if self.dim is None:
                self.dim = len(vecs[0])
                self.db.execute("insert or replace into meta values ('dim', ?)", (str(self.dim),))
                self._ensure_vec_table()
            import sqlite_vec
            self.db.executemany("insert into chunk_vec(rowid, embedding) values (?,?)",
                                [(i, sqlite_vec.serialize_float32(v)) for i, v in zip(ids, vecs) if len(v) == self.dim])

    # --- queries ---

    def own_vector(self, path: str) -> list[float] | None:
        if not self.vectors_enabled:
            return None
        rows = self.db.execute("select v.embedding from chunk_vec v join chunks c on c.id=v.rowid where c.path=?", (path,)).fetchall()
        vecs = [struct.unpack(f"{self.dim}f", r[0]) for r in rows]
        if not vecs:
            return None
        return [sum(c) / len(vecs) for c in zip(*vecs)]

    def semantic(self, path: str, k: int) -> dict[str, float]:
        """Best-chunk cosine similarity (0-1) per other note, from the mean of this note's chunk vectors."""
        vec = self.own_vector(path)
        if vec is None:
            return {}
        import sqlite_vec
        rows = self.db.execute(
            "select c.path, v.distance from chunk_vec v join chunks c on c.id=v.rowid where v.embedding match ? and k=?",
            (sqlite_vec.serialize_float32(vec), k * 4)).fetchall()
        best: dict[str, float] = {}
        for p, dist in rows:
            if p != path:
                best[p] = max(best.get(p, 0.0), max(0.0, 1.0 - dist))
        return dict(sorted(best.items(), key=lambda kv: -kv[1])[:k])

    def bm25(self, path: str, terms: list[str], k: int) -> dict[str, float]:
        """BM25 over title/tags/body for `terms` (OR), excluding `path`. Scores are divided by the note's own score for the
        same query (the best any note could do), so 1.0 means 'as relevant as the note itself', not just 'best of a weak set'."""
        if not terms:
            return {}
        q = " OR ".join(_fts_quote(t) for t in terms)
        rows = self.db.execute("select path, bm25(fts, 0, 4.0, 2.0, 1.0) from fts where fts match ? and path != ? order by 2 limit ?",
                               (q, path, k)).fetchall()
        scores = {p: -s for p, s in rows if s < 0}
        own = self.db.execute("select bm25(fts, 0, 4.0, 2.0, 1.0) from fts where fts match ? and path = ?", (q, path)).fetchone()
        ceiling = max([-own[0] if own and own[0] < 0 else 0.0, *scores.values()], default=0.0) or 1.0
        return {p: s / ceiling for p, s in scores.items()}
