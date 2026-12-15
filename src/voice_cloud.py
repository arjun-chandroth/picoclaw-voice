"""Optional cloud transcription routes for the PicoClaw voice panel."""
import base64
from concurrent.futures import ThreadPoolExecutor
import io
import json
import os
from pathlib import Path
import re
from threading import Lock
from time import monotonic
from urllib.error import HTTPError
from urllib.request import Request, urlopen
from uuid import uuid4
import wave

root = Path(__file__).resolve().parent
router = "https://openrouter.ai/api/v1"
local_reply_model = "qwen2.5:1.5b"
local_reply_options = {"num_gpu": 0, "num_ctx": 2048}
stt_workers = ThreadPoolExecutor(max_workers=2, thread_name_prefix="voice-api")
health_lock = Lock()
router_paused_until = 0.0


def pause_openrouter():
    global router_paused_until
    with health_lock:
        router_paused_until = max(router_paused_until, monotonic() + 180)


def openrouter_ready():
    with health_lock:
        return monotonic() >= router_paused_until


def router_key():
    env_key = os.environ.get("OPENROUTER_API_KEY", "").strip()
    if env_key:
        return env_key
    path = Path(os.environ.get("PICOCLAW_CONFIG", str(root / "config.json")))
    try:
        config = json.loads(path.read_text())
        return next((row["api_key"] for row in config.get("model_list", [])
                     if row.get("api_base", "").rstrip("/") == router and row.get("api_key")), "")
    except (OSError, ValueError, TypeError):
        return ""


def wav_bytes(pcm):
    buffer = io.BytesIO()
    with wave.open(buffer, "wb") as audio:
        audio.setparams((1, 2, 16000, 0, "NONE", "not compressed"))
        audio.writeframes(pcm)
    return buffer.getvalue()


def transcription_request(provider, key, model, pcm):
    data = wav_bytes(pcm)
    headers = {"Authorization": f"Bearer {key}"}
    if provider == "openrouter":
        endpoint = router + "/audio/transcriptions"
        headers["Content-Type"] = "application/json"
        body = json.dumps({
            "model": model, "language": "en",
            "input_audio": {"data": base64.b64encode(data).decode("ascii"), "format": "wav"},
        }).encode()
    else:
        endpoint = "https://api.openai.com/v1/audio/transcriptions"
        boundary = uuid4().hex
        headers["Content-Type"] = f"multipart/form-data; boundary={boundary}"
        body = (
            f'--{boundary}\r\nContent-Disposition: form-data; name="model"\r\n\r\n{model}\r\n'
            f'--{boundary}\r\nContent-Disposition: form-data; name="language"\r\n\r\nen\r\n'
            f'--{boundary}\r\nContent-Disposition: form-data; name="file"; filename="voice.wav"\r\n'
            'Content-Type: audio/wav\r\n\r\n'
        ).encode() + data + f"\r\n--{boundary}--\r\n".encode()
    return Request(endpoint, body, headers)


class CloudSpeech:
    def __init__(self):
        self.router_key = router_key()
        try:
            from realtime_voice import api_key
            self.openai_key = api_key()
        except (ImportError, OSError, RuntimeError):
            self.openai_key = ""
        self.routes = []
        if self.router_key:
            self.routes.extend([
                ("openrouter", "openai/whisper-large-v3-turbo", self.router_key, 0.80),
                ("openrouter", "openai/gpt-4o-mini-transcribe", self.router_key, 1.05),
            ])
        if self.openai_key:
            self.routes.append(("openai", "gpt-4o-mini-transcribe", self.openai_key, 0.85))
        self.latency = {model: initial for _, model, _, initial in self.routes}
        self.cooldown = {}
        self.inflight = set()
        self.lock = Lock()
        self.last_source = "local"

    def submit(self, pcm):
        with self.lock:
            available = [(provider, model, key) for provider, model, key, _ in self.routes
                         if model not in self.inflight and self.cooldown.get(model, 0) <= monotonic()
                         and (provider != "openrouter" or openrouter_ready())]
            if not available:
                return None
            provider, model, key = min(available, key=lambda route: self.latency[route[1]])
            self.inflight.add(model)
        future = stt_workers.submit(self.recognize, provider, model, key, pcm)
        future.add_done_callback(lambda _: self.done(model))
        return future

    def done(self, model):
        with self.lock:
            self.inflight.discard(model)

    def recognize(self, provider, model, key, pcm):
        start = monotonic()
        try:
            request = transcription_request(provider, key, model, pcm)
            with urlopen(request, timeout=2.5) as response:
                payload = json.loads(response.read(64 * 1024))
            text = payload.get("text", "")
            if not isinstance(text, str):
                return ""
            text = text.strip()
            words = re.findall(r"\b\w+\b", text)
            if (not words or re.fullmatch(r"[\[(].+[\])]", text)
                    or len(words) > max(6, len(pcm) // 4000 + 5)):
                return ""
            with self.lock:
                self.latency[model] = 0.6 * (monotonic() - start) + 0.4 * self.latency[model]
            return text
        except HTTPError as error:
            if provider == "openrouter" and error.code == 402:
                pause_openrouter()
                print("Voice API: OpenRouter credit limit. Local transcription is still running.", flush=True)
            with self.lock:
                self.cooldown[model] = monotonic() + (180 if error.code in {401, 402, 403} else 25)
        except (OSError, TypeError, ValueError):
            with self.lock:
                self.cooldown[model] = monotonic() + 25
        return ""


def warm_local_reply():
    body = json.dumps({"model": local_reply_model, "keep_alive": "15m",
                       "options": local_reply_options}).encode()
    request = Request("http://127.0.0.1:11434/api/generate", body, {"Content-Type": "application/json"})
    try:
        with urlopen(request, timeout=14) as response:
            response.read(2048)
    except (OSError, ValueError):
        pass
