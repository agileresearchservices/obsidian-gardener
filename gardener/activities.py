"""Activities: the only I/O boundary. Planning activities are read-only on the vault; only the write-queue ones change it."""
from __future__ import annotations
import contextlib, threading
import asyncio, contextvars, functools, os, time, logging
from pathlib import Path
from temporalio import activity
from .models import DriftConfig, PropagationPlan, Proposal, ReorgInput
from .settings import apply_settings, load_settings
from .applier import apply_add_link, apply_move, apply_create_note
from .importing import in_vault
from .frontmatter import apply_set_frontmatter, plan_frontmatter, spare_commented_tags
from .tagging import apply_add_tag, apply_rename_tag, parse_taxonomy, plan_tags
from .decisions import DecisionStore, drop_rejected, keys
from .paths_guard import safe_path
from .propagate import PROPAGATION_RECALL, ChangeStore, PropagationJudge, apply_add_addendum, change_hash, detect_changes, plan_propagation
from .settle import check_settled, find_conflicts
from .snapshot import head_label, snapshot_or_zip, vault_lock
from .planner import parse_never_move, parse_rules, plan_links, plan_reorg, validate
from .search import make_searcher
from .sqlite_index import SqliteIndex, ollama_embedder
from .llm import (new_client, DEFAULT_MODEL, BatchHandle, apply_verdicts, batch_status, cancel_batch, fetch_batch_verdicts,
                  submit_link_batch, VerdictCache, merge, partition, remember)
from .userwrite import UserChange, apply_user_change, check_batch
from .vault import parse_note, scan_vault

log = logging.getLogger(__name__)


_LOOP: contextvars.ContextVar = contextvars.ContextVar("gardener_activity_loop", default=None)
_ABANDONED: contextvars.ContextVar = contextvars.ContextVar("gardener_activity_abandoned", default=None)


def offload(fn):
    """Run a blocking activity body (vault scans, SQLite, Ollama and Anthropic HTTP, git) in a worker thread, so a slow one
    never stalls the event loop that serves the other activities and the Temporal pollers. The activity context (logger,
    info) is copied into the thread by asyncio.to_thread; heartbeat from the body with `heartbeat()` below. A thread cannot
    be cancelled, so a body that waits for something calls `stop_if_abandoned()` before it acts."""
    @functools.wraps(fn)
    async def wrapper(*args, **kwargs):
        _LOOP.set(asyncio.get_running_loop())
        abandoned = threading.Event()
        _ABANDONED.set(abandoned)
        try:
            return await asyncio.to_thread(fn, *args, **kwargs)
        except asyncio.CancelledError:
            abandoned.set()   # timed out or cancelled: the thread is still running
            raise
    return wrapper


def stop_if_abandoned() -> None:
    abandoned = _ABANDONED.get()
    if abandoned is not None and abandoned.is_set():
        raise RuntimeError("this attempt was abandoned; a retry does the work")


def heartbeat(*details) -> None:
    """activity.heartbeat for a body running in an offload thread: an async activity's heartbeat must run on the event loop."""
    loop = _LOOP.get()
    if loop is None:
        activity.heartbeat(*details)
    else:
        loop.call_soon_threadsafe(activity.heartbeat, *details, context=contextvars.copy_context())


@contextlib.contextmanager
def heartbeating(every: float = 10.0):
    """Keep heartbeating while the body is busy in one long step (waiting for the lock, a first snapshot of a big vault)."""
    stop = threading.Event()

    def tick() -> None:
        while not stop.wait(every):
            heartbeat()

    t = threading.Thread(target=contextvars.copy_context().run, args=(tick,), daemon=True)
    t.start()
    try:
        yield
    finally:
        stop.set()
        t.join()


@activity.defn
@offload
def resolve_input_activity(inp: ReorgInput) -> ReorgInput:
    """Merge <home>/config.json (read now, on the worker's machine) into the run's input, so a scheduled run always uses the
    current settings."""
    return apply_settings(inp, load_settings(inp.home))


def _skip_keys(state_path: str) -> set[str]:
    """Reject keys of proposals undone before, and of links recently judged out: planners pass over them BEFORE their caps."""
    if not state_path:
        return set()
    store = DecisionStore(state_path)
    try:
        return store.rejected() | store.judged_out()
    finally:
        store.close()


@activity.defn
@offload
def plan_reorg_activity(vault_path: str, rules_note: str, cfg: DriftConfig, sqlite_path: str = "", state_path: str = "") -> list[Proposal]:
    """Read-only: triage loose notes into the folders the rules note allows. Evidence: links, tags and (when the
    local index has vectors) the folders of the most similar notes. Nothing leaves the machine."""
    root = Path(vault_path)
    rules = root / rules_note
    if not rules.is_file():   # no rules note means no allowed destinations: propose nothing, don't retry forever
        activity.logger.warning("reorg skipped: rules note %s not found", rules_note)
        return []
    text = rules.read_text(encoding="utf-8")
    notes = scan_vault(vault_path, cfg.ignore_dirs)
    index = None
    sqlite_path = os.path.expanduser(sqlite_path) if sqlite_path else ""
    if sqlite_path and Path(sqlite_path).exists():
        try:
            index = SqliteIndex(sqlite_path)
        except Exception as e:  # noqa: BLE001 - index is optional evidence
            activity.logger.warning("reorg: index unavailable (%s), using links and tags only", e)
    neighbors = (lambda path: index.semantic(path, cfg.reorg_neighbors)) if index is not None and index.vectors_enabled else None
    skip = {rules_note}
    if cfg.reorg_quiet_minutes > 0:
        cutoff = time.time() - cfg.reorg_quiet_minutes * 60
        skip |= {n.path for n in notes if (root / n.path).stat().st_mtime > cutoff}
    allowed = parse_rules(text)
    props = plan_reorg(notes, cfg, allowed, neighbors=neighbors, never_move=parse_never_move(text), skip_paths=tuple(skip), skip=_skip_keys(state_path))
    return [p for p in props if validate(p, allowed)]


@activity.defn
@offload
def plan_frontmatter_activity(vault_path: str, cfg: DriftConfig) -> list[Proposal]:
    """Read-only: proposes missing required keys (where a default exists) and tag normalization."""
    return [kept for p in plan_frontmatter(scan_vault(vault_path, cfg.ignore_dirs), cfg) if (kept := spare_commented_tags(vault_path, p))]


@activity.defn
@offload
def plan_tags_activity(vault_path: str, cfg: DriftConfig, sqlite_path: str = "", state_path: str = "") -> list[Proposal]:
    """Read-only: proposes tags for notes that have few, learned from the vault's own tagged notes. Evidence: folder
    siblings, the tag named in the text, co-occurrence and (when the local index has vectors) the tags of the nearest
    notes. Nothing leaves the machine."""
    notes = scan_vault(vault_path, cfg.ignore_dirs)
    index = None
    sqlite_path = os.path.expanduser(sqlite_path) if sqlite_path else ""
    if sqlite_path and Path(sqlite_path).exists():
        try:
            index = SqliteIndex(sqlite_path)
        except Exception as e:  # noqa: BLE001 - index is optional evidence
            activity.logger.warning("tags: index unavailable (%s), using folders, text and co-occurrence only", e)
    neighbors = (lambda path: index.semantic(path, cfg.tag_neighbors)) if index is not None and index.vectors_enabled else None
    note = Path(vault_path) / cfg.tag_taxonomy_note
    taxonomy = parse_taxonomy(note.read_text(encoding="utf-8-sig", errors="replace")) if note.is_file() else None
    return plan_tags(notes, cfg, neighbors=neighbors, taxonomy=taxonomy, skip=_skip_keys(state_path))


# --- write-side activities: run ONLY on the control laptop's WRITE_QUEUE worker ---

@activity.defn
@offload
def conflicts_activity(vault_path: str) -> list[str]:
    return find_conflicts(vault_path)


@activity.defn
@offload
def apply_snapshotted_batch_activity(git_dir: str, vault_path: str, batch_number: int, batch: list[Proposal],
                                     state_path: str = "") -> dict[str, str]:
    """"before" snapshot, the batch, "after" snapshot, all under the vault lock, so runs that finish together apply one
    batch at a time and each batch can be undone by itself. A retry keeps the first attempt's "before". What the batch is
    about to change is written to the state DB first, so undoing it can remember exactly that."""
    wf = activity.info().workflow_id
    before, after = f"before batch {batch_number} [{wf}]", f"after batch {batch_number} [{wf}]"
    with heartbeating(), vault_lock(git_dir, stop_if_abandoned):
        stop_if_abandoned()   # given up on while waiting: running late would apply and snapshot out of turn
        if head_label(git_dir, vault_path) not in (before, after):
            snapshot_or_zip(git_dir, vault_path, before)
        try:
            if not state_path:
                return _apply_batch(vault_path, batch)
            store = DecisionStore(state_path)
            try:
                todo = drop_rejected(batch, store.rejected())   # checked under the lock: an undo may have happened since planning
                had = {p.id for p in todo if p.action == "create_note" and p.payload["source_id"] in store.imported(p.payload["source"])}
                # and never a second note for one item, wherever the first one is now. The target itself is left to the apply:
                # a retry finds its own write there
                new = [p for p in todo if p.action == "create_note" and p.id not in had]
                there = in_vault(vault_path, {p.payload["source_id"] for p in new}) if new else {}
                for p in new:
                    if (path := there.get(p.payload["source_id"])) not in (None, p.target):
                        store.record_import(p.payload["source"], p.payload["source_id"], path)
                        had.add(p.id)
                todo = [p for p in todo if p.id not in had]
                left = {p.id for p in todo}
                out = {p.id: "skipped:already_imported" if p.id in had else "skipped:undone" for p in batch if p.id not in left}
                store.record_applying(before, todo)
                seen = _seen_hashes(vault_path, todo)
                out.update(_apply_batch(vault_path, todo))
                store.forget_applying(before, [k for p in todo if out[p.id].startswith("skipped") for k in keys(p)])
                _keep_seen(state_path, vault_path, seen)
                _record_imports(store, state_path, vault_path, [p for p in todo if p.action == "create_note" and out[p.id] in ("applied", "already_applied")])
                return out
            finally:
                store.close()
        finally:
            snapshot_or_zip(git_dir, vault_path, after)


@activity.defn
@offload
def apply_user_changes_activity(git_dir: str, vault_path: str, label: str, number: int, changes: list[UserChange]) -> dict[str, str]:
    """Changes a person approved in the chat (see userwrite): "before" snapshot, the changes, "after" snapshot, all under the vault lock, so the
    set can be undone by itself (`gardener undo`). One result per path. Nothing is recorded in the decision store: a chat change is not a
    proposal the rule made, so undoing it never keeps a later automatic proposal from being made."""
    before, after = f"before batch {number} [{label}]", f"after batch {number} [{label}]"
    with heartbeating(), vault_lock(git_dir, stop_if_abandoned):
        stop_if_abandoned()
        if head_label(git_dir, vault_path) not in (before, after):
            snapshot_or_zip(git_dir, vault_path, before)
        try:
            out = check_batch(changes)
            for ch in changes:
                heartbeat(ch.path)
                if ch.path in out:
                    continue
                try:
                    out[ch.path] = apply_user_change(vault_path, ch)
                except Exception as e:  # noqa: BLE001 - the rest still applies and the "after" snapshot is still taken
                    activity.logger.exception("applying a change to %s failed", ch.path)
                    out[ch.path] = f"skipped:error:{type(e).__name__}"
            return out
        finally:
            snapshot_or_zip(git_dir, vault_path, after)


def _record_imports(store: DecisionStore, state_path: str, vault_path: str, made: list[Proposal]) -> None:
    """Remember each new note's source id and, after a bulk import mark it as already seen by propagate:
    old meetings must not add old decisions to newer notes."""
    for p in made:
        store.record_import(p.payload["source"], p.payload["source_id"], p.target)
    seen = {p.target: _hash_of(vault_path, p.target) for p in made if p.payload.get("bulk")}
    if seen:
        changes = ChangeStore(state_path)
        try:
            if not changes.is_empty():   # empty: propagate has not run yet and will baseline the whole vault, these included
                changes.mark_hashes(seen)
        finally:
            changes.close()


def _hash_of(vault_path: str, rel: str) -> str:
    path = safe_path(vault_path, rel)
    if path is None or not path.is_file():
        return ""
    return change_hash(parse_note(rel, path.read_text(encoding="utf-8-sig", errors="replace").replace("\r\n", "\n")))


def _seen_hashes(vault_path: str, batch: list[Proposal]) -> dict[str, str]:
    return {p.target: _hash_of(vault_path, p.target) for p in batch if p.action == "add_addendum"}


def _keep_seen(state_path: str, vault_path: str, before: dict[str, str]) -> None:
    """Gardener's own addendum must not make its target look edited (the blank lines around it can change the hash). Only a note
    whose last seen text was exactly the one just before the write is moved on: a person's pending edit stays pending."""
    if not before:
        return
    store = ChangeStore(state_path)
    try:
        known = store.known()
        store.mark_hashes({path: _hash_of(vault_path, path) for path, old in before.items() if old and known.get(path) == old})
    finally:
        store.close()


def _apply_batch(vault_path: str, batch: list[Proposal]) -> dict[str, str]:
    """One result per proposal. A proposal that raises is reported and the rest of the batch still applies, so the batch
    always gets its "after" snapshot and can be undone. Only the error's type goes in the results."""
    out: dict[str, str] = {}
    for p in batch:
        heartbeat(p.id)
        try:
            out[p.id] = _apply_one(vault_path, p)
        except Exception as e:  # noqa: BLE001
            activity.logger.exception("applying %s failed", p.id)
            out[p.id] = f"skipped:error:{type(e).__name__}"
    return out


def _apply_one(vault_path: str, p: Proposal) -> str:
    if p.action == "move":
        return apply_move(vault_path, p)
    if p.action == "create_note":
        return apply_create_note(vault_path, p)
    appliers = {"add_link": apply_add_link, "set_frontmatter": apply_set_frontmatter, "add_tag": apply_add_tag,
                "rename_tag": apply_rename_tag, "add_addendum": apply_add_addendum}
    return appliers[p.action](vault_path, p) if p.action in appliers else "skipped:unsupported_action"


@activity.defn
@offload
def settle_activity(vault_path: str, baseline: list[str], quiet_seconds: float) -> list[str]:
    state, detail = check_settled(vault_path, baseline, quiet_seconds)
    return [state, *detail]


@activity.defn
@offload
def log_run_activity(vault_path: str, cfg: DriftConfig, job: str, outcomes: dict[str, int]) -> None:
    """One line per finished run, so a run with nothing to do can be told from one that never ran. Counts only: no names, no text."""
    parts = [f"{len(scan_vault(vault_path, cfg.ignore_dirs))} notes checked", f"{outcomes.get('applied', 0)} applied",
             f"{outcomes.get('skipped', 0)} skipped"]
    if outcomes.get("deferred"):
        parts.append(f"{outcomes['deferred']} left for a later run")
    if outcomes.get("would_apply"):
        parts.append(f"{outcomes['would_apply']} would apply (writing is off)")
    log.info("%s: %s", job, ", ".join(parts))


@activity.defn
@offload
def plan_links_activity(vault_path: str, cfg: DriftConfig,
                              min_score: float | None, max_per_note: int, search_backend: str = "sqlite",
                              sqlite_path: str = "", ollama_url: str = "", embed_model: str = "", state_path: str = "") -> list[Proposal]:
    """Read-only. Backend per `search_backend` (sqlite; "local" is a test double)."""
    notes = scan_vault(vault_path, cfg.ignore_dirs)
    searcher = make_searcher(search_backend, notes, sqlite_path=sqlite_path,
                             embed=_embedder(ollama_url, embed_model))
    if min_score is None:  # each backend's own tuned default
        min_score = getattr(searcher, "default_min_score", 0.25)
    return plan_links(notes, searcher, min_score, max_per_note, skip=_skip_keys(state_path), cfg=cfg)


def _embedder(ollama_url: str, model: str):
    return ollama_embedder(ollama_url, model) if ollama_url and model else None


@activity.defn
@offload
def index_vault_activity(vault_path: str, cfg: DriftConfig, sqlite_path: str, ollama_url: str, embed_model: str) -> dict[str, int]:
    """Incrementally sync the SQLite search index to the vault (read-only on the vault; the DB lives elsewhere).
    Indexes everything except system folders, so archived notes stay searchable; planners still skip them."""
    notes = scan_vault(vault_path, cfg.index_ignore_dirs)
    index = SqliteIndex(os.path.expanduser(sqlite_path), _embedder(ollama_url, embed_model))
    try:
        stats = index.index_notes(notes, on_progress=heartbeat)
        return {**stats, "embed_failed": index.embed_failed}
    finally:
        index.db.close()


@activity.defn
@offload
def reindex_paths_activity(vault_path: str, cfg: DriftConfig, sqlite_path: str, ollama_url: str, embed_model: str,
                           paths: list[str]) -> dict[str, int]:
    """Bring the search index up to date for just these notes, right after a write, so search shows the change (and no longer shows a
    deleted note) without waiting for the next run. A path that is gone, unsafe (symlink, nested repository), in an ignored folder or
    not a note is dropped from the index, as a full scan would."""
    notes, gone = [], []
    for rel in paths:
        file = safe_path(vault_path, rel)
        if file is None or not rel.endswith(".md") or any(part in cfg.index_ignore_dirs for part in Path(rel).parts[:-1]) or not file.is_file():
            gone.append(rel)
            continue
        note = parse_note(rel, file.read_text(encoding="utf-8-sig", errors="replace"))
        note.mtime = file.stat().st_mtime
        notes.append(note)
    index = SqliteIndex(os.path.expanduser(sqlite_path), _embedder(ollama_url, embed_model))
    try:
        return {**index.index_paths(notes, gone), "embed_failed": index.embed_failed}
    finally:
        index.db.close()


def _anthropic():
    return new_client()


@activity.defn
@offload
def submit_judge_batch_activity(vault_path: str, cfg: DriftConfig, proposals: list[Proposal], model: str,
                                      cache_path: str = "") -> BatchHandle | None:
    """Submit one Message Batch (50% price, async) with a request per source note, only for pairs not in the verdict
    cache. None when nothing needs judging (everything cached, or no link proposals)."""
    notes = scan_vault(vault_path, cfg.ignore_dirs)
    model = model or DEFAULT_MODEL
    cache = VerdictCache(cache_path) if cache_path else None
    try:
        cached, pending = partition(notes, proposals, cache, model)
    finally:
        if cache:
            cache.close()
    log.info("verdict cache: %d pairs cached, %d to judge", sum(map(len, cached.values())), len(pending))
    return submit_link_batch(_anthropic(), notes, pending, model)


@activity.defn
@offload
def judge_batch_status_activity(batch_id: str) -> str:
    return batch_status(_anthropic(), batch_id)


@activity.defn
@offload
def cancel_judge_batch_activity(batch_id: str) -> None:
    cancel_batch(_anthropic(), batch_id)


@activity.defn
@offload
def collect_judge_batch_activity(vault_path: str, cfg: DriftConfig, proposals: list[Proposal],
                                       handle: BatchHandle | None, min_value: int = 4, cache_path: str = "",
                                       model: str = "") -> list[Proposal]:
    """Read finished batch results, store them in the verdict cache and merge with earlier cached verdicts.
    Requests that errored or expired leave their pairs '(unjudged)' and uncached, so the next run retries them."""
    notes = scan_vault(vault_path, cfg.ignore_dirs)
    model = model or DEFAULT_MODEL
    fresh = fetch_batch_verdicts(_anthropic(), handle) if handle is not None else {}
    cache = VerdictCache(cache_path) if cache_path else None
    try:
        cached, pending = partition(notes, proposals, cache, model)
        remember(cache, notes, pending, fresh, model)
    finally:
        if cache:
            cache.close()
    return apply_verdicts(notes, proposals, merge(cached, fresh), min_value)


@activity.defn
@offload
def detect_changes_activity(vault_path: str, cfg: DriftConfig, state_path: str, include_existing: bool = False,
                                  quiet_minutes: int = 10, max_notes: int = 20) -> list[str]:
    """Paths of notes new or edited since the last run, oldest edit first. A note edited within the last `quiet_minutes`
    (Obsidian autosave) is left for a later run, and at most `max_notes` are returned per run so a burst of edits cannot
    become a burst of API calls. The first run only records a baseline (returns nothing)."""
    store = ChangeStore(state_path)
    try:
        changed = detect_changes(scan_vault(vault_path, cfg.ignore_dirs), store, include_existing)
    finally:
        store.close()
    now, root, out = time.time(), Path(vault_path), []
    for n in changed:
        try:
            age = now - (root / n.path).stat().st_mtime
        except OSError:
            continue
        if age >= quiet_minutes * 60:
            out.append((age, n.path))
    out.sort(reverse=True)
    return [p for _, p in out[:max_notes]]


@activity.defn
@offload
def plan_propagation_activity(vault_path: str, cfg: DriftConfig, changed: list[str], search_backend: str, sqlite_path: str,
                                    ollama_url: str, embed_model: str,
                                    min_score: float | None, model: str, today: str) -> PropagationPlan:
    """Per changed note: find candidate older notes (same search backends as link planning), have Claude extract the
    note's decisions and judge each candidate, and propose dated addenda. Sent to the Anthropic API per changed note:
    its first 4000 chars, plus for each of up to 8 candidates a 300-char intro and up to 1800 chars of the passages most
    related to the changed note (upper bound about 4000 + 8 x 2100 = 20,800 chars)."""
    notes = scan_vault(vault_path, cfg.ignore_dirs)
    searcher = make_searcher(search_backend, notes,
                             sqlite_path=sqlite_path, embed=_embedder(ollama_url, embed_model))
    if min_score is None:  # recall matters here (Claude is the precise filter), so the floor is well below the link-planning default
        min_score = getattr(searcher, "default_min_score", 0.25) * PROPAGATION_RECALL
    props, processed = plan_propagation(notes, changed, searcher, PropagationJudge(model or DEFAULT_MODEL), today, min_score)
    return PropagationPlan(props, processed)


@activity.defn
@offload
def mark_seen_activity(state_path: str, judged: dict[str, str]) -> None:
    """Record the hashes that were actually judged (not a fresh scan), so edits made during judging are re-detected."""
    store = ChangeStore(state_path)
    try:
        store.mark_hashes(judged)
    finally:
        store.close()


@activity.defn
@offload
def filter_rejected_activity(state_path: str, proposals: list[Proposal], vault_path: str = "") -> list[Proposal]:
    """Drop proposals already made or undone (they are not made again), after forgetting notes that are gone."""
    store = DecisionStore(state_path)
    try:
        if vault_path:
            store.forget_gone(vault_path)
        return drop_rejected(proposals, store.rejected())
    finally:
        store.close()


@activity.defn
@offload
def record_skipped_activity(state_path: str, proposals: list[Proposal], reasons: list[str], nothing_written: bool) -> None:
    store = DecisionStore(state_path)
    try:
        store.record_suppressed(list(zip(proposals, reasons)), "would_suppress" if nothing_written else "suppressed")
    finally:
        store.close()


@activity.defn
@offload
def log_would_apply_activity(state_path: str, proposals: list[Proposal]) -> int:
    """Nothing is being written: record what would have been applied, so `history log` shows it."""
    store = DecisionStore(state_path)
    try:
        return store.record_would_auto(proposals)
    finally:
        store.close()


@activity.defn
@offload
def record_applied_activity(state_path: str, proposals: list[Proposal]) -> None:
    store = DecisionStore(state_path)
    try:
        store.record(proposals, activity.info().workflow_run_id)
    finally:
        store.close()


@activity.defn
@offload
def record_event_activity(state_path: str, text: str) -> None:
    """Something went wrong that nobody is watching: keep it for `gardener status`."""
    store = DecisionStore(state_path)
    try:
        store.add_event(text)
    finally:
        store.close()
