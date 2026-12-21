# gardener-chat

A local page (http://127.0.0.1:8766) where Claude searches your vault and proposes changes you approve. The conversation is a Temporal
workflow run by Gardener's worker; this plugin is only the page and its small API.

- Claude reads your notes through the same tools as the `mcp` plugin; what it reads is sent to Anthropic, so the chat refuses to start with
  `"claude": false` in `config.json`.
- It **proposes** creating, replacing or deleting a note (or remembering something under `Memory/`); you see the exact diff and approve or
  decline. Nothing is written without that, and a note you edited in the meantime is never overwritten. Every change is snapshotted and
  `gardener undo` reverses it.
- Transcripts are plain files in `~/.gardener/chat/` (owner only); note text never enters Temporal's history.
- Only this computer can reach it. Every request needs this computer's Host header, a per-process token and (for writes) the page's own
  Origin. Any program running as you can still reach the port: see SECURITY.md.

Install into Gardener's environment, then `gardener setup` (or add `"chat"` to `plugins` in `config.json` and install the `chat` service).
