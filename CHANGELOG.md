# Changelog

All notable changes are recorded here, in the format of [Keep a Changelog](https://keepachangelog.com/en/1.1.0/). Versions follow
[the pre-1.0 policy](docs/operations.md#versions).

## [Unreleased]
### Fixed
- Speak replies made no sound with the local Kokoro voice: the page's security policy did not allow the audio (a `blob:` URL), and the failure was silent. It is now allowed, a failure is shown and falls back to the browser voice, and there is a Test voice button.
- `gardener status` no longer lists "indexed without embeddings" for a week after Ollama came back and the notes were embedded.
- Chat: a failed, cancelled or retried step can no longer break the conversation (every tool request is always answered; transcript writes happen once, with fixed approval ids), an approval made during a turn is told to the model after it, the token budget and a waiting approval survive the 30-minute idle end, old tool results are shortened, `gardener stop` cancels chat turns, a conversation stops sending if Claude is turned off, and the page backs off when reconnecting.
### Added
- Linux: `gardener setup` and `gardener service` now install the background services as systemd user units (Temporal, the worker, plugin services, the optional watcher), restarting on crash like the macOS ones; upgrade and doctor handle them too. Reminders and the briefing show a desktop notification through `notify-send` when it is installed. The speech add-on keeps its models in `~/.cache/gardener/speech` on Linux (and reuses audio-overview's if present).
- `gardener chat prune [--days 90] [--yes]` lists, then deletes, chat transcripts and staged diffs not used for a while (they hold note text the model read, and the daily briefing adds one each weekday). Never touches the vault.
- The chat page's live-reply stream is capped at 8 open at once (a further one gets 429).
- Chat replies show markdown (bold, italic, `code`, bullet and numbered lists, headings, code blocks) instead of raw `**` and `-` marks. They are built as page elements, never as HTML, and links or images in model text are not made live.
- `gardener doctor` (and every run's pre-flight) now compares the search index with the vault's files and warns when notes are missing from it or it still lists notes that were moved or deleted.
- Morning briefing: a weekday 7:30 schedule (`gardener-briefing`, created paused; `gardener schedule enable briefing` turns it on, `gardener schedule run briefing` runs it once now) opens a new chat conversation that summarizes what changed in your vault, open loops, relevant Memory notes and, if the calendar is on, your day, then shows a notification. It uses Claude (a few cents a day), can only propose changes, and never speaks aloud by itself.
- Calendar look-ups in the chat, off unless you say yes in setup (`"calendar": true`): "what is on tomorrow?" runs Claude Code headless with your Google Calendar connector, read-only and locked down (fixed question, named tools only, minimal environment, empty working folder). Events are untrusted data. See docs/connectors.md.
- Reminders in the chat: "remind me tomorrow at nine to send the report" starts a durable Temporal timer (a `ReminderWorkflow` that survives restarts and outlives the conversation) that shows a macOS notification and leaves a note in the chat when due. Up to 20 at once, 30 days ahead; the chat can list and cancel them. They write nothing to the vault and do not call Claude.
- Web research in the chat, off unless you say yes in setup (`"web": true`): Claude can search the web and read pages with Anthropic's own tools when you ask, and the page lists what was sent to the web. Results are untrusted data; a memory saved after browsing is flagged untrusted.
- `speech` add-on: the chat's replies read aloud in a natural local voice (Kokoro, in its own Python 3.12 environment made by `uv`; reuses the audio-overview model files). Off unless you add it in setup; Speak replies uses it when it is running and the browser voice otherwise.
- Voice in the chat, both off until turned on: Talk (your browser's speech recognition fills the box; you press Send; Chrome sends audio to Google) and Speak replies (local voices read the model's reply; approvals are never spoken or voiced).
- Chat, in the one page (`ui` plugin, http://127.0.0.1:8765, now Chat · Search · Work · Monitor): Claude searches your vault and proposes creating, replacing or deleting notes (or saving a `Memory/` note) that you approve by their exact diff. One Temporal workflow per conversation: messages and decisions are Updates, model and tool calls are retried activities, the reply streams over a Workflow Stream (with polling as the fallback), and long conversations continue as new; transcripts are local files, not Temporal history. A context panel shows what was read and sent to Claude, and links to the conversation in the Temporal UI.
- Changes you direct from the chat can now be written, safely, without a UI yet: create, replace and delete a note with an approval bound to the exact diff, checked again at write time, snapshotted and undoable (`gardener/userwrite.py`, `apply_user_changes_activity`). Nothing calls it yet; the chat will.
- `Memory/` notes: the place the chat agent will keep long-term memory as ordinary notes you can read, edit and delete. The jobs never move, tag or add to them, search finds them (`memory: true` in `search_notes`), and `gardener/memory.py` builds them with inert text and a provenance flag. Nothing writes them yet.
- `search_notes` (MCP) reorders its best 20 hits with a small Claude model, which only returns scores; if it fails or Claude is off, the search order stands. `gardener eval --rerank` measures it; questions now match on the note's file name, so moved notes stay answers.
- `gardener eval` scores search (recall@5/@10, MRR, nDCG@10) on questions you confirmed, on a copy of the index, and `--sweep` tunes recency and link-neighbour weights with a held-out quarter. The weights are built in and off until the evaluation shows a gain; the index now stores each note's date.
- Search hits show the passage that matched by meaning (`passage` in `gardener query --json` and the `search_notes` MCP tool), also for meaning-only hits, which had no snippet before. An index made earlier is upgraded in place by its next writer.
- `reindex_paths_activity` brings the search index up to date for just the notes a write touched (nothing calls it yet; the chat will).
- `gardener mcp install-skill` installs the `vault-search` skill, which tells Claude agents when to search your notes first.
- `mcp` plugin: `gardener mcp` serves `search_notes`, `read_note`, `list_tags` and `backlinks` to Claude agents over MCP (stdio, read-only, refuses when Claude is off). Setup offers it as "search for Claude agents".
- `gardener stop` ends an apply after the batch in progress.
- Runs have a summary and a current step in the Temporal UI.

### Changed
- Chat: the Talk button is gone (it needed a browser feature most do not have and sent audio to Google in Chrome; use macOS Dictation or Wispr), and Stop shows only while a reply is being written or spoken.
- **Claude is on by default.** A `config.json` with no `claude` key now means on; `"claude": false` (setup's "no") turns it off, and a config that cannot be read counts as off. Setup still asks, defaults to yes and records the answer. Nothing is sent without a working sign-in or key.
- After the Mac sleeps, schedules make up only runs missed in the last hour.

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
