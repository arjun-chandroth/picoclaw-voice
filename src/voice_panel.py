"""GTK voice panel for the local PicoClaw console."""
from collections import deque
from contextlib import contextmanager
from concurrent.futures import FIRST_COMPLETED, ThreadPoolExecutor, wait
from functools import lru_cache
from itertools import chain
import json
import logging
from math import isqrt
import os
from pathlib import Path
from queue import Empty, Full, Queue, SimpleQueue
import re
import selectors
from struct import iter_unpack
import subprocess
import sys
from threading import Event, Lock, Thread
import time

import gi
gi.require_version("Gtk", "3.0")
gi.require_version("Gdk", "3.0")
from gi.repository import Gdk, GLib, Gtk

from voice_audio import AudioRoute, echo_route, microphone, monitor_interrupt
from voice_session import microphone_muted, set_microphone_muted

root = Path(__file__).resolve().parent
sys.path[:0] = [str(root / name) for name in ("voice-deps", "whisper-deps", "moonshine-deps", "kokoro-deps")]
from vosk import KaldiRecognizer, Model, SetLogLevel

rate = 16000
frame_ms = 20
frame_bytes = rate * frame_ms * 2 // 1000
record_command = ["parecord", "--raw", f"--rate={rate}", "--channels=1", "--format=s16le",
                  "--latency-msec=40", "--process-time-msec=20"]
speech_lock = Lock()
quick_phrases = {"who are you", "what time is it", "what is the time", "what day is it", "hello", "hi", "voice mode off"}
unfinished_words = {"a", "about", "and", "at", "but", "for", "in", "me", "of", "on",
                    "or", "search", "show", "the", "to", "with"}


def complete_text(text):
    words = re.findall(r"\b[\w']+\b", text.casefold())
    return len(words) >= 3 and words[-1] not in unfinished_words

transcriber = ThreadPoolExecutor(max_workers=1, thread_name_prefix="voice-decode")
stream_decoder = ThreadPoolExecutor(max_workers=1, thread_name_prefix="voice-stream")


def microphone_frames(stop, until, device=None):
    yield from microphone(stop, time.monotonic, until, record_command, device)


def collect_utterance(frames, detector, preview=None, quick=None, online=None, metrics=None, caption=None):
    lead_in = deque(maxlen=15)
    recent = deque(maxlen=8)
    utterance = []
    quiet_frames = 0
    voiced_frames = 0
    noise_level = 30.0
    speech_level = 0.0
    quick_text = []
    preview_at = 7
    candidate_job = None
    for frame in frames:
        energy = isqrt(sum(value * value for (value,) in iter_unpack("<h", frame)) // (frame_bytes // 2))
        detected = detector.is_speech(frame, rate)
        speech = detected and energy >= max(45, noise_level * 1.9, speech_level * 0.055)
        if speech:
            speech_level = max(energy, speech_level * 0.975)
            if metrics is not None:
                metrics["last_speech"] = time.monotonic()
        elif not utterance and not detected:
            noise_level += (energy - noise_level) * 0.08
        if not utterance:
            lead_in.append(frame)
            recent.append(speech)
            if sum(recent) < 4:
                continue
            utterance.extend(lead_in)
            voiced_frames = sum(recent)
            leading_audio = b"".join(lead_in)
            if quick is not None:
                quick.AcceptWaveform(leading_audio)
            if online is not None:
                online.feed(leading_audio)
            if caption is not None:
                caption(leading_audio)
            continue
        utterance.append(frame)
        if caption is not None:
            caption(frame)
        if online is not None:
            online.feed(frame)
        if quick is not None and quick.AcceptWaveform(frame):
            quick_text.append(json.loads(quick.Result()).get("text", ""))
        voiced_frames += int(speech)
        if preview is not None and speech and quiet_frames >= preview_at:
            preview(None)
            candidate_job = None
        quiet_frames = 0 if speech else quiet_frames + 1
        if quick is not None and quiet_frames == 23:
            partial = json.loads(quick.PartialResult()).get("partial", "")
            candidate = " ".join(filter(None, [*quick_text, partial]))
            if candidate in quick_phrases:
                return candidate
        if preview is not None and quiet_frames == preview_at and voiced_frames >= 6:
            candidate_job = preview(b"".join(utterance[:-2]))
        if quiet_frames >= 24 and candidate_job is not None and candidate_job.done():
            try:
                if complete_text(candidate_job.result()):
                    break
            except (RuntimeError, OSError, ValueError):
                candidate_job = None
        if quiet_frames >= 49 or len(utterance) >= 800:
            break
    if voiced_frames < 6:
        return b""
    trailing = max(0, quiet_frames - 8)
    return b"".join(utterance[:-trailing] if trailing else utterance)


@lru_cache(maxsize=1)
def streaming_model():
    pointer = root / "moonshine-small-model.path"
    if not pointer.is_file():
        return None
    try:
        from moonshine_voice import ModelArch, Transcriber
    except ImportError:
        return None
    model = Path(pointer.read_text().strip())
    if not model.is_dir():
        return None
    return Transcriber(
        model_path=model, model_arch=ModelArch.SMALL_STREAMING, update_interval=0.65,
        options={"vad_threshold": 0, "return_audio_data": False, "transcription_interval": 0.65,
                 "keyterms": "Chrome, Firefox, PicoClaw, Kerala, Onshape, Ubuntu"},
    )


class StreamingTranscript:
    def __init__(self, engine, progress=None):
        self.engine = engine
        self.progress = progress
        self.audio = SimpleQueue()
        self.stop = Event()
        self.paused = Event()
        self.lines = {}
        self.text = ""
        self.pending = bytearray()
        self.job = None
        self.sealed = False

    def update(self, event):
        line = getattr(event, "line", None)
        if line is not None and line.text.strip():
            self.lines[line.line_id] = line.text.strip()
            text = remove_transcript_loops(" ".join(self.lines.values()))
            if text != self.text:
                self.text = text
                if self.progress is not None and not self.stop.is_set():
                    self.progress(text)

    def feed(self, pcm):
        if self.sealed or self.stop.is_set():
            return
        self.pending.extend(pcm)
        if len(self.pending) >= frame_bytes * 8:
            self.flush()

    def flush(self):
        if self.pending:
            if self.job is None:
                self.job = stream_decoder.submit(self.decode)
            self.audio.put(bytes(self.pending))
            self.pending.clear()

    def decode(self):
        import numpy as np
        stream = self.engine.create_stream()
        stream.add_listener(self.update)
        stream.start()
        try:
            while not self.stop.is_set():
                if self.paused.is_set():
                    self.stop.wait(0.025)
                    continue
                audio = self.audio.get()
                if audio is None:
                    if self.stop.is_set():
                        return ""
                    final = stream.stop()
                    if final is not None:
                        for line in final.lines:
                            if line.text.strip():
                                self.lines[line.line_id] = line.text.strip()
                    return remove_transcript_loops(" ".join(self.lines.values()))
                samples = np.frombuffer(audio, dtype="<i2").astype(np.float32) / 32768.0
                stream.add_audio(samples, rate)
            return ""
        finally:
            stream.close()

    def result(self):
        return self.text

    def complete_phrase(self, text=None):
        if self.stop.is_set():
            return False
        return complete_text(self.text if text is None else text)

    def finish(self):
        if self.stop.is_set():
            return None
        self.paused.clear()
        if not self.sealed:
            self.flush()
            self.sealed = True
            self.audio.put(None)
        return self.job

    def close(self):
        self.stop.set()
        self.audio.put(None)


@lru_cache(maxsize=1)
def small_recognition_model():
    SetLogLevel(-1)
    return Model(str(root / "vosk-model-small-en-us-0.15"))


@lru_cache(maxsize=1)
def cpu_recognition_model():
    from faster_whisper import WhisperModel
    return WhisperModel(str(root / "whisper-base-en"), device="cpu", compute_type="int8",
                        cpu_threads=6, local_files_only=True)


def load_cuda_libraries():
    from ctypes import CDLL, RTLD_GLOBAL
    packages = root / "cuda-voice-deps" / "nvidia"
    for package, name in (("cublas", "libcublasLt.so.12"), ("cublas", "libcublas.so.12"),
                          ("cudnn", "libcudnn.so.9")):
        library = packages / package / "lib" / name
        if not library.is_file() and package == "cublas":
            library = Path("/usr/local/lib/ollama") / name
        CDLL(str(library) if library.is_file() else name, mode=RTLD_GLOBAL)


@lru_cache(maxsize=1)
def recognition_model():
    from ctranslate2 import get_cuda_device_count
    from faster_whisper import WhisperModel
    try:
        if get_cuda_device_count():
            load_cuda_libraries()
            for directory in ("whisper-small-en", "whisper-base-en"):
                path = root / directory
                if (path / "model.bin").is_file():
                    model = WhisperModel(str(path), device="cuda", compute_type="int8_float16",
                                         local_files_only=True)
                    # Exercise CUDA before advertising a usable recognizer.
                    transcribe_audio(model, bytes(rate))
                    logging.getLogger(__name__).info("Whisper recognizer: CUDA (%s)", directory)
                    return model
    except (RuntimeError, OSError, ValueError) as error:
        logging.getLogger(__name__).warning("Whisper CUDA unavailable, using CPU: %s", error)
    model = cpu_recognition_model()
    transcribe_audio(model, bytes(rate))
    return model


def remove_transcript_loops(text):
    words = text.split()
    keys = [re.sub(r"[^\w']", "", word.casefold()) for word in words]
    cleaned = []
    index = 0
    while index < len(words):
        for size in range(1, min(12, (len(words) - index) // 3) + 1):
            pattern = keys[index:index + size]
            if not all(pattern) or keys[index + size:index + size * 3] != pattern * 2:
                continue
            end = index + size * 3
            while keys[end:end + size] == pattern:
                end += size
            cleaned.extend(words[index:index + size])
            index = end
            break
        else:
            cleaned.append(words[index])
            index += 1
    return " ".join(cleaned)


def transcribe_with_fallback(model, audio):
    global cuda_failed
    if model.model.device != "cuda":
        return transcribe_audio(model, audio)
    if not cuda_failed:
        try:
            return transcribe_audio(model, audio)
        except (RuntimeError, OSError) as error:
            cuda_failed = True
            logging.getLogger(__name__).warning("Whisper CUDA failed during speech, using CPU: %s", error)
    return transcribe_audio(cpu_recognition_model(), audio)


cuda_failed = False


def whisper_label(model):
    return "Whisper · RTX GPU" if model.model.device == "cuda" and not cuda_failed else "Whisper · CPU"


def transcribe_audio(model, audio):
    import numpy as np
    samples = np.frombuffer(audio, dtype="<i2").astype(np.float32) / 32768.0
    token_limit = max(14, min(100, round(len(samples) / rate * 9) + 8))
    segments, _ = model.transcribe(
        samples, language="en", beam_size=3, temperature=0.0,
        condition_on_previous_text=False, without_timestamps=True,
        no_repeat_ngram_size=5, repetition_penalty=1.12, max_new_tokens=token_limit,
    )
    transcript = " ".join(segment.text.strip() for segment in segments
                          if segment.avg_logprob >= -1.15 and segment.no_speech_prob < 0.75)
    return remove_transcript_loops(transcript)


def first_transcript(jobs, stop):
    active = {job: (name, validate) for name, job, validate in jobs if job is not None}
    deadline = time.monotonic() + 3.5
    preferred = next(iter(active), None)
    fallback = None
    try:
        while active and not stop.is_set() and time.monotonic() < deadline:
            ready, _ = wait(active, timeout=0.08, return_when=FIRST_COMPLETED)
            for job in tuple(active):
                if job not in ready:
                    continue
                name, validate = active.pop(job)
                try:
                    text = job.result()
                except Exception:
                    continue
                if isinstance(text, str):
                    text = remove_transcript_loops(text)
                    if text and validate(text):
                        if job is preferred or preferred not in active:
                            return name, text
                        if fallback is None:
                            fallback = (name, text)
                            deadline = min(deadline, time.monotonic() + 0.60)
            if fallback is not None and preferred not in active:
                return fallback
        return (fallback or ("", "")) if not stop.is_set() else ("", "")
    finally:
        for job in active:
            job.cancel()


def cpu_captions(progress):
    decoder = KaldiRecognizer(small_recognition_model(), rate)
    pending = bytearray()
    final = []
    previous = ""

    def feed(frame):
        nonlocal previous
        pending.extend(frame)
        if len(pending) < frame_bytes * 10:
            return
        if decoder.AcceptWaveform(bytes(pending)):
            final.append(json.loads(decoder.Result()).get("text", ""))
            fragment = ""
        else:
            fragment = json.loads(decoder.PartialResult()).get("partial", "")
        pending.clear()
        text = " ".join(filter(None, [*final, fragment]))
        if text and text != previous:
            previous = text
            progress(text)

    return feed


def capture(model, stop, wake=False, cloud=None, device=None, prefix=(), progress=None, metrics=None):
    from contextlib import closing, nullcontext
    deadline = time.monotonic() + 600 if wake else float("inf")
    pending = None
    remote = None
    streaming = streaming_model() if not wake and whisper_label(model) == "Whisper · RTX GPU" else None
    online = StreamingTranscript(streaming, progress) if streaming is not None else None

    def preview(audio):
        nonlocal pending
        if pending is not None:
            pending.cancel()
        if online is not None:
            if audio is None:
                online.paused.clear()
            else:
                online.paused.set()
        pending = transcriber.submit(transcribe_with_fallback, model, audio) if audio is not None else None
        return pending

    with closing(online) if online is not None else nullcontext():
        source = microphone_frames(stop, deadline, device) if device else microphone_frames(stop, deadline)
        with closing(source) as frames:
            if wake:
                grammar = json.dumps(["voice mode", "[unk]"])
                decoder = KaldiRecognizer(model, rate, grammar)
                for frame in frames:
                    if decoder.AcceptWaveform(frame):
                        text = json.loads(decoder.Result()).get("text", "")
                        if "voice mode" in text:
                            return text
                return ""
            from webrtcvad import Vad
            grammar = json.dumps(sorted(quick_phrases) + ["[unk]"])
            quick = KaldiRecognizer(small_recognition_model(), rate, grammar)
            caption = cpu_captions(progress) if progress is not None and online is None else None
            audio = collect_utterance(chain(prefix, frames), Vad(2), preview, quick, online, metrics, caption)
        if stop.is_set() or not audio or isinstance(audio, str):
            for job in (pending, remote):
                if job is not None:
                    job.cancel()
            if cloud is not None:
                cloud.last_source = "local quick recognition"
            return audio if isinstance(audio, str) and not stop.is_set() else ""
        def plausible(text):
            words = re.findall(r"\b[\w']+\b", text)
            return bool(words) and len(words) <= max(5, len(audio) // 4000 + 5)

        if pending is None:
            pending = transcriber.submit(transcribe_with_fallback, model, audio)
        # Streaming ASR supplies live captions without competing for the CPU
        # while the primary recognizer finishes the turn.
        if online is not None:
            online.paused.set()
        end = time.monotonic() + 1.9
        while not pending.done() and not stop.is_set() and time.monotonic() < end:
            wait((pending,), timeout=0.025)
        if stop.is_set():
            pending.cancel()
            return ""
        if pending.done():
            try:
                first = pending.result()
            except (OSError, RuntimeError, ValueError):
                first = ""
            if first and plausible(first):
                source = whisper_label(model)
                if cloud is not None:
                    cloud.last_source = source
                if metrics is not None:
                    metrics["asr_ready"] = time.monotonic()
                    metrics["recognizer"] = source
                return first
        if online is None and (engine := streaming_model()) is not None:
            online = StreamingTranscript(engine)
            online.feed(audio)
        live = online.finish() if online is not None else None
        if cloud is not None:
            remote = cloud.submit(audio)

        jobs = [
            ("local Whisper", pending, plausible),
            ("local Moonshine", live, lambda text: plausible(text) and online.complete_phrase(text)),
            ("online speech API", remote, plausible),
        ]
        try:
            source, result = first_transcript(jobs, stop)
        finally:
            if online is not None:
                online.close()
        if source == "local Whisper":
            source = whisper_label(model)
        if cloud is not None:
            cloud.last_source = source
        if metrics is not None:
            metrics["asr_ready"] = time.monotonic()
            metrics["recognizer"] = source
        return result or None


@lru_cache(maxsize=1)
def speech_voice():
    from piper import PiperVoice
    return PiperVoice.load(root / "voices/en_US-lessac-medium.onnx")


def spoken_text(text):
    text = re.sub(r"!?(?:\[([^\]]+)\])\(https?://[^\s)]+\)", r"\1", text)
    text = re.sub(r"(?m)^\s*(?:#{1,6}\s+|[-*]\s+)", "", text)
    text = text.replace("**", "").replace("`", "")
    text = re.sub(r"\s+", " ", text).strip()
    if len(text) > 2400:
        text = text[:2400].rsplit(" ", 1)[0] + "."
    return text


def warm_speech():
    try:
        with speech_lock:
            speech_voice()
    except (OSError, RuntimeError, ImportError):
        pass


@lru_cache(maxsize=1)
def kokoro_voice():
    from kokoro_onnx import Kokoro
    from onnxruntime import InferenceSession, SessionOptions
    assets = root / "voices/kokoro"
    options = SessionOptions()
    options.intra_op_num_threads = 4
    options.inter_op_num_threads = 1
    session = InferenceSession(str(assets / "kokoro-v1.0.int8.onnx"), sess_options=options,
                               providers=["CPUExecutionProvider"])
    return Kokoro.from_session(session, str(assets / "voices-v1.0.bin"))


def speech_pcm(text, engine):
    clean = spoken_text(text)
    if not clean:
        return
    if engine == "Kokoro":
        import numpy as np
        samples, rate = kokoro_voice().create(clean, voice="af_heart", speed=1.07, lang="en-us")
        yield (np.clip(samples, -1, 1) * 32767).astype("<i2").tobytes(), rate
        return
    from piper import SynthesisConfig
    synthesizer = speech_voice()
    pace = SynthesisConfig(length_scale=synthesizer.config.length_scale * 0.90)
    for chunk in synthesizer.synthesize(clean, syn_config=pace):
        yield chunk.audio_int16_bytes, chunk.sample_rate


@contextmanager
def prefetch(produce, cancel, name):
    """Overlap adjacent streaming stages with bounded lookahead."""
    pending = Queue(maxsize=3)
    closed = Event()
    done = Event()
    errors = []

    def transfer():
        try:
            for item in produce():
                while not cancel.is_set() and not closed.is_set():
                    try:
                        pending.put(item, timeout=0.025)
                        break
                    except Full:
                        continue
                else:
                    break
        except Exception as error:
            errors.append(error)
        finally:
            done.set()

    def receive():
        while not cancel.is_set() and not closed.is_set():
            try:
                yield pending.get(timeout=0.025)
            except Empty:
                if done.is_set() and pending.empty():
                    if errors:
                        raise errors[0]
                    return

    Thread(target=transfer, daemon=True, name=name).start()
    try:
        yield receive()
    finally:
        closed.set()


def play_sentences(sentences, cancel, route, engine="Piper", first_audio=None, on_sentence=None, reference=None):
    def render():
        # Inference can continue while the synthesizer works on the current clause.
        with prefetch(lambda: sentences, cancel, "voice-reply-stream") as chunks:
            for sentence in chunks:
                for pcm, sample_rate in speech_pcm(sentence, engine):
                    yield sentence, pcm, sample_rate
                    sentence = None

    with prefetch(render, cancel, "voice-speech-stream") as audio:
        return play_pcm(audio, cancel, route, first_audio, on_sentence, reference)


def play_pcm(audio, cancel, route, first_audio, on_sentence, reference):
    player = None
    audible = False
    try:
        for sentence, pcm, rate in audio:
            if cancel.is_set():
                break
            if sentence is not None and on_sentence is not None:
                on_sentence(sentence)
            if player is None:
                args = ["paplay", "--raw", f"--rate={rate}", "--channels=1", "--format=s16le",
                        "--latency-msec=45"]
                if route.sink:
                    args.append(f"--device={route.sink}")
                player = subprocess.Popen(args, stdin=subprocess.PIPE, bufsize=0,
                                          stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
                os.set_blocking(player.stdin.fileno(), False)
            with selectors.DefaultSelector() as writable:
                writable.register(player.stdin, selectors.EVENT_WRITE)
                remaining = memoryview(pcm)
                while remaining and not cancel.is_set():
                    if player.poll() is not None:
                        return False
                    if not writable.select(0.05):
                        continue
                    try:
                        written = os.write(player.stdin.fileno(), remaining)
                    except BlockingIOError:
                        continue
                    if written and reference is not None:
                        reference.add(remaining[:written], rate)
                    remaining = remaining[written:]
                    if written and not audible:
                        audible = True
                        if first_audio is not None:
                            first_audio()
        if player is None:
            return False
        player.stdin.close()
        deadline = time.monotonic() + 15
        while player.poll() is None:
            if cancel.wait(0.05) or time.monotonic() >= deadline:
                return False
        return player.returncode == 0 and not cancel.is_set()
    except (OSError, ValueError, RuntimeError, ImportError):
        return False
    finally:
        if player is not None:
            if player.poll() is None:
                player.terminate()
                try:
                    player.wait(timeout=0.5)
                except subprocess.TimeoutExpired:
                    player.kill()
                    player.wait()
            player.stdin.close()


def speak(text, cancel=None):
    return play_sentences([text], cancel or Event(), AudioRoute())


class VoicePanel:
    def __init__(self, reply, wake, cloud=None, greet=False, on_listening=None, route=None):
        from voice_chat import TurnRouter
        self.router = TurnRouter(reply)
        self.reply = reply
        self.cloud = cloud
        self.greet = greet
        self.on_listening = on_listening
        self.route = route or AudioRoute()
        self.model = None
        self.stop = Event()
        self.turn = Event()
        self.wake = wake
        self.mode = "loading"
        self.worker = None
        self.prefix = ()
        self.metrics = {}
        self.audio_failures = 0
        self.engine = "Piper"
        self.window = Gtk.Window(title="PicoClaw Voice", decorated=False)
        self.window.set_default_size(388, 338)
        self.window.set_keep_above(True)
        self.window.connect("delete-event", self.close)
        self.window.connect("key-press-event", self.escape)
        self.window.connect("realize", self.position)
        css = Gtk.CssProvider()
        css.load_from_data(b"""
          #picoclaw-panel { background: #171e29; color: #f0f5fc; }
          #picoclaw-panel label { color: #f0f5fc; }
          #picoclaw-panel .muted { color: #a8b6cb; }
          #picoclaw-panel .live { color: #7ce7ca; }
          #picoclaw-panel button { border-radius: 8px; }
        """)
        self.window.set_name("picoclaw-panel")
        Gtk.StyleContext.add_provider_for_screen(Gdk.Screen.get_default(), css,
                                                 Gtk.STYLE_PROVIDER_PRIORITY_APPLICATION)
        layout = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=12)
        layout.set_border_width(16)
        self.window.add(layout)
        top = Gtk.Box(spacing=8)
        self.mic = Gtk.Image.new_from_icon_name("audio-input-microphone-symbolic", Gtk.IconSize.BUTTON)
        top.pack_start(self.mic, False, False, 0)
        title = Gtk.Label()
        title.set_markup("<b>PicoClaw Voice</b>")
        top.pack_start(title, True, True, 0)
        self.mute = Gtk.ToggleButton(label="Mute")
        self.mute.set_active(microphone_muted())
        self.mute.connect("toggled", self.toggle_mute)
        top.pack_end(self.mute, False, False, 0)
        close = Gtk.Button.new_from_icon_name("window-close-symbolic", Gtk.IconSize.BUTTON)
        close.set_tooltip_text("Close voice mode")
        close.get_accessible().set_name("Close voice mode")
        close.connect("clicked", self.close)
        top.pack_end(close, False, False, 0)
        self.stop_speaking = Gtk.Button(label="Stop")
        self.stop_speaking.set_tooltip_text("Stop the current reply")
        self.stop_speaking.set_sensitive(False)
        self.stop_speaking.connect("clicked", lambda *_: self.turn.set())
        top.pack_end(self.stop_speaking, False, False, 0)
        layout.pack_start(top, False, False, 0)
        self.status = self.label("Starting")
        self.status.get_style_context().add_class("live")
        layout.pack_start(self.status, False, False, 0)
        self.model_status = self.label("Speech recognition · local")
        self.quality = self.label("Speak to interrupt" if self.route.isolated_output else "Speaker mode · Stop to interrupt playback")
        self.latency = self.label("Latency · —")
        for label in (self.model_status, self.quality, self.latency):
            label.get_style_context().add_class("muted")
            layout.pack_start(label, False, False, 0)
        if (root / "voices/kokoro/kokoro-v1.0.int8.onnx").is_file():
            voice = Gtk.ComboBoxText()
            voice.append("Piper", "Voice · Piper (fast)")
            voice.append("Kokoro", "Voice · Kokoro (natural)")
            voice.set_active_id(self.engine)
            voice.connect("changed", self.select_voice)
            layout.pack_start(voice, False, False, 0)
        frame = Gtk.ScrolledWindow()
        self.transcript = Gtk.TextView(editable=False, cursor_visible=False, wrap_mode=Gtk.WrapMode.WORD_CHAR)
        self.transcript.set_left_margin(8)
        self.transcript.set_right_margin(8)
        self.transcript.get_buffer().set_text("Say something when the microphone is listening.")
        frame.add(self.transcript)
        layout.pack_start(frame, True, True, 0)

    @staticmethod
    def label(text):
        label = Gtk.Label(label=text)
        label.set_xalign(0)
        label.set_line_wrap(True)
        return label

    def select_voice(self, control):
        self.engine = control.get_active_id() or "Piper"
        if self.engine == "Kokoro":
            def preload():
                try:
                    kokoro_voice()
                except (ImportError, RuntimeError, OSError, ValueError):
                    GLib.idle_add(control.set_active_id, "Piper")
            Thread(target=preload, daemon=True, name="voice-kokoro").start()

    def position(self, window):
        display = Gdk.Display.get_default()
        monitor = display.get_primary_monitor() or display.get_monitor(0)
        if monitor:
            area = monitor.get_workarea()
            window.move(area.x + max(0, area.width - 407), area.y + 64)

    def set_status(self, mode, label):
        self.mode = mode
        self.status.set_text(label)
        self.stop_speaking.set_sensitive(mode in {"working", "speaking"})
        self.mic.set_tooltip_text(label)
        self.mic.get_accessible().set_name(label)
        self.mic.set_opacity(1.0 if mode in {"listening", "wake"} else 0.45)

    def render(self, turn, callback, *args):
        def apply():
            if not self.stop.is_set() and self.turn is turn and not turn.is_set():
                callback(*args)
            return False
        GLib.idle_add(apply)

    def toggle_mute(self, button):
        muted = button.get_active()
        set_microphone_muted(muted)
        button.set_label("Unmute" if muted else "Mute")
        if muted:
            if self.model is not None:
                self.turn.set()
            self.set_status("muted", "Microphone muted")
        elif self.model is not None:
            GLib.timeout_add(80, self.resume_after_mute)

    def resume_after_mute(self):
        if self.stop.is_set() or microphone_muted():
            return False
        if self.mode == "listening":
            return False
        if self.worker and self.worker.is_alive():
            return True
        return self.listen()

    def sync_mute(self):
        if self.stop.is_set():
            return False
        muted = microphone_muted()
        if self.mute.get_active() != muted:
            self.mute.set_active(muted)
        return True

    def start(self):
        self.window.show_all()
        GLib.timeout_add(180, self.sync_mute)
        if self.mute.get_active():
            self.mute.set_label("Unmute")
        if self.wake:
            self.window.iconify()
        self.set_status("loading", "Loading speech recognition")
        self.run(self.load_model, self.loaded)
        from voice_cloud import warm_local_reply
        Thread(target=warm_local_reply, daemon=True).start()
        warm_worker = Thread(target=warm_speech)
        warm_worker.start()
        Gtk.main()
        if self.worker is not None:
            self.worker.join(timeout=5.5)
        warm_worker.join()

    def load_model(self):
        small = small_recognition_model()
        if self.wake:
            return small
        streaming_model()
        return recognition_model()

    def loaded(self, model):
        self.model = model
        if microphone_muted():
            self.set_status("muted", "Microphone muted")
            if self.on_listening is not None:
                notify, self.on_listening = self.on_listening, None
                notify()
        elif self.wake:
            self.set_status("wake", "Standby · listening for voice mode")
            self.run(lambda: capture(model, self.turn, wake=True), self.wake_done)
        elif self.greet:
            self.responded("Ready.")
        else:
            self.listen()

    def wake_done(self, text):
        if not text:
            self.close()
            return
        self.wake = False
        self.model = None
        self.window.deiconify()
        self.window.present()
        self.set_status("loading", "Loading speech recognition")
        self.run(self.load_model, self.loaded)

    def listen(self):
        if self.stop.is_set():
            return False
        if microphone_muted():
            if not self.mute.get_active():
                self.mute.set_active(True)
            self.set_status("muted", "Microphone muted")
            return False
        self.set_status("listening", "Listening")
        self.model_status.set_text(whisper_label(self.model) + " · Local recognition")
        self.turn = turn = Event()
        self.metrics = metrics = {}
        prefix, self.prefix = self.prefix, ()
        self.run(lambda: capture(self.model, turn, cloud=self.cloud, device=self.route.source,
                                 prefix=prefix, metrics=metrics,
                                 progress=lambda text: self.render(turn, self.show_text, text)), self.heard)
        if self.on_listening is not None:
            notify, self.on_listening = self.on_listening, None
            notify()
        return False

    def show_text(self, user, answer=""):
        label = f"You\n{user}"
        if answer:
            label += f"\n\nPicoClaw\n{answer}"
        buffer = self.transcript.get_buffer()
        buffer.set_text(label)
        mark = buffer.create_mark(None, buffer.get_end_iter(), False)
        self.transcript.scroll_mark_onscreen(mark)
        buffer.delete_mark(mark)

    def run(self, operation, completed):
        def work():
            try:
                result = operation()
            except (OSError, RuntimeError, ValueError) as error:
                GLib.idle_add(self.failed, str(error))
            except Exception:
                GLib.idle_add(self.failed, "Voice mode ran into an audio or model error.")
            else:
                GLib.idle_add(self.complete, completed, result)
        self.worker = Thread(target=work, daemon=True)
        self.worker.start()

    def complete(self, callback, result):
        if not self.stop.is_set():
            callback(result)
        return False

    def failed(self, message):
        if not self.stop.is_set():
            self.audio_failures += 1
            if self.audio_failures >= 2 and self.route.echo_cancelled:
                self.route = AudioRoute()
                self.quality.set_text("Audio reconnected · half-duplex")
            self.set_status("error", message)
            if self.model is not None and not microphone_muted():
                GLib.timeout_add_seconds(1, self.listen)
        return False

    def heard(self, text):
        if microphone_muted():
            self.set_status("muted", "Microphone muted")
            return
        if text and " ".join(text.casefold().strip(" .?!,").split()) in {"voice mode off", "close voice mode"}:
            self.close()
            return
        if text is None:
            self.responded("I didn’t catch that. Could you repeat it?")
            return
        if not text:
            self.listen()
            return
        self.audio_failures = 0
        self.set_status("working", "Thinking")
        self.show_text(text)
        source = self.metrics.get("recognizer", "") or (self.cloud.last_source if self.cloud else "")
        print(f"Voice You [{source or 'local'}]: {text}", flush=True)
        self.run(lambda: self.converse(text, self.turn), self.spoken)

    def converse(self, text, turn):
        from voice_chat import speech_units
        spoken = []
        started = time.monotonic()
        listening = Event()
        listening.set()
        playback = Event()

        def model(name, locality):
            self.render(turn, self.model_status.set_text, f"{name} · {locality}")

        def audio_started():
            playback.set()
            audio_at = time.monotonic()
            recognizing = self.metrics.get("asr_ready", started) - self.metrics.get("last_speech", started)
            overall = audio_at - self.metrics.get("last_speech", started)
            self.render(turn, self.set_status, "speaking", "Speaking")
            self.render(turn, self.latency.set_text, f"First audio · {overall:.2f} s   ·   STT {max(0, recognizing):.2f} s")

        def sentence(piece):
            spoken.append(piece)
            self.render(turn, self.show_text, text, " ".join(spoken))

        # Speaker echo on this laptop can look like user speech. Keep the mic
        # active while thinking and throughout playback on recognized headsets.
        suppress = None if self.route.isolated_output else playback
        with monitor_interrupt(self.route, turn, listening, microphone_frames,
                               suppress=suppress) as interrupt:
            parts = self.router.stream(text, turn, model)
            ok = play_sentences(speech_units(parts), turn, self.route, self.engine,
                                audio_started, sentence)
        prefix = interrupt.prefix if interrupt else ()
        print(f"PicoClaw: {' '.join(spoken)}", flush=True)
        return ok, prefix

    def responded(self, text):
        self.set_status("speaking", "Speaking")
        self.run(lambda: (play_sentences([text], self.turn, self.route, self.engine), ()), self.spoken)

    def spoken(self, result):
        success, prefix = result
        self.prefix = prefix
        if microphone_muted():
            self.set_status("muted", "Microphone muted")
        elif success or prefix or self.turn.is_set():
            self.listen()
        else:
            self.failed("Audio playback failed. Reconnecting.")

    def escape(self, window, event):
        return self.close() if event.keyval == Gdk.KEY_Escape else False

    def close(self, *_):
        self.stop.set()
        self.turn.set()
        self.window.destroy()
        Gtk.main_quit()
        return True


def open_panel(reply, wake=False, hybrid=False, greet=False, on_listening=None):
    ready, _ = Gtk.init_check()
    if not ready:
        raise RuntimeError("I couldn’t open voice mode without an Ubuntu desktop session.")
    from voice_cloud import CloudSpeech
    from voice_session import try_lock
    cloud = CloudSpeech() if hybrid else None
    with try_lock("conversation") as acquired:
        if not acquired:
            raise RuntimeError("A PicoClaw voice window is already open.")
        with echo_route() as route:
            VoicePanel(reply, wake, cloud=cloud, greet=greet, on_listening=on_listening,
                       route=route).start()
