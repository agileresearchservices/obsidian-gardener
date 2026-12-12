# Working on Obsidian Gardener (for coding agents and people)

Durable Temporal workflows that propose changes to an Obsidian vault. A person approves; every apply is snapshotted and reversible.
Start with [docs/architecture.md](docs/architecture.md), [SECURITY.md](SECURITY.md) and [CONTRIBUTING.md](CONTRIBUTING.md).

## Set up and check
    python3 -m venv .venv && . .venv/bin/activate && pip install -e '.[dev]'     # plus the Temporal CLI for the demo test
    pytest -q
    ruff check gardener tests scripts
    gardener demo                                                                # end to end on a throwaway vault

Work on a branch and open a PR; `main` is protected and CI must be green. Keep it simple: this project favours a small change that a new
user can understand over a clever one.

## Rules that must not be broken
- **Private folders** (`no_llm_folders`): their notes are never sent to the Anthropic API, never shown in Slack and never planned for change.
- **Nothing is written without approval**, unless the user opted a specific mechanical action into `auto_approve`.
- **An LLM only annotates or proposes.** It never decides an approval or applies a change.
- **Slack gets no note bodies or addendum text** (names, paths, tags, proposed values and one short reason only; see SECURITY.md); only the configured user's clicks count.
- **Writes** are atomic and byte-exact, refuse files changed since the proposal, and are snapshotted before and after.
- **Temporal replay:** a change to what a running workflow does must be guarded with `workflow.patched` (approval workflows stay open for days); `tests/test_replay.py` replays recorded histories.
- **One writer:** anything that changes the vault does it while holding `snapshot.vault_lock`.
  New `Proposal` fields need defaults.
- Do not test against a person's real vault, `~/.gardener` or running Temporal server. Tests use temp folders and throwaway servers.

## When planner behaviour changes
`tests/test_golden.py` compares every proposal on the sample vault with a recording. Re-record only for an intended change
(`pytest tests/test_golden.py --update-goldens`) and review the diff.
