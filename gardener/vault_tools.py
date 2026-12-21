"""The read tools an agent gets over the vault (search, read, tags, backlinks), with no MCP or chat in sight so each front end (the `mcp`
plugin, later the chat) shares them and they can be tested on their own. Read-only: nothing here writes to the vault or the index.

Every note that leaves here goes to a Claude agent, so the same switch applies as for the jobs: with `"claude": false` in config.json
nothing is returned. A note is only read if the index knows it (no `.obsidian`, `.git`, `.trash`) and its path is not a symlink."""
from __future__ import annotations
from collections import Counter
from pathlib import Path
from . import paths
from .frontmatter import normalize_tag
from .memory import is_memory_path
from .paths_guard import safe_path
from .query import browse, search
from .rerank import Reranker
from .settings import claude_allowed, load_settings
from .sqlite_index import SqliteIndex, ollama_embedder

MAX_READ = 200_000   # characters of one note a single call may return


class ToolError(Exception):
    """A message for the agent: what is wrong and what to do."""


class Vault:
    def __init__(self, home: str | Path | None = None) -> None:
        self.home = Path(home or paths.home()).expanduser()
        self.rerank = Reranker()   # reorders the best hits with a small Claude model; on any failure the search order stands

    def _open(self) -> tuple[SqliteIndex, str]:
        if not claude_allowed(self.home):
            raise ToolError("Claude is turned off in Gardener's config.json (\"claude\": false), so notes are not shared with agents. Run `gardener setup` to change it.")
        conf = load_settings(self.home)
        vault = conf.get("vault")
        db = self.home / "index.db"
        if not vault or not Path(vault).expanduser().is_dir():
            raise ToolError("No vault is set up: run `gardener setup`.")
        if not db.exists():
            raise ToolError(f"There is no search index at {db}: run a gardener job (or `gardener setup`) so the vault gets indexed.")
        return SqliteIndex(str(db), readonly=True), str(Path(vault).expanduser())

    def search_notes(self, query: str, limit: int = 10, tags: list[str] | None = None, folder: str = "") -> dict:
        index, vault = self._open()
        try:
            conf = load_settings(self.home)
            embed = ollama_embedder(conf.get("ollama_url", "http://localhost:11434"), conf.get("embed_model", "nomic-embed-text"), timeout=15)
            limit = max(1, min(int(limit), 50))
            if query.strip():
                hits, mode = search(index, query, limit, embed, tags or [], folder, marks=("**", "**"), rerank=self.rerank)
            else:
                hits, mode = browse(index, tags or [], folder)[:limit], "browse"
            tag_of = dict(index.db.execute("select path, tags from fts"))
            return {"mode": mode, "hits": [
                {"path": h.path, "title": h.title, "score": h.score, "matched_by": h.via, "snippet": h.snippet,
                 "passage": h.passage, "memory": is_memory_path(h.path), "tags": tag_of.get(h.path, "").split(), "file": str(Path(vault) / h.path)} for h in hits]}
        finally:
            index.db.close()

    def read_note(self, path: str, max_chars: int = 20_000) -> dict:
        index, vault = self._open()
        try:
            row = index.db.execute("select title from notes where path=?", (path,)).fetchone()
        finally:
            index.db.close()
        file = safe_path(vault, path) if row else None
        if file is None or not file.is_file():
            raise ToolError(f"No note at '{path}'. Use a path exactly as search_notes returned it.")
        text = file.read_text(encoding="utf-8-sig", errors="replace")
        cap = max(1, min(int(max_chars), MAX_READ))
        return {"path": path, "title": row[0], "text": text[:cap], "truncated": len(text) > cap, "chars": len(text)}

    def list_tags(self, prefix: str = "", limit: int = 100) -> dict:
        index, _ = self._open()
        try:
            counts: Counter[str] = Counter()
            for (raw,) in index.db.execute("select tags from fts"):
                counts.update({t for t in map(normalize_tag, raw.split()) if t})
        finally:
            index.db.close()
        want = normalize_tag(prefix) if prefix else ""
        rows = [(t, n) for t, n in counts.most_common() if not want or t == want or t.startswith(want + "/")]
        return {"tags": [{"tag": t, "notes": n} for t, n in rows[:max(1, min(int(limit), 500))]], "total": len(rows)}

    def backlinks(self, path: str) -> dict:
        index, _ = self._open()
        try:
            row = index.db.execute("select title from notes where path=?", (path,)).fetchone()
            if not row:
                raise ToolError(f"No note at '{path}'. Use a path exactly as search_notes returned it.")
            found = index.db.execute("select n.path, n.title from links l join notes n on n.path=l.src where l.dst=? order by n.path",
                                     (row[0].lower(),)).fetchall()
        finally:
            index.db.close()
        return {"path": path, "backlinks": [{"path": p, "title": t} for p, t in found]}
