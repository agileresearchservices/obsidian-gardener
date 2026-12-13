"""CI minutes are limited while the repo is private, and macOS counts tenfold. Keep the workflows from growing back."""
from pathlib import Path

import yaml

WORKFLOWS = Path(__file__).parents[1] / ".github" / "workflows"


def test_one_macos_job_and_no_second_run_on_merge():
    macos = 0
    for f in WORKFLOWS.glob("*.yml"):
        wf = yaml.safe_load(f.read_text())
        on = wf[True]  # YAML reads the key `on` as a boolean
        assert "branches" not in (on.get("push") or {}), f"{f.name}: a pull request has already run this"
        for job in wf["jobs"].values():
            matrix = job.get("strategy", {}).get("matrix", {})
            assert not any("macos" in str(os) for os in matrix.get("os", [])), f"{f.name}: add macOS as a single `include` entry"
            macos += "macos" in str(job["runs-on"]) or sum("macos" in str(i.get("os")) for i in matrix.get("include", []))
    assert macos == 1
