"""Activities: the only I/O boundary. Planning activities are read-only on the vault; only the write-queue ones change it."""
from __future__ import annotations
import contextlib, threading
import asyncio, contextvars, functools, os, time, logging
from pathlib import Path
from temporalio import activity
from .models import AutoRejectResult, DriftConfig, PropagationPlan, Proposal, ReorgInput
from .settings import apply_settings, drift_config, load_settings
from .applier import apply_add_link, apply_move
from .frontmatter import apply_set_frontmatter, plan_frontmatter
from .tagging import apply_add_tag, apply_rename_tag, apply_write_taxonomy, parse_taxonomy, plan_tags
from .decisions import DecisionStore, auto_reject_reason, drop_pending, drop_rejected, reason_kind, summary_text
from . import digest, slack_notify
from .privacy import is_private, sendable_links
from .propagate import PROPAGATION_RECALL, ChangeStore, PropagationJudge, apply_add_addendum, detect_changes, plan_propagation
from .settle import check_settled, find_conflicts
from .snapshot import head_label, snapshot_or_zip, vault_lock
from .planner import parse_never_move, parse_rules, plan_links, plan_reorg, validate
from .search import make_searcher
from .sqlite_index import SqliteIndex, ollama_embedder
from .llm import (DEFAULT_MODEL, BatchHandle, apply_verdicts, batch_status, cancel_batch, fetch_batch_verdicts,
                  submit_link_batch, VerdictCache, merge, partition, remember)
from .vault import scan_vault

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
    current settings, above all the current never-send folders."""
    return apply_settings(inp, load_settings(inp.home))


def _skip_keys(state_path: str, approval_timeout_days: float) -> set[str]:
    """Reject keys of proposals already rejected or still waiting in an approval: planners pass over them BEFORE their caps."""
    if not state_path:
        return set()
    store = DecisionStore(state_path)
    try:
        return store.rejected() | store.pending_keys(approval_timeout_days)
    finally:
        store.close()


@activity.defn
@offload
def plan_reorg_activity(vault_path: str, rules_note: str, cfg: DriftConfig, sqlite_path: str = "", state_path: str = "",
                        approval_timeout_days: float = 14.0) -> list[Proposal]:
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
    props = plan_reorg(notes, cfg, allowed, neighbors=neighbors, never_move=parse_never_move(text), skip_paths=tuple(skip), skip=_skip_keys(state_path, approval_timeout_days))
    return [p for p in props if validate(p, allowed)]


@activity.defn
@offload
def plan_frontmatter_activity(vault_path: str, cfg: DriftConfig) -> list[Proposal]:
    """Read-only: proposes missing required keys (where a default exists) and tag normalization."""
    return plan_frontmatter(scan_vault(vault_path, cfg.ignore_dirs), cfg)


@activity.defn
@offload
def plan_tags_activity(vault_path: str, cfg: DriftConfig, sqlite_path: str = "", state_path: str = "", approval_timeout_days: float = 14.0) -> list[Proposal]:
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
    return plan_tags(notes, cfg, neighbors=neighbors, taxonomy=taxonomy, skip=_skip_keys(state_path, approval_timeout_days))


# --- write-side activities: run ONLY on the control laptop's WRITE_QUEUE worker ---

@activity.defn
@offload
def snapshot_activity(git_dir: str, vault_path: str, label: str) -> str:
    # the workflow id tells one run's "batch 1" from another's when undo pairs "before" with "after"
    return snapshot_or_zip(git_dir, vault_path, f"{label} [{activity.info().workflow_id}]")


@activity.defn
@offload
def conflicts_activity(vault_path: str) -> list[str]:
    return find_conflicts(vault_path)


@activity.defn
@offload
def apply_batch_activity(vault_path: str, batch: list[Proposal]) -> dict[str, str]:
    """Only for histories recorded before apply_snapshotted_batch_activity existed."""
    return _apply_batch(vault_path, batch)


@activity.defn
@offload
def apply_snapshotted_batch_activity(git_dir: str, vault_path: str, batch_number: int, batch: list[Proposal]) -> dict[str, str]:
    """"before" snapshot, the batch, "after" snapshot, all under the vault lock, so approvals decided together apply one
    batch at a time and each batch can be undone by itself. A retry keeps the first attempt's "before"."""
    wf = activity.info().workflow_id
    before, after = f"before batch {batch_number} [{wf}]", f"after batch {batch_number} [{wf}]"
    with heartbeating(), vault_lock(git_dir, stop_if_abandoned):
        stop_if_abandoned()   # given up on while waiting: running late would apply and snapshot out of turn
        if head_label(git_dir, vault_path) not in (before, after):
            snapshot_or_zip(git_dir, vault_path, before)
        try:
            return _apply_batch(vault_path, batch)
        finally:
            snapshot_or_zip(git_dir, vault_path, after)


def _apply_batch(vault_path: str, batch: list[Proposal]) -> dict[str, str]:
    """One result per proposal. A proposal that raises is reported and the rest of the batch still applies, so the batch
    always gets its "after" snapshot and can be undone. Results reach Slack: only the error's type goes in them."""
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
    appliers = {"move": apply_move, "add_link": apply_add_link, "set_frontmatter": apply_set_frontmatter, "add_tag": apply_add_tag,
                "rename_tag": apply_rename_tag, "write_taxonomy": apply_write_taxonomy, "add_addendum": apply_add_addendum}
    return appliers[p.action](vault_path, p) if p.action in appliers else "skipped:unsupported_action"


@activity.defn
@offload
def settle_activity(vault_path: str, baseline: list[str], quiet_seconds: float) -> list[str]:
    state, detail = check_settled(vault_path, baseline, quiet_seconds)
    return [state, *detail]


@activity.defn
@offload
def plan_links_activity(vault_path: str, cfg: DriftConfig,
                              min_score: float | None, max_per_note: int, search_backend: str = "sqlite",
                              sqlite_path: str = "", ollama_url: str = "", embed_model: str = "", state_path: str = "",
                              approval_timeout_days: float = 14.0) -> list[Proposal]:
    """Read-only. Backend per `search_backend` (sqlite; "local" is a test double)."""
    notes = scan_vault(vault_path, cfg.ignore_dirs)
    searcher = make_searcher(search_backend, notes, sqlite_path=sqlite_path,
                             embed=_embedder(ollama_url, embed_model))
    if min_score is None:  # each backend's own tuned default
        min_score = getattr(searcher, "default_min_score", 0.25)
    return plan_links(notes, searcher, min_score, max_per_note, skip=_skip_keys(state_path, approval_timeout_days), cfg=cfg)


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


def _anthropic():
    import anthropic
    return anthropic.Anthropic()  # ANTHROPIC_API_KEY or `ant auth login`


@activity.defn
@offload
def submit_judge_batch_activity(vault_path: str, cfg: DriftConfig, proposals: list[Proposal], model: str,
                                      cache_path: str = "") -> BatchHandle | None:
    """Submit one Message Batch (50% price, async) with a request per source note, only for pairs not in the verdict
    cache. None when nothing needs judging (everything cached, or no link proposals)."""
    notes = scan_vault(vault_path, cfg.ignore_dirs)
    proposals = sendable_links(notes, proposals, cfg)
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
    proposals = sendable_links(notes, proposals, cfg)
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
    props, processed = plan_propagation(notes, changed, searcher, PropagationJudge(model or DEFAULT_MODEL), today, min_score,
                                       private=lambda path: is_private(path, cfg))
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
def filter_rejected_activity(state_path: str, proposals: list[Proposal]) -> list[Proposal]:
    """Drop proposals the user already rejected (they are never proposed again)."""
    store = DecisionStore(state_path)
    try:
        return drop_rejected(proposals, store.rejected())
    finally:
        store.close()


@activity.defn
@offload
def auto_reject_activity(state_path: str, cfg: DriftConfig, proposals: list[Proposal], floors: dict[str, float], learn_after: int,
                         dry_run: bool = False) -> AutoRejectResult:
    """Drop proposals below a confidence floor or matching a pattern the user keeps rejecting, before anyone is asked. They are
    logged once as `suppressed` (not remembered as rejected: they come back if their score rises or the pattern is lifted).
    `new` counts what was newly dropped, by action and kind of reason, for a count-only Slack line."""
    store = DecisionStore(state_path)
    try:
        counts = store.scope_counts(cfg) if learn_after > 0 else {}
        kept: list[Proposal] = []
        dropped: list[tuple[Proposal, str]] = []
        for p in proposals:
            reason = auto_reject_reason(p, floors, counts, learn_after)
            (dropped if reason else kept).append((p, reason) if reason else p)
        new: dict[str, int] = {}
        for p, reason in store.record_suppressed(dropped, "would_suppress" if dry_run else "suppressed"):
            k = f"{p.action} ({reason_kind(reason)})"
            new[k] = new.get(k, 0) + 1
        if dry_run:                                          # dry-run: log the verdicts, drop nothing
            return AutoRejectResult(proposals, new)
        return AutoRejectResult(kept, new)
    finally:
        store.close()


@activity.defn
@offload
def calibrated_floors_activity(state_path: str, actions: list[str]) -> dict[str, float]:
    """{action: lowest confidence at which your own past decisions show auto-approval is safe}; an action with too little
    evidence is absent (and so never auto-approves while `auto_calibrate` is on)."""
    store = DecisionStore(state_path)
    try:
        return {a: best for a in actions if (best := store.calibration(a)[1]) is not None}
    finally:
        store.close()


@activity.defn
@offload
def review_rejections_activity(home: str, vault_path: str, limit: int = 20) -> dict[str, int]:
    """Annotate your rejections with a likely gap (opt-in: `review_rejections` in config.json). Runs where the Anthropic key is.
    Returns counts by gap, never note names. Rejections touching private notes are skipped (never sent)."""
    from . import review
    conf = load_settings(home)
    if not conf.get("review_rejections"):
        return {}
    cfg = drift_config(conf)
    model = conf.get("llm_model") or review.DEFAULT_MODEL
    max_chars = int(conf.get("review_max_chars", 700))
    notes = scan_vault(vault_path, cfg.ignore_dirs)
    by_path = {n.path: n for n in notes}
    by_title = {n.title.lower(): n for n in notes}
    store = DecisionStore(str(Path(home).expanduser() / "state.db"))
    counts: dict[str, int] = {}
    try:
        client = _anthropic()
        for r in store.unreviewed_rejections(limit):
            link = next((s.split("link:", 1)[1] for s in r["scopes"] if "|link:" in s), "")
            involved = review.reviewable(r["action"], r["target"], link, by_path, by_title, cfg)
            if involved is None:
                continue
            detail = {"add_link": f"link to [[{link}]]", "add_tag": next((s.split("tag:", 1)[1] for s in r["scopes"] if "|tag:" in s), ""),
                      "move": next((s.split("to:", 1)[1] for s in r["scopes"] if "|to:" in s), "")}.get(r["action"], "")
            try:
                msg = client.messages.create(**review.request_params(model, review.build_prompt(r["action"], r["confidence"], r["evidence"], detail, involved, max_chars)))
                gap, why, suggestion = review.parse(msg)
            except Exception as e:  # noqa: BLE001 - one failure leaves that rejection unreviewed for the next run
                log.warning("review failed for one rejection (%s)", type(e).__name__)
                continue
            store.record_review(r["key"], gap, why, suggestion, model)
            counts[gap] = counts.get(gap, 0) + 1
        if counts and conf.get("slack_channel"):  # counts only: never a title, never the explanation
            try:
                sc = slack_notify.make_client()
                msg_text, blocks = slack_notify.build_warning_message(
                    "rejection review", f"reviewed {sum(counts.values())} rejection(s): " + ", ".join(f"{n} {g}" for g, n in sorted(counts.items()))
                    + " (`gardener approve why <key>` shows the explanation)", "info")
                sc.chat_postMessage(channel=slack_notify.resolve_channel(sc, conf["slack_channel"]), text=msg_text, blocks=blocks)
            except Exception as e:  # noqa: BLE001
                log.warning("review summary not posted (%s)", e)
        return counts
    finally:
        store.close()


@activity.defn
@offload
def log_would_auto_activity(state_path: str, proposals: list[Proposal]) -> int:
    """Dry-run: record what auto-approve would have applied, so `approve log` shows it before anything is switched on."""
    store = DecisionStore(state_path)
    try:
        return store.record_would_auto(proposals)
    finally:
        store.close()


@activity.defn
@offload
def weekly_summary_activity(home: str, days: int = 7) -> str:
    """One count-only Slack line: what the automation did in the last `days`. Counts by action, never note names."""
    conf = load_settings(home)
    channel = conf.get("slack_channel", "")
    store = DecisionStore(str(Path(home).expanduser() / "state.db"))
    try:
        text = summary_text(store.summary(time.time() - days * 86400), days)
    finally:
        store.close()
    if channel and text:
        try:
            client = slack_notify.make_client()
            msg, blocks = slack_notify.build_warning_message("weekly summary", text, "info")
            client.chat_postMessage(channel=slack_notify.resolve_channel(client, channel), text=msg, blocks=blocks)
        except Exception as e:  # noqa: BLE001
            log.warning("weekly summary not posted (%s)", e)
    return text


@activity.defn
@offload
def filter_pending_activity(state_path: str, proposals: list[Proposal], max_age_days: float) -> list[Proposal]:
    """Drop proposals that an earlier run still has waiting for approval (the schedule is no longer blocked by it)."""
    store = DecisionStore(state_path)
    try:
        return drop_pending(proposals, store.pending_keys(max_age_days))
    finally:
        store.close()


@activity.defn
@offload
def register_pending_activity(state_path: str, proposals: list[Proposal], wf_id: str) -> None:
    store = DecisionStore(state_path)
    try:
        store.add_pending(proposals, wf_id)
    finally:
        store.close()


@activity.defn
@offload
def clear_pending_activity(state_path: str, wf_id: str) -> None:
    store = DecisionStore(state_path)
    try:
        store.clear_pending(wf_id)
    finally:
        store.close()


@activity.defn
@offload
def record_decisions_activity(state_path: str, proposals: list[Proposal], auto_ids: list[str]) -> None:
    store = DecisionStore(state_path)
    try:
        store.record(proposals, set(auto_ids), activity.info().workflow_run_id)
    finally:
        store.close()


def _post_digest(cfg: DriftConfig, channel: str, pending: list[Proposal]) -> None:
    client = slack_notify.make_client()
    text, blocks = slack_notify.build_digest_message(pending, cfg)
    ch = slack_notify.resolve_channel(client, channel)
    resp = client.chat_postMessage(channel=ch, text=text, blocks=blocks)
    if resp and resp.get("ts"):
        slack_notify.remember_digest(client, resp.get("channel") or ch, resp["ts"], shown=slack_notify.digest_shown(pending, cfg))


@activity.defn
async def notify_proposals_activity(cfg: DriftConfig, channel: str, wf_id: str, proposals: list[Proposal]) -> bool:
    """Post ONE Slack digest of everything waiting for review: this workflow's proposals plus those of every other open
    approval workflow (titles and short reasons only; private folders summarised as a count), and mark the previous digest
    superseded. Never fails the workflow: a Slack or Temporal outage must not block approvals, which stay available in the CLI."""
    try:
        pending = list(proposals)
        try:
            for others in (await asyncio.wait_for(digest.pending_by_wf(activity.client(), skip=wf_id), 30)).values():
                pending += others
        except Exception as e:  # noqa: BLE001 - at worst the digest lists only this workflow's proposals
            log.warning("could not read the other open approvals (%s); digest shows this run only", e)
        pending = list({p.id: p for p in pending}.values())
        await asyncio.to_thread(_post_digest, cfg, channel, pending)
        return True
    except Exception as e:
        log.warning("slack notification failed (%s); approve in the CLI instead", e)
        return False


@activity.defn
@offload
def notify_warning_activity(channel: str, wf_id: str, text: str, style: str = "warning") -> bool:
    try:
        client = slack_notify.make_client()
        msg, blocks = slack_notify.build_warning_message(wf_id, text, style)
        client.chat_postMessage(channel=slack_notify.resolve_channel(client, channel), text=msg, blocks=blocks)
        return True
    except Exception as e:
        log.warning("slack notification failed (%s)", e)
        return False


@activity.defn
@offload
def notify_result_activity(channel: str, wf_id: str, results: dict[str, str], halted: str) -> bool:
    try:
        client = slack_notify.make_client()
        text, blocks = slack_notify.build_result_message(wf_id, results, halted)
        client.chat_postMessage(channel=slack_notify.resolve_channel(client, channel), text=text, blocks=blocks)
        return True
    except Exception as e:
        log.warning("slack notification failed (%s)", e)
        return False
