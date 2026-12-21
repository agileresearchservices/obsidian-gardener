"""Guided setup and uninstall. Everything that would touch the machine is faked: launchctl, brew, pipx, Ollama, Claude and
Temporal. Plists, config.json, the record and the data folder are real files in a temporary home."""
import builtins, contextlib, json, plistlib, sqlite3
from pathlib import Path
from types import SimpleNamespace

import pytest

from gardener import paths, plugins, preflight, record, schedule, service, settings, wizard
from gardener.plugins import Plugin

ROOT = Path(__file__).resolve().parent.parent
OK, FAIL = preflight.OK, preflight.FAIL


class Launchd:
    """launchctl, as far as service.py uses it."""
    def __init__(self):
        self.loaded, self.calls = set(), []

    def __call__(self, verb, *a):
        name = (Path(a[-1]).stem if verb == "bootstrap" else a[-1].rsplit("/", 1)[-1]).removeprefix("com.gardener.")
        if verb == "print":
            return SimpleNamespace(returncode=0 if name in self.loaded else 113, stdout="state = running\n", stderr="")
        self.calls.append((verb, name))
        (self.loaded.add if verb == "bootstrap" else self.loaded.discard)(name)
        return SimpleNamespace(returncode=0, stdout="", stderr="")

    def changes(self):
        return [c for c in self.calls if c[0] in ("bootstrap", "bootout")]


@pytest.fixture
def machine(tmp_path, monkeypatch):
    """A made-up Mac: an empty home and a vault; Temporal, Ollama and Claude answer as each test says."""
    home, vault = tmp_path / ".gardener", tmp_path / "Vault"
    (vault / "Notes").mkdir(parents=True)
    (vault / ".obsidian").mkdir()
    m = SimpleNamespace(home=home, vault=vault, tmp=tmp_path, run=[], launchd=Launchd(), ports=set(), temporal=True,
                        states={}, sched=[], installed={}, wispr=OK, claude=FAIL, ollama=FAIL, app=None, exec=[])
    monkeypatch.setattr(paths, "HOME", str(home))
    monkeypatch.setattr(Path, "home", classmethod(lambda cls: tmp_path))
    monkeypatch.setattr(wizard.sys, "platform", "darwin")
    monkeypatch.setattr(wizard.sys.stdin, "isatty", lambda: True, raising=False)
    monkeypatch.setattr(wizard.time, "sleep", lambda s: None)
    monkeypatch.setattr(wizard.shutil, "which", lambda name: f"/bin/{name}")

    def run(cmd, quiet=False, env=None, doing=""):
        m.run.append(cmd if env is None else [*(f"{k}={v}" for k, v in env.items()), *cmd])
        if cmd[:2] == ["brew", "list"]:
            return False
        if cmd[:2] == ["pipx", "inject"]:
            m.installed[cmd[-1].split("/")[-1]] = True
        if cmd[:2] == ["pipx", "uninject"]:
            m.installed.pop(cmd[-1].removeprefix("gardener-"), None)
        return True
    monkeypatch.setattr(wizard, "_run", run)
    m.indexed, m.triggered = [], []
    monkeypatch.setattr(wizard, "_index", lambda vault: m.indexed.append(vault))

    async def trigger(names):
        m.triggered += names
    monkeypatch.setattr(schedule, "trigger", trigger)
    monkeypatch.setattr(wizard, "_listening", lambda port: port in m.ports)
    monkeypatch.setattr(wizard, "_wait", lambda port, seconds=30: True)
    monkeypatch.setattr(wizard, "_temporal_up", lambda: m.temporal)
    monkeypatch.setattr(wizard, "_ollama_app", lambda: m.app)
    monkeypatch.setattr(wizard, "_installer", lambda: "pipx")
    monkeypatch.setattr(wizard, "plugin_source", lambda name: f"src/{name}")
    monkeypatch.setattr(wizard, "_plugin_stale", lambda name: False)
    monkeypatch.setattr(wizard.os, "execvp", lambda *a: m.exec.append(a))
    monkeypatch.setattr(service, "_launchctl", m.launchd)
    monkeypatch.setattr(service, "_port_open", lambda port=0: False)
    monkeypatch.setattr(preflight, "check_anthropic", lambda model: preflight.Check("anthropic", m.claude, "fake"))
    monkeypatch.setattr(preflight, "check_ollama", lambda url, model: preflight.Check("ollama", m.ollama, "fake"))
    monkeypatch.setattr("gardener.cli.doctor", lambda argv: 0)

    ui = Plugin(name="ui", services={"ui": (["gardener_ui.web", "--no-open"], 8765)})
    wispr = Plugin(name="wispr", checks=lambda h: [preflight.Check("plugin:wispr", m.wispr, "fake")])
    monkeypatch.setattr(plugins, "installed", lambda: {n: SimpleNamespace(name=n, load=lambda p=p: p)
                                                       for n, p in (("ui", ui), ("wispr", wispr)) if n in m.installed})

    async def client():
        return None

    async def states(c):
        return dict(m.states)

    async def install(vault, home, rules_note="Folder Rules.md", paused=False):
        m.sched.append(("install",))
        for n, (_, _, llm) in schedule.PLANS.items():
            m.states.setdefault(n, llm and not settings.claude_allowed(home))

    async def set_paused(names, paused):
        m.sched.append(("paused" if paused else "started", *names))
        m.states.update({n: paused for n in names})
    monkeypatch.setattr(schedule, "_client", client)
    monkeypatch.setattr(schedule, "schedule_states", states)
    monkeypatch.setattr(schedule, "install", install)
    monkeypatch.setattr(schedule, "set_paused", set_paused)
    return m


def answers(monkeypatch, *replies, then=None):
    """Type these answers; after them, `then` (e.g. "" = Enter) for every question, or fail on an unexpected one."""
    queue, asked = list(replies), []

    def read(prompt=""):
        asked.append(prompt)
        if queue:
            return queue.pop(0)
        if then is None or len(asked) > 100:
            raise AssertionError(f"unexpected question: {prompt!r}")
        return then
    monkeypatch.setattr(builtins, "input", read)
    return asked


def config(m) -> dict:
    return json.loads((m.home / "config.json").read_text())


def configured(m, monkeypatch, *, rules=True, ollama_service=False) -> None:
    """A machine set up by this version: Claude on, web page on, Wispr signed in, watcher declined, tags paused."""
    m.home.mkdir(exist_ok=True)
    (m.home / "config.json").write_text(json.dumps({"vault": str(m.vault), "claude": True, "plugins": ["ui", "wispr"]}, indent=2) + "\n")
    if rules:
        (m.vault / "Folder Rules.md").write_text("# Folder Rules\n")
    m.installed.update(ui=True, wispr=True)
    m.claude = m.ollama = m.wispr = OK
    m.ports |= {paths.TEMPORAL_PORT, wizard.OLLAMA_PORT}
    service.install(["temporal", "worker", "ui", *(["ollama"] if ollama_service else [])], m.home, str(m.vault))
    m.states.update({n: n == "gardener-tags" for n in schedule.PLANS} | {"gardener-import-wispr": False})
    m.launchd.calls.clear()


def plists(m) -> dict:
    return {p.name: p.read_bytes() for p in (m.tmp / "Library/LaunchAgents").glob("*.plist")}


# ---------------------------------------------------------------- first run

def test_saying_no_to_every_option_needs_only_the_vault(machine, monkeypatch):
    # vault, synced, claude, the page, wispr, agent search, watcher, keep awake, change notes
    answers(monkeypatch, str(machine.vault), "", "n", "n", "n", "n", "n", "n", "n", "n", "y")
    assert wizard.setup([]) == 0
    assert config(machine) == {"vault": str(machine.vault.resolve()), "sync_check": False, "claude": False, "automation": "on"}
    assert ["/bin/ollama", "pull", "nomic-embed-text"] in machine.run and record.read() == [("model", "nomic-embed-text")]
    assert machine.launchd.loaded == {"ollama", "temporal", "worker"}
    assert not any(c[0] in ("brew", "pipx", "ant", "open") or "login" in c for c in machine.run)
    assert not (machine.vault / "Folder Rules.md").exists()
    assert machine.states["gardener-links"] is True and machine.states["gardener-tags"] is False
    assert "gardener-tags" in machine.triggered and "gardener-links" not in machine.triggered
    assert machine.indexed == [machine.vault.resolve()]


def test_enter_at_every_question_of_a_first_run_turns_everything_on_and_runs_it(machine, monkeypatch):
    machine.claude = OK
    answers(monkeypatch, str(machine.vault), then="")
    assert wizard.setup([]) == 0
    assert settings.claude_allowed(machine.home) and machine.installed == {"ui": True, "wispr": True, "mcp": True}
    assert machine.launchd.loaded == {"ollama", "temporal", "worker", "ui", "watcher", "keepawake"}
    assert (machine.vault / "Folder Rules.md").exists() and config(machine)["automation"] == "on"
    assert not any(machine.states[n] for n in schedule.PLANS)
    assert set(schedule.PLANS) <= set(machine.triggered)


def test_not_letting_it_change_notes_is_recorded(machine, monkeypatch):
    answers(monkeypatch, str(machine.vault), "", "n", "n", "n", "n", "n", "n", "n", "n", "n")
    assert wizard.setup([]) == 0 and config(machine)["automation"] == "off"


def test_a_later_run_schedules_jobs_that_are_missing(machine, monkeypatch):
    configured(machine, monkeypatch)
    del machine.states["gardener-tags"]
    answers(monkeypatch, "")
    assert wizard.setup([]) == 0 and ("install",) in machine.sched and "gardener-tags" in machine.states


def test_numbers_may_be_separated_by_spaces(monkeypatch):
    answers(monkeypatch, "1 3")
    assert wizard.Ask().pick("?", ["a", "b", "c"], []) == [0, 2]


def test_setup_stops_without_ollama_and_installs_nothing(machine, monkeypatch, capsys):
    monkeypatch.setattr(wizard.shutil, "which", lambda name: None)
    answers(monkeypatch, str(machine.vault), "")
    assert wizard.setup([]) == 1
    assert "install Ollama" in capsys.readouterr().err
    assert not machine.launchd.calls and record.read() == []


def test_an_ollama_app_is_opened_not_installed_or_served(machine, monkeypatch):
    machine.app = machine.tmp / "Applications/Ollama.app"
    replies = iter([FAIL, OK])        # down; up after opening, with the model already there
    monkeypatch.setattr(preflight, "check_ollama", lambda url, model: preflight.Check("ollama", next(replies), ""))
    wizard._search(wizard.Ask())
    assert machine.run == [["open", "-a", str(machine.app)]]
    assert "ollama" not in machine.launchd.loaded and record.read() == []


def test_a_running_ollama_with_the_model_is_used_as_it_is(machine, monkeypatch):
    machine.ollama, machine.ports = OK, {wizard.OLLAMA_PORT}
    wizard._search(wizard.Ask())
    assert machine.run == [] and not machine.launchd.calls and record.read() == []


def test_the_ollama_app_is_looked_for_in_both_applications_folders(tmp_path, monkeypatch):
    monkeypatch.setattr(Path, "home", classmethod(lambda cls: tmp_path))
    (tmp_path / "Applications/Ollama.app").mkdir(parents=True)
    found = wizard._ollama_app()
    assert found in (Path("/Applications/Ollama.app"), tmp_path / "Applications/Ollama.app")
    if not Path("/Applications/Ollama.app").is_dir():
        assert found == tmp_path / "Applications/Ollama.app"


def test_only_what_setup_installs_with_homebrew_is_recorded(machine, monkeypatch):
    have = {"brew"}
    monkeypatch.setattr(wizard.shutil, "which", lambda name: f"/bin/{name}" if name in have else None)
    assert wizard._brew("ollama") and record.read() == [("brew", "ollama")]
    monkeypatch.setattr(wizard, "_run", lambda cmd, quiet=False, env=None: True)    # `brew list` finds it: it was already there
    assert not wizard._brew("temporal") and record.read() == [("brew", "ollama")]


def test_a_vault_obsidian_knows_is_offered_so_enter_is_enough(machine, monkeypatch):
    folder = machine.tmp / "Library/Application Support/obsidian"
    folder.mkdir(parents=True)
    (folder / "obsidian.json").write_text(json.dumps({"vaults": {"a": {"path": str(machine.vault)}}}))
    answers(monkeypatch, "")
    assert wizard._vault(wizard.Ask()) == machine.vault.resolve()


def test_without_a_terminal_it_does_nothing(machine, monkeypatch):
    monkeypatch.setattr(wizard.sys.stdin, "isatty", lambda: False, raising=False)
    assert wizard.setup([]) == 2 and wizard.uninstall([]) == 2 and not machine.run and not machine.launchd.calls


def test_leaving_part_way_is_not_a_failure(machine, monkeypatch):
    monkeypatch.setattr(builtins, "input", lambda prompt="": (_ for _ in ()).throw(KeyboardInterrupt))
    assert wizard.setup([]) == 0 and not machine.launchd.calls


def test_a_pasted_key_is_saved_for_the_owner_only(machine, monkeypatch):
    machine.home.mkdir(exist_ok=True)
    (machine.home / "config.json").write_text('{"claude": false}')     # a later run, after saying no
    replies = iter([FAIL, OK])
    monkeypatch.setattr(preflight, "check_anthropic", lambda model: preflight.Check("anthropic", next(replies), ""))
    monkeypatch.setattr(wizard.getpass, "getpass", lambda prompt: "test-key")
    answers(monkeypatch, "y", "2", "", "")      # use Claude; paste a key; no web; no calendar
    assert wizard._claude(wizard.Ask()) == (False, True)
    f = machine.home / "anthropic_api_key"
    assert f.read_text() == "test-key\n" and f.stat().st_mode & 0o777 == 0o600
    assert settings.claude_allowed(machine.home)


def test_a_sign_in_alone_does_not_turn_claude_back_on(machine, monkeypatch):
    machine.home.mkdir(exist_ok=True)
    (machine.home / "config.json").write_text('{"claude": false}')     # said no earlier: Enter changes nothing
    machine.claude = OK
    answers(monkeypatch, "")
    assert wizard._claude(wizard.Ask()) == (False, False) and not settings.claude_allowed(machine.home)   # a later run


def test_a_first_run_leaves_claude_off_and_says_so_without_a_working_sign_in(machine, monkeypatch):
    answers(monkeypatch, "y", "3")
    assert wizard._claude(wizard.Ask(), first=True) == (False, False)
    assert config(machine)["claude"] is False and not settings.claude_allowed(machine.home)   # on by default, so "off" is written down


def test_a_first_run_records_claude_on_when_the_sign_in_works(machine, monkeypatch):
    machine.claude = OK
    answers(monkeypatch, "", "", "")                # use Claude; no web; no calendar (the defaults)
    assert wizard._claude(wizard.Ask(), first=True) == (False, True) and config(machine)["claude"] is True and "web" not in config(machine) and "calendar" not in config(machine)
    answers(monkeypatch, "", "y", "y")
    wizard._claude(wizard.Ask())
    assert config(machine)["web"] is True and settings.web_allowed(machine.home) and settings.calendar_allowed(machine.home)


def test_claude_is_on_without_a_recorded_answer(machine):
    assert settings.claude_allowed(machine.home)


# ---------------------------------------------------------------- later runs: Enter changes nothing

@pytest.mark.parametrize("rules", [True, False])
@pytest.mark.parametrize("ollama_service", [True, False])
@pytest.mark.parametrize("enter", [[""], ["5"]], ids=["menu", "everything"])
def test_enter_changes_nothing_on_a_machine_that_is_set_up(machine, monkeypatch, rules, ollama_service, enter):
    configured(machine, monkeypatch, rules=rules, ollama_service=ollama_service)
    before_conf, before_plists, before_states = (machine.home / "config.json").read_bytes(), plists(machine), dict(machine.states)
    asked = answers(monkeypatch, *enter, then="")
    assert wizard.setup([]) == 0
    assert machine.run == []                                     # no install, inject, login, logout, pull or brew
    assert machine.launchd.changes() == []                       # no service stopped, started or restarted
    assert machine.sched == [] and machine.states == before_states
    assert (machine.home / "config.json").read_bytes() == before_conf and plists(machine) == before_plists
    assert record.read() == [] and (machine.vault / "Folder Rules.md").exists() == rules
    assert len(asked) > (5 if enter == ["5"] else 0)


def test_a_paused_job_stays_paused_and_only_a_changed_answer_is_applied(machine, monkeypatch):
    configured(machine, monkeypatch)
    names = list(wizard.JOBS)            # the order the jobs are shown in
    on = [str(names.index(n) + 1) for n in names if n not in ("gardener-tags", "gardener-links")]
    answers(monkeypatch, "3", "", ",".join(on))                  # jobs; keep automation; untick links
    assert wizard.setup([]) == 0
    assert machine.sched == [("paused", "gardener-links")] and machine.states["gardener-tags"] is True


def test_claude_can_be_turned_off_when_signed_in(machine, monkeypatch):
    configured(machine, monkeypatch)
    answers(monkeypatch, "2", "n")
    assert wizard.setup([]) == 0
    assert config(machine)["claude"] is False
    assert machine.sched == [("paused", "gardener-propagate", "gardener-links")]
    assert not any("logout" in c for c in machine.run)


def test_turning_claude_on_offers_its_jobs(machine, monkeypatch):
    configured(machine, monkeypatch)
    conf = config(machine) | {"claude": False}
    (machine.home / "config.json").write_text(json.dumps(conf))
    machine.states.update({"gardener-links": True, "gardener-propagate": True})
    answers(monkeypatch, "2", "y", then="")
    assert wizard.setup([]) == 0
    assert config(machine)["claude"] is True
    assert machine.sched == [("started", "gardener-links", "gardener-propagate")] and machine.states["gardener-tags"] is True


def test_a_plugin_turned_on_but_no_longer_installed_is_installed_again(machine, monkeypatch):
    configured(machine, monkeypatch)
    del machine.installed["wispr"]          # `pipx install --force` of a new Gardener, or a fresh install
    answers(monkeypatch, "")
    assert wizard.setup([]) == 0
    assert machine.run == [["pipx", "inject", "--force", wizard.Path(wizard.sys.prefix).name, "src/wispr"]]
    assert not any("login" in c for c in machine.run)


def test_a_plugin_older_than_gardener_is_injected_again(machine, monkeypatch):
    configured(machine, monkeypatch)
    monkeypatch.setattr(wizard, "_plugin_stale", lambda name: name == "ui")
    answers(monkeypatch, "")
    assert wizard.setup([]) == 0
    assert machine.run == [["pipx", "inject", "--force", wizard.Path(wizard.sys.prefix).name, "src/ui"]]


@pytest.mark.parametrize("core,plugin,stale", [(("abc", 2.0), ("abc", 1.0), False), (("abc", 1.0), ("def", 2.0), True),
                                               (("", 2.0), ("", 1.0), True), (("", 1.0), ("", 2.0), False), (("", 0.0), ("", 1.0), False)])
def test_a_plugin_is_stale_when_it_comes_from_another_commit_or_before_the_install(monkeypatch, core, plugin, stale):
    monkeypatch.setattr(wizard, "_origin", lambda package: core if package == "obsidian-gardener" else plugin)
    assert wizard._plugin_stale("ui") is stale


def test_a_service_that_is_out_of_date_is_rewritten_holding_the_vault_lock(machine, monkeypatch):
    configured(machine, monkeypatch)
    old = plistlib.loads(service.plist_path("worker").read_bytes())
    old["ProgramArguments"][0] = "/old/python"
    service.plist_path("worker").write_bytes(plistlib.dumps(old))
    held = []

    @contextlib.contextmanager
    def lock(git_dir, waiting=None):
        held.append(git_dir)
        yield
    monkeypatch.setattr("gardener.snapshot.vault_lock", lock)
    answers(monkeypatch, "")
    assert wizard.setup([]) == 0
    assert machine.launchd.changes() == [("bootout", "worker"), ("bootstrap", "worker")]
    assert held == [str(machine.home / "snapshots.git")]


def test_a_vault_that_is_gone_stops_setup_and_changes_nothing(machine, monkeypatch, capsys):
    configured(machine, monkeypatch)
    machine.vault.rename(machine.tmp / "Elsewhere")
    assert wizard.setup([]) == 1 and "gardener uninstall" in capsys.readouterr().err and not machine.launchd.changes()


# ---------------------------------------------------------------- plugins

def test_the_catalogue_lists_exactly_the_plugins_in_the_repository():
    assert set(wizard.CATALOGUE) == {p.name for p in (ROOT / "plugins").iterdir() if (p / "pyproject.toml").is_file()}


def test_each_add_on_is_one_question_and_yes_installs_and_signs_in(machine, monkeypatch):
    machine.home.mkdir()
    (machine.home / "config.json").write_text(json.dumps({"vault": str(machine.vault)}))
    answers(monkeypatch, "", "", "", "", "")      # add the page, Wispr and agent search (yes on a first run; not spoken replies, a big download); sign in to Wispr
    added = wizard._plugins(wizard.Ask(), first=True)
    assert added == {"ui", "wispr", "mcp"} and config(machine)["plugins"] == ["ui", "mcp"]
    wizard._sign_ins(wizard.Ask(), added)
    assert machine.run[-1][-2:] == ["wispr", "login"]


def test_removing_an_add_on_takes_a_yes(machine, monkeypatch):
    configured(machine, monkeypatch)
    answers(monkeypatch, "1", "", "", "", "")        # add-ons; Enter keeps both and does not add agent search
    assert wizard.setup([]) == 0 and machine.run == [] and "wispr" in machine.installed
    answers(monkeypatch, "1", "y", "n", "", "")      # remove the page; keep Wispr
    assert wizard.setup([]) == 0
    assert "ui" not in machine.installed and "ui" not in config(machine)["plugins"] and "ui" not in machine.launchd.loaded
    assert machine.run == [["pipx", "uninject", wizard.Path(wizard.sys.prefix).name, "gardener-ui"]]


def test_a_sign_in_is_offered_only_when_the_plugin_check_fails(machine, monkeypatch):
    configured(machine, monkeypatch)
    machine.wispr = FAIL
    answers(monkeypatch, "1", "", "", "", "", "")    # Enter keeps the add-ons; Enter at the offered sign-in = not now
    assert wizard.setup([]) == 0 and machine.run == []
    answers(monkeypatch, "1", "", "", "", "", "y")
    assert wizard.setup([]) == 0 and machine.run[-1][-2:] == ["wispr", "login"]


def test_plugins_come_from_the_installed_commit(monkeypatch):
    url = {"url": "file:///src/clone", "vcs_info": {"vcs": "git", "commit_id": "abc123", "requested_revision": "main"}}
    monkeypatch.setattr(wizard.metadata, "distribution", lambda name: SimpleNamespace(read_text=lambda f: json.dumps(url)))
    assert wizard.plugin_source("ui") == "git+file:///src/clone@abc123#subdirectory=plugins/ui"


def test_a_plugin_from_a_clone_comes_from_its_plugins_folder(tmp_path, monkeypatch):
    (tmp_path / "plugins/ui").mkdir(parents=True)
    (tmp_path / "plugins/ui/pyproject.toml").write_text("")
    url = {"url": tmp_path.as_uri(), "dir_info": {}}
    monkeypatch.setattr(wizard.metadata, "distribution", lambda name: SimpleNamespace(read_text=lambda f: json.dumps(url)))
    assert wizard.plugin_source("ui") == str(tmp_path / "plugins/ui") and wizard.plugin_source("nope") is None


# ---------------------------------------------------------------- services

def test_an_unchanged_service_is_not_restarted(machine, monkeypatch):
    configured(machine, monkeypatch)
    assert service.install(["temporal", "worker", "ui"], machine.home, str(machine.vault)) == 0
    assert machine.launchd.changes() == []


def test_turning_the_watcher_off_stops_it_holding_the_vault_lock(machine, monkeypatch):
    configured(machine, monkeypatch)
    service.install(["watcher"], machine.home, str(machine.vault))
    machine.launchd.calls.clear()
    held = []

    @contextlib.contextmanager
    def lock(git_dir, waiting=None):
        held.append(machine.launchd.changes().copy())
        yield
        held.append(machine.launchd.changes().copy())
    monkeypatch.setattr(wizard, "vault_lock", lock)
    answers(monkeypatch, "4", "n", "")
    assert wizard.setup([]) == 0
    assert held == [[], [("bootout", "watcher")]] and "watcher" not in service.managed()
    assert machine.launchd.changes() == [("bootout", "watcher")]          # the others are unchanged and keep running

def test_doctor_can_name_a_service_whose_module_is_gone(machine, monkeypatch):
    configured(machine, monkeypatch)
    spec = plistlib.loads(service.plist_path("ui").read_bytes())
    spec["ProgramArguments"][2] = "gardener_gone.web"
    service.plist_path("ui").write_bytes(plistlib.dumps(spec))
    assert "gardener_gone.web" in service.problems()["ui"] and "worker" not in service.problems()


# ---------------------------------------------------------------- uninstall

def installed_home(m) -> Path:
    m.home.mkdir(exist_ok=True)
    (m.home / "config.json").write_text(json.dumps({"vault": str(m.vault)}))
    (m.home / "anthropic_api_key").write_text("test-key")
    (m.home / "wispr_token.json").write_text("{}")
    db = sqlite3.connect(m.home / "state.db")
    db.execute("create table imports(source, source_id, path, ts)")
    db.execute("insert into imports values ('s', '1', 'Notes/meeting.md', 0)")
    db.commit()
    db.close()
    note = m.vault / "Notes" / "meeting.md"
    note.write_text("---\nimport_id: '1'\n---\nmet\n")
    return note


def vault_files(m) -> dict:
    return {p: p.read_bytes() for p in m.vault.rglob("*") if p.is_file()}


def test_uninstall_by_enter_backs_up_data_drops_sign_ins_and_keeps_notes(machine, monkeypatch):
    configured(machine, monkeypatch)
    note = installed_home(machine)
    machine.temporal = False
    answers(monkeypatch, "", "", "", "")   # remove, keep a backup, leave notes, remove the program
    assert wizard.uninstall([]) == 0
    backup = next((machine.tmp / "gardener-backups").iterdir())
    assert not machine.home.exists() and note.exists()
    assert (backup / "gardener-home" / "config.json").exists()
    assert not any((backup / "gardener-home" / s).exists() for s in wizard.SECRETS)
    assert (machine.tmp / "gardener-backups").stat().st_mode & 0o777 == 0o700
    assert not service.managed() and machine.exec == [("pipx", ["pipx", "uninstall", wizard.Path(wizard.sys.prefix).name])]


def test_uninstall_can_move_imported_notes_and_delete_the_data(machine, monkeypatch):
    note = installed_home(machine)
    answers(monkeypatch, "y", "n", "delete", "y", "n")
    assert wizard.uninstall([]) == 0
    assert not machine.home.exists() and not note.exists() and machine.vault.is_dir()
    assert next((machine.tmp / "gardener-backups").iterdir()).joinpath("notes", "Notes", "meeting.md").exists()
    assert machine.exec == []


@pytest.mark.parametrize("replies", [["n"], ["y", "n", "no"]])
def test_uninstall_changes_nothing_without_confirming(machine, monkeypatch, replies):
    configured(machine, monkeypatch)
    note = installed_home(machine)
    answers(monkeypatch, *replies)
    assert wizard.uninstall([]) == 1
    assert machine.home.exists() and note.exists() and not machine.launchd.changes() and machine.run == [] and machine.sched == []


def test_uninstall_goes_in_order_and_stops_the_writers_holding_the_lock(machine, monkeypatch):
    configured(machine, monkeypatch, ollama_service=True)
    installed_home(machine)
    record.add("model", "nomic-embed-text")
    record.add("brew", "temporal")
    events = []

    @contextlib.contextmanager
    def lock(git_dir, waiting=None):
        events.append("lock")
        yield
        events.append("unlock")

    async def drop():
        events.append("drop schedules")
        return ["gardener-tags"], 1
    monkeypatch.setattr(wizard, "vault_lock", lock)
    monkeypatch.setattr(wizard, "_drop_now", drop)
    monkeypatch.setattr(service, "uninstall", lambda names, quiet=False: events.append(("services", *names)) or 0)
    real_run = wizard._run
    monkeypatch.setattr(wizard, "_run", lambda cmd, quiet=False, env=None, doing="": events.append(cmd[-3:] if env else cmd[-2:]) or real_run(cmd, quiet, env))
    real_move = wizard.shutil.move
    monkeypatch.setattr(wizard.shutil, "move", lambda a, b: events.append("data") or real_move(a, b))
    answers(monkeypatch, "", "", "", "y", "y", "n")        # remove; backup; notes stay; model: yes; temporal: yes; keep program
    assert wizard.uninstall([]) == 0
    assert events == ["lock", "drop schedules", ("services", "worker"), "unlock", ["rm", "nomic-embed-text"],
                      ("services", "ollama", "temporal", "ui"), "data", ["uninstall", "--formula", "temporal"]]
    assert ["HOMEBREW_NO_AUTOREMOVE=1", "brew", "uninstall", "--formula", "temporal"] in machine.run
    assert record.read() == [] and not record.path().exists()


def test_without_a_record_uninstall_removes_nothing_shared(machine, monkeypatch, capsys):
    configured(machine, monkeypatch, ollama_service=False)
    installed_home(machine)
    answers(monkeypatch, "", "", "", "n")
    assert wizard.uninstall([]) == 0
    assert not any(c[0] in ("brew", "ollama") or "brew" in c or "rm" in c for c in machine.run)
    assert "pipx, Python and git" in capsys.readouterr().out


def test_what_setup_installed_is_kept_by_default_and_named(machine, monkeypatch, capsys):
    installed_home(machine)
    record.add("brew", "ollama")
    answers(monkeypatch, "", "", "", "", "n")
    assert wizard.uninstall([]) == 0
    assert record.read() == [("brew", "ollama")] and not any("brew" in c for c in machine.run)
    assert "HOMEBREW_NO_AUTOREMOVE=1 brew uninstall --formula ollama" in capsys.readouterr().out


def make_home(m, where: str) -> Path:
    home = {"home": m.tmp, "vault": m.vault / ".gardener", "contains": m.vault.parent, "foreign": m.tmp / "other"}[where]
    home.mkdir(exist_ok=True)
    if where != "foreign":
        (home / "config.json").write_text(json.dumps({"vault": str(m.vault)}))
        (home / "state.db").write_bytes(b"")
    (home / "anthropic_api_key").write_text("test-key")
    return home


@pytest.mark.parametrize("where", ["home", "vault", "contains", "foreign"])
def test_a_data_folder_that_is_not_safe_is_neither_moved_nor_deleted(machine, monkeypatch, where, capsys):
    home = make_home(machine, where)
    monkeypatch.setattr(paths, "HOME", str(home))
    monkeypatch.setenv("GARDENER_VAULT", str(machine.vault))
    before = vault_files(machine)
    answers(monkeypatch, "y", "n")
    assert wizard.uninstall([]) == 0
    assert (home / "anthropic_api_key").exists() and vault_files(machine) == before
    assert not (machine.tmp / "gardener-backups").exists()
    assert "it stays:" in capsys.readouterr().out


def test_a_data_folder_inside_an_unnamed_vault_stays(machine, monkeypatch):
    home = machine.vault / "Notes" / "gardener"
    home.mkdir()
    (home / "state.db").write_bytes(b"")
    assert "Obsidian vault" in wizard.data_problem(home, "", machine.tmp / "gardener-backups")


def test_only_markdown_files_inside_the_vault_are_offered_as_imported_notes(machine, monkeypatch):
    installed_home(machine)
    outside = machine.tmp / "outside.md"
    outside.write_text("not in the vault")
    (machine.vault / "Notes" / "data.txt").write_text("x")
    (machine.vault / "Notes" / "link.md").symlink_to(outside)
    db = sqlite3.connect(machine.home / "state.db")
    for p in ("../outside.md", str(outside), "Notes/data.txt", "Notes/link.md", "Notes", "Notes/gone.md"):
        db.execute("insert into imports values ('s', ?, ?, 0)", (p, p))
    db.commit()
    db.close()
    assert wizard.imported_notes(machine.home, str(machine.vault)) == [machine.vault / "Notes" / "meeting.md"]
    answers(monkeypatch, "", "", "y", "n")
    assert wizard.uninstall([]) == 0
    assert outside.exists() and (machine.vault / "Notes" / "data.txt").exists() and (machine.vault / "Notes" / "link.md").is_symlink()


def test_leaving_uninstall_part_way_changes_nothing(machine, monkeypatch):
    note = installed_home(machine)
    queue = ["y"]
    monkeypatch.setattr(builtins, "input", lambda prompt="": queue.pop(0) if queue else (_ for _ in ()).throw(EOFError))
    assert wizard.uninstall([]) == 1 and machine.home.exists() and note.exists() and machine.run == []


def test_the_record_lives_outside_the_data_folder_and_goes_when_empty(machine):
    record.add("brew", "temporal")
    assert not record.path().is_relative_to(machine.home)
    record.remove("brew", "temporal")
    assert not record.path().exists()



def test_a_note_of_your_own_at_an_imported_path_is_not_offered(machine, monkeypatch):
    note = installed_home(machine)
    note.write_text("my own note, written after the meeting note was renamed\n")
    assert wizard.imported_notes(machine.home, str(machine.vault)) == []


def test_a_data_folder_that_holds_another_vault_stays(machine, monkeypatch):
    installed_home(machine)
    (machine.home / "Second" / ".obsidian").mkdir(parents=True)
    assert "vault" in wizard.data_problem(machine.home, str(machine.vault), machine.tmp / "gardener-backups")


def test_with_several_vaults_none_is_picked_by_enter(machine, monkeypatch):
    other = machine.tmp / "Other"
    other.mkdir()
    monkeypatch.setattr(wizard, "known_vaults", lambda: [str(other), str(machine.vault)])
    answers(monkeypatch, "", "2")
    assert wizard._vault(wizard.Ask()) == machine.vault.resolve()


def test_a_temporal_address_from_the_shell_is_ignored(monkeypatch):
    monkeypatch.setenv("TEMPORAL_ADDRESS", "work.example:7233")
    wizard._own_server()
    assert wizard.paths.temporal_address() == "localhost:7234"


def test_a_local_vault_gets_no_pause_and_obsidian_sync_is_asked_about(machine, monkeypatch):
    machine.home.mkdir(exist_ok=True)
    answers(monkeypatch, "")
    wizard._sync(wizard.Ask(), machine.vault, first=True)
    assert config(machine)["sync_check"] is False
    (machine.home / "config.json").unlink()
    (machine.vault / ".obsidian").mkdir(exist_ok=True)
    (machine.vault / ".obsidian" / "core-plugins.json").write_text('{"sync": true}')
    asked = answers(monkeypatch, "")
    wizard._sync(wizard.Ask(), machine.vault, first=True)
    assert "[Y/n]" in asked[0] and config(machine)["sync_check"] is True
    answers(monkeypatch, "n")
    wizard._sync(wizard.Ask(), machine.vault)
    assert config(machine)["sync_check"] is False


@pytest.mark.parametrize("path", ["Library/Mobile Documents/iCloud~md~obsidian/V", "Library/CloudStorage/Dropbox/V", "Dropbox/V"])
def test_a_vault_in_a_synced_folder_keeps_the_pause_without_asking(machine, monkeypatch, path):
    vault = machine.tmp / path
    vault.mkdir(parents=True)
    answers(monkeypatch)
    wizard._sync(wizard.Ask(), vault, first=True)


def test_repair_after_an_upgrade_asks_nothing_and_keeps_each_job_as_it_was(machine, monkeypatch):
    configured(machine, monkeypatch)
    before = dict(machine.states)
    for name in ("worker", "temporal"):           # the upgrade stopped these, or they are out of date
        machine.launchd.loaded.discard(name)
    asked = answers(monkeypatch)
    monkeypatch.setattr(wizard.sys.stdin, "isatty", lambda: False, raising=False)
    assert wizard.setup(["--repair"]) == 0
    assert not asked and {"worker", "temporal"} <= machine.launchd.loaded and machine.states == before
