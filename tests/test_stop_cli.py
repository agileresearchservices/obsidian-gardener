"""`gardener stop` with nothing to stop, and what a run shows in the Temporal UI."""
import pytest
from temporalio.api.sdk.v1 import WorkflowMetadata
from temporalio.testing import WorkflowEnvironment

from gardener import schedule, stop
from gardener.run import flags_to_input, make_parser
from tests.helpers import gardening


async def test_stop_with_nothing_applying_says_so_and_succeeds(monkeypatch, capsys):
    try:
        env = await WorkflowEnvironment.start_local()
    except Exception as e:
        pytest.skip(str(e))
    async with env:
        monkeypatch.setenv("TEMPORAL_ADDRESS", env.client.service_client.config.target_host)
        assert await stop.stop() == 0
    assert "nothing is being applied right now" in capsys.readouterr().out


def test_every_schedule_says_what_it_is_in_the_ui():
    built = schedule.build_schedules("/v", "/h")
    assert built and all(f"scheduled {mode} run" == built[name].action.static_summary for name, (mode, _, _) in schedule.PLANS.items())


async def test_a_run_reports_its_last_step(tmp_path):
    v = tmp_path / "v"; (v / "inbox").mkdir(parents=True); (v / "inbox/a.md").write_text("# a\n"); (tmp_path / "h").mkdir()
    inp = flags_to_input(make_parser().parse_args(["frontmatter", "--vault", str(v), "--home", str(tmp_path / "h"), "--preview"]))
    async with gardening() as run:
        await run(inp, "details-run")
        meta = await run.env.client.get_workflow_handle("details-run").query("__temporal_workflow_metadata", result_type=WorkflowMetadata)
    assert meta.current_details == "frontmatter: done, 0 proposal(s)"
