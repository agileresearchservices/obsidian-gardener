"""The `ui` plugin: a read-only page on this computer to search the vault and watch Gardener work."""
from gardener.plugins import Plugin


def _main(argv: list[str]) -> int:
    from .web import main
    return main(argv)


plugin = Plugin(name="ui", help="search your notes and watch the jobs in your browser (read-only)",
                commands={"ui": _main}, services={"ui": (["gardener_ui.web", "--no-open"], 8765)})   # http://127.0.0.1:8765
