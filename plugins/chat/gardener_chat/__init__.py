"""The `chat` plugin: a page on this computer where Claude searches your vault and proposes changes you approve. The conversation is a
Temporal workflow (gardener/chat_flow.py, run by the worker); this package is only the page and its small local API."""
from gardener.plugins import Plugin


def _main(argv: list[str]) -> int:
    from .server import main
    return main(argv)


plugin = Plugin(name="chat", help="chat with Claude about your notes in your browser (it proposes, you approve)",
                commands={"chat": _main}, services={"chat": (["gardener_chat.server", "--no-open"], 8766)})   # http://127.0.0.1:8766
