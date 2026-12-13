"""One line per run in the worker's log: counts only, and there even when there was nothing to do."""
import logging
import pytest
from temporalio import activity
from temporalio.client import WorkflowFailureError
from gardener import worker
from gardener.models import DriftConfig, ReorgInput
from tests.helpers import gardening


def _vault(tmp_path, *notes):
    v = tmp_path / "v"; v.mkdir()
    for i, text in enumerate(notes):
        (v / f"Secret name {i}.md").write_text(text)
    return str(v)


async def test_each_run_logs_one_line_of_counts(tmp_path, caplog):
    caplog.set_level(logging.INFO, logger="gardener")
    tidy, untidy = "---\nstatus: current\n---\nbody\n", "body\n"
    inp = ReorgInput(_vault(tmp_path, tidy, untidy), mode="frontmatter", state_path=str(tmp_path / "s.db"),
                     config=DriftConfig(frontmatter_defaults={"status": "current"}), automation="off")
    async with gardening() as run:
        await run(inp)
    lines = [r.getMessage() for r in caplog.records if r.name == "gardener.activities"]
    assert lines == ["frontmatter: 2 notes checked, 0 applied, 0 skipped, 1 would apply (writing is off)"]
    assert "Secret" not in caplog.text


async def test_a_run_with_nothing_to_do_still_logs(tmp_path, caplog):
    caplog.set_level(logging.INFO, logger="gardener")
    async with gardening() as run:
        await run(ReorgInput(_vault(tmp_path, "body\n"), mode="frontmatter", state_path=str(tmp_path / "s.db")))
    assert "frontmatter: 1 notes checked, 0 applied, 0 skipped" in caplog.text


async def test_a_failed_run_says_so(tmp_path, caplog):
    @activity.defn(name="plan_frontmatter_activity")
    async def broken(vault_path: str, cfg: DriftConfig) -> list:
        raise RuntimeError("boom")

    async with gardening(broken) as run:
        with pytest.raises(WorkflowFailureError):
            await run(ReorgInput(_vault(tmp_path, "body\n"), mode="frontmatter"))
    assert "frontmatter: run failed" in caplog.text


def test_the_worker_prints_gardeners_messages(capsys):
    log = logging.getLogger("gardener")
    before, level = log.handlers[:], log.level
    log.handlers = []
    try:
        worker.log_to_console()
        logging.getLogger("gardener.activities").info("tags: 3 notes checked")
        assert "tags: 3 notes checked" in capsys.readouterr().err
    finally:
        log.handlers, log.level = before, level
