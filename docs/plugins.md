# Plugins

Optional features that bring things into your vault. Without one installed, Gardener is unchanged.

## Adding and removing
Run `gardener setup`: the first run offers the plugins, and on later runs choose **Plugins**. Ticking one installs it and signs you in;
unticking it asks first, then signs out, removes its service and uninstalls it.

| Plugin | What it does |
|---|---|
| `ui` | a read-only web page to search your notes and watch the jobs, at http://127.0.0.1:8765 |
| `wispr` | imports your Wispr Flow meetings as notes |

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

## Writing a plugin
A package declares one `gardener.plugins.Plugin` under the entry-point group `gardener.plugins` (see `plugins/wispr/`), and set-up's
catalogue lists it. A background service goes in `services` (see `plugins/ui/`). To import notes, give it a `sources` entry that follows
`gardener/importing.py`: it lists and fetches; Gardener does all the writing.
