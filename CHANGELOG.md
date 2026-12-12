# Changelog

All notable changes are recorded here, in the format of [Keep a Changelog](https://keepachangelog.com/en/1.1.0/). Versions follow
[the pre-1.0 policy](docs/operations.md#versions).

## [Unreleased]

## [0.1.0] - not yet released
The first release.

### Added
- One `gardener` command: `init`, `doctor`, `status`, `up`, `run`, `approve`, `undo`, `schedule`, `service`, `demo`.
- Jobs that only propose: missing frontmatter, tags learned from your own vault, duplicate-tag merges and an optional tag taxonomy, loose-note
  triage into your folders, related-note links, and propagation of changed decisions into affected notes.
- Approvals from the terminal or Slack: one digest for everything pending, bulk decisions, and rejections that are remembered. An approval applies
  as soon as it is made.
- Optional automation, off by default: auto-approve for mechanical actions, confidence floors, learned rejections and an audit log.
- `gardener run` waits for planning and says what is waiting, or why there is nothing.
- A git snapshot outside the vault around every applied batch (including notes a vault `.gitignore` hides), with `gardener undo`. Runs decided together apply one batch at a time.
- Local search (SQLite FTS5 and vectors) over the vault; optional Claude judging of link and propagation proposals.
- Scheduled and event-driven runs, and launchd services on macOS.
- A demo on a throwaway sample vault that touches nothing of yours.

### Security
- Folders listed as private are never sent to the Anthropic API, never shown in Slack and never planned for change.
- The data folder is owner-only; `doctor` warns about readable Slack tokens and an Ollama URL on another machine.
- Addenda are never auto-approved or approved from Slack, and model-written text is made inert before it enters a note.
- Text shown in Slack is escaped (no injected links or mentions); a halted apply never names files there.
- A private-folder entry is matched forgivingly and checked against the vault; symlinks are not followed; writes cannot leave the vault.
- Writes are atomic and byte-exact, and refuse files that changed since they were proposed.
