"""Activities. The only I/O boundary; DriftDetector is strictly read-only on the vault.
The report goes to REPORT_DIR (outside the vault) so the control laptop never writes into it here."""
from __future__ import annotations
from dataclasses import asdict
from pathlib import Path
from temporalio import activity
from .drift import detect_drift, render_report
from .models import DriftConfig, DriftReport, Finding, Proposal
from .planner import parse_rules, plan_reorg, validate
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
