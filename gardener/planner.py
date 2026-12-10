"""Reorg proposal generation. Deterministic heuristic planner (LLM planner plugs in later
behind the same signature). Every proposal needs a one-line reason and must satisfy the rules note."""
from __future__ import annotations
import re
from collections import Counter
from pathlib import PurePosixPath
from .models import DriftConfig, Note, Proposal


def parse_rules(text: str) -> list[str]:
    """Allowed top-level folders: bullets under a '## Folders' heading of the rules note."""
    m = re.search(r"^##\s+Folders\s*\n(.*?)(?=^##\s|\Z)", text, re.S | re.M)
    if not m:
        return []
    return [b.strip().strip("`/") for b in re.findall(r"^[-*]\s+(.+)$", m.group(1), re.M)]


def plan_reorg(notes: list[Note], cfg: DriftConfig, allowed: list[str]) -> list[Proposal]:
    inbox = {f.lower() for f in cfg.inbox_folders}
    folder_of = {n.title.lower(): PurePosixPath(n.path).parts[0] for n in notes if len(PurePosixPath(n.path).parts) > 1}
    allowed_l = {a.lower(): a for a in allowed}
    out: list[Proposal] = []
    for n in notes:
        parts = PurePosixPath(n.path).parts
        if len(parts) < 2 or parts[0].lower() not in inbox:
            continue
        votes = Counter(folder_of[t] for t in n.links if t in folder_of and folder_of[t].lower() not in inbox)
        votes.update(f for t in n.tags for f in [allowed_l.get(t.split("/")[0].lower())] if f)
        if not votes:
            continue
        dest, count = votes.most_common(1)[0]
        if dest.lower() not in allowed_l:
            continue
        total = sum(votes.values())
        out.append(Proposal(
            id=f"move:{n.path}", action="move", target=n.path,
            reason=f"{count} of {total} links/tags point to {dest}/",
            payload={"to": f"{dest}/{parts[-1]}"}, confidence=round(count / total, 2)))
    return out


def validate(p: Proposal, allowed: list[str]) -> bool:
    if not p.reason.strip():
        return False
    if p.action == "move":
        return PurePosixPath(p.payload.get("to", "")).parts[:1] and PurePosixPath(p.payload["to"]).parts[0] in allowed
    return True


def plan_links(notes: list[Note], searcher, min_score: float = 0.25, max_per_note: int = 5) -> list[Proposal]:
    """Propose 'Related' links. Guardrails: no self/existing links, score threshold, <= max_per_note per note.
    (Archived notes never appear: scan_vault skips them.)"""
    out: list[Proposal] = []
    by_title = {x.title.lower(): x.path for x in notes}
    for n in notes:
        existing = set(n.links)
        picked = 0
        for c in searcher.related(n, limit=max_per_note * 3):
            if picked >= max_per_note or c.score < min_score:
                break
            if c.target.lower() in existing or c.target.lower() == n.title.lower():
                continue
            why = ", ".join(f"{k} {v:g}" for k, v in c.signals.items() if v)
            out.append(Proposal(id=f"link:{n.path}->{c.target}", action="add_link", target=n.path,
                                reason=f"{c.target} looks related ({why})", payload={"link": c.target, "link_path": by_title.get(c.target.lower(), "")}, confidence=c.score))
            picked += 1
    return out
