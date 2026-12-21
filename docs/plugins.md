# Plugins

Optional features that bring things into your vault. Without one installed, Gardener is unchanged.

## Adding and removing
Run `gardener setup`: the first run asks about each add-on (plugin), and on later runs choose **Add-ons**. Adding one installs it and
signs you in; removing it signs out, removes its service and uninstalls it.

| Plugin | What it does |
|---|---|
| `ui` | the one web page: chat with Claude about your notes, search them, and watch the jobs, at http://127.0.0.1:8765 (see below) |
| `wispr` | imports your Wispr Flow meetings as notes |
| `speech` | reads the chat's replies aloud with a local Kokoro voice (needs `uv`; a 350 MB model; off unless you add it) |
| `mcp` | an MCP server so Claude agents can search and read your notes (read-only) (see below) |

Reinstalling Gardener removes plugins: run `gardener setup` again after [upgrading](operations.md#upgrading).

## The Wispr Flow plugin
Signing in (in set-up, or `gardener wispr login`) imports your meetings, asking whether to include all your past ones, and from then on
new ones arrive every 30 minutes. With Claude on, each meeting's title, date, attendees and summary go to the Anthropic API to be filed,
and the note can later be sent like any other: there is no per-meeting exclude. With Claude off, meetings land in `Meetings/`.

    gardener import wispr --preview     # what has not been imported yet
    gardener import wispr               # import it now (--since 2026-11-01 for only newer ones)

`gardener wispr logout` signs out and turns it off; imported notes stay.
`gardener doctor` checks that a sign-in is saved and still renewable; a sign-in Wispr has revoked shows up in `gardener status`
after the next run.

If you use `"actions"` in `config.json`, add `"create_note"` to it.

## Taking an import back
`gardener undo` only removes notes nothing has changed since. The `tags`, `links` and `frontmatter` runs that follow an import
edit the new notes, so undo those later batches first (`gardener undo --list`). An undone or deleted meeting is not imported
again; to allow it, `gardener history release create:wispr:<wispr_id>` and run `gardener import wispr`.

## What happens to an imported meeting
- One note per meeting: summary, then transcript. Only your own meetings, and only once Wispr marks them final.
- With Claude on, it picks one of your folders and some of your tags from the title, date, attendees and summary. It only proposes: a choice
  that is not on the list, or that it is unsure of, lands the note in `Meetings/` (change with `"import_folder"` in `config.json`).
  A line per folder in `Folder Rules.md` helps it choose; the note is not required.
- The text is made inert first (no embeds, HTML, code or live links), written once, snapshotted, and reversible with `gardener undo`.
  A note you delete or move is not imported again.
- `frontmatter`, `tags` and `links` then run, unless you paused their schedules. `propagate` picks new notes up on its own
  schedule. The first import and `gardener import` are history, so `propagate` ignores those notes.
- Nothing is fetched while `"automation"` is `"off"`.

## The MCP plugin: search from Claude agents
`gardener mcp` is a stdio [MCP](https://modelcontextprotocol.io) server over the same hybrid search as `gardener query` and the web page.
Add it in `gardener setup` (or `pipx inject obsidian-gardener ./plugins/mcp`), then register it with a client:

    claude mcp add gardener -- gardener mcp        # Claude Code; Claude Desktop takes the same command in its MCP config

To make agents reach for it, install the `vault-search` skill, which says when to search your notes first and how to treat what they say:

    gardener mcp install-skill                     # copies it to ~/.claude/skills/vault-search (never overwrites an edited copy; --force does)

Tools, all read-only: `search_notes` (query, limit, tags, folder), `read_note` (path), `list_tags` and `backlinks` (path). It needs the
search index (any job or set-up builds it) and reads the vault named in `config.json`. `search_notes` also has a small Claude model reorder the best 20 hits by meaning (one Haiku call per search; if it fails the search order stands). Whatever an agent reads is sent to Claude, so with
`"claude": false` every tool refuses. A note is read only if the index knows it, never through a symlink. Details: `plugins/mcp/README.md`.

## The page: search, chat, work, monitor
The `ui` plugin is the one page for Gardener, at http://127.0.0.1:8765, with four parts: **Chat**, **Search**, **Work** (running jobs and schedules) and
**Monitor** (recent results and the worker log).

Chat is where Claude searches your vault (the same hybrid search and reranking as the MCP plugin) and answers with the notes it used, streaming as it
writes. It can also *propose* creating, replacing or deleting a note, or remembering something under `Memory/`: you see the exact diff and approve
or decline. Nothing is written without that, a note you edited since the proposal is never overwritten, every change is snapshotted and `gardener
undo` reverses it, and what you undo is not done again. A conversation is a Temporal workflow (`chat-<id>`, with a link to it in the Temporal UI beside
the chat): your messages and decisions are Updates, each model call and tool call is an activity that is retried on failure, the reply streams over a
Workflow Stream, and a long conversation continues as new. Transcripts are files in `~/.gardener/chat/` (owner only); note text never enters
Temporal's history. Everything you say and every note Claude reads goes to Anthropic, so Chat refuses to start with `"claude": false`. Limits per
message: 8 model calls, 12 tool calls; per conversation: 400,000 tokens. Reminders, sub-agents and calendar, Slack and email look-ups come later.

## Writing a plugin
A package declares one `gardener.plugins.Plugin` under the entry-point group `gardener.plugins` (see `plugins/wispr/`), and set-up's
catalogue lists it. A background service goes in `services` (see `plugins/ui/`). To import notes, give it a `sources` entry that follows
`gardener/importing.py`: it lists and fetches; Gardener does all the writing.
