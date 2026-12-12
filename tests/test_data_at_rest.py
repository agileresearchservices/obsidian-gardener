import stat
from gardener import paths, preflight


def test_the_data_folder_is_owner_only(tmp_path, monkeypatch):
    monkeypatch.setattr(paths, "HOME", str(tmp_path / "h"))
    paths.secure_home()
    assert not (tmp_path / "h").exists()                       # never created just by looking
    paths.secure_home(create=True)
    assert stat.S_IMODE((tmp_path / "h").stat().st_mode) == 0o700


def test_the_users_own_home_is_never_chmodded(tmp_path, monkeypatch):
    tmp_path.chmod(0o755)
    monkeypatch.setattr(paths.Path, "home", staticmethod(lambda: tmp_path))
    monkeypatch.setattr(paths, "HOME", str(tmp_path))
    paths.secure_home()
    assert stat.S_IMODE(tmp_path.stat().st_mode) == 0o755


def test_an_ollama_on_another_machine_is_called_out_before_it_is_contacted():
    def get(_):
        raise AssertionError("not contacted")
    c = preflight.check_ollama("http://10.0.0.5:11434", "m", get=get)
    assert c.level == preflight.WARN and "private folders included" in c.detail
