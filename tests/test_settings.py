import json, uuid
import pytest
from temporalio import activity
from temporalio.testing import WorkflowEnvironment
from temporalio.worker import Worker
from gardener import activities as a, schedule
from gardener.models import DriftConfig, Proposal, ReorgInput
from gardener.settings import apply_settings, drift_config, load_settings
from gardener.workflows import SLOW_QUEUE, ReorgPlanWorkflow
from gardener.workflows import ApprovalWorkflow


def test_apply_settings_merges_lists_and_is_idempotent():
    conf = {"no_llm_folders": ["Payroll"], "frontmatter_defaults": {"status": "current"}, "slack_channel": "C1",
            "sync_check": False, "inbox_folders": ["inbox"], "reorg_max_moves": 3, "auto_approve": ["set_frontmatter"]}
    inp = ReorgInput("/v", config=DriftConfig(no_llm_folders=["Tax"], frontmatter_defaults={"status": "draft"}), auto_approve=["set_frontmatter"])
    once = apply_settings(inp, conf)
    assert once.config.no_llm_folders == ["Payroll", "Tax"] and once.config.frontmatter_defaults == {"status": "draft"}  # flags win
    assert once.config.inbox_folders == ["inbox"] and once.config.reorg_max_moves == 3
    assert once.slack_channel == "C1" and once.sync_check is False and once.auto_approve == ["set_frontmatter"]
    assert apply_settings(once, conf) == once
    assert drift_config({}).no_llm_folders == []


def test_load_settings_reads_the_file_each_time(tmp_path):
    assert load_settings(tmp_path) == {}
    (tmp_path / "config.json").write_text('{"no_llm_folders": ["A"]}')
    assert load_settings(tmp_path)["no_llm_folders"] == ["A"]
    (tmp_path / "config.json").write_text('{"no_llm_folders": []}')
    assert load_settings(tmp_path)["no_llm_folders"] == []


def test_schedules_carry_no_baked_config(tmp_path):
    (tmp_path / "config.json").write_text(json.dumps({"no_llm_folders": ["Payroll"], "slack_channel": "C9"}))
    for name, sc in schedule.build_schedules("/v", str(tmp_path)).items():
        inp = sc.action.args[0]
        if name in ("gardener-summary", "gardener-review"):
            assert inp.home == str(tmp_path) and not hasattr(inp, "slack_channel")
            continue
        assert inp.home == str(tmp_path) and inp.config.no_llm_folders == [] and inp.slack_channel == "", name


async def test_a_scheduled_run_uses_config_json_as_it_is_when_the_run_starts(tmp_path):
    seen = []

    @activity.defn(name="plan_frontmatter_activity")
    async def spy(vault_path: str, cfg: DriftConfig) -> list[Proposal]:
        seen.append(list(cfg.no_llm_folders))
        return []

    v = tmp_path / "v"; v.mkdir()
    home = tmp_path / "home"; home.mkdir()
    try:
        env = await WorkflowEnvironment.start_time_skipping()
    except Exception as e:
        pytest.skip(str(e))
    inp = schedule.build_schedules(str(v), str(home))["gardener-frontmatter"].action.args[0]
    inp.state_path = inp.git_dir = ""   # nothing durable needed for this check
    async with env:
        async with Worker(env.client, task_queue=SLOW_QUEUE, workflows=[ReorgPlanWorkflow, ApprovalWorkflow], activities=[a.resolve_input_activity, spy]):
            for folders in (["Payroll and Tax"], ["Payroll and Tax", "Medical"], []):
                (home / "config.json").write_text(json.dumps({"no_llm_folders": folders}))   # edited between runs, no reinstall
                await env.client.execute_workflow(ReorgPlanWorkflow.run, inp, id=str(uuid.uuid4()), task_queue=SLOW_QUEUE)
    assert seen == [["Payroll and Tax"], ["Payroll and Tax", "Medical"], []]
