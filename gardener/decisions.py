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
AUTO_SAFE = {"set_frontmatter", "rename_tag", "add_tag", "add_link", "move"}   # never model-written prose (add_addendum): a person reads that
# An opted-in action is still only auto-approved at or above this confidence (prose and file moves get the highest bar).
AUTO_FLOOR = {"rename_tag": 0.9, "add_tag": 0.85, "add_link": 0.8, "move": 0.9}


def is_new_tag(p: Proposal) -> bool:
    """A brand-new tag (not in the vault's vocabulary yet). A rename's payload also has a "new" key, holding the new name."""
    return p.action == "add_tag" and bool(p.payload.get("new"))


def wilson_lower(k: int, n: int, z: float = 1.96) -> float:
    """Lower bound of the 95% Wilson interval for a success rate k/n: how sure we are the true approval rate is at least this high."""
    if n <= 0:
        return 0.0
    ph = k / n
    return max(0.0, (ph + z * z / (2 * n) - z * ((ph * (1 - ph) + z * z / (4 * n)) / n) ** 0.5) / (1 + z * z / n))


def spot_check(key: str, percent: int) -> bool:
    """A deterministic share of otherwise auto-approvable proposals goes to a human anyway, so precision above the floor keeps
    being measured (otherwise automation blinds the very data that justifies it)."""
    return percent > 0 and int(hashlib.sha1(key.encode()).hexdigest()[:8], 16) % 100 < percent


def move_evidence_ok(p: Proposal) -> bool:
    """A move is auto-approved only with >= 3 units of evidence from >= 2 kinds (links, tags, similar notes): one wikilink is not enough."""
    ev = p.payload.get("evidence")
    if not ev:
        return False
    parts = [float(ev.get("links", 0)), float(ev.get("tags", 0)), float(ev.get("similar", 0))]
    return sum(parts) >= 3 and sum(1 for x in parts if x >= 1) >= 2


def auto_ok(p: Proposal, auto_approve: list[str], floors: dict[str, float] | None = None) -> bool:
    """Approved without asking? Only when the user opted in to the action (config `auto_approve`), the confidence reaches the
    floor, and the proposal is not a brand-new tag or a link the LLM judge never kept (no `judged` marker): those always need a human.
    Callers also exclude proposals touching never-send folders (slack_notify.is_hidden)."""
    if p.action not in auto_approve or p.action not in AUTO_SAFE or is_new_tag(p) or p.reason.rstrip().endswith("(unjudged)"):
        return False
    if p.action == "add_link" and not p.payload.get("judged"):
        return False  # only a link the LLM judge actually kept (a run without the judge, or one that sent nothing, has no marker)
    if p.action == "move" and not move_evidence_ok(p):
        return False
    return p.confidence >= {**AUTO_FLOOR, **(floors or {})}.get(p.action, 0.0)


# --- the Slack digest groups by kind (all links together), not by note ---
BULK_KINDS = {"add_link": "links", "add_tag": "tags", "rename_tag": "renames", "set_frontmatter": "frontmatter", "move": "moves",
              "add_addendum": "addenda"}
KIND_ORDER = ["links", "tags", "renames", "frontmatter", "newtag", "moves", "addenda"]
KIND_NAMES = {"links": "Links", "tags": "Tags", "renames": "Tag renames", "frontmatter": "Frontmatter changes", "moves": "Moves",
              "addenda": "Addenda (text not shown in Slack)"}
RISKY_KINDS = {"newtag", "moves", "addenda"}  # always rendered in the digest, never pushed off by the row limit
HIGH_BUTTON_KINDS = {"links", "tags", "renames", "frontmatter"}  # what "Approve all high-confidence" covers: never file moves or prose


def digest_key(p: Proposal, high: float = 0.8) -> str:
    """`links:high`, `renames:low`... for the bulk kinds (a new tag is never "high"); `g:<group label>` for everything
    else (the taxonomy note), which keeps its own row."""
    kind = BULK_KINDS.get(p.action)
    if kind is None:
        return "g:" + group_label(p)
    if is_new_tag(p):
        return f"newtag:{p.payload.get('tag', '?')}"            # a brand-new tag is decided one tag at a time, and is named
    judged_ok = p.action != "add_link" or bool(p.payload.get("judged"))  # a link the judge never kept is never "high"
    return f"{kind}:{'high' if p.confidence >= high and judged_ok else 'low'}"


def key_matches(key: str, p: Proposal, high: float = 0.8) -> bool:
    """`all:high` is every high-confidence proposal of the mechanical kinds (never moves or addenda, which keep their own rows)."""
    k = digest_key(p, high)
    return (k.endswith(":high") and k.split(":")[0] in HIGH_BUTTON_KINDS) if key == "all:high" else k == key


def digest_label(key: str) -> str:
    if key == "all:high":
        return "All high-confidence"
    if key.startswith("g:"):
        return key[2:]
    kind, tier = key.split(":", 1)
    if kind == "newtag":
        return f"New tag #{tier}"
    return KIND_NAMES.get(kind, kind) + ("" if tier == "high" else " (needs a look)")


def cli_only(key: str) -> bool:
    """Rows Slack can reject but never approve: addendum text is not posted there, so it cannot be read before approving."""
    return key.startswith("addenda:")


def needs_review_first(key: str) -> bool:
    """Rows the bot will not bulk-approve until their Details were opened: low-confidence kinds and brand-new tags."""
    return key.endswith(":low") or key.startswith("newtag:")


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
    """The pattern a proposal belongs to: the tag, the rename, the link title or the destination folder (a value, not where the
    note happens to live), or the folder for frontmatter and addenda. Rejecting a pattern in several separate reviews (and never
    approving it) teaches the planner to stop proposing it."""
    d = p.payload
    if p.action == "add_tag":
        return [f"add_tag|tag:{d.get('tag', '')}"]
    if p.action == "rename_tag":
        return [f"rename_tag|{d.get('old', '')}->{d.get('new', '')}"]
    if p.action == "add_link":
        return [f"add_link|link:{str(d.get('link', '')).lower()}"]
    if p.action == "move":
        return [f"move|to:{_folder(str(d.get('to', '')))}"]
    return [f"{p.action}|folder:{_folder(p.target)}"]          # frontmatter, addenda: the only pattern is where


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


def summary_text(summary: dict[str, dict[str, int]], days: int = 7) -> str:
    """A count-only line for Slack/the CLI from DecisionStore.summary(). Empty when nothing happened."""
    names = {"auto": "auto-approved", "approved": "approved by you", "rejected": "rejected by you", "private": "private-folder (auto-rejected, never shown)", "suppressed": "suppressed (floor or learned)",
             "auto_rejected": "stale-rejected", "would_auto": "would auto-approve (dry-run)", "would_suppress": "would suppress (dry-run)"}
    parts = []
    for decision, label in names.items():
        by = summary.get(decision)
        if by:
            parts.append(f"{label} {sum(by.values())} (" + ", ".join(f"{n} {a}" for a, n in sorted(by.items())) + ")")
    return f"last {days} days: " + "; ".join(parts) if parts else ""


def reason_kind(reason: str) -> str:
    return "below floor" if reason.startswith("confidence") else "learned"


class DecisionStore:
    def __init__(self, path: str) -> None:
        import os
        self.db = sqlite3.connect(os.path.expanduser(path), timeout=30)
        self.db.execute("pragma journal_mode=wal")
        self.db.execute("create table if not exists decisions(key text, action text, decision text, ts real)")
        self.db.execute("create table if not exists pending(key text, wf text, ts real)")  # proposals waiting in an approval workflow
        self.db.execute("create table if not exists reviews(key text primary key, ts real, gap text, explanation text, suggestion text, model text)")
        for col, typ in (("confidence", "real"), ("target", "text"), ("scopes", "text"), ("reason", "text"), ("evidence", "text"), ("run", "text")):  # added later: older files lack them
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

    def _insert(self, p: Proposal, decision: str, now: float, reason: str | None = None, run: str = "") -> None:
        self.db.execute("insert into decisions(key, action, decision, ts, confidence, target, scopes, reason, evidence, run) values (?,?,?,?,?,?,?,?,?,?)",
                        (reject_key(p), p.action, decision, now, p.confidence, p.target, json.dumps(scopes(p)), reason,
                         json.dumps(p.evidence, default=str) if p.evidence else None, run or None))

    def record(self, proposals: list[Proposal], auto: set[str] = frozenset(), run: str = "") -> None:
        """`run` is the workflow run recording them: a retried activity must not count a decision twice."""
        now = time.time()
        done = {k for (k,) in self.db.execute("select key from decisions where run = ?", (run,))} if run else set()
        for p in proposals:
            if p.status in ("approved", "rejected", "auto_rejected", "private_rejected") and reject_key(p) not in done:
                reason = {"auto_rejected": "stale: no decision before the timeout", "private_rejected": "private"}.get(p.status)
                self._insert(p, "auto" if p.id in auto else ("rejected" if p.status == "private_rejected" else p.status), now, reason, run)
        self.db.commit()

    def scope_counts(self, cfg: DriftConfig) -> dict[str, tuple[int, int]]:
        """{scope: (separate rejections, approvals)} for learning. A rejection is counted once per approval workflow that
        recorded it (they share a timestamp), so one bulk Reject of 25 notes is ONE rejection, not 25. Auto-approvals count as
        approvals (no one objected); rejections of notes under no_llm_folders are ignored (those are the automatic
        private-folder rejections)."""
        from .privacy import is_private
        rej: dict[str, set] = {}
        app: Counter = Counter()
        for target, raw, decision, ts in self.db.execute(
                "select target, scopes, decision, ts from decisions where scopes is not null and decision in ('rejected', 'approved', 'auto') "
                "and coalesce(reason, '') != 'private'"):  # 'private': rejected automatically because it touched a never-send folder
            if target and is_private(target, cfg):
                continue
            for s in json.loads(raw):
                if decision == "rejected":
                    rej.setdefault(s, set()).add(ts)
                else:
                    app[s] += 1
        return {s: (len(rej.get(s, ())), app[s]) for s in set(rej) | set(app)}

    def record_suppressed(self, items: list[tuple[Proposal, str]], decision: str = "suppressed") -> list[tuple[Proposal, str]]:
        """Log proposals dropped by a floor or a learned pattern (decision "suppressed", or "would_suppress" in dry-run), once
        per (proposal, kind of reason) so stats and the Slack line do not grow on every run. Returns the ones newly logged."""
        now, new = time.time(), []
        for p, reason in items:
            seen = self.db.execute("select 1 from decisions where key=? and decision=? and reason like ?",
                                   (reject_key(p), decision, reason.split(" ")[0] + "%")).fetchone()
            if not seen:
                self._insert(p, decision, now, reason)
                new.append((p, reason))
        self.db.commit()
        return new

    def record_would_auto(self, proposals: list[Proposal]) -> int:
        """Dry-run: log what auto-approve WOULD have applied (once per proposal), without applying it."""
        now, n = time.time(), 0
        for p in proposals:
            if not self.db.execute("select 1 from decisions where key=? and decision='would_auto'", (reject_key(p),)).fetchone():
                self._insert(p, "would_auto", now, "dry-run")
                n += 1
        self.db.commit()
        return n

    def audit(self, since: float, kinds: tuple[str, ...] = ("auto", "would_auto")) -> list[tuple[float, str, str, str, float | None, str]]:
        """(ts, decision, action, target, confidence, key) of automatic decisions since `since`, newest first."""
        q = ",".join("?" * len(kinds))
        return list(self.db.execute(
            f"select ts, decision, action, coalesce(target, ''), confidence, key from decisions where ts >= ? and decision in ({q}) order by ts desc",
            (since, *kinds)))

    def unreviewed_rejections(self, limit: int = 20) -> list[dict]:
        """Your own rejections (not the automatic private-folder ones, not timeouts) that have no review yet, newest first."""
        cur = self.db.execute(
            "select d.key, d.action, d.target, d.confidence, d.evidence, d.scopes from decisions d "
            "where d.decision='rejected' and coalesce(d.reason, '') != 'private' and d.target is not null "
            "and not exists (select 1 from reviews r where r.key = d.key) group by d.key order by max(d.ts) desc limit ?", (limit,))
        return [{"key": k, "action": a, "target": t, "confidence": c, "evidence": json.loads(e) if e else {}, "scopes": json.loads(s) if s else []}
                for k, a, t, c, e, s in cur]

    def record_review(self, key: str, gap: str, explanation: str, suggestion: str, model: str) -> None:
        self.db.execute("insert or replace into reviews values (?,?,?,?,?,?)", (key, time.time(), gap, explanation, suggestion, model))
        self.db.commit()

    def reviews(self, since: float = 0.0) -> list[tuple[str, str, str, str]]:
        """(key, gap, explanation, suggestion) of reviews since `since`, newest first."""
        return list(self.db.execute("select key, gap, explanation, suggestion from reviews where ts >= ? order by ts desc", (since,)))

    def why(self, prefix: str) -> list[dict]:
        """Every recorded decision whose key starts with `prefix` (or whose target does), oldest first, with everything stored about it."""
        cur = self.db.execute(
            "select ts, key, action, decision, confidence, target, scopes, reason, evidence from decisions "
            "where instr(key, ?) = 1 or target = ? order by ts", (prefix, prefix))
        names = [c[0] for c in cur.description]
        out = []
        for row in cur:
            d = dict(zip(names, row))
            d["scopes"] = json.loads(d["scopes"]) if d["scopes"] else []
            d["evidence"] = json.loads(d["evidence"]) if d["evidence"] else {}
            rv = self.db.execute("select gap, explanation, suggestion from reviews where key=?", (d["key"],)).fetchone()
            d["review"] = {"gap": rv[0], "explanation": rv[1], "suggestion": rv[2]} if rv else None
            out.append(d)
        return out

    def summary(self, since: float) -> dict[str, dict[str, int]]:
        """{decision: {action: count}} since `since`."""
        out: dict[str, dict[str, int]] = {}
        for decision, action, n in self.db.execute(
                "select case when decision = 'rejected' and coalesce(reason, '') = 'private' then 'private' else decision end, action, count(*) "
                "from decisions where ts >= ? group by 1, action", (since,)):
            out.setdefault(decision, {})[action] = n
        return out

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

    def calibration(self, action: str, min_n: int = 20, lower: float = 0.95) -> tuple[list[tuple[float, int, int, float]], float | None]:
        """How well confidence predicts YOUR decisions. For each confidence threshold seen: (threshold, N, approved, Wilson lower
        bound of the approval rate among your human decisions at or above it). And the lowest threshold whose lower bound reaches
        `lower` with at least `min_n` decisions (None: not enough evidence yet). Auto-approvals are not counted: nobody judged them."""
        rows = list(self.db.execute(
            "select confidence, decision from decisions where action=? and confidence is not null and decision in ('approved', 'rejected')", (action,)))
        out, best = [], None
        for t in sorted({round(c, 2) for c, _ in rows}):
            sel = [d for c, d in rows if c >= t - 1e-9]
            k = sum(d == "approved" for d in sel)
            lb = wilson_lower(k, len(sel))
            out.append((t, len(sel), k, lb))
            if best is None and len(sel) >= min_n and lb >= lower:
                best = t
        return out, best

    def stats(self) -> list[tuple[str, int, int, int]]:
        """(action, approved, rejected, auto) per action."""
        return list(self.db.execute(
            "select action, sum(decision='approved'), sum(decision='rejected' and coalesce(reason, '') != 'private'), sum(decision='auto') "
            "from decisions group by action order by action"))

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
