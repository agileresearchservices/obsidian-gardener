"""Activities. The only I/O boundary; DriftDetector is strictly read-only on the vault.
The report goes to REPORT_DIR (outside the vault) so the control laptop never writes into it here."""
from __future__ import annotations
from dataclasses import asdict
from pathlib import Path
from temporalio import activity
from .drift import detect_drift, render_report
from .models import DriftConfig, DriftReport, Finding, Proposal
from .applier import apply_add_link, apply_move
from .settle import check_settled, find_conflicts
from .snapshot import snapshot
from .planner import parse_rules, plan_links, plan_reorg, validate
from .search import make_searcher
from .sqlite_index import SqliteIndex, ollama_embedder
from .llm import AnthropicJudge, refine_link_proposals
from .vault import scan_vault


@activity.defn
async def run_drift_scan(vault_path: str, cfg: DriftConfig) -> DriftReport:
    notes = scan_vault(vault_path, cfg.ignore_dirs)
    return detect_drift(notes, cfg)


@activity.defn
async def write_report(report: DriftReport, report_dir: str, stamp: str) -> str:
    out = Path(report_dir)
    out.mkdir(parents=True, exist_ok=True)
    path = out / f"drift-{stamp}.md"
    path.write_text(render_report(report), encoding="utf-8")
    return str(path)


@activity.defn
async def plan_reorg_activity(vault_path: str, rules_note: str, cfg: DriftConfig) -> list[Proposal]:
    """Read-only: builds proposals, drops any that violate the rules note."""
    root = Path(vault_path)
    allowed = parse_rules((root / rules_note).read_text(encoding="utf-8"))
    notes = scan_vault(vault_path, cfg.ignore_dirs)
    return [p for p in plan_reorg(notes, cfg, allowed) if validate(p, allowed)]


# --- write-side activities: run ONLY on the control laptop's WRITE_QUEUE worker ---

@activity.defn
async def snapshot_activity(git_dir: str, vault_path: str, label: str) -> str:
    return snapshot(git_dir, vault_path, label)


@activity.defn
async def conflicts_activity(vault_path: str) -> list[str]:
    return find_conflicts(vault_path)


@activity.defn
async def apply_batch_activity(vault_path: str, batch: list[Proposal]) -> dict[str, str]:
    out: dict[str, str] = {}
    for p in batch:
        activity.heartbeat(p.id)
        if p.action == "move":
            out[p.id] = apply_move(vault_path, p)
        elif p.action == "add_link":
            out[p.id] = apply_add_link(vault_path, p)
        else:
            out[p.id] = "skipped:unsupported_action"
    return out


@activity.defn
async def settle_activity(vault_path: str, baseline: list[str], quiet_seconds: float) -> list[str]:
    state, detail = check_settled(vault_path, baseline, quiet_seconds)
    return [state, *detail]


@activity.defn
async def plan_links_activity(vault_path: str, cfg: DriftConfig, opensearch_url: str, index: str,
                              min_score: float | None, max_per_note: int, search_backend: str = "",
                              sqlite_path: str = "", ollama_url: str = "", embed_model: str = "") -> list[Proposal]:
    """Read-only. Backend per `search_backend`; empty keeps the old rule (OpenSearch if a URL is given, else local)."""
    notes = scan_vault(vault_path, cfg.ignore_dirs)
    searcher = make_searcher(search_backend, notes, opensearch_url=opensearch_url, opensearch_index=index, sqlite_path=sqlite_path,
                             embed=_embedder(ollama_url, embed_model))
    if min_score is None:  # each backend's own tuned default
        min_score = getattr(searcher, "default_min_score", 0.25)
    return plan_links(notes, searcher, min_score, max_per_note)


def _embedder(ollama_url: str, model: str):
    return ollama_embedder(ollama_url, model) if ollama_url and model else None


@activity.defn
async def index_vault_activity(vault_path: str, cfg: DriftConfig, sqlite_path: str, ollama_url: str, embed_model: str) -> dict[str, int]:
    """Incrementally sync the SQLite search index to the vault (read-only on the vault; the DB lives elsewhere)."""
    notes = scan_vault(vault_path, cfg.ignore_dirs)
    index = SqliteIndex(sqlite_path, _embedder(ollama_url, embed_model))
    try:
        return index.index_notes(notes)
    finally:
        index.db.close()


@activity.defn
async def judge_links_activity(vault_path: str, cfg: DriftConfig, proposals: list[Proposal], model: str) -> list[Proposal]:
    """LLM filter over heuristic link proposals (needs ANTHROPIC_API_KEY or `ant auth login` on this worker).
    Sends only titles, tags and short excerpts. Falls back to the heuristic proposals per note on any failure."""
    notes = scan_vault(vault_path, cfg.ignore_dirs)
    return refine_link_proposals(notes, proposals, AnthropicJudge(model or "claude-opus-5-5"))
