"""The commands that AGENTS.md, the Claude skill and the CLI help tell people to run must exist."""
import re
from pathlib import Path
from gardener import cli

ROOT = Path(__file__).resolve().parent.parent


def test_documented_commands_exist():
    for f in ("AGENTS.md", ".claude/skills/gardener/SKILL.md", "README.md", "docs/operations.md"):
        for cmd in re.findall(r"`gardener ([a-z][a-z-]*)|^ {4}gardener ([a-z][a-z-]*)", (ROOT / f).read_text(), re.M):
            name = cmd[0] or cmd[1]
            assert name in cli.COMMANDS, f"{f} mentions `gardener {name}`, which does not exist"
