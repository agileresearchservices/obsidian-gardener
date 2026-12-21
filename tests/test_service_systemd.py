"""The Linux backend of `gardener service`: systemd user units made from the same specs as the macOS plists. systemctl is faked."""
import subprocess
from pathlib import Path
import pytest
from gardener import service


class Systemd:
    """A stand-in for `systemctl --user`: unit state kept in a dict."""
    def __init__(self): self.calls, self.active = [], set()

    def __call__(self, *a):
        self.calls.append(a)
        unit = next((x for x in a if x.endswith(".service")), "")
        if a[0] in ("enable", "start") : self.active.add(unit)
        if a[0] in ("stop", "disable"): self.active.discard(unit)
        out = f"ActiveState={'active' if unit in self.active else 'inactive'}\nMainPID={4242 if unit in self.active else 0}\n" if a[0] == "show" else ""
        return subprocess.CompletedProcess(a, 0 if (a[0] != "is-active" or unit in self.active) else 3, out, "")


@pytest.fixture
def linux(tmp_path, monkeypatch):
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setattr(Path, "home", lambda: tmp_path)
    monkeypatch.setattr(service.sys, "platform", "linux")
    monkeypatch.setattr(service.shutil, "which", lambda n: f"/usr/bin/{n}")
    monkeypatch.setattr(service, "_lingering", lambda: True)
    sc = Systemd()
    monkeypatch.setattr(service, "_systemctl", sc)
    monkeypatch.setattr(service, "_freed", lambda port: True)
    return sc


def test_a_unit_keeps_arguments_with_spaces_and_percent_signs_whole(linux, tmp_path):
    spec = service.specs(tmp_path / "g", python="/opt/py thon/bin/python", vault="/Users/a b/My %Vault", rules_note='Rules "x".md')["watcher"]
    text = service.unit_text("watcher", spec)
    assert "Restart=always" in text and "WantedBy=default.target" in text and "append:" in text
    unit = service.unit_path("watcher"); unit.parent.mkdir(parents=True); unit.write_text(text)
    assert service.installed_args("watcher") == spec["ProgramArguments"]                 # what was written reads back exactly


def test_linux_has_no_keepawake_or_ollama_unit(linux, tmp_path):
    assert {"temporal", "worker"} <= set(service.specs(tmp_path / "g")) and not {"keepawake", "ollama"} & set(service.specs(tmp_path / "g"))


def test_install_writes_units_starts_them_and_leaves_unchanged_ones_alone(linux, tmp_path, capsys):
    assert service.supported() and service.managed() == []
    assert service.install(["temporal", "worker"], tmp_path / "g", quiet=True) == 0
    assert service.managed() == ["temporal", "worker"] and service.loaded("worker")
    assert ("enable", "--now", "gardener-worker.service") in linux.calls and ("daemon-reload",) in linux.calls
    linux.calls.clear()
    assert service.changed(["temporal", "worker"], tmp_path / "g") == []                 # same unit, running: nothing to do
    service.install(["worker"], tmp_path / "g")
    assert "worker: unchanged" in capsys.readouterr().out and all(c[0] == "is-active" for c in linux.calls)   # looked, did not touch
    linux.active.discard("gardener-worker.service")                                      # it stopped: setup restarts it
    assert service.changed(["worker"], tmp_path / "g") == ["worker"]
    service.status(["worker"]); service.stop(["temporal"])
    assert not service.loaded("temporal") and service.unit_path("temporal").exists()     # stop keeps the file
    service.uninstall(["worker", "temporal"], quiet=True)
    assert service.managed() == [] and ("disable", "--now", "gardener-worker.service") in linux.calls


def test_problems_names_a_missing_program(linux, tmp_path):
    service.install(["temporal"], tmp_path / "g", quiet=True)
    service.unit_path("temporal").write_text(service.unit_path("temporal").read_text().replace("ExecStart=", "ExecStart=/nope/"))
    assert "which is not there" in service.problems()["temporal"]


def test_a_user_without_lingering_is_told_how_to_keep_services_running(linux, tmp_path, monkeypatch, capsys):
    monkeypatch.setattr(service, "_lingering", lambda: False)
    service.install(["temporal"], tmp_path / "g")
    assert "loginctl enable-linger" in capsys.readouterr().out
