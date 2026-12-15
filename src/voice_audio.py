"""Dedicated audio routing and interruption for the desktop voice assistant."""
from collections import deque
from contextlib import contextmanager
from dataclasses import dataclass
from math import isqrt
import json
import os
import secrets
import logging
import selectors
from struct import iter_unpack
import subprocess
from threading import Event, Lock, Thread
from time import monotonic

log = logging.getLogger(__name__)
rate = 16000
frame_bytes = 640


@dataclass(frozen=True)
class AudioRoute:
    source: str | None = None
    sink: str | None = None
    isolated_output: bool = False

    @property
    def echo_cancelled(self):
        return bool(self.source and self.sink)


def pulse(*args):
    result = subprocess.run(["pactl", *args], check=True, capture_output=True, text=True, timeout=4)
    return result.stdout.strip()


def isolated_output(sink):
    """Only enable live playback interruption on an identified personal output."""
    try:
        devices = json.loads(pulse("--format=json", "list", "sinks"))
        device = next(row for row in devices if row["name"] == sink)
        port = device.get("active_port") or ""
        properties = device.get("properties", {})
        return "headphone" in port or (
            properties.get("device.form_factor") in {"headphone", "headset"}
        )
    except (OSError, ValueError, StopIteration, subprocess.SubprocessError):
        return False


@contextmanager
def echo_route():
    module = None
    route = AudioRoute()
    try:
        physical_source = pulse("get-default-source")
        physical_sink = pulse("get-default-sink")
        token = f"{os.getpid()}_{secrets.token_hex(2)}"
        source = f"picoclaw_mic_{token}"
        sink = f"picoclaw_speaker_{token}"
        if not physical_source.endswith(".monitor"):
            module = pulse("load-module", "module-echo-cancel", "aec_method=webrtc",
                           f"source_master={physical_source}", f"sink_master={physical_sink}",
                           f"source_name={source}", f"sink_name={sink}")
            if pulse("get-default-source") == source:
                pulse("set-default-source", physical_source)
            if pulse("get-default-sink") == sink:
                pulse("set-default-sink", physical_sink)
            if source in pulse("list", "short", "sources") and sink in pulse("list", "short", "sinks"):
                route = AudioRoute(source, sink, isolated_output(physical_sink))
    except (OSError, subprocess.SubprocessError) as error:
        log.debug("Dedicated echo-cancelled audio unavailable: %s", type(error).__name__)
    try:
        yield route
    finally:
        if module and module.isdecimal():
            try:
                pulse("unload-module", module)
            except (OSError, subprocess.SubprocessError):
                pass


def microphone(stop, ticker, until, command, device=None):
    args = command + ([f"--device={device}"] if device else [])
    pending = bytearray()
    with subprocess.Popen(args, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL) as recorder:
        try:
            with selectors.DefaultSelector() as reads:
                reads.register(recorder.stdout, selectors.EVENT_READ)
                while not stop.is_set() and ticker() < until:
                    if not reads.select(0.06):
                        continue
                    data = os.read(recorder.stdout.fileno(), 2560)
                    if not data:
                        if not stop.is_set():
                            raise RuntimeError("The microphone stream ended. Reconnecting.")
                        return
                    pending.extend(data)
                    while len(pending) >= frame_bytes:
                        yield bytes(pending[:frame_bytes])
                        del pending[:frame_bytes]
        finally:
            if recorder.poll() is None:
                recorder.terminate()
                try:
                    recorder.wait(timeout=1)
                except subprocess.TimeoutExpired:
                    recorder.kill()


class PlaybackReference:
    """Check for residual speaker audio after PipeWire's acoustic canceller."""
    def __init__(self):
        import numpy as np
        self.samples = np.empty(0, dtype=np.float32)
        self.lock = Lock()
        self.epoch = None
        self.base = 0

    def add(self, pcm, sample_rate):
        import numpy as np
        raw = np.frombuffer(pcm, dtype="<i2").astype(np.float32)
        if sample_rate != rate and raw.size > 1:
            positions = np.arange(max(1, round(raw.size * rate / sample_rate))) * sample_rate / rate
            raw = np.interp(positions, np.arange(raw.size), raw).astype(np.float32)
        with self.lock:
            now = monotonic()
            if self.epoch is None:
                self.epoch = now
            played = int((now - self.epoch) * rate)
            drop = max(0, min(self.samples.size, played - 24000 - self.base))
            self.base += drop
            self.samples = np.concatenate((self.samples[drop:], raw))

    def resembles_echo(self, frame):
        import numpy as np
        signal = np.frombuffer(frame, dtype="<i2").astype(np.float32)
        signal -= signal.mean()
        with self.lock:
            if self.epoch is None:
                return False
            played = int((monotonic() - self.epoch) * rate) - self.base
            start = max(0, played - 14000)
            end = max(0, played + 4800)
            reference = self.samples[start:end:2]
        signal = signal[::2]
        length = signal.size
        norm = np.linalg.norm(signal)
        if reference.size < length or norm < 1:
            return False
        prefix = np.concatenate(([0.0], np.cumsum(reference * reference, dtype=np.float64)))
        energy = prefix[length:] - prefix[:-length]
        matching = np.abs(np.correlate(reference, signal, mode="valid"))
        similarity = matching / np.maximum(1.0, norm * np.sqrt(energy))
        return bool(similarity.max(initial=0) >= 0.46)


class SpeechInterrupt:
    """Detect near speech only on the dedicated, echo-filtered microphone."""

    def __init__(self, cancel, active, reference=None):
        from webrtcvad import Vad
        self.detector = Vad(3)
        self.cancel = cancel
        self.active = active
        self.reference = reference
        self.votes = deque(maxlen=9)
        self.buffer = deque(maxlen=22)
        self.prefix = ()

    def feed(self, frame):
        self.buffer.append(frame)
        if not self.active.is_set():
            self.votes.clear()
            return False
        energy = isqrt(sum(value * value for (value,) in iter_unpack("<h", frame)) // (frame_bytes // 2))
        voiced = energy >= 220 and self.detector.is_speech(frame, rate)
        if voiced and self.reference is not None and self.reference.resembles_echo(frame):
            voiced = False
        self.votes.append(voiced)
        if sum(self.votes) < 7:
            return False
        self.prefix = tuple(self.buffer)
        self.cancel.set()
        return True


@contextmanager
def monitor_interrupt(route, cancel, active, microphone_factory, reference=None, suppress=None):
    stopped = Event()
    monitor = None
    worker = None
    if route.echo_cancelled:
        monitor = SpeechInterrupt(cancel, active, reference)

        def detect():
            try:
                for frame in microphone_factory(stopped, float("inf"), route.source):
                    if suppress is not None and suppress.is_set():
                        break
                    if monitor.feed(frame):
                        break
            except (RuntimeError, OSError) as error:
                log.debug("Interruption monitor unavailable: %s", type(error).__name__)

        worker = Thread(target=detect, daemon=True, name="voice-interruption")
        worker.start()
    try:
        yield monitor
    finally:
        stopped.set()
        if worker is not None:
            worker.join(timeout=1.3)
