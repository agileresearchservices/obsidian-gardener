"""`gardener upgrade` and doctor's version line. Nothing is installed and GitHub is never asked: git, pipx and the new
`gardener` processes are faked. Pausing and waiting are tried against a throwaway Temporal dev server."""
import subprocess, sys
from types import SimpleNamespace

import pytest

from gardener import cli, preflight, schedule, upgrade, wizard
from tests.test_wizard_temporal import needs_temporal, server, until  # noqa: F401 - `server` is a fixture


def test_the_newest_release_is_the_highest_version_tag(monkeypatch):
    out = "".join(f"abc\trefs/tags/{t}\n" for t in ("v0.1.0", "v0.10.0", "v0.9.1", "v1.0.0-rc1", "vnext"))
    monkeypatch.setattr(subprocess, "run", lambda cmd, **kw: SimpleNamespace(returncode=0, stdout=out))
    assert upgrade.latest_release() == (0, 10, 0)
    monkeypatch.setattr(subprocess, "run", lambda cmd, **kw: SimpleNamespace(returncode=128, stdout=""))
    assert upgrade.latest_release() is None


@pytest.fixture
def machine(monkeypatch):
    """A set-up pipx install of 0.1.0 with 0.2.0 released, `tags` paused by its user and every other job on."""
    m = SimpleNamespace(did=[], installs=True, busy=0, states={n: n == "gardener-tags" for n in schedule.PLANS})

    class Handle:
        def __init__(self, name): self.name = name

        async def pause(self, note=""):
            m.did.append(f"pause {self.name}")

    class Client:
        get_schedule_handle = staticmethod(Handle)

        async def count_workflows(self, query):
            return SimpleNamespace(count=m.busy)

    async def jobs():
        return Client(), dict(m.states)
    monkeypatch.setattr(upgrade, "_jobs", jobs)
    monkeypatch.setattr(upgrade, "_stop_writers", lambda: m.did.append("stop writers"))
    monkeypatch.setattr(upgrade, "_install", lambda v: m.did.append(f"install {v}") or m.installs)
    monkeypatch.setattr(upgrade, "_gardener", lambda *a: m.did.append(" ".join(a)) or True)
    monkeypatch.setattr(upgrade, "latest_release", lambda timeout=10: (0, 2, 0))
    monkeypatch.setattr(upgrade, "JOB_WAIT_SECONDS", 0)
    monkeypatch.setattr(cli, "version", lambda: "0.1.0")
    monkeypatch.setattr(wizard, "_installer", lambda: "pipx")
    monkeypatch.setattr(wizard, "_config", lambda: {"vault": "/a/vault"})
    monkeypatch.setattr(wizard, "_temporal_up", lambda: True)
    return m


ON = sorted(n for n in schedule.PLANS if n != "gardener-tags")


def enabled(did: list[str]) -> list[str]:
    return sorted(next(d for d in did if d.startswith("schedule enable")).split()[2:])


def test_upgrade_pauses_installs_restarts_and_turns_the_same_jobs_back_on(machine, capsys):
    assert upgrade.main(["--yes"]) == 0
    did = machine.did
    assert sorted(did[:len(ON)]) == [f"pause {n}" for n in ON]
    assert did[len(ON):len(ON) + 3] == ["stop writers", "install 0.2.0", "setup --repair"]
    assert enabled(did) == ON and did[-1] == "doctor"
    assert "Upgraded to 0.2.0" in capsys.readouterr().out


@pytest.mark.parametrize("why", ["a job is still running", "did not install"])
def test_an_upgrade_that_cannot_be_done_puts_everything_back(machine, why, capsys):
    machine.busy, machine.installs = (1, True) if why == "a job is still running" else (0, False)
    assert upgrade.main(["--yes"]) == 1
    assert why in capsys.readouterr().err
    assert ("install 0.2.0" in machine.did) == (not machine.busy)
    assert "setup --repair" in machine.did and enabled(machine.did) == ON and "doctor" not in machine.did


def test_nothing_is_upgraded_while_temporal_is_down(machine, monkeypatch, capsys):
    monkeypatch.setattr(wizard, "_temporal_up", lambda: False)
    assert upgrade.main(["--yes"]) == 1
    assert machine.did == [] and "not running" in capsys.readouterr().err


def test_a_gardener_never_set_up_is_only_installed(machine, monkeypatch):
    monkeypatch.setattr(wizard, "_config", lambda: {})
    assert upgrade.main(["--yes"]) == 0 and machine.did == ["install 0.2.0"]


def test_check_only_and_the_newest_release_change_nothing(machine, monkeypatch, capsys):
    assert upgrade.main(["--check"]) == 0
    assert "0.2.0 is available; you have 0.1.0" in capsys.readouterr().out
    monkeypatch.setattr(cli, "version", lambda: "0.2.0")
    assert upgrade.main([]) == 0
    assert "is the newest release" in capsys.readouterr().out and machine.did == []


def test_upgrade_needs_pipx_an_answer_and_a_network(machine, monkeypatch):
    monkeypatch.setattr(sys.stdin, "isatty", lambda: False, raising=False)
    assert upgrade.main([]) == 2
    monkeypatch.setattr(wizard, "_installer", lambda: "pip")
    assert upgrade.main(["--yes"]) == 1
    monkeypatch.setattr(upgrade, "latest_release", lambda timeout=10: None)
    assert upgrade.main(["--check"]) == 1 and machine.did == []


def test_doctor_says_when_there_is_a_newer_release(monkeypatch):
    monkeypatch.setattr(cli, "version", lambda: "0.1.0")
    monkeypatch.setattr(upgrade, "latest_release", lambda timeout=10: (0, 2, 0))
    assert preflight.check_update() == []                # GARDENER_NO_UPDATE_CHECK, as conftest sets it
    monkeypatch.delenv("GARDENER_NO_UPDATE_CHECK")
    [c] = preflight.check_update()
    assert c.level == preflight.WARN and "gardener upgrade" in c.detail
    for newest in ((0, 1, 0), None):                     # up to date, or offline: neither is a problem
        monkeypatch.setattr(upgrade, "latest_release", lambda timeout=10, newest=newest: newest)
        assert [c.level for c in preflight.check_update()] == [preflight.OK]


@needs_temporal
async def test_pausing_on_a_real_server_waits_for_running_jobs(server, tmp_path, monkeypatch):  # noqa: F811
    monkeypatch.setattr(schedule, "claude_works", lambda: False)

    async def client():
        return server
    monkeypatch.setattr(schedule, "_client", client)
    await schedule.install(str(tmp_path), str(tmp_path))
    before = await schedule.schedule_states(server)

    async def jobs():
        return server, await schedule.schedule_states(server)
    monkeypatch.setattr(upgrade, "_jobs", jobs)

    async def listed():
        return set(await schedule.schedule_states(server)) == {*schedule.PLANS, schedule.BRIEFING}
    await until(listed)
    monkeypatch.setattr(upgrade, "JOB_WAIT_SECONDS", 0)
    paused: list[str] = []
    await upgrade._pause(paused)
    assert set(paused) == {n for n, off in before.items() if not off}
    assert all((await schedule.schedule_states(server)).values())

    await server.start_workflow("SomeWorkflow", id="busy", task_queue="nobody-polls-this")   # stays running

    async def running():
        return (await server.count_workflows(upgrade.BUSY)).count == 1
    await until(running)
    with pytest.raises(upgrade.Stop, match="still running"):
        await upgrade._pause([])
