---
name: gardener
description: Help someone install and run Obsidian Gardener on their vault (set up, demo, check status, see what changed, undo, uninstall). Use when the user asks to try, set up, run, remove or troubleshoot gardener.
---
# Helping someone use Obsidian Gardener

Gardener changes notes by itself, by rule. Anything that makes it run for real changes the user's vault, so that is their call.

## Safe to run (read-only, or only on a throwaway vault)
- `gardener --version`, `gardener doctor`, `gardener status`, the web page at http://127.0.0.1:8765 (only with the `ui` plugin; read-only, but it shows every note, so mention that before screen sharing)
- `gardener demo --offline` (builds its own sample vault and deletes it; without `--offline` it sends the made-up sample notes to Claude)
- `gardener history log`, `gardener history why <id or note>`, `gardener history skipped`, `gardener undo --list`
- `gardener run tags|frontmatter|reorg --preview` (writes nothing to the vault; needs Gardener running)

## Theirs to run
`gardener setup` and `gardener uninstall` ask questions and need a terminal: ask the user to run them and explain the choices. Setup is
also how plugins are added or removed and Claude is turned on or off. Do not answer the Claude question for them.

## Only when the user explicitly asks for that exact step
- Anything that sends note excerpts to the Anthropic API: `gardener run links` and `propagate` (even with `--preview`), and
  `gardener schedule install` without `--paused` when Claude is on.
- `gardener run <job>` without `--preview`, `gardener schedule install` and `gardener schedule enable`: these change notes. Show a preview first.
- `gardener undo <sha> --apply`, `gardener history release`, `gardener service install`.
- Changing `claude`, `actions`, `min_confidence` or `automation` in `config.json`: explain what it would then send or apply by itself.

## Privacy
With Claude on, any note can be sent to the Anthropic API; there are no private folders. Say so plainly if asked. When reporting a
problem, include `gardener doctor` output, never note contents.

## Installing
`sh install.sh --dry-run` shows what would be installed and changes nothing; `sh install.sh` installs programs on the user's machine, so
ask first. Ollama with `nomic-embed-text` is required.

## Order for a first run
`gardener demo --offline`, then the user runs `gardener setup`. Gardener's Temporal UI is at `localhost:8234`. Details: README and
`docs/reference.md`.
