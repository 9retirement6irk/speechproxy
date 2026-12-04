"""speechproxy: makes a speech server that only reads and writes WAV usable by any app.

It sits in front of an OpenAI-compatible speech server, such as OpenVINO Model Server:

- Text-to-speech (POST /v1/audio/speech): asks the server for WAV and converts it to the
  format the app asked for (MP3, Opus, AAC or FLAC).
- Speech-to-text (POST /v1/audio/transcriptions and /translations): converts whatever the
  app recorded (WebM, Ogg, MP4, ...) to 16 kHz mono WAV before the server sees it.
- Voices (GET /v1/audio/voices): answers with the list in VOICES, for servers with none.

Everything else is passed through. Nothing is logged but the method, path and status.
"""

import json
import os
import subprocess
import tempfile
import time
import urllib.error
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

KOKORO_VOICES = (
    "af_heart af_bella af_nicole af_sarah af_sky af_alloy af_aoede af_jessica af_kore af_nova af_river "
    "am_adam am_michael am_liam am_echo am_eric am_fenrir am_onyx am_puck am_santa "
    "bf_emma bf_isabella bf_alice bf_lily bm_george bm_fable bm_lewis bm_daniel"
)

TTS_UPSTREAM = os.environ.get("TTS_UPSTREAM", "").rstrip("/")
STT_UPSTREAM = os.environ.get("STT_UPSTREAM", "").rstrip("/")
API_KEY = os.environ.get("API_KEY", "")
VOICES = [voice for voice in os.environ.get("VOICES", KOKORO_VOICES).replace(",", " ").split() if voice]
PORT = int(os.environ.get("PORT", "8000"))
# The largest request read into memory, in bytes.
MAX_BODY = int(os.environ.get("MAX_BODY_MB", "64")) * 1024 * 1024
UPSTREAM_TIMEOUT = int(os.environ.get("UPSTREAM_TIMEOUT", "300"))
FFMPEG_TIMEOUT = 120

# What ffmpeg writes for each format an app may ask for, and how the answer is labelled.
SPEECH_FORMATS = {
    "mp3": (["-f", "mp3", "-b:a", "96k"], "audio/mpeg"),
    "opus": (["-c:a", "libopus", "-b:a", "48k", "-f", "ogg"], "audio/ogg"),
    "aac": (["-c:a", "aac", "-b:a", "96k", "-f", "adts"], "audio/aac"),
    "flac": (["-f", "flac"], "audio/flac"),
}


def is_wav_or_mp3(audio):
    """Whether the audio is already something every speech server reads."""
    if audio[:4] == b"RIFF" and audio[8:12] == b"WAVE":
        return True
    if audio[:3] == b"ID3":
        return True
    # An MPEG audio frame: eleven set bits, then a layer that is not "reserved".
    return len(audio) > 2 and audio[0] == 0xFF and audio[1] & 0xE0 == 0xE0 and audio[1] & 0x06 != 0


def run_ffmpeg(audio, arguments, suffix):
    """Converts audio through files, since some formats can't be read or written as a stream."""
    with tempfile.TemporaryDirectory() as folder:
        source, target = os.path.join(folder, "in"), os.path.join(folder, "out" + suffix)
        with open(source, "wb") as file:
            file.write(audio)
        try:
            done = subprocess.run(
                ["ffmpeg", "-nostdin", "-loglevel", "error", "-y", "-i", source, "-vn", *arguments, target],
                capture_output=True,
                timeout=FFMPEG_TIMEOUT,
            )
        except (OSError, subprocess.TimeoutExpired):
            return None
        if done.returncode != 0 or not os.path.exists(target):
            return None
        with open(target, "rb") as file:
            return file.read() or None


def to_wav(audio):
    """16 kHz mono 16-bit WAV, which is what Whisper works at."""
    return run_ffmpeg(audio, ["-ac", "1", "-ar", "16000", "-c:a", "pcm_s16le", "-f", "wav"], ".wav")


def boundary_of(content_type):
    for piece in content_type.split(";")[1:]:
        name, _, value = piece.strip().partition("=")
        if name.lower() == "boundary":
            return value.strip('"').encode()
    return None


def split_multipart(body, boundary):
    """The parts of a multipart body as (header bytes, content bytes), or None when malformed."""
    marker = b"--" + boundary
    pieces = body.split(marker)
    if len(pieces) < 3 or not pieces[-1].startswith(b"--"):
        return None
    parts = []
    for piece in pieces[1:-1]:
        if not piece.startswith(b"\r\n") or not piece.endswith(b"\r\n"):
            return None
        headers, separator, content = piece[2:-2].partition(b"\r\n\r\n")
        if not separator:
            return None
        parts.append((headers, content))
    return parts


def join_multipart(parts, boundary):
    out = b""
    for headers, content in parts:
        out += b"--" + boundary + b"\r\n" + headers + b"\r\n\r\n" + content + b"\r\n"
    return out + b"--" + boundary + b"--\r\n"


def is_file_part(headers):
    for line in headers.split(b"\r\n"):
        name, _, value = line.partition(b":")
        if name.strip().lower() == b"content-disposition":
            return b'name="file"' in value or b"name=file" in value
    return False


def with_wav_upload(body, content_type):
    """The upload with its audio as WAV. Unchanged when it already is, or can't be converted."""
    boundary = boundary_of(content_type)
    parts = split_multipart(body, boundary) if boundary else None
    if not parts:
        return body
    changed = False
    for index, (headers, content) in enumerate(parts):
        if not is_file_part(headers) or is_wav_or_mp3(content):
            continue
        wav = to_wav(content)
        if wav is None:
            continue
        parts[index] = (b'Content-Disposition: form-data; name="file"; filename="audio.wav"\r\nContent-Type: audio/wav', wav)
        changed = True
    return join_multipart(parts, boundary) if changed else body


class Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def log_message(self, format, *args):
        # Method, path, status and how long it took only: never headers, text or audio.
        took = "%.1fs" % (time.monotonic() - getattr(self, "started", time.monotonic()))
        print(self.command, self.path.split("?")[0], args[1] if len(args) > 1 else "", took, flush=True)

    def parse_request(self):
        self.started = time.monotonic()
        return super().parse_request()

    def reply(self, status, body, content_type="application/json"):
        if isinstance(body, (dict, list)):
            body = json.dumps(body).encode()
        try:
            self.send_response(status)
            self.send_header("Content-Type", content_type)
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)
        except (BrokenPipeError, ConnectionResetError):
            # The app hung up before the answer was ready, usually because it stopped waiting.
            self.close_connection = True
            print(self.command, self.path.split("?")[0], "the app hung up before the answer was sent", flush=True)

    def allowed(self):
        if not API_KEY or self.headers.get("Authorization", "") == "Bearer " + API_KEY:
            return True
        self.reply(401, {"error": "Unauthorized request due to invalid or missing api-key"})
        return False

    def read_body(self):
        try:
            length = int(self.headers.get("Content-Length") or 0)
        except ValueError:
            length = -1
        if length < 0 or length > MAX_BODY:
            self.close_connection = True
            self.reply(413, {"error": "The request is too large"})
            return None
        return self.rfile.read(length)

    def forward(self, upstream, body=None, content_type=None):
        """Sends this request to a speech server and returns (status, body, content type)."""
        if not upstream:
            return 404, json.dumps({"error": "No speech server is set up for this"}).encode(), "application/json"
        headers = {}
        if content_type or self.headers.get("Content-Type"):
            headers["Content-Type"] = content_type or self.headers["Content-Type"]
        if self.headers.get("Authorization"):
            headers["Authorization"] = self.headers["Authorization"]
        request = urllib.request.Request(upstream + self.path, data=body, headers=headers, method=self.command)
        try:
            with urllib.request.urlopen(request, timeout=UPSTREAM_TIMEOUT) as response:
                return response.status, response.read(), response.headers.get("Content-Type", "application/octet-stream")
        except urllib.error.HTTPError as error:
            return error.code, error.read(), error.headers.get("Content-Type", "application/json")
        except Exception:
            return 502, json.dumps({"error": "The speech server did not answer"}).encode(), "application/json"

    def route(self):
        """Which kind of request this is, and the speech server it belongs to."""
        path = self.path.split("?")[0].rstrip("/")
        if path.endswith("/audio/speech"):
            return "speech", TTS_UPSTREAM
        if path.endswith("/audio/voices"):
            return "voices", TTS_UPSTREAM
        if path.endswith("/audio/transcriptions") or path.endswith("/audio/translations"):
            return "transcribe", STT_UPSTREAM
        if path.endswith("/models"):
            return "models", None
        return "other", TTS_UPSTREAM or STT_UPSTREAM

    def models(self):
        """The models of both speech servers in one list."""
        found, last = [], None
        for upstream in dict.fromkeys(filter(None, (TTS_UPSTREAM, STT_UPSTREAM))):
            last = self.forward(upstream)
            try:
                found += json.loads(last[1]).get("data", []) if last[0] == 200 else []
            except (ValueError, AttributeError):
                pass
        if found or last is None:
            return self.reply(200, {"object": "list", "data": found})
        self.reply(*last)

    def do_GET(self):
        if self.path.split("?")[0] == "/health":
            return self.reply(200, {"status": "ok"})
        if not self.allowed():
            return
        kind, upstream = self.route()
        if kind == "voices":
            return self.reply(200, {"voices": VOICES})
        if kind == "models":
            return self.models()
        self.reply(*self.forward(upstream))

    def do_POST(self):
        if not self.allowed():
            return
        body = self.read_body()
        if body is None:
            return
        kind, upstream = self.route()
        if kind == "transcribe":
            return self.reply(*self.forward(upstream, with_wav_upload(body, self.headers.get("Content-Type", ""))))
        if kind != "speech":
            return self.reply(*self.forward(upstream, body))
        try:
            payload = json.loads(body)
            wanted = str(payload.get("response_format") or "mp3").lower()
        except (ValueError, AttributeError):
            return self.reply(400, {"error": "The request is not a JSON object"})
        if wanted in ("wav", "pcm"):
            return self.reply(*self.forward(upstream, body))
        if wanted not in SPEECH_FORMATS:
            return self.reply(400, {"error": "Unsupported response_format: " + wanted})
        payload["response_format"] = "wav"
        status, audio, content_type = self.forward(upstream, json.dumps(payload).encode(), "application/json")
        if status != 200:
            return self.reply(status, audio, content_type)
        arguments, label = SPEECH_FORMATS[wanted]
        converted = run_ffmpeg(audio, arguments, "." + wanted)
        if converted is None:
            return self.reply(502, {"error": "The audio could not be converted"})
        self.reply(200, converted, label)


def main():
    print("speechproxy listening on", PORT, flush=True)
    print("text-to-speech server:", TTS_UPSTREAM or "(none)", flush=True)
    print("speech-to-text server:", STT_UPSTREAM or "(none)", flush=True)
    ThreadingHTTPServer(("0.0.0.0", PORT), Handler).serve_forever()


if __name__ == "__main__":
    main()
