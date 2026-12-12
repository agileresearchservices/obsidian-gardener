# How it works

    schedule / gardener run
            │
            ▼
    ReorgPlanWorkflow ── plan activities (read-only): scan vault → SQLite index → planner
            │             drop proposals you already rejected or that are still waiting; private notes never planned
            ▼
    ApprovalWorkflow ──── waits (durably, for days) for your decision: CLI `gardener approve`, or Slack buttons
                          and applies approvals as they come (a short quiet period groups a burst)
            │             decisions are logged to ~/.gardener/state.db
            ▼
    ApplyBatchesWorkflow ─ snapshot → apply a batch of approved changes → snapshot (git, outside the vault)
                           a changed-since-plan or conflicting note is skipped, never overwritten

**Why Temporal.** Approval can take days and must survive restarts; applying must stop on the first problem and be resumable. Temporal gives
durable waits, retries and one place to see every run (UI at `localhost:8233`). Workflows are deterministic orchestration; everything that touches
files, the index, Slack or an API is an activity on one of three task queues: `gardener-slow` (reads, planning), `gardener-write` (the single
vault writer), `gardener-llm` (anything that calls an API).

**Planners are pure functions** over scanned notes (`planner.py`, `tagging.py`, `frontmatter.py`, `propagate.py`), so they are cheap to test
and to re-run. **Policy** (`decisions.py`) decides what may be auto-approved or auto-rejected and records every decision; it never applies
anything. **Apply** (`applier.py`, `rawio.py`) edits files byte-exactly (line endings, BOM and YAML comments are preserved) and refuses to touch
a note that changed after it was planned.

**Privacy.** `no_llm_folders` is enforced in layers: planners skip those notes (so there is never a proposal to decide), the Slack builders never render
them, the API call sites never send them, and when Slack is used the approval workflow also rejects any proposal that still touches one. See [SECURITY.md](../SECURITY.md).
