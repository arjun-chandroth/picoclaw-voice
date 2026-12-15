"""Local wake phrase listener for Ubuntu desktop sessions."""
import json
import logging
from logging.handlers import RotatingFileHandler
import os
from pathlib import Path
import selectors
import signal
import subprocess
import sys
from threading import Event, Thread
from time import monotonic

from voice_cloud import warm_local_reply
from voice_session import microphone_muted, try_lock, voice_active

root = Path(__file__).resolve().parent
sys.path.insert(0, str(root / "voice-deps"))
from vosk import KaldiRecognizer, Model, SetLogLevel

phrase = "voice mode on"
grammar = json.dumps([phrase, "voice mode off", "voice mode", "[unk]"])
log = logging.getLogger("picoclaw-voice-wake")
record_command = ["parecord", "--raw", "--rate=16000", "--channels=1", "--format=s16le",
                  "--latency-msec=40", "--process-time-msec=20"]


def initialize_log():
    folder = Path.home() / ".local/state/picoclaw-voice"
    folder.mkdir(parents=True, exist_ok=True, mode=0o700)
    handler = RotatingFileHandler(folder / "wake.log", maxBytes=192 * 1024, backupCount=2)
    handler.setFormatter(logging.Formatter("%(asctime)s %(levelname)s %(message)s"))
    log.addHandler(handler)
    log.setLevel(logging.INFO)


class WakeDetector:
    def __init__(self, model):
        self.recognizer = KaldiRecognizer(model, 16000, grammar)
        self.stable_bytes = 0

    def feed(self, audio):
        if self.recognizer.AcceptWaveform(audio):
            self.stable_bytes = 0
            return json.loads(self.recognizer.Result()).get("text") == phrase
        partial = json.loads(self.recognizer.PartialResult()).get("partial")
        self.stable_bytes = self.stable_bytes + len(audio) if partial == phrase else 0
        return self.stable_bytes >= 3840


def listen(model, stop, maintain=None):
    detector = WakeDetector(model)
    next_check = 0.0
    with subprocess.Popen(record_command, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL) as microphone:
        try:
            with selectors.DefaultSelector() as selector:
                selector.register(microphone.stdout, selectors.EVENT_READ)
                while not stop.is_set() and not voice_active() and not microphone_muted():
                    if maintain is not None and monotonic() >= next_check:
                        maintain()
                        next_check = monotonic() + 1
                    if not selector.select(0.2):
                        continue
                    chunk = os.read(microphone.stdout.fileno(), 2560)
                    if not chunk:
                        if not stop.is_set():
                            raise OSError("Microphone stream ended")
                        return False
                    if detector.feed(chunk):
                        return not voice_active()
        finally:
            if microphone.poll() is None:
                microphone.terminate()
                try:
                    microphone.wait(timeout=1)
                except subprocess.TimeoutExpired:
                    microphone.kill()
    return False


class ResidentWindow:
    def __init__(self):
        self.process = None
        self.ready = False
        self.next_start = 0.0
        self.next_model_warmup = 0.0

    def maintain(self):
        now = monotonic()
        if now >= self.next_model_warmup:
            self.next_model_warmup = now + 600
            Thread(target=warm_local_reply, daemon=True, name="voice-warmup").start()
        if self.process is not None and self.process.poll() is not None:
            if not self.ready:
                self.next_start = monotonic() + 2
            self.close()
        if self.process is None and monotonic() >= self.next_start:
            command = [sys.executable, str(root / "voice_desktop.py"), "--resident"]
            self.process = subprocess.Popen(command, stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                                            stderr=subprocess.DEVNULL, start_new_session=True, bufsize=0)
            os.set_blocking(self.process.stdout.fileno(), False)
        if self.process is not None and not self.ready:
            self.read()

    def read(self):
        try:
            events = os.read(self.process.stdout.fileno(), 32)
        except BlockingIOError:
            return b""
        if b"r" in events and not self.ready:
            self.ready = True
            log.info("Voice models are warm.")
        return events

    def show(self, stop):
        self.maintain()
        if self.process is None:
            return 1
        self.process.stdin.write(b"o")
        requested = monotonic()
        listening = False
        with selectors.DefaultSelector() as selector:
            selector.register(self.process.stdout, selectors.EVENT_READ)
            while not stop.is_set():
                if not selector.select(0.15):
                    if not listening and monotonic() - requested > 15:
                        self.close()
                        return 1
                    continue
                events = self.read()
                if b"l" in events and not listening:
                    listening = True
                    log.info("Conversation mic ready %.2fs after wake.", monotonic() - requested)
                if b"c" in events:
                    return 0
                if b"e" in events or self.process.poll() is not None:
                    return 1
        return 0

    def close(self):
        process, self.process = self.process, None
        self.ready = False
        if process is None:
            return
        if process.poll() is None:
            try:
                os.killpg(process.pid, signal.SIGTERM)
                process.wait(timeout=2)
            except subprocess.TimeoutExpired:
                try:
                    os.killpg(process.pid, signal.SIGKILL)
                except ProcessLookupError:
                    pass
                process.wait()
            except ProcessLookupError:
                process.wait()
        process.stdin.close()
        process.stdout.close()


def supervise(model, stop, window):
    retry = 1
    while not stop.is_set():
        listening_since = monotonic()
        try:
            window.maintain()
            if voice_active() or microphone_muted():
                stop.wait(0.25)
                continue
            if listen(model, stop, window.maintain) and not stop.is_set():
                log.info("Wake phrase accepted; opening voice window.")
                status = window.show(stop)
                if status and not stop.is_set():
                    log.warning("Voice window exited with status %s.", status)
                elif not stop.is_set():
                    log.info("Voice window closed.")
                stop.wait(0.4)
            retry = 1
        except OSError as error:
            if stop.is_set():
                break
            if monotonic() - listening_since > 10:
                retry = 1
            log.warning("Audio or window unavailable (%s); retrying in %ss.", type(error).__name__, retry)
            stop.wait(retry)
            retry = min(retry * 2, 20)


def main():
    os.umask(0o077)
    with try_lock("wake-listener") as acquired:
        if not acquired:
            return
        initialize_log()
        stop = Event()
        for name in (signal.SIGINT, signal.SIGTERM):
            signal.signal(name, lambda *_: stop.set())
        SetLogLevel(-1)
        model = Model(str(root / "vosk-model-small-en-us-0.15"))
        log.info("Wake listener ready. Idle recognition is local.")
        window = ResidentWindow()
        try:
            supervise(model, stop, window)
        finally:
            window.close()
            log.info("Wake listener stopped.")


if __name__ == "__main__":
    main()
