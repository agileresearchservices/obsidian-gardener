"""iCloud settle check: no placeholders, no new conflict copies, nothing modified recently."""
from __future__ import annotations
import re, time
from pathlib import Path

_CONFLICT = re.compile(r"^(?P<base>.+) (?:[2-9]|[1-9]\d)\.md$")   # sync copies count from 2; "Report 2025.md" is just a note


def find_conflicts(vault: str) -> list[str]:
    root, out = Path(vault), []
    for p in root.rglob("*.md"):
        m = _CONFLICT.match(p.name)
        if m and (p.parent / f"{m['base']}.md").exists():
            out.append(p.relative_to(root).as_posix())
    return sorted(out)


def check_settled(vault: str, baseline_conflicts: list[str], quiet_seconds: float, now: float | None = None):
    """Returns (state, detail): settled | unsettled | conflict."""
    now = time.time() if now is None else now
    root = Path(vault)
    new_conf = sorted(set(find_conflicts(vault)) - set(baseline_conflicts))
    if new_conf:
        return "conflict", new_conf
    pending = [p.relative_to(root).as_posix() for p in root.rglob("*.icloud")]
    recent = [p.relative_to(root).as_posix() for p in root.rglob("*")
              if p.is_file() and not {".trash", ".obsidian", ".git"} & set(p.relative_to(root).parts) and now - p.stat().st_mtime < quiet_seconds]
    if pending or recent:
        return "unsettled", pending + recent
    return "settled", []
