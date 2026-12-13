---
name: gardener
description: Help someone install and run Obsidian Gardener on their vault (set up, demo, check status, see what changed, undo). Use when the user asks to try, set up, run or troubleshoot gardener.
---
# Helping someone use Obsidian Gardener

Gardener changes notes by itself, by rule. Anything that makes it run for real changes the user's vault, so that is their call.

## Safe to run (read-only, or only on a throwaway vault)
- `gardener --version`, `gardener doctor`, `gardener status`, `gardener ui` (a local read-only page; it shows private notes too, so mention that before screen sharing)
- `gardener demo --offline` (builds its own sample vault and deletes it; without `--offline` it sends the made-up sample notes to Claude)
- `gardener history log`, `gardener history why <id or note>`, `gardener history skipped`, `gardener undo --list`
- `gardener run tags|frontmatter|reorg|links --preview` (writes nothing to the vault; needs `gardener up` running). Without `--llm` it calls no API.

## Only when the user explicitly asks for that exact step
- Anything that sends note excerpts to the Anthropic API: `gardener run propagate` (always, even with `--preview`), any run with `--llm`,
  and `gardener schedule install` without `--paused` (it turns the Claude jobs on when a sign-in works).
- `gardener init` (writes their config): ask for the vault path and which folders are private first.
- `gardener run <job>` without `--preview`, `gardener schedule install` and `gardener schedule enable`: these change notes. Show a preview first.
- `gardener undo <sha> --apply`, `gardener history release`, `gardener service install`.
- Changing `actions`, `min_confidence` or `automation` in `config.json`: explain what it would then apply by itself.

## Privacy
Do not open or quote notes in the user's private folders. When reporting a problem, include `gardener doctor` output, never note contents.

## Installing
`sh install.sh --dry-run` shows what would be installed and changes nothing; `sh install.sh` installs programs on the user's machine, so ask first.

## Order for a first run
`gardener demo --offline`, then `gardener init --vault <path> --private <folder>`, then in one terminal `gardener up` and in another
`gardener run frontmatter --preview`. Details: README and `docs/reference.md`.
