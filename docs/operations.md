# Operating Gardener: upgrades, rollback, versions and releases

## Versions
Gardener is **experimental and pre-1.0**. A patch release (0.x.**y**) is fixes, security updates and packaging. A minor release (0.**x**.0) is new
features or breaking changes, with the breaking changes and what to do about them spelled out in [CHANGELOG.md](../CHANGELOG.md). Version numbers say
nothing about whether workflows already running under an older version can continue under a newer one; read "Upgrading" below.

`gardener --version` prints what is installed.

## Upgrading
    gardener upgrade            # --check: only say whether there is a newer version

It pauses the jobs, waits for a running one to finish, installs the newest release, restarts the services and turns the same
jobs back on. It works for a pipx install (what `install.sh` makes). `gardener doctor` also says when there is a newer release.
Both find it by reading the repository's version tags with `git ls-remote`; nothing about you or your vault is sent. Set
`GARDENER_NO_UPDATE_CHECK=1` to stop `doctor` looking. To hear about releases by email, watch the repository on GitHub
(Watch → Custom → Releases).

### By hand
For any other install, a particular version, or a version without `gardener upgrade` (0.1.x). A Temporal workflow that
is part-way through is continued by whatever code the worker is running now, so upgrade when nothing is running.

1. `gardener status`, and note which schedules are on. Pause them: `gardener schedule disable <those names>`.
2. Wait until no workflow is running: `temporal workflow list --address localhost:7234 --query 'ExecutionStatus="Running"'`
3. Update and reinstall: in your clone, `git pull --ff-only` (or check out the release tag), then `pipx install --force .`. If you
   installed with the `curl` line: `pipx install --force git+https://github.com/agileresearchservices/obsidian-gardener@vX.Y.Z`.
4. `gardener setup` and press Enter. It reinstalls missing plugins, brings older ones up to date and restarts the services.
5. `gardener schedule enable <the names you paused>`, then check `gardener doctor` and `gardener status`.

For a development install, `pip install -e .` whenever `pyproject.toml` changed. To move to another vault: `gardener uninstall`
(keep the backup), then `gardener setup`.

**macOS:** if your vault is in Documents, Desktop or iCloud Drive, macOS may block the background services, so jobs find no notes. If that
happens, allow the Python that Gardener runs on under System Settings → Privacy & Security → Full Disk Access.

Every finished run adds one line there, such as `tags: 42 notes checked, 0 applied, 0 skipped`, so a job with nothing to do can be told from
one that did not run.

**For contributors:** a change that alters the commands an already running workflow would issue must be guarded with `workflow.patched`, or it will
fail to replay. New `Proposal` fields need defaults.

## Rolling back
- **A change made to your vault:** `gardener undo --list`, then `gardener undo <sha>` to see it and `gardener undo <sha> --apply` to reverse it.
  What you reverse is not proposed again (`gardener history release` forgets that).
- **The code:** follow "Upgrading" with the previous release tag. Roll back only while nothing is running (`temporal workflow list`).

## Where things live
`~/.gardener/` (or `GARDENER_HOME`): `config.json`, `state.db` (what was done, skipped and undone), the search index, `snapshots.git`,
`temporal.db`, and `logs/` for services. `~/.config/gardener/installed` lists what Gardener itself installed. Your vault is wherever
`config.json` points; Gardener's own data is never stored inside it.

## Uninstalling
`gardener uninstall` lists what it found, asks you to confirm, then asks:
- **Keep a backup** of your data in `~/gardener-backups` (default yes; otherwise you must type `delete`). Saved secrets are deleted, not
  backed up.
- **Move imported meeting notes** out of your vault (default no). Nothing else in your vault is touched.
- **Remove each thing Gardener installed**, such as the Temporal CLI, Ollama or the search model (default keep). What you had before is
  left alone, and so are pipx, Python, git, your Claude sign-in and API keys: it prints the command for those.
- **Remove the program** (default yes).

It ends by printing how to restore from the backup.

To move Gardener to another vault, uninstall (keeping the backup), then run `gardener setup`: history and undo snapshots belong to one vault.

## The web page
The optional `ui` plugin (add it in `gardener setup`). Its service (`logs/ui.log`) serves http://127.0.0.1:8765. It can also be started
by hand with the `ui` command, where `--port` picks another port. It listens on 127.0.0.1 only, refuses requests addressed to any other host name (so a web page cannot reach it
through DNS rebinding), accepts only GET except for the Chat API (which needs a token and the page's own Origin, and changes a note only after you approve its diff), and opens the index and `state.db` read-only. It does not log requests, so search terms and chats are not
written to its log (a chat's transcript is a file in `~/.gardener/chat/`). It shows every note, so do not expose the port (an SSH tunnel or a reverse proxy) without adding sign-in.

## Releasing (maintainers)
1. In a PR: if the Temporal CLI has a newer release, update its version and both checksums at the top of `install.sh` (from that release's
   `checksums.txt`). Set `version` in `pyproject.toml`, make the same tag the default `GARDENER_REF` in `install.sh`, and add the `## [X.Y.Z] - date` section to `CHANGELOG.md`. Check them with `python scripts/release_check.py vX.Y.Z`; the tag run checks them again.
2. After it merges: `git tag vX.Y.Z <merge commit on main> && git push origin vX.Y.Z`.
3. The `release` workflow builds the sdist and wheel and **drafts** a GitHub release. Read it, then publish it.

Nothing is published to PyPI.
