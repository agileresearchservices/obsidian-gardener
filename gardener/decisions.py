"""Approval memory and metrics, kept in the durable state DB (same file as the propagation change store).

- A rejected proposal is never proposed again (keyed so that re-editing a source note does not resurrect a rejected addendum).
- Every approve/reject/auto decision is logged, so `approve stats` shows which producers are worth their reviewing time."""
from __future__ import annotations
import hashlib, json, sqlite3, time
from .models import Proposal

# Actions that CAN be auto-approved, and only when the user lists them in `auto_approve` (config.json / --auto-approve). Everything is
# snapshotted before it is applied. Not listed: write_taxonomy (creates a note), which always needs a click.
AUTO_SAFE = {"set_frontmatter", "rename_tag", "add_tag", "add_link", "move", "add_addendum"}
# An opted-in action is still only auto-approved at or above this confidence (prose and file moves get the highest bar).
AUTO_FLOOR = {"rename_tag": 0.9, "add_tag": 0.85, "add_link": 0.8, "move": 0.9, "add_addendum": 0.9}


def is_new_tag(p: Proposal) -> bool:
    """A brand-new tag (not in the vault's vocabulary yet). A rename's payload also has a "new" key, holding the new name."""
    return p.action == "add_tag" and bool(p.payload.get("new"))


def auto_ok(p: Proposal, auto_approve: list[str], floors: dict[str, float] | None = None) -> bool:
    """Approved without asking? Only when the user opted in to the action (config `auto_approve`), the confidence reaches the
    floor, and the proposal is not a brand-new tag or a link the LLM judge never saw ("(unjudged)"): those always need a human."""
    if p.action not in auto_approve or p.action not in AUTO_SAFE or is_new_tag(p) or p.reason.rstrip().endswith("(unjudged)"):
        return False
    return p.confidence >= {**AUTO_FLOOR, **(floors or {})}.get(p.action, 0.0)


# --- the Slack digest groups by kind (all links together), not by note ---
BULK_KINDS = {"add_link": "links", "add_tag": "tags", "rename_tag": "renames", "set_frontmatter": "frontmatter", "move": "moves",
              "add_addendum": "addenda"}
KIND_ORDER = ["links", "tags", "renames", "frontmatter", "moves", "addenda"]
KIND_NAMES = {"links": "Links", "tags": "Tags", "renames": "Tag renames", "frontmatter": "Frontmatter changes", "moves": "Moves",
              "addenda": "Addenda (text not shown in Slack)"}
HIGH_BUTTON_KINDS = {"links", "tags", "renames", "frontmatter"}  # what "Approve all high-confidence" covers: never file moves or prose


def digest_key(p: Proposal, high: float = 0.8) -> str:
    """`links:high`, `renames:low`... for the bulk kinds (a new tag is never "high"); `g:<group label>` for everything
    else (the taxonomy note), which keeps its own row."""
    kind = BULK_KINDS.get(p.action)
    if kind is None:
        return "g:" + group_label(p)
    return f"{kind}:{'high' if p.confidence >= high and not is_new_tag(p) else 'low'}"


def key_matches(key: str, p: Proposal, high: float = 0.8) -> bool:
    """`all:high` is every high-confidence proposal of the mechanical kinds (never moves or addenda, which keep their own rows)."""
    k = digest_key(p, high)
    return (k.endswith(":high") and k.split(":")[0] in HIGH_BUTTON_KINDS) if key == "all:high" else k == key


def digest_label(key: str) -> str:
    if key == "all:high":
        return "All high-confidence"
    if key.startswith("g:"):
        return key[2:]
    kind, tier = key.split(":")
    return KIND_NAMES.get(kind, kind) + ("" if tier == "high" else " (needs a look)")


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
