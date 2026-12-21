# Changelog

All notable changes are recorded here, in the format of [Keep a Changelog](https://keepachangelog.com/en/1.1.0/). Versions follow
[the pre-1.0 policy](docs/operations.md#versions).

## [Unreleased]

## [0.3.0] - 2026-12-21
The biggest release so far: Gardener now has a **chat** that searches your vault and can change it with your approval, better search, and
reminders and a morning briefing. The chat and everything around it is **new and experimental**; the tidying jobs are unchanged.
Works on macOS and Linux (Windows is not supported).

### Upgrading from 0.2.x
- `gardener upgrade` (it pauses the jobs while it happens), then `gardener setup` once to update your services and see the new questions. The new
  ones (`speech`, web, calendar) default to **no**.
- **Claude is now on by default.** A `config.json` with no `claude` key means on, so notes can be sent to the Anthropic API unless you answered
  no in setup (`"claude": false`). A config that cannot be read counts as off. Nothing is sent without a working sign-in or key.
- The `ui` plugin (http://127.0.0.1:8765) is no longer read-only: only its token-guarded `/api/chat/` endpoints can start a change, and only after
  you approve the exact diff. See SECURITY.md.
- A new schedule `gardener-briefing` is created paused. Nothing else in the existing jobs changes.

### Added
- **Chat** in the one page (`ui` plugin, now Chat · Search · Work · Monitor): Claude searches your vault, answers with the notes it read, and
  proposes creating, replacing or deleting notes, or saving a `Memory/` note, which you approve by their exact diff. The approval is checked
  again when the file is written; every change is snapshotted and `gardener undo` reverses it. Replies show markdown and stream live. One Temporal
  workflow per conversation (messages and decisions are Updates, model and tool calls are retried activities, long conversations continue as
  new); transcripts are local files, never Temporal history. A context panel shows what was read and sent to Claude and links to the
  conversation in the Temporal UI. `gardener chat prune` deletes old transcripts, and `gardener stop` cancels running chat turns.
- **Memory:** the chat keeps long-term memory as ordinary notes in `Memory/` that you can read, edit and delete; the jobs never move, tag or add
  to them. A memory saved after the agent read untrusted text (a note or a web page) is flagged.
- **Better search:** hits show the passage that matched, also for meaning-only hits; the `search_notes` MCP tool reorders its best 20 hits with a
  small Claude model (if it fails or Claude is off, the plain order stands); the index is brought up to date right after a write.
  `gardener eval` scores search on questions you confirmed (recall, MRR, nDCG), and tunes recency and link weights, which stay off until they win.
- **Reminders:** "remind me tomorrow at nine to send the report" starts a durable Temporal timer that survives restarts and shows a desktop
  notification and a note in the chat. Up to 20 at once, 30 days ahead; no Claude call, nothing written to the vault.
- **Morning briefing:** a weekday 7:30 schedule (paused until `gardener schedule enable briefing`; `gardener schedule run briefing` runs it now)
  opens a chat conversation summarizing what changed, open loops, relevant memories and, if the calendar is on, your day. A few cents a day;
  it can only propose changes and never speaks by itself.
- **Web research** (off unless `"web": true`, asked in setup): the chat can search the web and read pages with Anthropic's own tools; the page
  lists what was sent. Results are untrusted data.
- **Calendar look-ups** (off unless `"calendar": true`, asked in setup): "what is on tomorrow?" runs Claude Code headless with your Google
  Calendar connector, read-only and locked down (fixed question, named tools only, minimal environment). See docs/connectors.md.
- **Spoken replies:** Speak replies reads the chat's replies aloud, with the optional `speech` add-on (a natural local voice, Kokoro, in its own
  Python 3.12 environment made by `uv`) or else your browser's voices. Off until turned on; approvals are never spoken.
- **Search for Claude agents:** the `mcp` plugin (`gardener mcp`) serves `search_notes`, `read_note`, `list_tags` and `backlinks` over MCP
  (read-only); `gardener mcp install-skill` installs the `vault-search` skill.
- **Linux:** setup and `gardener service` install the background services as systemd user units (run `loginctl enable-linger $USER` once so they
  survive logout); notifications use `notify-send`. `install.sh` downloads a checksummed Temporal CLI. Tested in clean containers; see
  README for what Linux does not do (Ollama is installed by its own installer).
- `gardener doctor` and every run's pre-flight warn when the search index and the vault's files disagree.
- `gardener stop` ends an apply after the batch in progress; runs show a summary and current step in the Temporal UI.

### Changed
- After the Mac sleeps, schedules make up only runs missed in the last hour.
- Keeping the Mac awake is a macOS-only option.

### Fixed
- `gardener status` no longer lists "indexed without embeddings" for a week after Ollama came back.
- Chat: a failed, cancelled or retried step can no longer break the conversation, and a waiting approval and the token budget survive the 30-minute idle end.

## [0.2.2] - 2026-12-15
### Changed
- The propagate "nothing to do" message says `--include-existing` only affects a first run.

## [0.2.1] - 2026-12-14
### Security
- Temporary files are never written through a symlink.
- Moving a note never replaces a file that appeared at the same moment.
- Text Claude writes into a note can no longer add wikilinks, tags or `key::` properties.
- The Wispr Flow sign-in ignores any answer but the one to the sign-in you started.

## [0.2.0] - 2026-12-14
From 0.1.x, upgrade [by hand](docs/operations.md#upgrading) this once: `gardener upgrade` starts with this version.

### Added
- `gardener upgrade` moves a pipx install to the newest release, pausing the jobs while it happens.
- `gardener doctor` says when there is a newer release.

### Fixed
- Deleted notes leave the search index at the next propagate run, also when no other note has changed.

## [0.1.1] - 2026-12-14
### Changed
- `gardener demo` and `gardener init` end by pointing you to `gardener setup`.
- The tests use invented dates and events.

## [0.1.0] - 2026-12-13
The first release.

### Added
- `gardener setup`: guided set-up that asks for your vault, signs you in, adds or removes plugins and starts the jobs. Safe to run again.
  `install.sh` starts it. `gardener uninstall` removes it, keeps a backup by default and never removes what Gardener did not install.
- Jobs for missing frontmatter, tags learned from your own vault, duplicate-tag merges, loose-note triage into your folders, related-note
  links, and propagation of changed decisions into affected notes. Every batch is snapshotted and `gardener undo` reverses it.
- Claude is optional and used only after you say yes. Ollama with `nomic-embed-text` is required.
- Gardener runs its own Temporal server on ports 7234 (UI 8234), on 127.0.0.1 only.
- Optional plugins: a local, read-only web page to search the vault and watch the jobs, and a Wispr Flow meeting import
  ([docs/plugins.md](docs/plugins.md)).
- One `gardener` command: `setup`, `uninstall`, `doctor`, `status`, `up`, `run`, `history`, `undo`, `schedule`, `service`, `demo`.
  `gardener demo` is an end-to-end test on a throwaway vault.
- `install.sh` installs Gardener and whatever it is missing on macOS or Linux; it is safe to run again and has `--dry-run`.
- Every dependency is pinned to an exact version.
- A vault that is not synced to other devices gets no pause between batches of changes.
- Imported notes are recognised in the vault, so a fresh install neither copies nor re-sends them.
