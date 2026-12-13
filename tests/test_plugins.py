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


def test_installed_but_not_turned_on_does_nothing(home, monkeypatch, capsys):
    install(monkeypatch, FAKE)
    assert plugins.load() == [] and plugins.schedules() == {}
    assert cli.main(["--help"]) == 0
    assert "plugins:" not in capsys.readouterr().out
    assert cli.main(["fake", "x"]) == 2
    assert "not turned on" in capsys.readouterr().err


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
