"""Bulk tagging, no LLM: propose tags for notes that have few, learned entirely from the vault's own tagged notes.

Why tags matter here: they are indexed (FTS `tags` column) and, later, a relatedness signal, so a note with no tags is
harder to search and to link. Nothing is invented from outside the vault:

- **Vocabulary** = tags used by at least `tag_min_uses` notes. A tag is proposed for a note only when at least two
  independent signals agree (folder siblings, the tag's name in the title/text, co-occurrence with the note's own tags,
  tags of its nearest notes in the embedding index) and their combined score reaches `tag_min_confidence`.
- **New tags** are the one exception to "existing vocabulary": a word that recurs in the titles of at least
  `tag_new_min_notes` notes (but not in most of them) becomes a tag for those notes, a few per run.
- One proposal per (note, tag), so approving "add #x" is one decision for every note that gets it, and a rejected
  (note, tag) is never proposed again. Notes under `no_llm_folders` are neither sources nor targets.
Pure functions over `Note`s; the write is `apply_add_tag`, which reuses the byte-exact frontmatter writer."""
from __future__ import annotations
import re
from collections import Counter, defaultdict
from pathlib import Path, PurePosixPath
from typing import Callable
import yaml
from .frontmatter import _FM, _fm_tags, apply_set_frontmatter, normalize_tag
from .models import DriftConfig, Note, Proposal
from .privacy import is_private
from .rawio import SkipFile, load
from .search import _STOP

FOLDER_MIN_NOTES = 3        # a folder prior needs this many tagged notes to mean anything
FOLDER_MIN_SHARE = 0.25
FOLDER_DECAY = 0.8          # a parent folder counts this much less than the folder below it
COOC_MIN_COUNT = 2
COOC_MIN_RATIO = 0.3
NEIGHBOR_MIN_VOTES = 2
NEIGHBOR_MIN_SHARE = 0.3
NEW_TAG_MAX_SHARE = 0.2     # a word in the title of more than this share of notes is not a topic
MAX_NGRAM = 4
_WORD = re.compile(r"[a-z0-9]+")
_TITLE_WORD = re.compile(r"[a-z][a-z0-9]{3,}")


def note_tags(n: Note) -> set[str]:
    return {t for t in map(normalize_tag, n.tags) if t}


def _ngrams(text: str) -> Counter:
    words = _WORD.findall(text.lower())
    out: Counter = Counter()
    for size in range(1, MAX_NGRAM + 1):
        for i in range(len(words) - size + 1):
            out[" ".join(words[i:i + size])] += 1
    return out


def _combine(signals: dict[str, float]) -> float:
    miss = 1.0
    for s in signals.values():
        miss *= 1.0 - s
    return 1.0 - miss


def plan_tags(notes: list[Note], cfg: DriftConfig, neighbors: Callable[[str], dict[str, float]] | None = None) -> list[Proposal]:
    """`neighbors(path) -> {other path: similarity}` is the optional embedding-index evidence (absent without vectors)."""
    block = {t for t in map(normalize_tag, cfg.tag_blocklist) if t}
    pool = [n for n in notes if not is_private(n.path, cfg) and n.path.lower() != "todo.md"]
    tags_of = {n.path: note_tags(n) for n in pool}
    uses = Counter(t for ts in tags_of.values() for t in ts)
    vocab = {t for t, c in uses.items() if c >= cfg.tag_min_uses and t not in block and len(t) >= 3}
    targets = [n for n in pool if len(tags_of[n.path]) < cfg.tag_min_tags]
    if not targets:
        return []

    folder_total: Counter = Counter()                    # folder prefix -> tagged notes under it
    folder_tags: dict[tuple, Counter] = defaultdict(Counter)
    cooc: dict[str, Counter] = defaultdict(Counter)
    for n in pool:
        ts = tags_of[n.path]
        if not ts:
            continue
        parts = PurePosixPath(n.path).parts[:-1]
        for d in range(1, len(parts) + 1):
            folder_total[parts[:d]] += 1
            folder_tags[parts[:d]].update(ts)
        if len(ts) <= 30:
            for a in ts:
                cooc[a].update(b for b in ts if b != a)

    per_note: dict[str, list[tuple[str, float, str, bool]]] = {}   # path -> [(tag, score, why, is_new)]
    for n in targets:
        have = tags_of[n.path]
        parts = PurePosixPath(n.path).parts[:-1]
        grams_title, grams_body = _ngrams(n.title), _ngrams(n.body)
        votes: Counter = Counter()
        weight = 0.0
        if neighbors is not None:
            near = {p: s for p, s in neighbors(n.path).items() if tags_of.get(p)}
            weight = sum(near.values())
            for p, s in near.items():
                for t in tags_of[p]:
                    votes[t] += s
            nvotes = Counter(t for p in near for t in tags_of[p])
        else:
            nvotes = Counter()
        picks: list[tuple[str, float, str, bool]] = []
        for t in vocab - have:
            sig: dict[str, float] = {}
            why: list[str] = []
            for d in range(len(parts), 0, -1):            # folder prior: the deepest folder that speaks wins
                total = folder_total[parts[:d]] - (1 if have else 0)
                if total < FOLDER_MIN_NOTES:
                    continue
                share = folder_tags[parts[:d]][t] / total
                if share >= FOLDER_MIN_SHARE:
                    s = min(1.0, share) * 0.8 * FOLDER_DECAY ** (len(parts) - d)
                    if s > sig.get("folder", 0.0):
                        sig["folder"] = s
                        why_folder = f"{round(100 * share)}% of {total} notes in {'/'.join(parts[:d])}/"
            if "folder" in sig:
                why.append(why_folder)
            phrase = t.replace("-", " ").replace("/", " ")
            if grams_title[phrase]:
                sig["lexical"] = 0.6
                why.append("named in the title")
            elif grams_body[phrase] >= 2:
                sig["lexical"] = 0.35
                why.append(f"named {grams_body[phrase]}x in the text")
            if have:
                best = max(((cooc[e][t] / uses[e], e) for e in have if cooc[e][t] >= COOC_MIN_COUNT), default=(0.0, ""))
                if best[0] >= COOC_MIN_RATIO:
                    sig["cooccur"] = 0.6 * best[0]
                    why.append(f"{round(100 * best[0])}% of #{best[1]} notes also have it")
            if weight and nvotes[t] >= NEIGHBOR_MIN_VOTES and votes[t] / weight >= NEIGHBOR_MIN_SHARE:
                sig["similar"] = 0.8 * votes[t] / weight
                why.append(f"{nvotes[t]} similar notes have it")
            if len(sig) >= 2 and _combine(sig) >= cfg.tag_min_confidence:
                picks.append((t, _combine(sig), "; ".join(why), False))
        picks.sort(key=lambda x: (-x[1], x[0]))
        if picks:
            per_note[n.path] = picks[:cfg.tag_max_per_note]

    # New tags: a word that recurs in note titles and is not yet a tag.
    title_words: dict[str, list[str]] = defaultdict(list)
    for n in pool:
        for w in set(_TITLE_WORD.findall(n.title.lower())):
            if w not in _STOP and w not in uses and w not in block:
                title_words[w].append(n.path)
    limit = max(cfg.tag_new_min_notes, int(NEW_TAG_MAX_SHARE * len(pool)))
    new_terms = sorted((w for w, ps in title_words.items() if cfg.tag_new_min_notes <= len(ps) <= limit),
                       key=lambda w: (-len(title_words[w]), w))[:cfg.tag_max_new_tags]
    target_paths = {n.path for n in targets}
    got_new: set[str] = set()
    for w in new_terms:
        df = len(title_words[w])
        for p in title_words[w]:
            if p in target_paths and p not in got_new and len(per_note.get(p, [])) < cfg.tag_max_per_note:
                per_note.setdefault(p, []).append((w, min(0.8, 0.4 + 0.05 * df), f"new tag: '{w}' is in the titles of {df} notes", True))
                got_new.add(p)

    order = sorted(per_note, key=lambda p: (-max(s for _, s, _, _ in per_note[p]), p))[:cfg.tag_max_notes]
    out: list[Proposal] = []
    for path in order:
        for t, score, why, is_new in per_note[path]:
            out.append(Proposal(id=f"tag:{path}#{t}", action="add_tag", target=path, reason=why,
                                payload={"tag": t, "new": is_new}, confidence=round(score, 2)))
    return out


def apply_add_tag(vault: str, p: Proposal) -> str:
    """Add one tag to the note's frontmatter `tags`. Returns applied | already_applied | skipped:<reason>. Idempotent: the
    write itself is apply_set_frontmatter's (byte-exact, verified, refuses a note whose tags changed in between)."""
    path = Path(vault) / p.target
    if not path.exists():
        return "skipped:source_missing"
    try:
        tf = load(path)
    except SkipFile as e:
        return f"skipped:{e.reason}"
    m = _FM.match(tf.text)
    current = None
    if m:
        try:
            loaded = yaml.safe_load(m.group(1))
        except yaml.YAMLError:
            return "skipped:invalid_frontmatter"
        if loaded is not None and not isinstance(loaded, dict):
            return "skipped:invalid_frontmatter"
        current = (loaded or {}).get("tags")
    existing = _fm_tags({"tags": current}) if current is not None else []
    if existing is None:
        return "skipped:invalid_frontmatter"                # tags is a scalar we don't know how to extend
    tag = normalize_tag(p.payload["tag"])
    if tag in {normalize_tag(t) for t in existing}:
        return "already_applied"
    return apply_set_frontmatter(vault, Proposal(p.id, "set_frontmatter", p.target, p.reason,
                                                 {"set": {"tags": [*existing, tag]}, "expect": {"tags": current}}))
