"""Approval memory and metrics, kept in the durable state DB (same file as the propagation change store).

- A rejected proposal is never proposed again (keyed so that re-editing a source note does not resurrect a rejected addendum).
- Every approve/reject/auto decision is logged, so `approve stats` shows which producers are worth their reviewing time."""
from __future__ import annotations
import hashlib, json, sqlite3, time
from .models import Proposal

AUTO_SAFE = {"set_frontmatter"}  # mechanical, byte-exact, snapshot-covered; prose edits (addenda, moves, links) always need a human


def reject_key(p: Proposal) -> str:
    if p.action == "add_addendum":
        return p.id.rsplit(":", 1)[0]  # addendum:<target><-<source>, without the per-edit marker
    if p.action == "set_frontmatter":
        return f"{p.id}#{hashlib.sha1(json.dumps(p.payload.get('set'), sort_keys=True, default=str).encode()).hexdigest()[:10]}"
    return p.id


def group_label(p: Proposal) -> str:
    d = p.payload
    if p.action == "set_frontmatter":
        return "set " + ", ".join(f"{k}={v}" for k, v in (d.get("set") or {}).items())
    if p.action == "add_addendum":
        return f"addenda from {d.get('source', '?')}"
    if p.action == "add_tag":
        return f"add {'new ' if d.get('new') else ''}tag #{d.get('tag', '?')}"
    if p.action == "rename_tag":
        return f"rename #{d.get('old', '?')} -> #{d.get('new', '?')}"
    if p.action == "write_taxonomy":
        return f"create {p.target}"
    if p.action == "add_link":
        return f"links added to {p.target}"
    if p.action == "move":
        return "moves to " + (d.get("to", "?").rsplit("/", 1)[0] if "/" in d.get("to", "") else "vault root")
    return p.action


class DecisionStore:
    def __init__(self, path: str) -> None:
        import os
        self.db = sqlite3.connect(os.path.expanduser(path), timeout=30)
        self.db.execute("pragma journal_mode=wal")
        self.db.execute("create table if not exists decisions(key text, action text, decision text, ts real)")
        self.db.execute("create table if not exists pending(key text, wf text, ts real)")  # proposals waiting in an approval workflow

    def pending_keys(self, max_age_days: float) -> set[str]:
        """Keys of proposals still waiting for a decision in some approval workflow. Entries older than `max_age_days` (the
        approval timeout) are ignored, so an approval that was terminated or lost can't hide its proposals forever."""
        cutoff = time.time() - max_age_days * 86400
        return {k for (k,) in self.db.execute("select key from pending where ts > ?", (cutoff,))}

    def add_pending(self, proposals: list[Proposal], wf: str) -> None:
        now = time.time()
        self.db.execute("delete from pending where wf=?", (wf,))  # idempotent under activity retries
        self.db.executemany("insert into pending values (?,?,?)", [(reject_key(p), wf, now) for p in proposals])
        self.db.commit()

    def clear_pending(self, wf: str) -> None:
        self.db.execute("delete from pending where wf=?", (wf,))
        self.db.commit()

    def rejected(self) -> set[str]:
        return {k for (k,) in self.db.execute("select key from decisions where decision='rejected'")}

    def record(self, proposals: list[Proposal], auto: set[str] = frozenset()) -> None:
        now = time.time()
        rows = [(reject_key(p), p.action, "auto" if p.id in auto else p.status, now) for p in proposals if p.status in ("approved", "rejected")]
        self.db.executemany("insert into decisions values (?,?,?,?)", rows)
        self.db.commit()

    def stats(self) -> list[tuple[str, int, int, int]]:
        """(action, approved, rejected, auto) per action."""
        return list(self.db.execute(
            "select action, sum(decision='approved'), sum(decision='rejected'), sum(decision='auto') from decisions group by action order by action"))

    def close(self) -> None:
        self.db.close()


def drop_rejected(proposals: list[Proposal], rejected: set[str]) -> list[Proposal]:
    return [p for p in proposals if reject_key(p) not in rejected]


def drop_pending(proposals: list[Proposal], pending: set[str]) -> list[Proposal]:
    """Proposals already waiting in an approval workflow are not proposed a second time."""
    return [p for p in proposals if reject_key(p) not in pending]
