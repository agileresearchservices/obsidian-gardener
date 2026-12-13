import json, re, shutil
from types import SimpleNamespace as NS
import pytest
from gardener import demo

needs_temporal = pytest.mark.skipif(not shutil.which("temporal"), reason="needs the Temporal CLI")


@needs_temporal
async def test_demo_runs_offline_without_ollama_or_a_key(capsys, monkeypatch):
    monkeypatch.delenv("ANTHROPIC_API_KEY", raising=False)
    assert await demo.main(["--offline"]) == 0, capsys.readouterr().out[-3000:]
    out = capsys.readouterr().out
    assert "== frontmatter ==" in out and "== reorg ==" in out and "== links ==" not in out
    assert "16 passed, 0 failed" in out and "worker log: tags: " in out


def _reply(data) -> NS:
    return NS(stop_reason="end_turn", content=[NS(type="text", text=json.dumps(data))])


def fake_claude(monkeypatch):
    """Stands in for the Anthropic API: keeps every link, and finds the expense process outdated."""
    from anthropic.resources.messages.batches import Batches
    from anthropic.resources.messages.messages import Messages
    from anthropic.resources.models import Models
    batches: list = []

    def candidates(prompt: str) -> list[str]:
        return re.findall(r"<candidate>\ntitle: (.+)", prompt)

    def create_batch(self, requests):
        batches.append(requests)
        return NS(id=str(len(batches) - 1))

    def results(self, batch_id):
        for r in batches[int(batch_id)]:
            verdicts = [{"target": t, "keep": True, "value": 5, "reason": "same work"} for t in candidates(r["params"]["messages"][0]["content"])]
            yield NS(custom_id=r["custom_id"], result=NS(type="succeeded", message=_reply({"verdicts": verdicts})))

    def judge(self, **kw):
        return _reply({"decisions": ["claims are approved in the Finance Portal"], "impacts": [
            {"target": t, "impact": "outdated" if t == "Expense Approval" else "none", "section": "Approval", "reason": "tool changed",
             "addendum": "Approval is now in the Finance Portal." if t == "Expense Approval" else ""}
            for t in candidates(kw["messages"][0]["content"])]})

    monkeypatch.setattr(Models, "retrieve", lambda self, model, **kw: NS(id=model))
    monkeypatch.setattr(Messages, "create", judge)
    monkeypatch.setattr(Batches, "create", create_batch)
    monkeypatch.setattr(Batches, "retrieve", lambda self, batch_id: NS(processing_status="ended"))
    monkeypatch.setattr(Batches, "results", results)
    monkeypatch.setenv("ANTHROPIC_API_KEY", "test-only")


@needs_temporal
async def test_demo_runs_all_five_jobs(capsys, monkeypatch):
    fake_claude(monkeypatch)
    code = await demo.main([])
    out = capsys.readouterr().out
    assert code == 0, out[-3000:]
    assert "== links ==" in out and "== propagate ==" in out and "[FAIL]" not in out


def test_sample_vault_has_a_private_folder(tmp_path):
    demo.build_sample(tmp_path)
    demo.build_features(tmp_path)
    assert (tmp_path / "Private/Salary.md").exists() and (tmp_path / "Folder Rules.md").exists()
    assert demo.CANARY in (tmp_path / "Private/Expense Notes.md").read_text()
