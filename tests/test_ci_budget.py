"""Actions minutes are limited while the repo is private: pull requests are checked locally (scripts/check.sh)."""
from pathlib import Path

import yaml

WORKFLOWS = Path(__file__).parents[1] / ".github" / "workflows"


def test_nothing_runs_on_a_pull_request_or_a_merge():
    for f in WORKFLOWS.glob("*.yml"):
        on = yaml.safe_load(f.read_text())[True]  # YAML reads the key `on` as a boolean
        assert "pull_request" not in on and "branches" not in (on.get("push") or {}), f.name
