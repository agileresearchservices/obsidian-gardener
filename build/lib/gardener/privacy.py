"""Per-folder 'never send to the Anthropic API' rules. Search and indexing stay fully local and unaffected."""
from __future__ import annotations
from .models import DriftConfig, Note, Proposal


def is_private(path: str, cfg: DriftConfig) -> bool:
    p = path.lower()
    return any(p == f.strip("/").lower() or p.startswith(f.strip("/").lower() + "/") for f in cfg.no_llm_folders if f.strip("/"))


def sendable_links(notes: list[Note], proposals: list[Proposal], cfg: DriftConfig) -> list[Proposal]:
    """Link proposals that may be shown to Claude: neither the source nor the target note is private."""
    if not cfg.no_llm_folders:
        return proposals
    private_titles = {n.title.lower() for n in notes if is_private(n.path, cfg)}
    return [p for p in proposals if not is_private(p.target, cfg) and str(p.payload.get("link", "")).lower() not in private_titles]
