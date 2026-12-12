"""The only code that writes to the vault. Idempotent so Temporal retries are safe."""
from __future__ import annotations
import logging, re
from pathlib import Path
from .models import Proposal
from .paths_guard import safe_path
from .rawio import SkipFile, load, save

log = logging.getLogger(__name__)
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
    src, dst = safe_path(vault, p.target), safe_path(vault, p.payload["to"])
    if src is None or dst is None:
        return "skipped:outside_vault"
    if not src.exists():
        return "already_applied" if dst.exists() else "skipped:source_missing"
    if dst.exists():
        return "skipped:destination_exists"
    mds = [m for m in root.rglob("*.md") if not set(ignore) & set(m.relative_to(root).parts)]  # one walk serves the clash check and the link rewrite
    # moving would make [[stem]] ambiguous if another note already has this stem
    if any(m.name == src.name and m != src for m in mds):
        return "skipped:stem_collision"
    dst.parent.mkdir(parents=True, exist_ok=True)
    src.rename(dst)
    for md in (dst if m == src else m for m in mds if not m.is_symlink()):
        try:
            tf = load(md)
        except SkipFile as e:
            log.warning("not rewriting links in %s (%s)", md.relative_to(root), e.reason)  # can't edit it safely
            continue
        n = rewrite_links(tf.text, p.target, p.payload["to"])
        if n != tf.text:
            save(md, tf, n)
    return "applied"


_REL = re.compile(r"^## Related\s*\n", re.M)


def apply_add_link(vault: str, p: Proposal) -> str:
    """Add [[link]] to a '## Related' section at the end of the note. Idempotent."""
    path = safe_path(vault, p.target)
    if path is None:
        return "skipped:outside_vault"
    if not path.exists():
        return "skipped:source_missing"
    link = f"[[{p.payload['link']}]]"
    try:
        tf = load(path)
    except SkipFile as e:
        return f"skipped:{e.reason}"
    text = tf.text
    if link in text:
        return "already_applied"
    body = text.rstrip("\n")
    if _REL.search(text):
        text = body + f"\n- {link}\n"  # Related must be the last section
    else:
        text = body + f"\n\n## Related\n- {link}\n"
    save(path, tf, text)
    return "applied"
