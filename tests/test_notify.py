import subprocess
from gardener import notify


def run_with(monkeypatch, platform, which):
    seen = []
    monkeypatch.setattr(notify.sys, "platform", platform)
    monkeypatch.setattr(notify.shutil, "which", lambda n: which)
    monkeypatch.setattr(notify.subprocess, "run", lambda cmd, **kw: seen.append(cmd))
    return notify.send("Gardener", "stretch; $(rm -rf ~)"), seen


def test_macos_uses_osascript_with_the_text_as_an_argument(monkeypatch):
    ok, seen = run_with(monkeypatch, "darwin", None)
    assert ok and seen[0][0] == "osascript" and seen[0][-1] == "stretch; $(rm -rf ~)" and "rm -rf" not in " ".join(seen[0][:-1])


def test_linux_uses_notify_send_when_installed_and_does_nothing_without_it(monkeypatch):
    ok, seen = run_with(monkeypatch, "linux", "/usr/bin/notify-send")
    assert ok and seen[0][0] == "notify-send" and seen[0][-2:] == ["Gardener", "stretch; $(rm -rf ~)"] and "--" in seen[0]
    ok, seen = run_with(monkeypatch, "linux", None)
    assert not ok and not seen
    ok, seen = run_with(monkeypatch, "win32", None)
    assert not ok and not seen


def test_a_failing_program_is_not_an_error(monkeypatch):
    monkeypatch.setattr(notify.sys, "platform", "darwin")
    def boom(*a, **k): raise subprocess.TimeoutExpired("x", 1)
    monkeypatch.setattr(notify.subprocess, "run", boom)
    assert notify.send("a", "b") is False
