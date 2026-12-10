"""Frontmatter cleanup: deterministic planner + a text-surgery applier.
The applier edits only the keys it was asked to change, line by line, so comments, key order and formatting of
everything else in the note's frontmatter (and the whole body) are left byte-for-byte alone."""
from __future__ import annotations
import re
from pathlib import Path
import yaml
from .models import DriftConfig, Note, Proposal
from .rawio import SkipFile, load, save

_FM = re.compile(r"\A---\n(.*?)\n---\n?", re.S)
_MISSING = object()


def normalize_tag(tag: str) -> str:
    t = str(tag).strip().lstrip("#").lower()
    t = re.sub(r"[\s_]+", "-", t)
    return re.sub(r"[^a-z0-9/\-]", "", t).strip("-/")


def _fm_tags(fm: dict) -> list[str] | None:
    raw = fm.get("tags")
    if raw is None:
        return None
    if isinstance(raw, str):
        return [p for p in re.split(r"[,\s]+", raw) if p]
    return [str(t) for t in raw] if isinstance(raw, list) else None


def plan_frontmatter(notes: list[Note], cfg: DriftConfig) -> list[Proposal]:
    """One proposal per note that needs changes: fill missing required keys that have a default, and make `tags`
    a clean list (lowercase, hyphenated, deduplicated). Nothing is invented: keys without a default are left to the user."""
    out: list[Proposal] = []
    for n in notes:
        if n.path.lower() == "todo.md":
            continue
        fm = n.frontmatter
        setv: dict = {}
        expect: dict = {}
        why: list[str] = []
        for key in cfg.required_frontmatter:
            if key not in fm and key in cfg.frontmatter_defaults:
                setv[key] = cfg.frontmatter_defaults[key]
                expect[key] = None
                why.append(f"add {key}: {cfg.frontmatter_defaults[key]}")
        tags = _fm_tags(fm)
        if tags is not None:
            clean = list(dict.fromkeys(t for t in map(normalize_tag, tags) if t))
            if clean != fm.get("tags"):
                setv["tags"], expect["tags"] = clean, fm.get("tags")
                why.append("normalize tags")
        if setv:
            out.append(Proposal(id=f"fm:{n.path}", action="set_frontmatter", target=n.path,
                                reason="; ".join(why), payload={"set": setv, "expect": expect},
                                confidence=0.8 if "status" in setv else 1.0))
    return out


def _dump(v) -> str:
    s = yaml.safe_dump(v, default_flow_style=True, width=10**6, allow_unicode=True).strip()
    return s[:-4].strip() if s.endswith("\n...") else s


def _is_continuation(line: str) -> bool:
    return line[:1] in (" ", "\t") or line.startswith("- ") or line == "-" or line == ""


def _set_key(lines: list[str], key: str, value) -> list[str]:
    new = f"{key}: {_dump(value)}"
    pat = re.compile(rf"^{re.escape(key)}\s*:")
    for i, line in enumerate(lines):
        if pat.match(line):
            j = i + 1
            while j < len(lines) and _is_continuation(lines[j]) and not lines[j] == "":
                j += 1
            return lines[:i] + [new] + lines[j:]
    return lines + [new]


def apply_set_frontmatter(vault: str, p: Proposal) -> str:
    """Returns applied | already_applied | skipped:<reason>. Safe to retry; refuses to touch a note that changed since planning."""
    path = Path(vault) / p.target
    if not path.exists():
        return "skipped:source_missing"
    try:
        tf = load(path)
    except SkipFile as e:
        return f"skipped:{e.reason}"
    text = tf.text  # LF-only view; save() restores the file's own line endings and BOM
    setv: dict = p.payload["set"]
    expect: dict = p.payload.get("expect", {})
    m = _FM.match(text)
    if m is None and text.startswith("---"):
        return "skipped:unsupported_frontmatter"  # CRLF or unterminated: don't stack a second block on top
    current: dict = {}
    if m:
        try:
            loaded = yaml.safe_load(m.group(1))
        except yaml.YAMLError:
            return "skipped:invalid_frontmatter"
        if loaded is not None and not isinstance(loaded, dict):
            return "skipped:invalid_frontmatter"
        current = loaded or {}
    if all(current.get(k, _MISSING) == v for k, v in setv.items()):
        return "already_applied"
    if any(current.get(k) != expect.get(k) for k in setv):
        return "skipped:changed_since_plan"
    if m:
        lines = m.group(1).split("\n")
        for k, v in setv.items():
            lines = _set_key(lines, k, v)
        new_text = "---\n" + "\n".join(lines) + "\n---\n" + text[m.end():] if text[m.end() - 1:m.end()] == "\n" \
            else "---\n" + "\n".join(lines) + "\n---" + text[m.end():]
    else:
        lines = [f"{k}: {_dump(v)}" for k, v in setv.items()]
        new_text = "---\n" + "\n".join(lines) + "\n---\n" + text
    check = _FM.match(new_text)
    try:
        ok = check is not None and all((yaml.safe_load(check.group(1)) or {}).get(k, _MISSING) == v for k, v in setv.items())
    except yaml.YAMLError:
        ok = False
    if not ok:
        return "skipped:verify_failed"  # never write something we can't read back as intended
    save(path, tf, new_text)
    return "applied"
