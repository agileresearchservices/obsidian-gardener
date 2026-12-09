"""Drift detection: pure function over scanned notes."""
from __future__ import annotations
from collections import Counter
from pathlib import PurePosixPath
from .models import DriftConfig, DriftReport, Finding, Note


def detect_drift(notes: list[Note], cfg: DriftConfig) -> DriftReport:
    findings: list[Finding] = []
    inbound: Counter[str] = Counter()
    for n in notes:
        for t in n.links:
            inbound[t] += 1

    folder_counts: Counter[str] = Counter(str(PurePosixPath(n.path).parent) for n in notes)
    inbox = {f.lower() for f in cfg.inbox_folders}

    for n in notes:
        if n.path.lower() == "todo.md":
            continue
        if not n.links and inbound[n.title.lower()] == 0:
            findings.append(Finding("orphan", n.path, "no outgoing links and no backlinks"))
        for key in cfg.required_frontmatter:
            if key not in n.frontmatter:
                findings.append(Finding("missing_frontmatter", n.path, f"missing '{key}'"))

    for folder, count in sorted(folder_counts.items()):
        top = PurePosixPath(folder).parts[0].lower() if folder != "." else ""
        if top in inbox and count > cfg.max_inbox_notes:
            findings.append(Finding("inbox_dump", folder, f"{count} notes (limit {cfg.max_inbox_notes})"))
        elif count > cfg.max_folder_notes:
            findings.append(Finding("oversized_folder", folder, f"{count} notes (limit {cfg.max_folder_notes})"))
    return DriftReport(note_count=len(notes), findings=findings)


def render_report(report: DriftReport) -> str:
    lines = [f"# Drift report", "", f"{report.note_count} notes scanned, {len(report.findings)} findings.", ""]
    by_kind: dict[str, list[Finding]] = {}
    for f in report.findings:
        by_kind.setdefault(f.kind, []).append(f)
    for kind, items in sorted(by_kind.items()):
        lines += [f"## {kind} ({len(items)})", ""]
        lines += [f"- `{f.path}`: {f.detail}" for f in items]
        lines.append("")
    return "\n".join(lines)
