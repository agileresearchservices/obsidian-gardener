"""The only code that writes to the vault. Idempotent so Temporal retries are safe."""
from __future__ import annotations
import re
from pathlib import Path
from .models import Proposal

_LINK = re.compile(r"(\[\[)([^\]|#]+)((?:#[^\]|]*)?(?:\|[^\]]*)?\]\])")


def rewrite_links(text: str, old_rel: str, new_rel: str) -> str:
    """Rewrite only path-qualified links to the moved note; stem-only links keep resolving."""
    old_p, new_p = old_rel.removesuffix(".md"), new_rel.removesuffix(".md")

    def sub(m: re.Match) -> str:
        target = m.group(2).strip().removesuffix(".md")
        return f"{m.group(1)}{new_p}{m.group(3)}" if target == old_p else m.group(0)

    return _LINK.sub(sub, text)


def apply_move(vault: str, p: Proposal, ignore: tuple[str, ...] = (".obsidian", ".git", ".trash")) -> str:
    """Returns applied | already_applied | skipped:<reason>."""
    root = Path(vault)
    src, dst = root / p.target, root / p.payload["to"]
    if not src.exists():
        return "already_applied" if dst.exists() else "skipped:source_missing"
    if dst.exists():
        return "skipped:destination_exists"
    # moving would make [[stem]] ambiguous if another note already has this stem
    clash = [q for q in root.rglob(src.name) if q != src and not set(ignore) & set(q.relative_to(root).parts)]
    if clash:
        return "skipped:stem_collision"
    dst.parent.mkdir(parents=True, exist_ok=True)
    src.rename(dst)
    for md in root.rglob("*.md"):
        if set(ignore) & set(md.relative_to(root).parts):
            continue
        t = md.read_text(encoding="utf-8")
        n = rewrite_links(t, p.target, p.payload["to"])
        if n != t:
            md.write_text(n, encoding="utf-8")
    return "applied"


_REL = re.compile(r"^## Related\s*\n", re.M)


def apply_add_link(vault: str, p: Proposal) -> str:
    """Add [[link]] to a '## Related' section at the end of the note. Idempotent."""
    path = Path(vault) / p.target
    if not path.exists():
        return "skipped:source_missing"
    link = f"[[{p.payload['link']}]]"
    text = path.read_text(encoding="utf-8")
    if link in text:
        return "already_applied"
    if _REL.search(text):
        text = text.rstrip("\n") + f"\n- {link}\n"  # Related must be the last section
    else:
        text = text.rstrip("\n") + f"\n\n## Related\n- {link}\n"
    path.write_text(text, encoding="utf-8")
    return "applied"
