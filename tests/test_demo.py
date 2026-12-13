import shutil
import pytest
from gardener import demo


@pytest.mark.skipif(not shutil.which("temporal"), reason="needs the Temporal CLI")
async def test_demo_runs_end_to_end_without_ollama_or_a_key(capsys, monkeypatch):
    for k in ("ANTHROPIC_API_KEY",):
        monkeypatch.delenv(k, raising=False)
    assert await demo.main([]) == 0
    out = capsys.readouterr().out
    assert "[frontmatter]" in out and "[tags]" in out and "[reorg]" in out
    assert "private folder untouched: yes" in out and "nothing under Private/ was proposed: yes" in out
    assert "undoing batch" in out and "applied 0: what you undo is not redone" in out


def test_sample_vault_has_a_private_folder(tmp_path):
    demo.build_sample(tmp_path)
    assert (tmp_path / "Private/Salary.md").exists() and (tmp_path / "Folder Rules.md").exists()
