"""Coordinate the wake listener and voice windows belonging to this user."""
from contextlib import contextmanager
import fcntl
import os
from pathlib import Path

runtime = Path(__file__).resolve().parent / "voice-runtime"


@contextmanager
def try_lock(name):
    runtime.mkdir(mode=0o700, exist_ok=True)
    flags = os.O_RDWR | os.O_CREAT | os.O_CLOEXEC | os.O_NOFOLLOW
    fd = os.open(runtime / f"{name}.lock", flags, 0o600)
    try:
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            yield False
        else:
            yield True
    finally:
        os.close(fd)


def voice_active():
    with try_lock("conversation") as acquired:
        return not acquired


def microphone_muted():
    return (runtime / "muted").is_file()


def set_microphone_muted(muted):
    runtime.mkdir(mode=0o700, exist_ok=True)
    path = runtime / "muted"
    if muted:
        fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_CLOEXEC | os.O_NOFOLLOW, 0o600)
        os.close(fd)
    else:
        path.unlink(missing_ok=True)
