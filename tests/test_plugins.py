"""A plugin does nothing until it is installed AND listed in config.json."""
import json

import pytest

from gardener import cli, paths, plugins, preflight


class FakeEntry:
    def __init__(self, obj):
        self.name, self._obj = "fake", obj

    def load(self):
        if isinstance(self._obj, Exception):
            raise self._obj
        return self._obj


@pytest.fixture
def home(tmp_path, monkeypatch):
    monkeypatch.setattr(paths, "HOME", str(tmp_path))
    return tmp_path


def install(monkeypatch, obj):
    monkeypatch.setattr(plugins, "entry_points", lambda group: [FakeEntry(obj)] if group == plugins.GROUP else [])


def enable(home, *names):
    (home / "config.json").write_text(json.dumps({"plugins": list(names)}))


FAKE = plugins.Plugin(name="fake", help="a test plugin", commands={"fake": lambda argv: print("ran", *argv)},
                      schedules={"gardener-fake": lambda vault, home, paused: None})


def test_installed_but_not_turned_on_runs_nothing_but_its_commands(home, monkeypatch, capsys):
    install(monkeypatch, FAKE)
    assert plugins.load() == [] and plugins.schedules() == {}
    assert cli.main(["fake", "x"]) == 0             # its own commands work: signing in is how it is turned on
    assert capsys.readouterr().out == "ran x\n"


def test_without_a_plugin_there_is_no_import_command_or_plugin_help(home, monkeypatch, capsys):
    monkeypatch.setattr(plugins, "entry_points", lambda group: [])
    assert cli.main(["--help"]) == 0
    assert "plugins:" not in capsys.readouterr().out
    assert cli.main(["import", "wispr"]) == 2


def test_turning_on_and_off_keeps_the_other_settings(home):
    (home / "config.json").write_text(json.dumps({"vault": "/v", "plugins": ["other"]}))
    plugins.set_enabled("fake", True)
    plugins.set_enabled("fake", True)
    assert json.loads((home / "config.json").read_text()) == {"vault": "/v", "plugins": ["other", "fake"]}
    plugins.set_enabled("fake", False)
    assert json.loads((home / "config.json").read_text()) == {"vault": "/v", "plugins": ["other"]}


def test_turned_on_adds_its_command_help_and_schedule(home, monkeypatch, capsys):
    install(monkeypatch, FAKE)
    enable(home, "fake")
    assert cli.main(["fake", "x", "y"]) == 0
    assert capsys.readouterr().out == "ran x y\n"
    cli.main(["--help"])
    assert "a test plugin" in capsys.readouterr().out
    assert list(plugins.schedules()) == ["gardener-fake"]


def test_missing_or_broken_plugin_is_reported_and_never_raises(home, monkeypatch):
    enable(home, "fake", "gone")
    install(monkeypatch, ImportError("no module named mcp"))
    loaded, problems = plugins.load_report()
    assert loaded == [] and set(problems) == {"fake", "gone"}
    assert [c.level for c in preflight.check_plugins(str(home))] == [preflight.FAIL, preflight.FAIL]
