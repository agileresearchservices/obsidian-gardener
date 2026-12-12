---
name: gardener
description: Help someone install and run Obsidian Gardener on their vault (set up, demo, check status, review proposals, undo). Use when the user asks to try, set up, run or troubleshoot gardener.
---
# Helping someone use Obsidian Gardener

The user decides what changes in their vault. You help them see and understand; you do not decide.

## Safe to run (read-only, or only on a throwaway vault)
- `gardener --version`, `gardener doctor`, `gardener status`
- `gardener demo` (builds its own sample vault and deletes it)
- `gardener approve list`, `gardener approve why <id or note>`, `gardener approve log`, `gardener undo --list`
- `gardener run <job> --preview` (plans only; needs `gardener up` running)

## Only when the user explicitly asks for that exact step
- `gardener init` (writes their config): ask for the vault path and which folders are private first.
- `gardener run <job>` without `--preview`, and `gardener approve yes` or `no`: show what is waiting, then let them choose. Never pick for them.
- `gardener undo <sha> --apply`, `gardener schedule enable`, `gardener service install`.
- Turning on `auto_approve` or `automation` in `config.json`: explain what it would apply without asking.

## Privacy
Do not open or quote notes in the user's private folders. Do not read or print Slack tokens. When reporting a problem, include
`gardener doctor` output, never note contents.

## Order for a first run
`gardener demo`, then `gardener init --vault <path> --private <folder>`, then in one terminal `gardener up` and in another
`gardener run tags --preview`. Details: README and `docs/reference.md`.
