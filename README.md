# Obsidian Gardener

[![License: MIT](https://img.shields.io/badge/license-MIT-blue.svg)](LICENSE)
![Python 3.11 or newer](https://img.shields.io/badge/python-3.11%2B-blue)

> **Experimental, pre-1.0.** It changes your notes by itself, without asking. Every change can be undone. Keep your own backup anyway, and read
> [the version policy](docs/operations.md#versions) before upgrading.

Keeps an [Obsidian](https://obsidian.md) vault tidy on its own. Small, durable [Temporal](https://temporal.io) workflows look through your notes
for missing frontmatter, duplicate or missing tags, loose notes that belong in a folder and related notes worth linking. What passes a strict rule is
applied; the rest is left alone and logged. Nothing to review and nothing to click. [Claude](https://www.anthropic.com) is on by default and can be turned off.

- **Self-sustaining.** Schedules run the jobs; a rule in code, not you and not a model, decides what is applied.
- **Claude is on unless you say no.** Search and indexing stay on your computer. With Claude on, **any note can be sent to the Anthropic API**; turn it off in `gardener setup`.
- **Reversible.** A git snapshot (outside your vault) before and after every batch; `gardener undo` reverses one, and it is never redone. Each change is made only once, so reverting by hand sticks too.
- **Boring to run.** Plain Temporal workflows and a SQLite index; a worker you can leave running, or schedule.

## Install
macOS or Linux, with an Obsidian vault on this computer:

    curl -fsSL https://raw.githubusercontent.com/agileresearchservices/obsidian-gardener/main/install.sh | sh

(This line works once the repository is public; until then, run `sh install.sh` in a clone.) It installs what is missing, then starts
the guided set-up. It never runs `sudo`. Missing tools come from [Homebrew](https://brew.sh) if you have it; on Linux without it, the
script downloads the Temporal CLI into `~/.local/bin` and tells you how to get the rest. What you already have is reused.

To read it first:

    git clone https://github.com/agileresearchservices/obsidian-gardener && cd obsidian-gardener
    less install.sh
    sh install.sh --dry-run        # shows what it would run; changes nothing
    sh install.sh

Gardener needs [Ollama](https://ollama.com) with the `nomic-embed-text` model (about 300 MB), which runs on your computer and powers
search. Set-up gets it for you where it can. Everything else is optional.

## Set up
    gardener setup                           # guided: asks a few questions, then everything runs

It asks for your vault (picked from Obsidian's list), then about Claude, the three add-ons and running in the background. Pressing
Enter says yes; answer `n` to leave something out. When it finishes, search is ready and the jobs you allowed are running.

Run it again any time to add or remove add-ons, turn Claude on or off, or change jobs. On a later run, Enter changes nothing.

On Linux, setup installs the same services as systemd user units (`~/.config/systemd/user/gardener-*.service`); run `loginctl enable-linger $USER` once so they keep running when you log out and start at boot. Without systemd, run `gardener up` under your own service manager, then run setup again to schedule the jobs. Desktop notifications use `notify-send` when it is installed. Ollama is installed and started by its own Linux installer, not by Gardener.

**macOS:** if your vault is in Documents, Desktop or iCloud Drive, macOS may block the background services, so jobs find no notes.
If that happens, allow the Python that Gardener runs on under System Settings → Privacy & Security → Full Disk Access.

## Everyday use
    gardener status                          # is it running, and what happened?
    gardener doctor                          # what is installed, in plain words

Set-up starts everything for you. `gardener init --vault ~/Vault` only writes the config; after it, use set-up, or by hand:

    gardener up                              # terminal 1: Temporal and the worker
    gardener run frontmatter --preview       # terminal 2: what would it do? (also: tags, reorg)
    gardener run frontmatter                 # do it: what passes the rules is applied, with a snapshot
    gardener schedule install                # from here on it runs itself
    gardener history log                     # what changed
    gardener undo --list                     # not what you wanted? reverse a batch; it is not proposed again

The Temporal UI (jobs and schedules) is at http://localhost:8234. Gardener runs its own Temporal server on ports 7234 and 8234, so it
never uses one you already have.

## Try it on a sample vault (touches nothing of yours)
    gardener demo --offline

It builds a sample vault in a temp folder, runs jobs on it, shows each change, undoes some and ends with a pass/fail list. With Claude
turned on, `gardener demo` runs all five jobs and sends excerpts of the made-up notes to the Anthropic API.

## What it does

| Job | Changes | Applied when | Needs |
|---|---|---|---|
| `frontmatter` | missing required keys (you set the defaults), tag clean-up | always | nothing |
| `tags` | tags for notes that have few, merges of near-duplicate tags | strong agreement between signals | nothing |
| `reorg` | loose notes (vault root, `inbox/`) moved into the right folder | two kinds of evidence agree | a `Folder Rules.md` note |
| `links` | a `## Related` section linking notes that belong together | Claude kept the link and search scores it high | Claude |
| `propagate` | dated addenda in older notes when a newer note changes their facts | the related note scores high enough | Claude |

The rule and its thresholds are in [docs/reference.md](docs/reference.md#what-gets-applied). `gardener history why <note>` shows the evidence behind
anything done or skipped.

**Read this before enabling `propagate`:** it writes sentences composed by a model into your notes, and nobody reads them first. They are
sanitised, dated, marked as updates and undoable; they can still be wrong. Leave `add_addendum` out of `actions` in `config.json` if you would
rather not.

## Optional extras
Choose these in `gardener setup`, now or later.

- **Claude:** finds links, carries updates between notes and files imported meetings. You sign in through your browser or paste an
  API key, and it is billed to your Claude Console account. **With it on, any note can be sent to the Anthropic API.** There is no way
  to mark a folder private; the only control is turning Claude on or off. See [SECURITY.md](SECURITY.md).
- **Web page** (plugin `ui`): one page at http://127.0.0.1:8765 to chat with Claude about your notes (it proposes changes, you approve their exact diff), search them, and watch the jobs.
- **Meetings from Wispr Flow** (plugin `wispr`): see [docs/plugins.md](docs/plugins.md).
- **Search for Claude agents** (plugin `mcp`): `claude mcp add gardener -- gardener mcp` lets Claude Code, Claude Desktop and other MCP clients
  search and read your notes. Read-only; what an agent reads goes to Claude. See [docs/plugins.md](docs/plugins.md).

## Upgrade
    gardener upgrade

It pauses the jobs, installs the newest release and turns them back on. `gardener doctor` says when there is one.

## Uninstall
    gardener uninstall

It shows what it found and asks before doing anything. It can keep a backup of your settings, history and undo snapshots, and offers
to remove only what Gardener itself installed. Your vault is never deleted. [Details](docs/operations.md#uninstalling).

## More
[docs/reference.md](docs/reference.md) (every setting and command) · [docs/architecture.md](docs/architecture.md) (how it works) ·
[docs/operations.md](docs/operations.md) (upgrade, rollback, releases) · [CHANGELOG.md](CHANGELOG.md) · [AGENTS.md](AGENTS.md) (for coding agents) ·
[SECURITY.md](SECURITY.md) (what leaves your machine) · [CONTRIBUTING.md](CONTRIBUTING.md) · MIT licensed.
