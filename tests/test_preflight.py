import asyncio
import pytest
from temporalio.testing import WorkflowEnvironment
from temporalio.worker import Worker
from gardener import paths, preflight as pf
from gardener.workflows import SLOW_QUEUE, WRITE_QUEUE, ReorgPlanWorkflow


def test_vault_and_paths(tmp_path):
    v = tmp_path / "v"; v.mkdir(); (v / "a.md").write_text("x")
    assert pf.check_vault(str(v)).level == pf.OK
    assert pf.check_vault(str(tmp_path / "nope")).level == pf.FAIL
    got = {c.name: c for c in pf.check_outside_vault(str(v), state=str(tmp_path / "out/state.db"), index=str(v / "idx.db"), cache="")}
    assert got["state"].level == pf.OK and "inside the vault" in got["index"].detail and got["cache"].level == pf.FAIL


def test_ollama_states():
    up = lambda u: {"models": [{"name": "nomic-embed-text:latest"}]}
    assert pf.check_ollama("http://localhost:11434", "nomic-embed-text", up).level == pf.OK
    assert "ollama pull" in pf.check_ollama("http://localhost:11434", "other-model", up).detail
    def down(u): raise ConnectionRefusedError("refused")
    assert "ollama serve" in pf.check_ollama("http://localhost:11434", "m", down).detail


def test_anthropic_states():
    class Ok:
        class models:
            @staticmethod
            def retrieve(m): return object()
    class Bad:
        class models:
            @staticmethod
            def retrieve(m): raise RuntimeError("401 unauthorized")
    assert pf.check_anthropic("m", Ok()).level == pf.OK
    c = pf.check_anthropic("m", Bad())
    assert c.level == pf.FAIL and "ant auth login" in c.detail


def test_sqlite_vec_check_runs():
    assert pf.check_sqlite_vec().level in (pf.OK, pf.WARN)         # WARN: keyword-only search, never a blocker


async def test_temporal_reports_queues_with_and_without_workers():
    try:
        env = await WorkflowEnvironment.start_local()
    except Exception as e:
        pytest.skip(str(e))
    async with env:
        async with Worker(env.client, task_queue=SLOW_QUEUE, workflows=[ReorgPlanWorkflow]):
            await asyncio.sleep(0.5)
            got = {c.name: c for c in await pf.check_temporal("x", [SLOW_QUEUE, WRITE_QUEUE], client=env.client)}
    assert got["temporal"].level == pf.OK
    assert got[f"worker:{SLOW_QUEUE}"].level == pf.OK and got[f"worker:{WRITE_QUEUE}"].level == pf.FAIL


async def test_unreachable_server_fails_cleanly():
    got = await pf.check_temporal("127.0.0.1:1", [SLOW_QUEUE])
    assert len(got) == 1 and got[0].level == pf.FAIL and "gardener up" in got[0].detail


def test_doctor_names_settings_that_no_longer_do_anything():
    got = pf.check_config({"auto_approve": ["move"], "slack_channel": "C1", "reject_expired": False, "no_llm_folders": []})
    assert got[0].level == pf.WARN and "auto_approve" in got[0].detail and "slack_channel" in got[0].detail and "reject_expired" not in got[0].detail
    assert pf.check_config({"actions": [], "min_confidence": {}, "automation": "off"}) == []


def test_api_key_comes_from_the_environment_then_a_private_file(tmp_path, monkeypatch):
    monkeypatch.setattr(paths, "HOME", str(tmp_path))
    monkeypatch.delenv("ANTHROPIC_API_KEY", raising=False)
    assert paths.anthropic_auth() == {}                      # no file: the SDK looks for an `ant auth login` profile
    (tmp_path / "anthropic_api_key").write_text("\n")
    assert paths.anthropic_auth() == {}
    (tmp_path / "anthropic_api_key").write_text("from-file\n")
    assert paths.anthropic_auth() == {"api_key": "from-file"}
    monkeypatch.setenv("ANTHROPIC_API_KEY", "from-env")
    assert paths.anthropic_auth() == {}                      # the SDK reads the environment itself
