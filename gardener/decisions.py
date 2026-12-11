"""Approval memory and metrics, kept in the durable state DB (same file as the propagation change store).

- A rejected proposal is never proposed again (keyed so that re-editing a source note does not resurrect a rejected addendum).
- Every approve/reject/auto decision is logged, so `approve stats` shows which producers are worth their reviewing time.
- Three kinds of "no": `rejected` (a human, or the automatic private-folder rejection), `auto_rejected` (left unanswered past the
  timeout; permanent like a rejection) and `suppressed` (dropped by a confidence floor or a pattern learned from the user's own
  rejections; NOT permanent, it is re-evaluated every run so a proposal returns when its score rises or the pattern is lifted)."""
from __future__ import annotations
import hashlib, json, re, sqlite3, time
from collections import Counter
from pathlib import PurePosixPath
from .models import DriftConfig, Proposal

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
    floor, and the proposal is not a brand-new tag or a link the LLM judge never kept (no `judged` marker): those always need a human.
    Callers also exclude proposals touching never-send folders (slack_notify.is_hidden)."""
    if p.action not in auto_approve or p.action not in AUTO_SAFE or is_new_tag(p) or p.reason.rstrip().endswith("(unjudged)"):
        return False
    if p.action == "add_link" and not p.payload.get("judged"):
        return False  # only a link the LLM judge actually kept (a run without the judge, or one that sent nothing, has no marker)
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


# --- auto-reject: floors and patterns learned from the user's own rejections ---

def _folder(path: str, depth: int = 2) -> str:
    return "/".join(PurePosixPath(path).parts[:-1][:depth]) or "(vault root)"


def scopes(p: Proposal) -> list[str]:
    """The patterns a proposal belongs to: the folder of its note, plus the tag, rename, link title or destination folder.
    Rejecting several of one pattern (and never approving one) teaches the planner to stop proposing it."""
    d, out = p.payload, [f"{p.action}|folder:{_folder(p.target)}"]
    if p.action == "add_tag":
        out.append(f"add_tag|tag:{d.get('tag', '')}")
    elif p.action == "rename_tag":
        out.append(f"rename_tag|{d.get('old', '')}->{d.get('new', '')}")
    elif p.action == "add_link":
        out.append(f"add_link|link:{str(d.get('link', '')).lower()}")
    elif p.action == "move":
        out.append(f"move|to:{_folder(str(d.get('to', '')))}")
    return out


def auto_reject_reason(p: Proposal, floors: dict[str, float] | None = None, counts: dict[str, tuple[int, int]] | None = None,
                       learn_after: int = 0) -> str:
    """Why a proposal should be dropped before anyone is asked, or "". `counts` is DecisionStore.scope_counts():
    {scope: (human rejections, approvals)}. A pattern is learned only when it has `learn_after` rejections and no approval."""
    floor = (floors or {}).get(p.action)
    if floor is not None and p.confidence < floor:
        return f"confidence {p.confidence:g} below {floor:g}"
    if learn_after > 0 and counts:
        for s in scopes(p):
            rejected, approved = counts.get(s, (0, 0))
            if rejected >= learn_after and approved == 0:
                return f"learned: {rejected} similar rejected, none approved ({s})"
    return ""


def reason_kind(reason: str) -> str:
    return "below floor" if reason.startswith("confidence") else "learned"


class DecisionStore:
    def __init__(self, path: str) -> None:
        import os
        self.db = sqlite3.connect(os.path.expanduser(path), timeout=30)
        self.db.execute("pragma journal_mode=wal")
        self.db.execute("create table if not exists decisions(key text, action text, decision text, ts real)")
        self.db.execute("create table if not exists pending(key text, wf text, ts real)")  # proposals waiting in an approval workflow
        for col, typ in (("confidence", "real"), ("target", "text"), ("scopes", "text"), ("reason", "text")):  # added later: older files lack them
            try:
                self.db.execute(f"alter table decisions add column {col} {typ}")
            except sqlite3.OperationalError:
                pass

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
        """Never proposed again: rejected by a human, or left unanswered past the timeout. (`suppressed` is not in here.)"""
        return {k for (k,) in self.db.execute("select key from decisions where decision in ('rejected', 'auto_rejected')")}

    def _insert(self, p: Proposal, decision: str, now: float, reason: str | None = None) -> None:
        self.db.execute("insert into decisions(key, action, decision, ts, confidence, target, scopes, reason) values (?,?,?,?,?,?,?,?)",
                        (reject_key(p), p.action, decision, now, p.confidence, p.target, json.dumps(scopes(p)), reason))

    def record(self, proposals: list[Proposal], auto: set[str] = frozenset()) -> None:
        now = time.time()
        for p in proposals:
            if p.status in ("approved", "rejected", "auto_rejected", "private_rejected"):
                reason = {"auto_rejected": "stale: no decision before the timeout", "private_rejected": "private"}.get(p.status)
                self._insert(p, "auto" if p.id in auto else ("rejected" if p.status == "private_rejected" else p.status), now, reason)
        self.db.commit()

    def scope_counts(self, cfg: DriftConfig) -> dict[str, tuple[int, int]]:
        """{scope: (human rejections, approvals)} for learning. Auto-approvals count as approvals (no one objected);
        rejections of notes under no_llm_folders are ignored (those are the automatic private-folder rejections)."""
        from .privacy import is_private
        rej: Counter = Counter()
        app: Counter = Counter()
        for target, raw, decision in self.db.execute(
                "select target, scopes, decision from decisions where scopes is not null and decision in ('rejected', 'approved', 'auto') "
                "and coalesce(reason, '') != 'private'"):  # 'private': rejected automatically because it touched a never-send folder
            if target and is_private(target, cfg):
                continue
            for s in json.loads(raw):
                (rej if decision == "rejected" else app)[s] += 1
        return {s: (rej[s], app[s]) for s in set(rej) | set(app)}

    def record_suppressed(self, items: list[tuple[Proposal, str]]) -> list[tuple[Proposal, str]]:
        """Log proposals dropped by a floor or a learned pattern, once per (proposal, kind of reason) so stats and the Slack
        line do not grow on every run. Returns the ones newly logged."""
        now, new = time.time(), []
        for p, reason in items:
            seen = self.db.execute("select 1 from decisions where key=? and decision='suppressed' and reason like ?",
                                   (reject_key(p), reason.split(" ")[0] + "%")).fetchone()
            if not seen:
                self._insert(p, "suppressed", now, reason)
                new.append((p, reason))
        self.db.commit()
        return new

    def suppressed(self, limit: int = 50) -> list[tuple[str, str, str, float | None, float]]:
        """(key, action, reason, confidence, ts), newest first."""
        return list(self.db.execute(
            "select key, action, reason, confidence, ts from decisions where decision='suppressed' order by ts desc limit ?", (limit,)))

    def release(self, prefix: str, dry_run: bool = False) -> int:
        """Forget rejections, stale rejections and suppressions so the planner may propose them again: rows whose key starts
        with `prefix`, or that belong to exactly the scope `prefix` (e.g. `add_link|link:ai`, never a substring). It must name
        something specific (`add_link:Notes/x`, `add_tag|tag:ai`), not just an action. Returns how many rows match (removed
        unless dry_run)."""
        prefix = prefix.strip()
        if len(prefix) < 3 or not re.search(r"[:|]\S", prefix):
            raise ValueError("release needs at least 3 characters and something specific after the action, "
                             "like add_link:Notes/x or add_tag|tag:ai, to avoid forgetting everything")
        where = ("decision in ('rejected', 'auto_rejected', 'suppressed') and (instr(key, ?) = 1 or "
                 "exists (select 1 from json_each(coalesce(decisions.scopes, '[]')) where value = ?))")
        if dry_run:
            return self.db.execute(f"select count(*) from decisions where {where}", (prefix, prefix)).fetchone()[0]
        n = self.db.execute(f"delete from decisions where {where}", (prefix, prefix)).rowcount
        self.db.commit()
        return n

    def stats(self) -> list[tuple[str, int, int, int]]:
        """(action, approved, rejected, auto) per action."""
        return list(self.db.execute(
            "select action, sum(decision='approved'), sum(decision='rejected'), sum(decision='auto') from decisions group by action order by action"))

    def stats_extra(self) -> dict[str, dict]:
        """Per action: suppressed and auto_rejected counts, and the confidence range of approved/auto proposals (the data for
        choosing a floor: it should sit below what you reliably approve)."""
        out: dict[str, dict] = {}
        for action, supp, stale, lo, avg in self.db.execute(
                "select action, sum(decision='suppressed'), sum(decision='auto_rejected'), "
                "min(case when decision in ('approved','auto') then confidence end), avg(case when decision in ('approved','auto') then confidence end) "
                "from decisions group by action"):
            out[action] = {"suppressed": supp or 0, "auto_rejected": stale or 0, "min_conf": lo, "avg_conf": avg}
        return out

    def close(self) -> None:
        self.db.close()


def drop_rejected(proposals: list[Proposal], rejected: set[str]) -> list[Proposal]:
    return [p for p in proposals if reject_key(p) not in rejected]


def drop_pending(proposals: list[Proposal], pending: set[str]) -> list[Proposal]:
    """Proposals already waiting in an approval workflow are not proposed a second time."""
    return [p for p in proposals if reject_key(p) not in pending]
