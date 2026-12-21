"""The `mcp` plugin: `gardener mcp` serves the vault's search to Claude agents over MCP (stdio), read-only.
Kept light: the MCP library is imported only when the server starts."""
from gardener.plugins import Plugin


def _main(argv: list[str]) -> int:
    from .server import main
    return main(argv)


plugin = Plugin(name="mcp", help="let Claude agents search and read your notes (MCP server, read-only)", commands={"mcp": _main})
