"""The `wispr` plugin. Kept light: the MCP library is imported only when a command or an activity needs it."""
from gardener.plugins import Plugin

from .source import WisprSource


def _main(argv: list[str]) -> int:
    from .cli import main
    return main(argv)


def _checks(home: str):
    from .cli import checks
    return checks(home)


plugin = Plugin(name="wispr", help="Wispr Flow meetings: login, logout, list, status", commands={"wispr": _main}, checks=_checks,
                sources={"wispr": WisprSource()})
