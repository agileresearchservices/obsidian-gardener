"""`gardener upgrade`: move a pipx install to the newest release, without cutting a job off half-way.

The newest release is the highest vX.Y.Z tag of the repository, read with `git ls-remote`: nothing about you or your vault
is sent. Only `gardener upgrade` and `gardener doctor` look; GARDENER_NO_UPDATE_CHECK=1 stops doctor looking."""
from __future__ import annotations
import argparse, asyncio, os, re, subprocess, sys, time

from . import paths

REPO = "https://github.com/agileresearchservices/obsidian-gardener"
TAG = re.compile(r"refs/tags/v(\d+)\.(\d+)\.(\d+)$", re.M)
JOB_WAIT_SECONDS = 600
BUSY = 'ExecutionStatus="Running"'


class Stop(Exception):
    pass


def latest_release(timeout: int = 10) -> tuple[int, int, int] | None:
    """The newest released version, or None when it cannot be read (offline, say). Never asks for a password."""
    env = {**os.environ, "GIT_TERMINAL_PROMPT": "0", "GCM_INTERACTIVE": "never"}
    try:
        done = subprocess.run(["git", "ls-remote", "--tags", "--refs", REPO, "v*"], capture_output=True, text=True,
                              timeout=timeout, env=env)
    except (OSError, subprocess.TimeoutExpired):
        return None
    found = [tuple(map(int, m)) for m in TAG.findall(done.stdout)] if done.returncode == 0 else []
    return max(found, default=None)


def number(version: str) -> tuple[int, ...]:
    m = re.match(r"(\d+)\.(\d+)\.(\d+)", version)
    return tuple(map(int, m.groups())) if m else (0, 0, 0)


def text(version: tuple[int, ...]) -> str:
    return ".".join(map(str, version))


async def _jobs():
    """(a client of Gardener's Temporal server, {schedule: paused})."""
    from temporalio.client import Client
    from . import schedule
    client = await asyncio.wait_for(Client.connect(paths.temporal_address()), 5)
    return client, await schedule.schedule_states(client)


async def _pause(paused: list[str]) -> None:
    """Pause every job that is on, adding each to `paused` as it goes, so that a failure still turns it back on; then wait until
    nothing is running: a workflow part-way through would be continued by the new code."""
    client, states = await _jobs()
    for name, off in states.items():
        if not off:
            await client.get_schedule_handle(name).pause(note="paused by gardener upgrade")
            paused.append(name)
    deadline, said = time.monotonic() + JOB_WAIT_SECONDS, False
    while (await client.count_workflows(BUSY)).count:
        if time.monotonic() >= deadline:
            raise Stop("a job is still running, so nothing was upgraded. Try again when it has finished "
                       f"({paths.TEMPORAL_UI} shows it).")
        if not said:
            print("  waiting for the running job to finish...", flush=True)
            said = True
        await asyncio.sleep(5)


def _gardener(*args: str) -> bool:
    """Run a gardener command in a new process: after the install, that is the new version."""
    # -P: never a `gardener` folder in the current directory in place of the installed one
    return subprocess.run([sys.executable, "-P", "-m", "gardener.cli", *args]).returncode == 0


def _install(version: str) -> bool:
    return subprocess.run(["pipx", "install", "--force", f"git+{REPO}@v{version}"]).returncode == 0


def _stop_writers() -> None:
    """Stop the services that change the vault, between two writes. `setup --repair` starts them again."""
    from . import service
    if not service.supported():
        return
    from .snapshot import vault_lock
    if writers := [s for s in service.managed() if s in service.WRITERS]:
        with vault_lock(str(paths.home() / "snapshots.git"),
                        lambda: print("  waiting for a change being written to the vault to finish", flush=True)):
            service.stop(writers)


def upgrade(version: str) -> int:
    """Pause, wait, install, restart, and turn the same jobs back on, whatever went wrong on the way."""
    from . import wizard
    wizard._own_server()
    set_up = bool(wizard._config().get("vault"))
    paused: list[str] = []
    installed = False
    try:
        if set_up:
            if not wizard._temporal_up():
                raise Stop("Gardener's Temporal server is not running, so it cannot tell whether a job is part-way through. "
                           "Start it (`gardener setup`, or `gardener up`), then run `gardener upgrade` again.")
            print("Pausing the jobs...", flush=True)
            try:
                asyncio.run(_pause(paused))
            except Stop:
                raise
            except Exception as e:  # noqa: BLE001 - said in words
                raise Stop(f"could not pause the jobs ({type(e).__name__}: {e}), so nothing was upgraded") from None
            _stop_writers()
        print(f"Installing {version}...", flush=True)
        installed = _install(version)
        if not installed:
            raise Stop("the new version did not install (see above). If `gardener` no longer runs: "
                       f"pipx install --force git+{REPO}@v{version}")
    except Stop as e:
        print(f"\n{e}", file=sys.stderr)
    finally:
        if set_up and wizard._temporal_up():
            if not _gardener("setup", "--repair"):
                print("Not everything restarted: run `gardener setup`.", file=sys.stderr)
            if paused and not _gardener("schedule", "enable", *paused):
                print(f"The jobs are still paused. Turn them on with: gardener schedule enable {' '.join(paused)}", file=sys.stderr)
    if not installed:
        return 1
    print(f"\nUpgraded to {version}.")
    if set_up:
        from . import service
        if not service.supported():
            print("Restart `gardener up` (or your service manager), so that the worker runs the new version.")
        _gardener("doctor")
    return 0


def main(argv: list[str]) -> int:
    ap = argparse.ArgumentParser(prog="gardener upgrade", description="Upgrade to the newest release. Jobs are paused while "
                                 "it happens and turned back on afterwards.")
    ap.add_argument("--check", action="store_true", help="only say whether there is a newer version")
    ap.add_argument("--yes", action="store_true", help="do not ask first")
    a = ap.parse_args(argv)
    from .cli import version
    from .wizard import _installer
    now, newest = version(), latest_release()
    if newest is None:
        print(f"could not look for a newer version: is this computer online? ({REPO}/releases)", file=sys.stderr)
        return 1
    if newest <= number(now):
        print(f"gardener {now} is the newest release")
        return 0
    new = text(newest)
    print(f"gardener {new} is available; you have {now}. What changed: {REPO}/blob/v{new}/CHANGELOG.md")
    if a.check:
        return 0
    if _installer() != "pipx":
        print(f"This Gardener was not installed with pipx, so upgrade it the way you installed it: {REPO}/blob/main/docs/operations.md#upgrading")
        return 1
    if not a.yes:
        if not sys.stdin.isatty():
            print("run `gardener upgrade` in a terminal, or add --yes", file=sys.stderr)
            return 2
        if input("Upgrade now? [Y/n] ").strip().lower() not in ("", "y", "yes"):
            print("nothing was changed")
            return 0
    return upgrade(new)
