# speechproxy

A small proxy that makes a speech server which only reads and writes WAV usable by any app.

[OpenVINO Model Server](https://github.com/openvinotoolkit/model_server) runs Kokoro and Whisper
on Intel GPUs and NPUs behind OpenAI-compatible endpoints, but it returns speech only as WAV and
transcribes only WAV and MP3. Many apps ask for MP3 speech, and browsers record WebM, Ogg or MP4.
speechproxy sits in front and converts in both directions with ffmpeg.

| Request | What speechproxy does |
| --- | --- |
| `POST /v1/audio/speech` | Asks the server for WAV, then converts to the `response_format` the app wanted: `mp3` (the default, as with OpenAI), `opus`, `aac` or `flac`. `wav` and `pcm` pass through. |
| `POST /v1/audio/transcriptions`, `/v1/audio/translations` | Converts the uploaded audio to 16 kHz mono WAV. WAV and MP3 uploads pass through untouched, as does anything ffmpeg can't read. |
| `GET /v1/audio/voices` | Answers `{"voices": [...]}` from `VOICES`, for servers that can't list their voices. |
| `GET /v1/models` | The models of both servers in one list. |
| `GET /health` | `{"status": "ok"}`, without a key. |
| Anything else | Passed through. |

## Settings

| Variable | Meaning | Default |
| --- | --- | --- |
| `TTS_UPSTREAM` | Address of the text-to-speech server, such as `http://ovms-tts:8000` | none |
| `STT_UPSTREAM` | Address of the speech-to-text server, such as `http://ovms-stt:8000` | none |
| `API_KEY` | When set, every request must carry `Authorization: Bearer <key>`. The header is passed on to the servers, so use the same key there. | none |
| `VOICES` | Voice names, separated by spaces or commas | Kokoro's 28 English voices |
| `PORT` | Port to listen on | `8000` |
| `MAX_BODY_MB` | Largest request accepted | `64` |
| `UPSTREAM_TIMEOUT` | Seconds to wait for a speech server | `300` |

The log shows each request's method, path and status, and nothing else: no keys, text or audio.

## Running it

```yaml
services:
  speechproxy:
    image: ghcr.io/9retirement6irk/speechproxy:latest
    ports: ["8002:8000"]
    environment:
      - TTS_UPSTREAM=http://ovms-tts:8000
      - STT_UPSTREAM=http://ovms-stt:8000
      - API_KEY=${OVMS_API_KEY}
```

[compose.example.yaml](compose.example.yaml) is a whole project: Kokoro and Whisper on OpenVINO
Model Server with speechproxy in front of both.

## Developing

It is one file, `proxy.py`, using only Python's standard library and the `ffmpeg` command.

```bash
python -m unittest -v                # needs ffmpeg
docker build --target test .         # the same tests, inside the image
```

Every push to `main` runs the tests inside the image, then builds it and pushes it to GitHub's
container registry.
