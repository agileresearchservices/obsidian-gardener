"""CI minutes are limited while the repo is private (and macOS counts tenfold). Keep the workflows from growing back."""
from pathlib import Path

import yaml

WORKFLOWS = Path(__file__).parents[1] / ".github" / "workflows"


def load(name):
    wf = yaml.safe_load((WORKFLOWS / name).read_text())
    return wf[True], wf["jobs"]  # YAML reads the key `on` as a boolean


def test_a_pull_request_runs_one_linux_job():
    on_pr = []
    for f in WORKFLOWS.glob("*.yml"):
        on, jobs = load(f.name)
        assert "branches" not in (on.get("push") or {}), f"{f.name}: the pull request has already run this"
        assert all(j["runs-on"] == "ubuntu-latest" and "strategy" not in j for j in jobs.values()) or f.name == "release.yml", f.name
        if "pull_request" in on:
            on_pr += [f"{f.name}:{name}" for name in jobs]
    assert on_pr == ["test.yml:test"]
