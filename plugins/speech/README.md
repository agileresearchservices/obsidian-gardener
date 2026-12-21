# gardener-speech

An optional [Obsidian Gardener](../../README.md) add-on: the chat's replies read aloud in a natural voice, made on this computer with [Kokoro](https://github.com/thewh1teagle/kokoro-onnx) (82M parameters, CPU). Nothing is sent anywhere.

It is a small service on `127.0.0.1:8767` that only the Gardener page's server talks to. Kokoro needs `onnxruntime`, which has no build for the newest Pythons, so the service runs in its own Python 3.12 environment that [`uv`](https://docs.astral.sh/uv/) creates and caches (`brew install uv`). The model files (about 350 MB) are the ones the audio-overview project keeps in `~/Library/Caches/audio-overview/models/`; if they are not there they are downloaded once and checked against fixed SHA-256 hashes.

Add it with `gardener setup` (Add-ons: spoken replies; off unless you say yes). In the chat, tick **Speak replies**: the page uses this voice when it is running and the browser's voice otherwise. Only the model's reply text is spoken (markdown removed), never approvals or notes.

    GARDENER_SPEECH_VOICE=af_heart   # another Kokoro voice name, in the service's environment
