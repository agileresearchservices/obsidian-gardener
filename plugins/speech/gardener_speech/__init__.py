"""The `speech` plugin: a small local service that turns the chat's replies into speech with Kokoro."""
from gardener.plugins import Plugin

PORT = 8767     # http://127.0.0.1:8767, used only by the Gardener page's server

plugin = Plugin(name="speech", help="read the chat's replies aloud with a local Kokoro voice (needs `uv`; downloads a 350 MB model once)",
                services={"speech": (["gardener_speech.launch"], PORT)})
