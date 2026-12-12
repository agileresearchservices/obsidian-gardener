"""What a new user meets: clear messages instead of tracebacks."""
import pytest

from gardener import cli, paths, service
from gardener.settle import check_settled


@pytest.fixture
def fresh(tmp_path, monkeypatch):
    monkeypatch.setattr(paths, "HOME", str(tmp_path / "home"))
    monkeypatch.delenv("GARDENER_VAULT", raising=False)
    from gardener import undo
    monkeypatch.setattr(undo, "HOME", str(tmp_path / "home"))
    return tmp_path


@pytest.mark.parametrize("argv", [["run", "tags"], ["schedule", "install"]])
def test_without_a_configured_vault_the_error_says_what_to_do(fresh, capsys, argv):
    with pytest.raises(SystemExit):
        cli.main(argv)
    assert "gardener init --vault" in capsys.readouterr().err


def test_undo_on_a_fresh_install_says_there_is_nothing(fresh, capsys):
    cli.main(["undo", "--list"])
    assert "nothing to undo" in capsys.readouterr().out


def test_temporal_down_is_a_message(fresh, monkeypatch, capsys):
    monkeypatch.setenv("TEMPORAL_ADDRESS", "127.0.0.1:1")
    assert cli.main(["approve", "list"]) == 1
    assert "gardener up" in capsys.readouterr().err


def test_llm_flag_needs_no_model_name():
    from gardener.llm import DEFAULT_MODEL
    from gardener.run import make_parser
    assert make_parser().parse_args(["links", "--vault", "/v", "--llm"]).llm == DEFAULT_MODEL
    assert make_parser().parse_args(["links", "--vault", "/v"]).llm == ""


def test_services_are_macos_only(monkeypatch, capsys):
    monkeypatch.setattr(service.sys, "platform", "linux")
    assert service.main(["install"]) == 2
    assert "gardener up" in capsys.readouterr().err


def test_obsidians_own_writes_do_not_hold_a_batch_back(tmp_path):
    (tmp_path / ".obsidian").mkdir(); (tmp_path / ".obsidian/workspace.json").write_text("{}")
    assert check_settled(str(tmp_path), [], 30)[0] == "settled"
