"""Bulk tagging and tag clean-up, no LLM: propose tags for notes that have few, learned entirely from the vault's own tagged notes.

Why tags matter here: they are indexed (FTS `tags` column) and, later, a relatedness signal, so a note with no tags is
harder to search and to link. Nothing is invented from outside the vault:

- **Vocabulary** = tags used by at least `tag_min_uses` notes. A tag is proposed for a note only when at least two
  independent signals agree (folder siblings, the tag's name in the title/text, co-occurrence with the note's own tags,
  tags of its nearest notes in the embedding index) and their combined score reaches `tag_min_confidence`.
- **New tags** are the one exception to "existing vocabulary": a word that recurs in the titles of at least
  `tag_new_min_notes` notes (but not in most of them) becomes a tag for those notes, a few per run.
- One proposal per (note, tag), so approving "add #x" is one decision for every note that gets it, and a rejected
  (note, tag) is never proposed again. Notes under `no_llm_folders` are neither sources nor targets.
- **Aliases**: tags that differ only by plural or hyphenation (`meeting`/`meetings`, `machine-learning`/`machinelearning`) are
  merged into the most-used one by `rename_tag` proposals, one per note, grouped as "rename #old -> #new". An optional note at
  the vault root (`Tag Taxonomy.md`, `tag_taxonomy_note` in config.json) overrides what is learned:

      ## Tags
      - kubernetes (k8s, kube): container orchestration
      ## Never use
      - misc

  Listed tags are vocabulary even when rarely used, listed aliases are renamed to their tag, "never use" tags are never
  proposed. When the note does not exist, one `write_taxonomy` proposal offers to create it from what the vault uses.
  Renames touch frontmatter `tags` only (an inline `#tag` in the body is left alone).
Pure functions over `Note`s; writes reuse the byte-exact frontmatter writer."""
from __future__ import annotations
import os, re
from collections import Counter, defaultdict
from dataclasses import dataclass, field
from pathlib import Path, PurePosixPath
from typing import Callable
import yaml
from .frontmatter import _FM, _fm_tags, apply_set_frontmatter, normalize_tag
from .models import DriftConfig, Note, Proposal
from .planner import _bullets
from .query import STOPWORDS
from .privacy import is_private
from .paths_guard import safe_path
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
NEW_TAG_MAX_TEXT_SHARE = 0.4  # nor is a word that appears in the text of more than this share of notes

# Tags that say nothing about a note. USELESS_TAGS are never proposed (not even when the vault already uses them) unless the
# taxonomy note lists them; GENERIC_WORDS are additionally never turned into a *new* tag, together with ordinary stop words.
USELESS_TAGS = frozenset("""notes note misc general todo todos untitled draft drafts temp tmp stuff other various random new old
miscellaneous unsorted inbox""".split())
GENERIC_WORDS = USELESS_TAGS | frozenset("""meeting meetings call calls email emails discussion agenda minutes summary overview update updates
review reviews report reports plan plans list lists task tasks item items thing things idea ideas thought thoughts topic topics info
information document documents doc docs file files page pages section sections part parts version versions template templates copy
final today tomorrow yesterday daily weekly monthly yearly week weeks month months year years date dates time log logs
monday tuesday wednesday thursday friday saturday sunday january february march april may june july august september october
november december""".split())


def is_useless(tag: str, taxonomy: "Taxonomy", new: bool = False) -> bool:
    """A tag that would not help find anything: generic, a stop word, a bare number. The taxonomy note can allow any of them."""
    if tag in taxonomy.canonical:
        return False
    if tag.isdigit() or tag in USELESS_TAGS:
        return True
    if new:
        return tag in GENERIC_WORDS or tag in STOPWORDS or tag in _STOP or all(p in GENERIC_WORDS or p in STOPWORDS for p in tag.split("-"))
    return False
MAX_NGRAM = 4
_WORD = re.compile(r"[^\W_]+")                 # unicode letters and digits (accented, CJK...), not just ascii
_TITLE_WORD = re.compile(r"[^\W\d_][^\W_]{3,}")


@dataclass
class Taxonomy:
    canonical: set[str] = field(default_factory=set)
    aliases: dict[str, str] = field(default_factory=dict)   # variant -> canonical
    never: set[str] = field(default_factory=set)


_BULLET = re.compile(r"^#?([^\s(:]+)\s*(?:\(([^)]*)\))?\s*(?::.*)?$")


def parse_taxonomy(text: str) -> Taxonomy:
    """`- tag (alias, alias): description` bullets under `## Tags`; bullets under `## Never use` are blocked tags."""
    tax = Taxonomy()
    aliases: dict[str, str] = {}
    for b in _bullets(text, "Tags"):
        m = _BULLET.match(b.strip())
        name = normalize_tag(m.group(1)) if m else ""
        if not name:
            continue
        tax.canonical.add(name)
        for a in (m.group(2) or "").split(","):
            a = normalize_tag(a)
            if a and a != name:
                aliases[a] = name
    tax.aliases = {a: c for a, c in aliases.items() if a not in tax.canonical}
    for b in _bullets(text, "Never use"):
        t = normalize_tag(b.split(":")[0])
        if t:
            tax.never.add(t)
    return tax


def _stem(w: str) -> str:
    if len(w) > 4 and w.endswith("ies"):
        return w[:-3] + "y"
    return w[:-1] if len(w) > 3 and w.endswith("s") and not w.endswith("ss") else w


def _key(tag: str) -> str:
    return "/".join(_stem(seg.replace("-", "")) for seg in tag.split("/"))


def learn_aliases(uses: Counter, tax: Taxonomy, min_uses: int) -> dict[str, str]:
    """variant -> canonical. The taxonomy note's aliases win; otherwise tags with the same key (plural / hyphenation
    variants) merge into the most used one, unless the taxonomy lists two of them as separate tags."""
    alias = {a: c for a, c in tax.aliases.items()}
    groups: dict[str, list[str]] = defaultdict(list)
    for t in uses:
        if t not in alias and t not in tax.never:
            groups[_key(t)].append(t)
    for members in groups.values():
        explicit = [m for m in members if m in tax.canonical]
        if len(members) < 2 or len(explicit) > 1:
            continue
        if not explicit and sum(uses[m] for m in members) < min_uses:
            continue
        canon = explicit[0] if explicit else min(members, key=lambda m: (-uses[m], len(m), m))
        alias.update({m: canon for m in members if m != canon})
    return alias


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


def uses_raw(raw_of: dict[str, set[str]], tag: str) -> int:
    return sum(tag in ts for ts in raw_of.values())


def taxonomy_proposal(cfg: DriftConfig, uses: Counter, alias: dict[str, str], vocab: set[str]) -> Proposal:
    """Offer to create the taxonomy note from what the vault uses; the user edits it afterwards."""
    tags = sorted(vocab, key=lambda t: (-uses[t], t))[:100]
    lines = ["# Tag Taxonomy", "",
             "Gardener's tag vocabulary. Edit freely: `- tag (alias, alias): description` under Tags (aliases are renamed to the tag),",
             "tags under Never use are never proposed. Gardener reads this note on every `tags` run.", "", "## Tags"]
    for t in tags:
        al = sorted(a for a, c in alias.items() if c == t)
        lines.append(f"- {t}" + (f" ({', '.join(al)})" if al else "") + f": {uses[t]} notes")
    lines += ["", "## Never use", ""]
    return Proposal(id="taxonomy:create", action="write_taxonomy", target=cfg.tag_taxonomy_note,
                    reason=f"{len(tags)} tags in use; the note lets you merge aliases and block tags",
                    payload={"text": "\n".join(lines), "tags": len(tags)}, confidence=1.0)


def plan_tags(notes: list[Note], cfg: DriftConfig, neighbors: Callable[[str], dict[str, float]] | None = None,
              taxonomy: Taxonomy | None = None, skip: frozenset | set = frozenset()) -> list[Proposal]:
    """`neighbors(path) -> {other path: similarity}` is the optional embedding-index evidence (absent without vectors).
    `taxonomy` is the parsed Tag Taxonomy note, or None when the vault has none (then creating it is proposed).
    `skip` holds reject keys already rejected or waiting: they are passed over BEFORE the per-note and per-run caps, so they
    cannot hold the slots new candidates should take."""
    tax = taxonomy or Taxonomy()
    block = {t for t in map(normalize_tag, cfg.tag_blocklist) if t} | tax.never
    pool = [n for n in notes if not is_private(n.path, cfg) and n.path.lower() != "todo.md" and n.path != cfg.tag_taxonomy_note]
    raw_of = {n.path: note_tags(n) for n in pool}
    alias = learn_aliases(Counter(t for ts in raw_of.values() for t in ts), tax, cfg.tag_min_uses)
    tags_of = {p: {alias.get(t, t) for t in ts} for p, ts in raw_of.items()}   # a note with #meetings already has #meeting
    uses = Counter(t for ts in tags_of.values() for t in ts)
    vocab = {t for t in set(t for t, c in uses.items() if c >= cfg.tag_min_uses) | tax.canonical
             if t not in block and (len(t) >= 3 or t in tax.canonical) and not is_useless(t, tax)}   # short tags (ai, ml) only when the taxonomy lists them

    renames: list[Proposal] = []
    for n in pool:
        was = [str(t) for t in (_fm_tags(n.frontmatter) or [])]
        for old in dict.fromkeys(normalize_tag(t) for t in (_fm_tags(n.frontmatter) or [])):
            new = alias.get(old)
            if new and new != old and new not in block:
                # hyphenation or a rename the taxonomy note lists is safe to automate; a plural merge (rails/rail, teams/team) is a
                # guess, so it scores below the auto-approve floor and always gets a look
                safe = tax.aliases.get(old) == new or old.replace("-", "") == new.replace("-", "")
                renames.append(Proposal(id=f"rename:{n.path}#{old}->{new}", action="rename_tag", target=n.path,
                                        reason=f"#{old} ({uses_raw(raw_of, old)} notes) and #{new} ({uses[new]} notes) are the same tag" + ("" if safe else " (plural/singular guess: check)"),
                                        payload={"old": old, "new": new, "was": was}, confidence=0.9 if safe else 0.7,
                                        evidence={"old_uses": uses_raw(raw_of, old), "new_uses": uses[new], "kind": "hyphen/taxonomy" if safe else "plural guess"}))
    renames.sort(key=lambda p: (p.payload["new"], p.payload["old"], p.target))
    renames = renames[:cfg.tag_max_renames]
    extra: list[Proposal] = []
    if taxonomy is None and len(vocab) >= 5:
        extra.append(taxonomy_proposal(cfg, uses, alias, vocab))

    targets = [n for n in pool if len(tags_of[n.path]) < cfg.tag_min_tags]
    if not targets:
        return extra + renames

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
    sig_of: dict[tuple[str, str], dict] = {}                        # (path, tag) -> the signals behind it, kept as the proposal's evidence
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
            if len(sig) >= 2 and _combine(sig) >= cfg.tag_min_confidence and f"tag:{n.path}#{t}" not in skip:
                picks.append((t, _combine(sig), "; ".join(why), False))
                sig_of[(n.path, t)] = {k: round(v, 3) for k, v in sig.items()}
        picks.sort(key=lambda x: (-x[1], x[0]))
        if picks:
            per_note[n.path] = picks[:cfg.tag_max_per_note]

    # New tags: a word that recurs in note titles and is not yet a tag.
    title_words: dict[str, list[str]] = defaultdict(list)
    known = {_key(t) for t in uses} | {_key(leaf) for t in uses for leaf in t.split("/")}   # existing tags and their leaves, plural/hyphen-folded
    for n in pool:
        for w in set(_TITLE_WORD.findall(n.title.lower())):
            if w not in uses and _key(w) not in known and w not in block and not is_useless(w, tax, new=True):   # "projects" is not new when #project exists
                title_words[w].append(n.path)
    limit = max(cfg.tag_new_min_notes, int(NEW_TAG_MAX_SHARE * len(pool)))
    cands = {w for w, ps in title_words.items() if cfg.tag_new_min_notes <= len(ps) <= limit}
    if cands:                                            # a word that is all over the text is a common word, not a topic
        in_text: Counter = Counter()
        for n in pool:
            in_text.update(cands & set(_WORD.findall((n.title + " " + n.body).lower())))
        cands = {w for w in cands if in_text[w] <= NEW_TAG_MAX_TEXT_SHARE * len(pool)}
    new_terms = [w for w in sorted(cands, key=lambda w: (-len(title_words[w]), w))
                 if any(f"tag:{p}#{w}" not in skip for p in title_words[w])][:cfg.tag_max_new_tags]
    target_paths = {n.path for n in targets}
    got_new: set[str] = set()
    for w in new_terms:
        df = len(title_words[w])
        for p in title_words[w]:
            if p in target_paths and p not in got_new and len(per_note.get(p, [])) < cfg.tag_max_per_note and f"tag:{p}#{w}" not in skip:
                per_note.setdefault(p, []).append((w, min(0.8, 0.4 + 0.05 * df), f"new tag: '{w}' is in the titles of {df} notes", True))
                sig_of[(p, w)] = {"title_notes": df}
                got_new.add(p)

    order = sorted(per_note, key=lambda p: (-max(s for _, s, _, _ in per_note[p]), p))[:cfg.tag_max_notes]
    out: list[Proposal] = []
    was_of = {n.path: [str(t) for t in (_fm_tags(n.frontmatter) or [])] for n in pool}
    for path in order:
        for t, score, why, is_new in per_note[path]:
            out.append(Proposal(id=f"tag:{path}#{t}", action="add_tag", target=path, reason=why,
                                payload={"tag": t, "new": is_new, "was": was_of.get(path, [])}, confidence=round(score, 2),
                                evidence=sig_of.get((path, t), {})))
    return extra + renames + out


def _current_tags(vault: str, p: Proposal):
    """(current raw `tags` value, list of its entries) of the proposal's note, or a "skipped:<reason>" string."""
    path = safe_path(vault, p.target)
    if path is None:
        return "skipped:outside_vault"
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
    if m and _tags_have_comment(m.group(1)):
        return "skipped:tags_have_comments"                 # rewriting the tags line would drop a trailing `# comment`
    if isinstance(current, list) and any(not isinstance(t, str) for t in current):
        return "skipped:non_string_tag"                     # YAML read `yes`/`null`/`007` as True/None/7: writing it back would change the tag
    existing = _fm_tags({"tags": current}) if current is not None else []
    if existing is None:
        return "skipped:invalid_frontmatter"                # tags is a scalar we don't know how to extend
    return current, existing


def _tags_have_comment(fm_text: str) -> bool:
    """True when the `tags` key (its line and any block-list lines under it) carries a YAML comment."""
    lines, inside = fm_text.split("\n"), False
    for line in lines:
        if re.match(r"^tags\s*:", line):
            inside = True
        elif inside and (not line.strip() or line[:1] in " -\t"):
            pass
        else:
            inside = False
        if inside and re.search(r"(^|\s)#", line.split(":", 1)[1] if line.startswith("tags") else line):
            return True
    return False


def _changed_since_plan(p: Proposal, existing: list) -> bool:
    """The user removed or renamed a tag after planning (additions are fine: our own sibling proposals add tags to the same note)."""
    was = p.payload.get("was")
    return was is not None and not {normalize_tag(t) for t in was} <= {normalize_tag(t) for t in existing}


def _write_tags(vault: str, p: Proposal, current, new: list) -> str:
    """The write is apply_set_frontmatter's: byte-exact, verified, refuses a note whose tags changed since we read them."""
    return apply_set_frontmatter(vault, Proposal(p.id, "set_frontmatter", p.target, p.reason,
                                                 {"set": {"tags": new}, "expect": {"tags": current}}))


def apply_add_tag(vault: str, p: Proposal) -> str:
    """Add one tag to the note's frontmatter `tags`. Returns applied | already_applied | skipped:<reason>. Idempotent."""
    got = _current_tags(vault, p)
    if isinstance(got, str):
        return got
    current, existing = got
    tag = normalize_tag(p.payload["tag"])
    if tag in {normalize_tag(t) for t in existing}:
        return "already_applied"
    if _changed_since_plan(p, existing):
        return "skipped:changed_since_plan"
    return _write_tags(vault, p, current, [*existing, tag])


def apply_rename_tag(vault: str, p: Proposal) -> str:
    """Replace the old tag by the new one in frontmatter `tags` (kept in place, no duplicate if the new one is there)."""
    got = _current_tags(vault, p)
    if isinstance(got, str):
        return got
    current, existing = got
    old, new = normalize_tag(p.payload["old"]), normalize_tag(p.payload["new"])
    if old not in {normalize_tag(t) for t in existing}:
        return "already_applied"
    if _changed_since_plan(p, existing):
        return "skipped:changed_since_plan"
    out: list = []
    for t in existing:
        if normalize_tag(t) == old:
            t = new
        if normalize_tag(t) not in {normalize_tag(x) for x in out}:
            out.append(t)
    return _write_tags(vault, p, current, out)


def apply_write_taxonomy(vault: str, p: Proposal) -> str:
    """Create the taxonomy note. Never overwrites: if a note with that name exists by now, it wins."""
    root = Path(vault).resolve()
    path = (root / p.target).resolve()
    if root not in path.parents:
        return "skipped:outside_vault"
    if path.exists():
        return "already_applied" if path.read_text(encoding="utf-8", errors="replace") == p.payload["text"] else "skipped:destination_exists"
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(f".{path.name}.{os.getpid()}.tmp")
    tmp.write_text(p.payload["text"], encoding="utf-8", newline="\n")
    try:
        os.link(tmp, path)                                  # atomic and never overwrites: a crash can't leave a truncated note
    except FileExistsError:
        return "skipped:destination_exists"
    finally:
        tmp.unlink(missing_ok=True)
    return "applied"
