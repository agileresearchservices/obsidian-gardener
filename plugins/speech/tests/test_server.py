import http.client, json, threading, time, wave, io
from http.server import ThreadingHTTPServer

from gardener_speech import server


class FakeVoice:
    def synth(self, text):
        self.said = text
        return [0.0, 0.5, -0.5, 1.0] * 10, 24000


def start(factory=FakeVoice):
    engine = server.Engine(factory)
    for _ in range(100):
        if engine.voice or engine.error:
            break
        time.sleep(0.01)
    httpd = ThreadingHTTPServer(("127.0.0.1", 0), server.make_handler(engine, 0))
    port = httpd.server_address[1]
    httpd.RequestHandlerClass = server.make_handler(engine, port)
    threading.Thread(target=httpd.serve_forever, daemon=True).start()
    return httpd, port, engine


def call(port, method, path, body=None, headers=None):
    c = http.client.HTTPConnection("127.0.0.1", port)
    h = {"Host": f"127.0.0.1:{port}", **(headers or {})}
    c.request(method, path, body=body, headers=h)
    r = c.getresponse()
    return r.status, r.read(), r.getheader("Content-Type")


def test_speaks_a_reply_as_wav_with_markup_removed():
    httpd, port, engine = start()
    try:
        code, data, kind = call(port, "POST", "/speak", json.dumps({"text": "## Title\n**Bold** and [a link](http://x.example/y) `code` ```\nskip\n```"}), {"Content-Type": "application/json"})
        assert code == 200 and kind == "audio/wav"
        with wave.open(io.BytesIO(data)) as w:
            assert w.getframerate() == 24000 and w.getnchannels() == 1
        assert engine.voice.said == "Title Bold and a link code"
    finally:
        httpd.shutdown()


def test_refuses_another_host_a_wrong_type_and_bad_bodies():
    httpd, port, _ = start()
    try:
        assert call(port, "POST", "/speak", "{}", {"Host": "evil.example", "Content-Type": "application/json"})[0] == 403
        assert call(port, "GET", "/health", headers={"Host": "evil.example"})[0] == 403
        assert call(port, "POST", "/speak", "{}", {"Content-Type": "text/plain"})[0] == 415
        assert call(port, "POST", "/speak", "not json", {"Content-Type": "application/json"})[0] == 400
        assert call(port, "POST", "/speak", json.dumps({"text": "```x```"}), {"Content-Type": "application/json"})[0] == 400
        assert call(port, "PUT", "/speak")[0] == 405
    finally:
        httpd.shutdown()


def test_health_says_when_the_voice_could_not_load():
    def broken():
        raise RuntimeError("no model")
    httpd, port, _ = start(broken)
    try:
        code, data, _ = call(port, "GET", "/health")
        assert code == 200 and json.loads(data) == {"ready": False, "error": "RuntimeError: no model"}
        assert call(port, "POST", "/speak", json.dumps({"text": "hi"}), {"Content-Type": "application/json"})[0] == 503
    finally:
        httpd.shutdown()
