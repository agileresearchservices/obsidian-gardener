"""What a new user meets: clear messages instead of tracebacks."""
import pytest

from gardener import cli, paths, service
from gardener.settle import check_settled
from gardener import preflight
from gardener.run import main as run_main
from gardener.llm import DEFAULT_MODEL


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
    assert cli.main(["status"]) == 1
    assert "gardener up" in capsys.readouterr().out
    assert cli.main(["schedule", "list"]) == 1
    assert "gardener up" in capsys.readouterr().err


def test_llm_flag_needs_no_model_name():
    from gardener.llm import DEFAULT_MODEL
    from gardener.run import make_parser
    assert make_parser().parse_args(["links", "--vault", "/v", "--llm"]).llm == DEFAULT_MODEL
    assert make_parser().parse_args(["links", "--vault", "/v"]).llm == ""


def test_services_need_launchd_or_systemd(monkeypatch, capsys):
    monkeypatch.setattr(service.sys, "platform", "linux")
    monkeypatch.setattr(service.shutil, "which", lambda n: None)          # a Linux without systemd
    assert service.main(["install"]) == 2
    assert "gardener up" in capsys.readouterr().err


def test_obsidians_own_writes_do_not_hold_a_batch_back(tmp_path):
    (tmp_path / ".obsidian").mkdir(); (tmp_path / ".obsidian/workspace.json").write_text("{}")
    assert check_settled(str(tmp_path), [], 30)[0] == "settled"


def test_a_run_says_why_it_found_nothing(tmp_path):
    from gardener.models import DriftConfig, Proposal, ReorgInput
    from gardener.run import outcome
    say = lambda mode, **cfg: outcome(ReorgInput(str(tmp_path), mode=mode, config=DriftConfig(**cfg)), [])
    assert "frontmatter_defaults" in say("frontmatter")
    assert "gardener init --create-rules" in say("reorg")
    assert "fewer than 2 tags" in say("tags")
    assert "--include-existing" in say("propagate")
    mk = lambda i, status: Proposal(f"tag:{i}.md#x", "add_tag", f"{i}.md", "r", {"tag": "x"}, status=status)
    out = outcome(ReorgInput(str(tmp_path), mode="tags"), [mk(1, "applied"), mk(2, "skipped"), mk(3, "deferred")])
    assert "applied: 1 add_tag" in out and "skipped" in out and "left for a later run: 1 add_tag" in out and "gardener undo --list" in out
    out = outcome(ReorgInput(str(tmp_path), mode="tags"), [mk(1, "would_apply")])
    assert "would apply (nothing was written): 1 add_tag" in out and "gardener undo" not in out and "nothing to do" not in out


def test_links_are_capped_per_run():
    from gardener.models import DriftConfig, Note
    from gardener.planner import plan_links

    class Everything:
        def related(self, note, limit):
            from types import SimpleNamespace as NS
            return [NS(target=f"T{i}", score=0.5 + i / 100, signals={}) for i in range(5)]

    notes = [Note(path=f"n{i}.md", title=f"n{i}", frontmatter={}, body="", links=[], tags=[]) for i in range(20)]
    got = plan_links(notes, Everything(), cfg=DriftConfig())
    assert len(got) == 30 and min(p.confidence for p in got) >= 0.53


def test_a_default_for_any_frontmatter_key_is_used():
    from gardener.frontmatter import plan_frontmatter
    from gardener.models import DriftConfig, Note
    n = Note(path="a.md", title="a", frontmatter={}, body="", links=[], tags=[])
    got = plan_frontmatter([n], DriftConfig(frontmatter_defaults={"type": "note"}))
    assert got[0].payload["set"] == {"type": "note"}


@pytest.mark.parametrize("mode,asks", [("links", True), ("propagate", True), ("tags", False)])
async def test_the_jobs_that_need_claude_ask_for_it_without_a_flag(tmp_path, monkeypatch, mode, asks):
    seen = {}

    async def checks(vault, sqlite, ollama, embed, uses_llm, model, *a, **kw):
        seen.update(uses_llm=uses_llm, model=model)
        return [preflight.Check("stop", preflight.FAIL, "stop here: nothing is started")]

    monkeypatch.setattr(preflight, "run", checks)
    (tmp_path / "config.json").write_text('{"claude": true}')
    assert await run_main([mode, "--vault", str(tmp_path), "--home", str(tmp_path)]) == 1
    assert seen == {"uses_llm": asks, "model": DEFAULT_MODEL}
