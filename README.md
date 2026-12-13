# Obsidian Gardener

[![License: MIT](https://img.shields.io/badge/license-MIT-blue.svg)](LICENSE)
![Python 3.11 to 3.13](https://img.shields.io/badge/python-3.11%20to%203.13-blue)

> **Experimental, pre-1.0.** It changes your notes by itself, without asking. Every change can be undone. Keep your own backup anyway, and read
> [the version policy](docs/operations.md#versions) before upgrading.

Keeps an [Obsidian](https://obsidian.md) vault tidy on its own. Small, durable [Temporal](https://temporal.io) workflows look through your notes
for missing frontmatter, duplicate or missing tags, loose notes that belong in a folder and related notes worth linking. What passes a strict rule is
applied; the rest is left alone and logged. Nothing to review and nothing to click. [Claude](https://www.anthropic.com) is an optional extra.

- **Self-sustaining.** Schedules run the jobs; a rule in code, not you and not a model, decides what is applied.
- **Private stays private.** Folders you list are never sent to the Anthropic API or changed. Without an API key nothing leaves your machine.
- **Reversible.** A git snapshot (outside your vault) before and after every batch; `gardener undo` reverses one, and it is never redone. Each change is made only once, so reverting by hand sticks too.
- **Boring to run.** Plain Temporal workflows and a SQLite index; a worker you can leave running, or schedule.

## Before you start
macOS or Linux, with:
- [Python](https://www.python.org/downloads/) 3.11 to 3.13
- [pipx](https://pipx.pypa.io/stable/how-to/install-pipx.html) (`brew install pipx` or `sudo apt install pipx`, then `pipx ensurepath`)
- the [Temporal CLI](https://docs.temporal.io/cli/setup-cli) (`brew install temporal`; on Linux, download it from that page and put `temporal` on your `PATH`)
- git

## Try it in two minutes (touches nothing of yours)

    git clone https://github.com/agileresearchservices/obsidian-gardener && cd obsidian-gardener && pipx install .
    gardener demo

The demo builds a sample vault in a temp folder, runs three jobs, shows what was applied and skipped, undoes a batch and shows it stays undone.

## Use it on your vault

    gardener init --vault ~/Vault --private "Taxes" --private "Medical"      # writes ~/.gardener/config.json; your notes are not touched
    gardener up                              # terminal 1: Temporal and the worker
    gardener run frontmatter --preview       # terminal 2: what would it do? (also: tags, reorg)
    gardener run frontmatter                 # do it: what passes the rules is applied, with a snapshot
    gardener schedule install && gardener schedule enable gardener-frontmatter gardener-tags gardener-reorg     # keep doing it
    gardener history log                     # what changed
    gardener undo --list                     # not what you wanted? reverse a batch; it is not proposed again

`gardener doctor` checks what is installed, in plain words. Nothing here needs Ollama or an API key. With one you can
[add Claude](#add-claude-optional).

**Start with `--preview`.** It writes nothing and `gardener history log --all` shows what would be applied and skipped. To keep every job in that
mode, scheduled ones included, put `"automation": "off"` in `config.json`.

## Add Claude (optional)
Claude is needed for links (`gardener run links --llm`) and propagation (`gardener run propagate`). Sign in with `ant auth login`, or save an
[API key](https://platform.claude.com/settings/keys) in a file only you can read:

    (umask 077; cat > ~/.gardener/anthropic_api_key)      # after `gardener init`: paste the key, press Enter, then Ctrl-D
    gardener doctor --llm                                 # checks that it works

Background services do not see your shell's variables, so use one of these two for them. An `ANTHROPIC_API_KEY` that is set wins over the file.

## What it does

| Job | Changes | Applied when | Needs |
|---|---|---|---|
| `frontmatter` | missing required keys (you set the defaults), tag clean-up | always | nothing |
| `tags` | tags for notes that have few, merges of near-duplicate tags | strong agreement between signals | nothing |
| `reorg` | loose notes (vault root, `inbox/`) moved into the right folder | two kinds of evidence agree | a `Folder Rules.md` note |
| `links` | a `## Related` section linking notes that belong together | Claude kept the link and search scores it high | an Anthropic API key |
| `propagate` | dated addenda in older notes when a newer note changes their facts | the related note scores high enough | an Anthropic API key |

The rule and its thresholds are in [docs/reference.md](docs/reference.md#what-gets-applied). `gardener history why <note>` shows the evidence behind
anything done or skipped.

**Read this before enabling `propagate`:** it writes sentences composed by a model into your notes, and nobody reads them first. They are
sanitised, dated, marked as updates and undoable; they can still be wrong. Leave `add_addendum` out of `actions` in `config.json` if you would
rather not.

## Optional extras
- **Claude:** judges link candidates and writes propagation addenda. Titles, tags and short excerpts of non-private notes go to the Anthropic API;
  see [SECURITY.md](SECURITY.md).
- **Semantic search:** run [Ollama](https://ollama.com) (`ollama pull nomic-embed-text`) and similar-note evidence turns on. Without it, search is keyword-only.
- **Unattended:** `gardener service install` keeps Temporal and the worker running across reboots (macOS launchd).

## More
[docs/reference.md](docs/reference.md) (every setting and command) · [docs/architecture.md](docs/architecture.md) (how it works) ·
[docs/operations.md](docs/operations.md) (upgrade, rollback, releases) · [docs/roadmap.md](docs/roadmap.md) · [CHANGELOG.md](CHANGELOG.md) · [AGENTS.md](AGENTS.md) (for coding agents) ·
[SECURITY.md](SECURITY.md) (what leaves your machine) · [CONTRIBUTING.md](CONTRIBUTING.md) · MIT licensed.
