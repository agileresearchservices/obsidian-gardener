# Obsidian Gardener

[![test](https://github.com/agileresearchservices/obsidian-gardener/actions/workflows/test.yml/badge.svg)](https://github.com/agileresearchservices/obsidian-gardener/actions/workflows/test.yml)
[![License: MIT](https://img.shields.io/badge/license-MIT-blue.svg)](LICENSE)
![Python 3.11 to 3.13](https://img.shields.io/badge/python-3.11%20to%203.13-blue)

> **Experimental, pre-1.0.** It changes your notes only when you approve, and every change can be undone. Keep your own backup anyway, and read
> [the version policy](docs/operations.md#versions) before upgrading.

Keeps an [Obsidian](https://obsidian.md) vault tidy without ever changing it behind your back. Small, durable [Temporal](https://temporal.io)
workflows look through your notes and **propose** changes: missing frontmatter, duplicate or missing tags, loose notes that belong in a folder,
related-note links. You review each proposal and approve it; every apply is snapshotted first and can be undone. [Claude](https://www.anthropic.com)
and Slack are optional extras, not requirements.

- **You decide.** Nothing is written until you approve (or explicitly opt in to auto-approve a specific mechanical action).
- **Private stays private.** Folders you list never reach the Anthropic API, Slack, or a proposal. By default nothing leaves your machine at all.
- **Reversible.** A git snapshot (outside your vault) before and after every batch; `gardener undo` reverses one.
- **Boring to run.** Plain Temporal workflows and a SQLite index; a worker you can leave running, or schedule.

## Try it in two minutes (touches nothing of yours)

    git clone https://github.com/agileresearchservices/obsidian-gardener && cd obsidian-gardener && pipx install .      # Python 3.11 to 3.13, plus the Temporal CLI: brew install temporal
    gardener demo

The demo builds a sample vault in a temp folder, proposes changes, approves some, shows the before and after, and shows how to undo.

## Use it on your vault

    gardener init --vault ~/Vault --private "Taxes" --private "Medical"      # writes ~/.gardener/config.json; your notes are not touched
    gardener up                 # terminal 1: Temporal and the worker
    gardener run tags           # terminal 2: plan (also: frontmatter, reorg, links)
    gardener approve list       # review what it proposes
    gardener approve yes --group <text>   # approve a group from the list (or ids, 'prefix*'); `no` rejects
    gardener status             # is it running? what is waiting?
    gardener undo --list        # changed your mind? reverse a batch

`gardener doctor` checks what is installed, in plain words. Nothing here needs Slack, Ollama or an API key.

## Your first week
Run `tags` and `frontmatter` first; they need nothing else. Expect a handful of proposals, not hundreds: it only proposes what the vault itself already
suggests (tags you already use, folders your links point to). Approve what looks right, reject what does not; a rejected proposal is never made again.
An approval is applied right away (after a short pause, so several clicks go together); the rest stay waiting.
`gardener status` shows what is running and waiting; `gardener approve log` and `gardener approve why <note>` show what was done automatically and why;
`gardener undo --list` reverses a batch. Leave `auto_approve` off until you trust it.

## What it does

| Job | Proposes | Needs |
|---|---|---|
| `frontmatter` | missing required keys (you set the defaults), tag clean-up | nothing |
| `tags` | tags for notes that have few, merges of near-duplicate tags | nothing |
| `reorg` | moving loose notes (vault root, `inbox/`) into the right folder | a `Folder Rules.md` note |
| `links` | a `## Related` section linking notes that belong together | optional Claude judging |
| `propagate` | dated addenda to older notes when a newer note changes their facts | an Anthropic API key |

Every proposal carries its reason (`gardener approve list --full`); once decided, `gardener approve why <note>` shows the evidence.

## Optional extras
- **Slack approvals:** one digest message with bulk Approve/Reject buttons, only you can click. See [docs/reference.md](docs/reference.md#slack-approvals).
- **Claude:** judges link candidates and writes propagation addenda. Titles, tags and short excerpts of non-private notes go to the Anthropic API;
  see [SECURITY.md](SECURITY.md).
- **Semantic search:** run [Ollama](https://ollama.com) (`ollama pull nomic-embed-text`) and similar-note evidence turns on. Without it, search is keyword-only.
- **Automation:** `auto_approve` for mechanical actions (renames, tags, frontmatter), with confidence floors, per-run caps, a dry-run mode,
  an audit log (`gardener approve log`) and `gardener undo`. Off by default.
- **Unattended:** `gardener schedule install` creates paused schedules; `gardener service install` keeps Temporal and the worker running across reboots (macOS launchd).

## More
[docs/reference.md](docs/reference.md) (every setting and command) · [docs/architecture.md](docs/architecture.md) (how it works) ·
[docs/operations.md](docs/operations.md) (upgrade, rollback, releases) · [docs/roadmap.md](docs/roadmap.md) · [CHANGELOG.md](CHANGELOG.md) · [AGENTS.md](AGENTS.md) (for coding agents) ·
[SECURITY.md](SECURITY.md) (what leaves your machine) · [CONTRIBUTING.md](CONTRIBUTING.md) · MIT licensed.
