# Operating Gardener: upgrades, rollback, versions and releases

## Versions
Gardener is **experimental and pre-1.0**. A patch release (0.x.**y**) is fixes, security updates and packaging. A minor release (0.**x**.0) is new
features or breaking changes, with the breaking changes and what to do about them spelled out in [CHANGELOG.md](../CHANGELOG.md). Version numbers say
nothing about whether workflows already running under an older version can continue under a newer one; read "Upgrading" below.

`gardener --version` prints what is installed.

## Upgrading
A Temporal workflow that is part-way through is continued by whatever code the worker is running now. Approval workflows (ids ending `-approve`) can
stay open for days while they wait for you, so upgrade like this:

1. See what is on: `gardener status`, and note which schedules are enabled.
2. Pause them: `gardener schedule disable <those names>`.
3. Wait until no planning or apply workflow is running. Approvals that are only waiting for you may stay:
   `temporal workflow list --query 'ExecutionStatus="Running"'`
4. Update the code (`git pull --ff-only` or check out the release tag), then reinstall: `pipx install --force .`, or for a development
   install `pip install -e .` whenever `pyproject.toml` changed. Do not upgrade unrelated packages in the same environment.
5. Restart the worker (and the Slack bot if you use it). macOS services: `launchctl kickstart -k gui/$(id -u)/com.gardener.worker` (and
   `.../com.gardener.slack-bot`). Otherwise stop `gardener up` and start it again.
6. Re-enable the schedules you paused: `gardener schedule enable <names>`.
7. Check: `gardener doctor`, `gardener status`, and the newest lines of `~/.gardener/logs/worker.log` (services) or the `gardener up` terminal.

**For contributors:** a change that alters the commands an already running workflow would issue must be guarded with `workflow.patched`, or it will
fail to replay. This matters most for `ApprovalWorkflow`, which is the one likely to be open during an upgrade. New `Proposal` fields need defaults.

## Rolling back
- **A change made to your vault:** `gardener undo --list`, then `gardener undo <sha>` to see it and `gardener undo <sha> --apply` to reverse it.
- **The code:** follow "Upgrading" with the previous release tag. If approvals were created by the newer version, decide or reject them first. Roll back only while no apply is running
  (`temporal workflow list`): an older version cannot replay one the newer version started.

## Where things live
`~/.gardener/` (or `GARDENER_HOME`): `config.json`, `state.db` (your decisions), the search index, `snapshots.git`, and `logs/` for services.
Your vault is wherever `config.json` points; Gardener's own data is never stored inside it.

## Releasing (maintainers)
1. In a PR: set `version` in `pyproject.toml` and add the `## [X.Y.Z] - date` section to `CHANGELOG.md`. CI checks both.
2. After it merges: `git tag vX.Y.Z <merge commit on main> && git push origin vX.Y.Z`.
3. The `release` workflow builds the sdist and wheel and **drafts** a GitHub release. Read it, then publish it.

Nothing is published to PyPI.
