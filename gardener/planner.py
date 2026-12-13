"""Reorg proposal generation. Deterministic heuristic planner (LLM planner plugs in later
behind the same signature). Every proposal needs a one-line reason and must satisfy the rules note."""
from __future__ import annotations
import re
from collections import Counter
from pathlib import PurePosixPath
from .models import DriftConfig, Note, Proposal
from .decisions import move_evidence_ok
from .propagate import change_hash


def _bullets(text: str, heading: str) -> list[str]:
    m = re.search(rf"^##\s+{heading}\s*\n(.*?)(?=^##\s|\Z)", text, re.S | re.M)
    return re.findall(r"^[-*]\s+(.+)$", m.group(1), re.M) if m else []


def _folder_name(bullet: str) -> str:
    """'Projects: active work' or 'Projects - active work' -> 'Projects' (an optional description is ignored)."""
    return re.split(r"\s*:\s+|\s+[-\u2013\u2014]\s+", bullet.strip(), maxsplit=1)[0].strip().strip("`/")


def parse_rules(text: str) -> list[str]:
    """Allowed top-level folders: bullets under a '## Folders' heading of the rules note."""
    return [f for f in (_folder_name(b) for b in _bullets(text, "Folders")) if f not in ("", ".", "..")]


def parse_never_move(text: str) -> list[str]:
    """Top-level folders that are neither a source nor a destination: bullets under '## Never move'."""
    return [_folder_name(b) for b in _bullets(text, "Never move")]


def plan_reorg(notes: list[Note], cfg: DriftConfig, allowed: list[str], neighbors=None,
               never_move: list[str] = (), skip_paths: tuple[str, ...] = (), skip: frozenset | set = frozenset()) -> list[Proposal]:
    """Triage: loose notes (inbox folders, or the vault root unless a hub) get a destination from three kinds of evidence:
    wikilinks, tags and, when `neighbors(path) -> {path: similarity}` is given, the folders of the most similar notes.
    Private and never-move folders are never a source or a destination."""
    from .privacy import is_private
    inbox = {f.lower() for f in cfg.inbox_folders}
    blocked = {f.lower() for f in never_move}

    def private(path: str) -> bool:
        return is_private(path, cfg) or PurePosixPath(path).parts[0].lower() in blocked

    top = lambda path: PurePosixPath(path).parts[0]
    allowed_l = {a.lower(): a for a in allowed if not private(a + "/x")}
    folder_of = {n.title.lower(): top(n.path) for n in notes if len(PurePosixPath(n.path).parts) > 1}
    backlinks = Counter(t for n in notes for t in set(n.links))
    out: list[Proposal] = []
    for n in notes:
        parts = PurePosixPath(n.path).parts
        if n.path in skip_paths or private(n.path):
            continue
        loose_root = len(parts) == 1 and backlinks[n.title.lower()] < cfg.reorg_hub_backlinks
        if not (loose_root or (len(parts) > 1 and parts[0].lower() in inbox)):
            continue
        by_path = "[[" + n.path.removesuffix(".md")
        if any(by_path + end in other.body for other in notes if is_private(other.path, cfg) for end in ("]]", "|", "#", ".md")):
            continue   # moving would mean rewriting a link inside a private note, or breaking it
        votes: Counter[str] = Counter()
        counts = {"links": 0, "tags": 0}
        for t in n.links:
            f = folder_of.get(t)
            if f and f.lower() not in inbox and f.lower() in allowed_l:     # a link to a private/never-move note is not evidence
                votes[f] += 1; counts["links"] += 1
        for t in n.tags:
            f = allowed_l.get(t.split("/")[0].lower())
            if f:
                votes[f] += 1; counts["tags"] += 1
        similar = 0.0
        if neighbors is not None:
            for path, score in neighbors(n.path).items():
                if len(PurePosixPath(path).parts) > 1 and top(path).lower() not in inbox and top(path).lower() in allowed_l:
                    votes[top(path)] += score; similar += score
        votes = Counter({f: v for f, v in votes.items() if f.lower() in allowed_l})
        if not votes:
            continue
        dest, weight = votes.most_common(1)[0]
        total = sum(votes.values())
        if total < cfg.reorg_min_evidence or weight / total < cfg.reorg_min_confidence:
            continue
        dest = allowed_l[dest.lower()]
        if parts[0].lower() == dest.lower() and len(parts) == 2:
            continue                                    # already there
        if f"move:{n.path}" in skip:
            continue                                    # undone before: must not use up a reorg_max_moves slot
        out.append(Proposal(
            id=f"move:{n.path}", action="move", target=n.path,
            reason=f"{counts['links']} links, {counts['tags']} tags, similar-note weight {similar:.1f}: {round(100 * weight / total)}% point to {dest}/",
            payload={"to": f"{dest}/{parts[-1]}", "evidence": {"links": counts["links"], "tags": counts["tags"], "similar": round(similar, 1)}},
            confidence=round(weight / total, 2),
            evidence={"links": counts["links"], "tags": counts["tags"], "similar": round(similar, 1), "share": round(weight / total, 2)}))
    out.sort(key=lambda p: (not move_evidence_ok(p.payload["evidence"]), -p.confidence))   # a move that cannot be applied must not take a slot
    return out[:cfg.reorg_max_moves]


def validate(p: Proposal, allowed: list[str]) -> bool:
    if not p.reason.strip():
        return False
    if p.action == "move":
        return PurePosixPath(p.payload.get("to", "")).parts[:1] and PurePosixPath(p.payload["to"]).parts[0] in allowed
    return True


def plan_links(notes: list[Note], searcher, min_score: float = 0.25, max_per_note: int = 5, skip: frozenset | set = frozenset(),
               cfg: DriftConfig | None = None) -> list[Proposal]:
    """Propose 'Related' links. Guardrails: no self/existing links, score threshold, <= max_per_note per note.
    (Archived notes never appear: scan_vault skips them.) `skip` holds reject keys already undone or judged out: they are passed over
    BEFORE the per-note cap, so they cannot hold the slots a new candidate should take."""
    out: list[Proposal] = []
    from .privacy import is_private
    by_title = {x.title.lower(): x.path for x in notes}
    private_titles = {t for t, path in by_title.items() if cfg is not None and is_private(path, cfg)}
    for n in notes:
        if cfg is not None and is_private(n.path, cfg):
            continue                                    # a private note neither gets links nor is linked to
        existing = set(n.links)
        picked = 0
        for c in searcher.related(n, limit=max_per_note * 3):
            if picked >= max_per_note or c.score < min_score:
                break
            if c.target.lower() in existing or c.target.lower() == n.title.lower() or f"link:{n.path}->{c.target}" in skip \
                    or c.target.lower() in private_titles:
                continue
            why = ", ".join(f"{k} {v:g}" for k, v in c.signals.items() if v)
            out.append(Proposal(id=f"link:{n.path}->{c.target}", action="add_link", target=n.path,
                                reason=f"{c.target} looks related ({why})", payload={"link": c.target, "link_path": by_title.get(c.target.lower(), ""), "target_hash": change_hash(n)},
                                confidence=c.score,
                                evidence={"signals": {k: round(v, 3) for k, v in c.signals.items()}, "score": round(c.score, 3), "min_score": min_score}))
            picked += 1
    cap = (cfg or DriftConfig()).link_max_proposals   # a large vault would otherwise get thousands at once
    if len(out) > cap:
        out = sorted(out, key=lambda p: (-p.confidence, p.id))[:cap]
    return out
