"""The `ui` plugin: the one page on this computer: chat about the vault, search it, and watch Gardener work."""
from gardener.plugins import Plugin


def _main(argv: list[str]) -> int:
    from .web import main
    return main(argv)


plugin = Plugin(name="ui", help="chat with Claude about your notes, search them and watch the jobs, in your browser",
                commands={"ui": _main}, services={"ui": (["gardener_ui.web", "--no-open"], 8765)})   # http://127.0.0.1:8765
