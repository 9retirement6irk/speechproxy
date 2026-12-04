"""Runs the proxy against a stand-in speech server. Needs ffmpeg."""

import json
import math
import struct
import subprocess
import tempfile
import threading
import unittest
import urllib.error
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import proxy


def wav(seconds=0.5, rate=24000):
    data = b"".join(struct.pack("<h", int(9000 * math.sin(i * 0.05))) for i in range(int(rate * seconds)))
    header = b"RIFF" + struct.pack("<I", 36 + len(data)) + b"WAVEfmt " + struct.pack("<IHHIIHH", 16, 1, 1, rate, rate * 2, 2, 16)
    return header + b"data" + struct.pack("<I", len(data)) + data


def webm():
    """A short WebM recording, as a browser makes."""
    with tempfile.NamedTemporaryFile(suffix=".wav") as source, tempfile.NamedTemporaryFile(suffix=".webm") as target:
        source.write(wav(1, 48000))
        source.flush()
        subprocess.run(["ffmpeg", "-loglevel", "error", "-y", "-i", source.name, "-c:a", "libopus", target.name], check=True)
        return target.read()


class FakeSpeechServer(BaseHTTPRequestHandler):
    """Reads and writes WAV only, as OpenVINO Model Server does, and remembers what it was sent."""

    seen = []

    def log_message(self, *args):
        pass

    def answer(self, status, body, content_type="application/json"):
        self.send_response(status)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self):
        self.answer(200, json.dumps({"data": [{"id": "kokoro"}]}).encode())

    def do_POST(self):
        body = self.rfile.read(int(self.headers["Content-Length"]))
        FakeSpeechServer.seen.append((self.path, self.headers.get("Content-Type", ""), self.headers.get("Authorization"), body))
        if self.path.endswith("/audio/speech"):
            payload = json.loads(body)
            if payload.get("response_format") not in ("wav", "pcm"):
                return self.answer(400, b'{"error":"Unsupported response_format"}')
            if payload.get("voice") == "nobody":
                return self.answer(404, b'{"error":"voice not found"}')
            return self.answer(200, wav(), "audio/wav")
        parts = proxy.split_multipart(body, proxy.boundary_of(self.headers["Content-Type"]))
        audio = next(content for headers, content in parts if proxy.is_file_part(headers))
        if not proxy.is_wav_or_mp3(audio):
            return self.answer(400, b'{"error":"not valid wav nor mp3"}')
        self.answer(200, b'{"text":"hello"}')


def serve(handler):
    server = ThreadingHTTPServer(("127.0.0.1", 0), handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    return server


def multipart(audio, filename, content_type):
    boundary = b"----test1234"
    parts = [
        (b'Content-Disposition: form-data; name="model"', b"whisper-turbo"),
        (b'Content-Disposition: form-data; name="file"; filename="' + filename + b'"\r\nContent-Type: ' + content_type, audio),
        (b'Content-Disposition: form-data; name="language"', b"en"),
    ]
    return proxy.join_multipart(parts, boundary), "multipart/form-data; boundary=" + boundary.decode()


class ProxyTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.upstream = serve(FakeSpeechServer)
        address = "http://127.0.0.1:%d" % cls.upstream.server_port
        proxy.TTS_UPSTREAM = proxy.STT_UPSTREAM = address
        proxy.API_KEY = "test-key"
        proxy.VOICES = ["af_heart", "bm_george"]
        cls.server = serve(proxy.Handler)
        cls.base = "http://127.0.0.1:%d" % cls.server.server_port

    @classmethod
    def tearDownClass(cls):
        cls.server.shutdown()
        cls.upstream.shutdown()

    def setUp(self):
        FakeSpeechServer.seen.clear()

    def call(self, path, body=None, content_type="application/json", key="test-key"):
        headers = {"Content-Type": content_type}
        if key:
            headers["Authorization"] = "Bearer " + key
        request = urllib.request.Request(self.base + path, data=body, headers=headers)
        try:
            with urllib.request.urlopen(request) as response:
                return response.status, response.read(), response.headers.get("Content-Type")
        except urllib.error.HTTPError as error:
            return error.code, error.read(), error.headers.get("Content-Type")

    def speak(self, **extra):
        return self.call("/v1/audio/speech", json.dumps({"model": "kokoro", "voice": "af_heart", "input": "hi", **extra}).encode())

    def test_speech_is_converted_to_the_format_asked_for(self):
        status, audio, content_type = self.speak(response_format="mp3")
        self.assertEqual((status, content_type), (200, "audio/mpeg"))
        self.assertTrue(proxy.is_wav_or_mp3(audio) and audio[:4] != b"RIFF")
        self.assertEqual(json.loads(FakeSpeechServer.seen[-1][3])["response_format"], "wav")

        status, audio, content_type = self.speak(response_format="opus")
        self.assertEqual((status, content_type, audio[:4]), (200, "audio/ogg", b"OggS"))
        self.assertEqual(self.speak(response_format="aac")[2], "audio/aac")
        self.assertEqual(self.speak(response_format="flac")[1][:4], b"fLaC")

    def test_speech_is_mp3_when_no_format_is_named_as_openai_does(self):
        self.assertEqual(self.speak()[2], "audio/mpeg")

    def test_wav_speech_and_errors_pass_through(self):
        status, audio, content_type = self.speak(response_format="wav")
        self.assertEqual((status, content_type, audio[:4]), (200, "audio/wav", b"RIFF"))
        self.assertEqual(self.speak(voice="nobody")[0], 404)
        self.assertEqual(self.speak(response_format="midi")[0], 400)
        self.assertEqual(self.call("/v1/audio/speech", b"not json")[0], 400)

    def test_a_browser_recording_reaches_the_server_as_16k_mono_wav(self):
        body, content_type = multipart(webm(), b"voice-note.webm", b"audio/webm")
        status, answer, _ = self.call("/v1/audio/transcriptions", body, content_type)
        self.assertEqual((status, json.loads(answer)), (200, {"text": "hello"}))

        path, sent_type, authorization, sent = FakeSpeechServer.seen[-1]
        self.assertEqual((path, sent_type, authorization), ("/v1/audio/transcriptions", content_type, "Bearer test-key"))
        parts = proxy.split_multipart(sent, proxy.boundary_of(sent_type))
        self.assertEqual([content for _, content in parts if len(content) < 20], [b"whisper-turbo", b"en"])
        headers, audio = parts[1]
        self.assertIn(b'filename="audio.wav"', headers)
        self.assertEqual((audio[:4], audio[8:12]), (b"RIFF", b"WAVE"))
        channels, rate = struct.unpack("<HI", audio[22:28])
        self.assertEqual((channels, rate), (1, 16000))

    def test_wav_and_unreadable_uploads_are_sent_as_they_are(self):
        body, content_type = multipart(wav(), b"note.wav", b"audio/wav")
        self.assertEqual(self.call("/v1/audio/transcriptions", body, content_type)[0], 200)
        self.assertEqual(FakeSpeechServer.seen[-1][3], body)

        body, content_type = multipart(b"this is not audio at all", b"note.webm", b"audio/webm")
        self.assertEqual(self.call("/v1/audio/transcriptions", body, content_type)[0], 400)
        self.assertEqual(FakeSpeechServer.seen[-1][3], body)

    def test_voices_models_and_health(self):
        self.assertEqual(json.loads(self.call("/v1/audio/voices")[1]), {"voices": ["af_heart", "bm_george"]})
        self.assertEqual(json.loads(self.call("/v1/models")[1])["data"], [{"id": "kokoro"}])
        self.assertEqual(self.call("/health", key=None)[0], 200)

    def test_a_wrong_or_missing_key_is_refused_before_anything_is_sent(self):
        self.assertEqual(self.call("/v1/audio/voices", key=None)[0], 401)
        self.assertEqual(self.call("/v1/audio/speech", b"{}", key="wrong")[0], 401)
        self.assertEqual(FakeSpeechServer.seen, [])

    def test_recognises_wav_and_mp3(self):
        self.assertTrue(proxy.is_wav_or_mp3(wav()))
        self.assertTrue(proxy.is_wav_or_mp3(b"ID3\x04\x00"))
        self.assertTrue(proxy.is_wav_or_mp3(b"\xff\xfb\x90\x00"))
        self.assertFalse(proxy.is_wav_or_mp3(b"\x1aE\xdf\xa3webm"))
        self.assertFalse(proxy.is_wav_or_mp3(b"OggS"))
        self.assertFalse(proxy.is_wav_or_mp3(b""))


if __name__ == "__main__":
    unittest.main()
