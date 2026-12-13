# Plugins

Optional features that bring things into your vault. Without one installed, Gardener is unchanged.

## Using the Wispr Flow plugin

    pipx inject obsidian-gardener ./plugins/wispr    # 1. install (in a venv: pip install ./plugins/wispr)
    gardener wispr login                             # 2. sign in: turns it on and schedules it

There is no config file to edit and nothing to restart. From then on new meetings arrive every 30 minutes (the first run takes
the last 7 days). To bring in older ones:

    gardener import wispr --since 2026-11-01 --preview     # what would come in
    gardener import wispr --since 2026-11-01

`gardener wispr logout` signs out and turns it off; imported notes stay. `gardener doctor` shows whether the sign-in is good.

## What happens to an imported meeting
- One note per meeting: summary, then transcript. Only your own meetings, and only once Wispr marks them final.
- Claude picks one of your folders and some of your tags from the title, date, attendees and summary. It only proposes: a choice
  that is not on the list, or that it is unsure of, lands the note in `Meetings/` (change with `"import_folder"` in `config.json`).
  A line per folder in `Folder Rules.md` helps it choose; the note is not required.
- The text is made inert first (no embeds, HTML, code or live links), written once, snapshotted, and reversible with `gardener undo`.
  A note you delete or move is not imported again.
- `frontmatter`, `tags` and `links` then run, unless you paused their schedules. `propagate` picks new notes up on its own
  schedule. A bulk `gardener import` is history, so `propagate` ignores those notes.
- Nothing is fetched while `"automation"` is `"off"`.

## Writing a plugin
A package declares one `gardener.plugins.Plugin` under the entry-point group `gardener.plugins` (see `plugins/wispr/`). To import
notes, give it a `sources` entry that follows `gardener/importing.py`: it lists and fetches; Gardener does all the writing.
