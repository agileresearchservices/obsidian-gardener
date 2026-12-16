"""The rule that decides every proposal, and the memory of what was decided (same file as the propagation change store).

Nobody is asked. A proposal is applied when its action is enabled, it passes its safety condition and it reaches its confidence
floor; otherwise it is skipped, which is NOT permanent: it is looked at again on a later run. Each change is made once: what was
applied, or undone by you, is never made again (so putting a note back by hand sticks too), until `history release`. The
exception is an addendum: each later change to its source may add another, unless you undid one for that pair. Every decision is logged: `gardener history log|why|stats|skipped|release`."""
from __future__ import annotations
import hashlib, json, os, re, sqlite3, time
from dataclasses import replace
from pathlib import Path
from pathlib import PurePosixPath
from .models import Proposal
from .vault import parse_note

ACTIONS = ("set_frontmatter", "rename_tag", "add_tag", "add_link", "move", "add_addendum", "create_note")
# Minimum confidence per action (config `min_confidence` overrides). An addendum's confidence is a search score, not model certainty.
FLOORS = {"rename_tag": 0.9, "add_tag": 0.85, "add_link": 0.55, "move": 0.9, "add_addendum": 0.5}
JUDGE_MEMORY_DAYS = 90   # a link the judge did not keep does not take a planning slot again for this long (the verdict cache's life)


def move_evidence_ok(evidence: dict | None) -> bool:
    """A move needs >= 3 units of evidence from >= 2 kinds (links, tags, similar notes): one wikilink is not enough."""
    if not evidence:
        return False
    parts = [float(evidence.get("links", 0)), float(evidence.get("tags", 0)), float(evidence.get("similar", 0))]
    return sum(parts) >= 3 and sum(1 for x in parts if x >= 1) >= 2


def skip_reason(p: Proposal, actions, floors: dict[str, float] | None = None) -> str:
    """Why a proposal is not applied, or "" when it is."""
    if p.action not in actions or p.action not in ACTIONS:
        return "action not enabled"
    if p.action == "move" and not move_evidence_ok(p.payload.get("evidence")):
        return "weak evidence for a move"
    floor = {**FLOORS, **(floors or {})}.get(p.action, 0.0)
    if p.confidence < floor:
        return f"confidence {p.confidence:g} below {floor:g}"
    if p.action == "add_link" and (p.reason.rstrip().endswith("(unjudged)") or not p.payload.get("judged")):
        return "not judged by Claude"
    return ""


JUDGED_OUT = "judged: not kept"


def reject_key(p: Proposal) -> str:
    if p.action == "add_addendum":
        return p.id.rsplit(":", 1)[0]  # addendum:<target><-<source>, without the per-edit marker
    if p.action == "set_frontmatter":
        return f"{p.id}#{hashlib.sha1(json.dumps(p.payload.get('set'), sort_keys=True, default=str).encode()).hexdigest()[:10]}"
    return p.id


def keys(p: Proposal) -> list[str]:
    """What applying `p` settles, remembered one by one. Frontmatter is settled per key, so undoing a default `status` still
    holds when the same note later needs its tags tidied."""
    if p.action != "set_frontmatter":
        return [reject_key(p)]
    return [_field_key(p, f, v) for f, v in (p.payload.get("set") or {}).items()]


def _field_key(p: Proposal, field: str, value) -> str:
    if field != "tags":
        return f"{p.id}#{field}"
    return f"{p.id}#tags:{hashlib.sha1(json.dumps(value, sort_keys=True, default=str).encode()).hexdigest()[:10]}"


def _under(key: str, old: str, new: str) -> str:
    """`key` as it reads when the note at `old` is at `new`, or "" when it is not about that note. A move's own key stays put:
    it names the one move that was undone."""
    action, sep, rest = key.partition(":")
    if action == "move" or not (rest == old or rest.startswith((old + "#", old + "->", old + "<-"))):
        return ""
    return action + sep + new + rest[len(old):]


def _under_prefix(prefix: str, old: str, new: str) -> str:
    """`_under` for something typed to `history release`, which may carry the path without `.md`."""
    action, sep, rest = prefix.partition(":")
    if action == "move" or "|" in prefix:
        return ""
    if rest == old.removesuffix(".md"):
        return action + sep + new.removesuffix(".md")
    return _under(prefix, old, new)


def _folder(path: str, depth: int = 2) -> str:
    return "/".join(PurePosixPath(path).parts[:-1][:depth]) or "(vault root)"


def scopes(p: Proposal) -> list[str]:
    """The pattern a proposal belongs to: the tag, the rename, the link title or the destination folder (a value, not where the
    note happens to live), or the folder for frontmatter and addenda. `history release` can name one."""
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


def summary_text(summary: dict[str, dict[str, int]], days: int = 7) -> str:
    """A count-only line from DecisionStore.summary(). Empty when nothing happened."""
    names = {"auto": "applied", "approved": "applied", "undone": "undone by you",      # "approved", "rejected": the earlier
             "rejected": "rejected by you", "auto_rejected": "rejected",               # approval workflow's words
             "suppressed": "skipped", "would_auto": "would apply (nothing written)", "would_suppress": "would skip (nothing written)"}
    counts: dict[str, dict[str, int]] = {}
    for decision, label in names.items():
        for action, n in summary.get(decision, {}).items():
            by = counts.setdefault(label, {})
            by[action] = by.get(action, 0) + n
    parts = [f"{label} {sum(by.values())} (" + ", ".join(f"{n} {a}" for a, n in sorted(by.items())) + ")" for label, by in counts.items()]
    return f"last {days} days: " + "; ".join(parts) if parts else ""


class DecisionStore:
    def __init__(self, path: str, readonly: bool = False) -> None:
        if readonly:   # queries only (the web UI): an existing file, opened so that nothing in it can change
            self.db = sqlite3.connect(f"file:{os.path.expanduser(path)}?mode=ro", uri=True, timeout=30)
            return
        self.db = sqlite3.connect(os.path.expanduser(path), timeout=30)
        self.db.execute("pragma journal_mode=wal")
        self.db.execute("create table if not exists decisions(key text, action text, decision text, ts real)")
        # what a batch was about to change, so that undoing it can remember exactly those proposals
        self.db.execute("create table if not exists applied(batch text, path text, key text, action text, ts real, unique(batch, path, key))")
        self.db.execute("create table if not exists events(ts real, text text)")   # things that went wrong, shown by `gardener status`
        for col, typ in (("confidence", "real"), ("target", "text"), ("scopes", "text"), ("reason", "text"), ("evidence", "text"), ("run", "text"), ("gone", "real")):  # added later: older files lack them
            try:
                self.db.execute(f"alter table decisions add column {col} {typ}")
            except sqlite3.OperationalError:
                pass
        # what was imported from where. Never forgotten: a note you delete or move must not come back (unlike `decisions`)
        self.db.execute("create table if not exists imports(source text, source_id text, path text, ts real, unique(source, source_id))")
        self.db.execute("create table if not exists import_runs(source text primary key, ts real)")
        # what each note with a history looked like when last seen, to recognise it under a new name after you rename it
        self.db.execute("create table if not exists fingerprints(path text primary key, hash text)")

    def rejected(self) -> set[str]:
        """Settled, never proposed again: applied, undone by you (or rejected under an earlier version). What was said about a
        note holds under each path Gardener's own moves gave it, so a change undone before or after a move is not redone."""
        keys = {k for (k,) in self.db.execute("select key from decisions where decision in ('undone', 'rejected', 'auto_rejected')"
                                           " or (decision in ('auto', 'approved') and action != 'add_addendum' and gone is null)")}
        for move, dest in self.db.execute("select key, path from applied where action = 'move' order by ts"):
            src = move.removeprefix("move:")
            if dest != src:
                keys |= {moved for k in list(keys) for moved in (_under(k, src, dest), _under(k, dest, src)) if moved}
        return keys

    def judged_out(self) -> set[str]:
        """Links Claude recently judged not worth keeping: planners pass over them so they do not use up the per-run slots."""
        cutoff = time.time() - JUDGE_MEMORY_DAYS * 86400
        return {k for (k,) in self.db.execute("select key from decisions where reason = ? and ts > ?", (JUDGED_OUT, cutoff))}

    def _insert(self, p: Proposal, decision: str, now: float, reason: str | None = None, run: str = "", key: str = "") -> None:
        self.db.execute("insert into decisions(key, action, decision, ts, confidence, target, scopes, reason, evidence, run) values (?,?,?,?,?,?,?,?,?,?)",
                        (key or reject_key(p), p.action, decision, now, p.confidence, p.target, json.dumps(scopes(p)), reason,
                         json.dumps(p.evidence, default=str) if p.evidence else None, run or None))

    def record(self, proposals: list[Proposal], run: str = "") -> None:
        """Log what was applied. `run` is the workflow run recording it: a retried activity must not count it twice."""
        now = time.time()
        done = {k for (k,) in self.db.execute("select key from decisions where run = ?", (run,))} if run else set()
        for p in proposals:
            for key in keys(p) if p.status == "applied" else []:
                if key not in done:
                    self._insert(p, "auto", now, None, run, key)
                    done.add(key)   # the same key twice in one batch is one change
        self.db.commit()

    def imported(self, source: str) -> set[str]:
        return {i for (i,) in self.db.execute("select source_id from imports where source = ?", (source,))}

    def record_import(self, source: str, source_id: str, path: str) -> None:
        self.db.execute("insert or ignore into imports values (?,?,?,?)", (source, source_id, path, time.time()))
        self.db.commit()

    def last_import(self, source: str) -> float | None:
        """When an import of this source last finished, or None."""
        row = self.db.execute("select ts from import_runs where source = ?", (source,)).fetchone()
        return row[0] if row else None

    def mark_import_run(self, source: str, covered: float | None = None) -> None:
        self.db.execute("insert or replace into import_runs values (?,?)", (source, covered or time.time()))
        self.db.commit()

    def record_applying(self, batch: str, proposals: list[Proposal]) -> None:
        now = time.time()
        rows = [(batch, path, key, p.action, now) for p in proposals for key in keys(p)
                for path in [p.target, *([p.payload["to"]] if p.action == "move" else [])]]
        self.db.executemany("insert or ignore into applied values (?,?,?,?,?)", rows)
        self.db.commit()

    def forget_applying(self, batch: str, keys: list[str]) -> None:
        """Proposals of a batch that changed nothing: undoing the batch must not count them."""
        self.db.executemany("delete from applied where batch = ? and key = ?", [(batch, k) for k in keys])
        self.db.commit()

    def record_undone(self, batch: str, paths: list[str]) -> int:
        """The user reversed these files of a batch: never propose those changes again."""
        now, found = time.time(), {}
        for path in paths:
            for key, action in self.db.execute("select key, action from applied where batch = ? and path = ?", (batch, path)):
                found[key] = (action, path)
        for key, (action, path) in found.items():
            if not self.db.execute("select 1 from decisions where key = ? and decision = 'undone'", (key,)).fetchone():
                scoped = self.db.execute("select scopes from decisions where key = ? and scopes is not null limit 1", (key,)).fetchone()
                self.db.execute("insert into decisions(key, action, decision, ts, target, scopes) values (?,?,'undone',?,?,?)",
                                (key, action, now, path, scoped[0] if scoped else None))
        self.db.commit()
        return len(found)

    def add_event(self, text: str) -> None:
        self.db.execute("insert into events values (?,?)", (time.time(), text))
        self.db.commit()

    def events(self, since: float) -> list[tuple[float, str]]:
        """(ts, text) newest first."""
        return list(self.db.execute("select ts, text from events where ts >= ? order by ts desc", (since,)))

    def record_suppressed(self, items: list[tuple[Proposal, str]], decision: str = "suppressed") -> list[tuple[Proposal, str]]:
        """Log skipped proposals (decision "suppressed", or "would_suppress" when nothing is being written), once per
        (proposal, kind of reason) so the log does not grow on every run. Returns the ones newly logged."""
        now, new = time.time(), []
        for p, reason in items:
            if reason == JUDGED_OUT:   # an expired "judged out" is replaced, so its 90 days start again
                self.db.execute("delete from decisions where key=? and reason=? and ts <= ?", (reject_key(p), reason, now - JUDGE_MEMORY_DAYS * 86400))
            seen = self.db.execute("select 1 from decisions where key=? and decision=? and reason like ?",
                                   (reject_key(p), decision, reason.split(" ")[0] + "%")).fetchone()
            if not seen:
                self._insert(p, decision, now, reason)
                new.append((p, reason))
        self.db.commit()
        return new

    def record_would_auto(self, proposals: list[Proposal]) -> int:
        """Nothing is being written: log what WOULD have been applied (once per proposal)."""
        now, n = time.time(), 0
        for p in proposals:
            if not self.db.execute("select 1 from decisions where key=? and decision='would_auto'", (reject_key(p),)).fetchone():
                self._insert(p, "would_auto", now, "nothing written")
                n += 1
        self.db.commit()
        return n

    def audit(self, since: float, kinds: tuple[str, ...] = ("auto", "approved", "would_auto", "undone")) -> list[tuple[float, str, str, str, float | None, str]]:
        """(ts, decision, action, target, confidence, key) of automatic decisions since `since`, newest first."""
        q = ",".join("?" * len(kinds))
        return list(self.db.execute(
            f"select ts, decision, action, coalesce(target, ''), confidence, key from decisions where ts >= ? and decision in ({q}) order by ts desc",
            (since, *kinds)))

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
            out.append(d)
        return out

    def summary(self, since: float) -> dict[str, dict[str, int]]:
        """{decision: {action: count}} since `since`."""
        out: dict[str, dict[str, int]] = {}
        for decision, action, n in self.db.execute(
                "select decision, action, count(*) from decisions where ts >= ? group by decision, action", (since,)):
            out.setdefault(decision, {})[action] = n
        return out

    def suppressed(self, limit: int = 50) -> list[tuple[str, str, str, float | None, float]]:
        """(key, action, reason, confidence, ts), newest first."""
        return list(self.db.execute(
            "select key, action, reason, confidence, ts from decisions where decision='suppressed' order by ts desc limit ?", (limit,)))

    def _moves(self) -> list[tuple[str, str]]:
        """(source, destination) of every move made, oldest first."""
        return [(move.removeprefix("move:"), dest) for move, dest in
                self.db.execute("select key, path from applied where action = 'move' order by ts") if dest != move.removeprefix("move:")]

    def forget_gone(self, vault: str) -> None:
        """A note deleted or renamed away takes "already made" with it, so a new note reusing its name (`Untitled.md`) starts
        fresh. Gone means: no file under any path Gardener's own moves link it to. The rows stay, marked, so `history` still shows
        what was done; undos keep holding. A note you rename by hand is the exception: if exactly one new note has the same
        text as one that vanished, it is that note, and its history (undos included) follows it to the new name."""
        root = Path(vault)
        if not root.is_dir():
            return
        moves = self._moves()
        self._follow_renames(root, moves)
        gone = []
        for rowid, target in self.db.execute("select rowid, target from decisions where decision in ('auto', 'approved') and target != '' and gone is null"):
            if not self._exists(root, self._paths(target, moves)):
                gone.append((time.time(), rowid))
        self.db.executemany("update decisions set gone = ? where rowid = ?", gone)
        self._remember_notes(root, moves)
        self.db.commit()

    @staticmethod
    def _paths(target: str, moves: list[tuple[str, str]]) -> set[str]:
        paths = {target}
        for src, dest in moves:
            if src in paths or dest in paths:
                paths |= {src, dest}
        return paths

    @staticmethod
    def _exists(root: Path, paths: set[str]) -> bool:
        return any((root / p).exists() or (root / p).with_name(f".{Path(p).name}.icloud").exists() for p in paths)

    def _with_history(self) -> set[str]:
        return {t for (t,) in self.db.execute(
            "select distinct target from decisions where decision in ('auto', 'approved', 'undone') and target != '' and gone is null")}

    @staticmethod
    def _fingerprint(root: Path, rel: str) -> str:
        from .propagate import content_hash   # propagate imports this module
        try:
            return content_hash(parse_note(rel, (root / rel).read_text(encoding="utf-8-sig", errors="replace")))
        except OSError:
            return ""

    def _remember_notes(self, root: Path, moves: list[tuple[str, str]]) -> None:
        """Fingerprint every note that has a history, so a later rename can be recognised."""
        for target in self._with_history():
            paths = self._paths(target, moves)
            here = next((p for p in sorted(paths) if (root / p).is_file()), None)
            if here and (fp := self._fingerprint(root, here)):
                self.db.executemany("insert or replace into fingerprints values (?,?)", [(p, fp) for p in paths])

    def _follow_renames(self, root: Path, moves: list[tuple[str, str]]) -> None:
        vanished: dict[str, list[set[str]]] = {}   # text hash -> the vanished notes (as sets of paths) that had it
        for target in self._with_history():
            paths = self._paths(target, moves)
            row = self.db.execute("select hash from fingerprints where path = ?", (target,)).fetchone()
            if row and not self._exists(root, paths) and paths not in vanished.get(row[0], []):
                vanished.setdefault(row[0], []).append(paths)
        if not vanished:
            return
        from .vault import scan_vault
        from .propagate import content_hash
        known = {p for (p,) in self.db.execute("select path from fingerprints")} | self._with_history()
        arrived: dict[str, list[str]] = {}
        for n in scan_vault(str(root), []):
            if n.path not in known and (h := content_hash(n)) in vanished:
                arrived.setdefault(h, []).append(n.path)
        for h, olds in vanished.items():
            if len(olds) == 1 and len(arrived.get(h, [])) == 1:
                new = arrived[h][0]
                for old in olds[0]:
                    for rowid, key, decision in list(self.db.execute(
                            "select rowid, key, decision from decisions where decision in ('auto', 'approved', 'undone') and target = ?", (old,))):
                        if decision == "undone":   # an undo also stays at the old name: a different note given it is never made that change either
                            self.db.execute("insert into decisions(key, action, decision, ts, target, scopes) select ?, action, decision, ts, ?, scopes "
                                            "from decisions where rowid = ?", (_under(key, old, new) or key, new, rowid))
                        else:
                            self.db.execute("update decisions set key = ?, target = ? where rowid = ?", (_under(key, old, new) or key, new, rowid))
                    self.db.execute("delete from fingerprints where path = ?", (old,))

    def release(self, prefix: str, dry_run: bool = False) -> int:
        """Forget applied changes, undos and skips so the planner may propose them again: rows whose key starts
        with `prefix`, or that belong to exactly the scope `prefix` (e.g. `add_link|link:ai`, never a substring). It must name
        something specific (`link:Notes/x`, `add_tag|tag:ai`), not just an action. Returns how many rows match (removed
        unless dry_run)."""
        prefix = prefix.strip()
        if len(prefix) < 3 or not re.search(r"[:|]\S", prefix):
            raise ValueError("release needs at least 3 characters and something specific after the action, "
                             "like link:Notes/x or add_tag|tag:ai, to avoid forgetting everything")
        prefixes = [prefix]
        for src, dest in self._moves():   # what is held under one path of a moved note is held under the other
            prefixes += [other for one in list(prefixes) for other in (_under_prefix(one, src, dest), _under_prefix(one, dest, src))
                         if other and other not in prefixes]
        where = ("decision in ('auto', 'approved', 'undone', 'rejected', 'auto_rejected', 'suppressed') and (instr(key, ?) = 1 or "
                 "exists (select 1 from json_each(coalesce(decisions.scopes, '[]')) where value = ?))")
        rows: set[int] = set()
        for one in prefixes:
            rows |= {r for (r,) in self.db.execute(f"select rowid from decisions where {where}", (one, one))}
        imports: set[int] = set()
        for one in prefixes:
            imports |= {r for (r,) in self.db.execute(
                "select rowid from imports where instr('create:' || source || ':' || source_id, ?) = 1", (one,))}
        if not dry_run:
            self.db.executemany("delete from decisions where rowid = ?", [(r,) for r in rows])
            self.db.executemany("delete from imports where rowid = ?", [(r,) for r in imports])
            self.db.commit()
        return max(len(rows), len(imports))

    def stats(self) -> list[tuple[str, int, int, int, float | None]]:
        """(action, applied, skipped, undone, lowest applied confidence) per action."""
        return list(self.db.execute(
            "select action, sum(decision in ('auto', 'approved')), sum(decision='suppressed'), sum(decision='undone'), "
            "min(case when decision in ('auto', 'approved') then confidence end) from decisions group by action order by action"))

    def close(self) -> None:
        self.db.close()


def drop_rejected(proposals: list[Proposal], rejected: set[str]) -> list[Proposal]:
    """Leave out what is settled. A frontmatter proposal keeps only the keys that are not."""
    out = []
    for p in proposals:
        if reject_key(p) in rejected:
            continue
        if p.action == "set_frontmatter":
            setv = p.payload.get("set") or {}
            keep = {f: v for f, v in setv.items() if _field_key(p, f, v) not in rejected}
            if not keep:
                continue
            if len(keep) < len(setv):
                expect = p.payload.get("expect") or {}
                p = replace(p, payload={**p.payload, "set": keep, "expect": {f: expect[f] for f in keep if f in expect}})
        out.append(p)
    return out
