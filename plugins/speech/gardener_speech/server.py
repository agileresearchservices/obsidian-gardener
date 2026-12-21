"""The voice server: `POST /speak {"text": "..."}` returns a WAV of it; `GET /health` says whether the voice is ready.

Standard library plus Kokoro (and numpy), run by `launch.py` under Python 3.12. It listens on 127.0.0.1 only, answers only requests whose Host
header is this computer's, and keeps nothing: the text is spoken and forgotten. The Gardener page's server is its only client.

The model files (about 350 MB) are the ones the audio-overview project downloads; they are used from there if present, otherwise fetched
once into this add-on's own cache folder (`~/Library/Caches/gardener/speech`, or `~/.cache/gardener/speech` on Linux) and checked against fixed SHA-256 hashes (a file that does not match is discarded)."""
from __future__ import annotations
import hashlib, io, json, os, re, struct, sys, threading, urllib.request, wave
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

PORT = 8767
def model_dir() -> Path:
    """AUDIO_OVERVIEW_MODEL_DIR if set; else the audio-overview project's folder if it already has the models; else this add-on's own cache."""
    if os.environ.get("AUDIO_OVERVIEW_MODEL_DIR"):
        return Path(os.environ["AUDIO_OVERVIEW_MODEL_DIR"])
    cache = Path.home() / "Library/Caches" if sys.platform == "darwin" else Path(os.environ.get("XDG_CACHE_HOME") or Path.home() / ".cache")
    other = cache / "audio-overview/models"
    return other if (other / "kokoro-v1.0.onnx").exists() else cache / "gardener/speech"


MODEL_DIR = model_dir()
RELEASE = "https://github.com/thewh1teagle/kokoro-onnx/releases/download/model-files-v1.0"
MODEL_FILES = {   # name -> (sha256, size)
    "kokoro-v1.0.onnx": ("7d5df8ecf7d4b1878015a32686053fd0eebe2bc377234608764cc0ef3636a6c5", 325_532_387),
    "voices-v1.0.bin": ("bca610b8308e8d99f32e6fe4197e7ec01679264efed0cac9140fe9c29f1fbf7d", 28_214_398),
}
VOICE, SPEED = os.environ.get("GARDENER_SPEECH_VOICE", "af_heart"), 1.15
MAX_CHARS = 1000
MAX_BODY = 8 * 1024


def clean(text: str) -> str:
    """The reply as plain words: no code, links, tables or markup characters (they sound like noise when read out)."""
    t = re.sub(r"```.*?```", " ", text, flags=re.S)
    t = re.sub(r"`([^`]*)`", r"\1", t)
    t = re.sub(r"!?\[([^\]]*)\]\([^)]*\)", r"\1", t)
    t = re.sub(r"https?://\S+", "", t)
    t = re.sub(r"^\s{0,3}(#{1,6}|>|[-*+]|\d+[.)])\s+", "", t, flags=re.M)
    t = re.sub(r"[*_~|#>]+", " ", t)
    return " ".join(t.split())[:MAX_CHARS]


def wav_bytes(samples, rate: int) -> bytes:
    """16-bit mono WAV from floats in -1..1 (a list or a numpy array)."""
    data = struct.pack(f"<{len(samples)}h", *(max(-32768, min(32767, int(x * 32767))) for x in (samples.tolist() if hasattr(samples, "tolist") else samples)))
    out = io.BytesIO()
    with wave.open(out, "wb") as w:
        w.setnchannels(1)
        w.setsampwidth(2)
        w.setframerate(rate)
        w.writeframes(data)
    return out.getvalue()


def _sha256(p: Path) -> str:
    h = hashlib.sha256()
    with p.open("rb") as f:
        while chunk := f.read(1 << 20):
            h.update(chunk)
    return h.hexdigest()


def ensure_models() -> tuple[Path, Path]:
    MODEL_DIR.mkdir(parents=True, exist_ok=True)
    for name, (digest, size) in MODEL_FILES.items():
        path = MODEL_DIR / name
        if path.is_file() and _sha256(path) == digest:
            continue
        tmp = path.with_name(path.name + ".part")
        h, n = hashlib.sha256(), 0
        try:
            with urllib.request.urlopen(f"{RELEASE}/{name}", timeout=60) as r, tmp.open("wb") as out:
                while chunk := r.read(1 << 20):
                    n += len(chunk)
                    if n > size:
                        raise RuntimeError(f"{name} is larger than expected")
                    h.update(chunk)
                    out.write(chunk)
            if n != size or h.hexdigest() != digest:
                raise RuntimeError(f"{name} does not match its checksum, so it was discarded")
            tmp.rename(path)
        finally:
            tmp.unlink(missing_ok=True)
    return MODEL_DIR / "kokoro-v1.0.onnx", MODEL_DIR / "voices-v1.0.bin"


class Kokoro:
    def __init__(self) -> None:
        from kokoro_onnx import Kokoro as K
        model, voices = ensure_models()
        self.k = K(str(model), str(voices))
        self.lock = threading.Lock()          # one speech at a time: the model is not for parallel use

    def synth(self, text: str):
        with self.lock:
            samples, rate = self.k.create(text, voice=VOICE, speed=SPEED, lang="en-us")
        return samples, rate


class Engine:
    """Loads the voice in the background (the first start may download it) so the server answers /health at once."""
    def __init__(self, factory=Kokoro) -> None:
        self.voice, self.error = None, ""
        threading.Thread(target=self._load, args=(factory,), daemon=True).start()

    def _load(self, factory) -> None:
        try:
            self.voice = factory()
        except Exception as e:  # noqa: BLE001 - reported by /health
            self.error = f"{type(e).__name__}: {e}"
            print("voice failed to load:", self.error, file=sys.stderr)


def make_handler(engine: Engine, port: int):
    hosts = {f"127.0.0.1:{port}", f"localhost:{port}"}

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *a) -> None:
            pass

        def _send(self, code: int, body: bytes, kind: str = "application/json") -> None:
            self.send_response(code)
            self.send_header("Content-Type", kind)
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
            self.wfile.write(body)

        def _json(self, code: int, obj: dict) -> None:
            self._send(code, json.dumps(obj).encode())

        def _gate(self) -> bool:
            if self.headers.get("Host", "") not in hosts:      # a web page on another name (DNS rebinding) is refused
                self._json(403, {"error": "forbidden"})
                return False
            return True

        def do_GET(self) -> None:
            if not self._gate():
                return
            if self.path == "/health":
                self._json(200, {"ready": engine.voice is not None, "error": engine.error})
            else:
                self._json(404, {"error": "not found"})

        do_PUT = do_DELETE = lambda self: self._json(405, {"error": "method not allowed"}) if self._gate() else None   # noqa: E731

        def do_POST(self) -> None:
            if not self._gate():
                return
            if self.path != "/speak":
                return self._json(404, {"error": "not found"})
            if self.headers.get("Content-Type", "").split(";")[0].strip() != "application/json":
                return self._json(415, {"error": "send JSON"})
            try:
                n = int(self.headers.get("Content-Length", "0"))
                if not 0 < n <= MAX_BODY:
                    raise ValueError
                text = clean(str(json.loads(self.rfile.read(n)).get("text", "")))
            except (ValueError, AttributeError):
                return self._json(400, {"error": "bad request"})
            if not text:
                return self._json(400, {"error": "nothing to say"})
            if engine.voice is None:
                return self._json(503, {"error": engine.error or "the voice is still loading"})
            try:
                samples, rate = engine.voice.synth(text)
            except Exception as e:  # noqa: BLE001
                return self._json(500, {"error": type(e).__name__})
            self._send(200, wav_bytes(samples, rate), "audio/wav")

    return Handler


def main(port: int = PORT) -> int:
    server = ThreadingHTTPServer(("127.0.0.1", port), make_handler(Engine(), port))
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    return 0


if __name__ == "__main__":
    sys.exit(main())
