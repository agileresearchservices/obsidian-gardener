# Operating Gardener: upgrades, rollback, versions and releases

## Versions
Gardener is **experimental and pre-1.0**. A patch release (0.x.**y**) is fixes, security updates and packaging. A minor release (0.**x**.0) is new
features or breaking changes, with the breaking changes and what to do about them spelled out in [CHANGELOG.md](../CHANGELOG.md). Version numbers say
nothing about whether workflows already running under an older version can continue under a newer one; read "Upgrading" below.

`gardener --version` prints what is installed.

## Upgrading
A Temporal workflow that is part-way through is continued by whatever code the worker is running now, so upgrade when nothing is running:

1. See what is on: `gardener status`, and note which schedules are enabled.
2. Pause them: `gardener schedule disable <those names>`.
3. Wait until no workflow is running: `temporal workflow list --query 'ExecutionStatus="Running"'`
4. Stop the worker and watcher, so nothing runs while files change (macOS services: `gardener service uninstall --only worker --only watcher`;
   otherwise stop `gardener up`). Update the code (`git pull --ff-only` or check out the release tag), then reinstall: `pipx install --force .`; if you installed with the
   `curl` line, `pipx install --force git+https://github.com/agileresearchservices/obsidian-gardener@main` (nothing to pull). For a development
   install `pip install -e .` whenever `pyproject.toml` changed. Do not upgrade unrelated packages in the same environment.
   A plugin is upgraded separately: `pipx inject --force obsidian-gardener ./plugins/wispr` (see [plugins.md](plugins.md)).
5. Start them again. macOS services: `gardener service install --only worker`, and
   `gardener service install --only watcher --vault <vault>` if you use it. Otherwise `gardener up`.
6. `gardener schedule install --vault <vault>` if the changelog says schedules changed (existing ones stay as they are; new ones start enabled
   unless you add `--paused`). Then `gardener schedule enable <the names you paused>`.
7. Check: `gardener doctor`, `gardener status`, and the newest lines of `~/.gardener/logs/worker.log` (services) or the `gardener up` terminal.

Every finished run adds one line there, such as `tags: 42 notes checked, 0 applied, 0 skipped`, so a job with nothing to do can be told from
one that did not run.

**For contributors:** a change that alters the commands an already running workflow would issue must be guarded with `workflow.patched`, or it will
fail to replay. New `Proposal` fields need defaults.

## Rolling back
- **A change made to your vault:** `gardener undo --list`, then `gardener undo <sha>` to see it and `gardener undo <sha> --apply` to reverse it.
  What you reverse is not proposed again (`gardener history release` forgets that).
- **The code:** follow "Upgrading" with the previous release tag. Roll back only while nothing is running (`temporal workflow list`).

## Where things live
`~/.gardener/` (or `GARDENER_HOME`): `config.json`, `state.db` (what was done, skipped and undone), the search index, `snapshots.git`, and `logs/` for services.
Your vault is wherever `config.json` points; Gardener's own data is never stored inside it.

## The web page
`gardener ui` (or the `ui` service, `logs/ui.log`) serves http://127.0.0.1:8765; `--port` picks another. It listens on 127.0.0.1 only,
refuses requests addressed to any other host name (so a web page cannot reach it through DNS rebinding), accepts only GET, and opens the
index and `state.db` read-only. It does not log requests, so search terms are not written anywhere. It shows private notes, so do not
expose the port (an SSH tunnel or a reverse proxy) without adding sign-in.

## Releasing (maintainers)
1. In a PR: if the Temporal CLI has a newer release, update its version and both checksums at the top of `install.sh` (from that release's
   `checksums.txt`). Set `version` in `pyproject.toml` and add the `## [X.Y.Z] - date` section to `CHANGELOG.md`. Check them with `python scripts/release_check.py vX.Y.Z`; the tag run checks them again.
2. After it merges: `git tag vX.Y.Z <merge commit on main> && git push origin vX.Y.Z`.
3. The `release` workflow builds the sdist and wheel and **drafts** a GitHub release. Read it, then publish it.

Nothing is published to PyPI.
