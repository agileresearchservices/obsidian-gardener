# Plugins

Optional features that bring things into your vault. Without one installed, Gardener is unchanged.

## Using the Wispr Flow plugin

    pipx inject obsidian-gardener ./plugins/wispr    # 1. install (in a venv: pip install ./plugins/wispr)
    gardener wispr login                             # 2. sign in: turns it on and schedules it

Without a clone of this repository (the `curl` install), step 1 is
`pipx inject obsidian-gardener "git+https://github.com/agileresearchservices/obsidian-gardener@main#subdirectory=plugins/wispr"`.

There is no config file to edit and nothing to restart. Signing in imports **all** your meetings straight away, and from then
on new ones arrive every 30 minutes. Each meeting's title, date, attendees and summary go to the Anthropic API to be filed, so
list private folders first and do not sign in if a meeting must not be sent: there is no per-meeting exclude.

    gardener import wispr --preview     # what has not been imported yet
    gardener import wispr               # import it now (--since 2026-11-01 for only newer ones)

`gardener wispr logout` signs out and turns it off; imported notes stay. Do that before uninstalling the plugin.
`gardener doctor` checks that a sign-in is saved and still renewable; a sign-in Wispr has revoked shows up in `gardener status`
after the next run.

Upgrading Gardener does not upgrade the plugin: repeat step 1 with `pipx inject --force`.

If you use `"actions"` in `config.json`, add `"create_note"` to it.

## Taking an import back
`gardener undo` only removes notes nothing has changed since. The `tags`, `links` and `frontmatter` runs that follow an import
edit the new notes, so undo those later batches first (`gardener undo --list`). An undone or deleted meeting is not imported
again; to allow it, `gardener history release create:wispr:<wispr_id>` and run `gardener import wispr`.

## What happens to an imported meeting
- One note per meeting: summary, then transcript. Only your own meetings, and only once Wispr marks them final.
- Claude picks one of your folders and some of your tags from the title, date, attendees and summary. It only proposes: a choice
  that is not on the list, or that it is unsure of, lands the note in `Meetings/` (change with `"import_folder"` in `config.json`).
  A line per folder in `Folder Rules.md` helps it choose; the note is not required.
- The text is made inert first (no embeds, HTML, code or live links), written once, snapshotted, and reversible with `gardener undo`.
  A note you delete or move is not imported again.
- `frontmatter`, `tags` and `links` then run, unless you paused their schedules. `propagate` picks new notes up on its own
  schedule. The first import and `gardener import` are history, so `propagate` ignores those notes.
- Nothing is fetched while `"automation"` is `"off"`.

## Writing a plugin
A package declares one `gardener.plugins.Plugin` under the entry-point group `gardener.plugins` (see `plugins/wispr/`). To import
notes, give it a `sources` entry that follows `gardener/importing.py`: it lists and fetches; Gardener does all the writing.
