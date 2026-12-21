# How it works

    schedule / gardener run
            │
            ▼
    ReorgPlanWorkflow ── plan activities (read-only): scan vault → SQLite index → planner
            │             drop what you undid before
            │             decide each proposal by rule: apply, or skip and log
            ▼
    ApplyBatchesWorkflow ─ snapshot → apply a batch → snapshot (git, outside the vault)
                           a changed-since-plan or conflicting note is skipped, never overwritten
                           decisions and problems are logged to ~/.gardener/state.db

**Why Temporal.** Runs are scheduled, some wait hours for a batch of model verdicts, and applying must stop on the first problem and be resumable.
Temporal gives durable waits, retries and one place to see every run (Gardener's own server; UI at `localhost:8234`). Workflows are deterministic orchestration; everything
that touches files, the index or an API is an activity on one of three task queues: `gardener-slow` (reads, planning), `gardener-write` (the single
vault writer), `gardener-llm` (anything that calls an API).

**Planners are pure functions** over scanned notes (`planner.py`, `tagging.py`, `frontmatter.py`, `propagate.py`), so they are cheap to test
and to re-run. **Policy** (`decisions.py`) is the one rule that says what is applied, and the memory of what was done, skipped and undone. What was applied or undone is not proposed again, so nobody has to say no twice.
**Apply** (`applier.py`, `rawio.py`) edits files byte-exactly (line endings, BOM and YAML comments are preserved) and refuses to touch a note that
changed after it was planned. **Undo** (`undo.py`) reverses a batch and records what it reversed, so it is not proposed again.

**Privacy.** Search and indexing are local. A job gets a Claude client unless `config.json` says `"claude": false` (`gardener setup` asks, defaults to yes and records the answer);
with it on, any note can be sent to the Anthropic API. See [SECURITY.md](../SECURITY.md).
