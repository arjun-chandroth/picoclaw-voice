"""Resident desktop application and tray for the PicoClaw voice assistant."""
from contextlib import redirect_stdout
import os
from pathlib import Path
import sys

import gi

from quiet_console import respond
from voice_panel import (GLib, Gtk, open_panel, recognition_model, small_recognition_model,
                         streaming_model, warm_speech)
from voice_session import microphone_muted, set_microphone_muted

root = Path(__file__).resolve().parent


def open_conversation(on_listening=None):
    open_panel(lambda text, cancel: respond(text, voice=True, cancel=cancel),
               hybrid=True, on_listening=on_listening)


class Tray:
    def __init__(self, open_voice):
        self.active = False
        from gi.repository import GIRepository
        typedefs = next((root / "tray-gi").glob("usr/lib/*/girepository-1.0"), None)
        if typedefs is not None:
            GIRepository.Repository.prepend_search_path(str(typedefs))
        gi.require_version("AyatanaAppIndicator3", "0.1")
        from gi.repository import AyatanaAppIndicator3 as Indicator
        self.indicator = Indicator.Indicator.new("picoclaw-voice", "audio-input-microphone-symbolic",
                                                 Indicator.IndicatorCategory.APPLICATION_STATUS)
        self.indicator.set_status(Indicator.IndicatorStatus.ACTIVE)
        menu = Gtk.Menu()
        self.status = Gtk.MenuItem(label="Standby")
        self.status.set_sensitive(False)
        menu.append(self.status)
        start = Gtk.MenuItem(label="Open voice assistant")
        start.connect("activate", lambda *_: open_voice())
        menu.append(start)
        self.mute = Gtk.CheckMenuItem(label="Mute microphone")
        self.mute.set_active(microphone_muted())
        self.mute.connect("toggled", lambda item: set_microphone_muted(item.get_active()))
        menu.append(self.mute)
        menu.show_all()
        self.indicator.set_menu(menu)
        GLib.timeout_add(250, self.sync)

    def sync(self):
        muted = microphone_muted()
        if self.mute.get_active() != muted:
            self.mute.set_active(muted)
        self.status.set_label("Muted" if muted else ("Conversation open" if self.active else "Standby"))
        icon = "microphone-sensitivity-muted-symbolic" if muted else "audio-input-microphone-symbolic"
        self.indicator.set_icon_full(icon, "PicoClaw Voice")
        return True


def serve():
    protocol = sys.stdout.buffer

    def notify(event):
        protocol.write(event)
        protocol.flush()

    serving = {"active": False}
    tray = None

    def launch(reply_to_supervisor=False):
        if serving["active"]:
            if reply_to_supervisor:
                notify(b"e")
            return
        serving["active"] = True
        if tray:
            tray.active = True
        try:
            open_conversation((lambda: notify(b"l")) if reply_to_supervisor else None)
        except (OSError, RuntimeError):
            if reply_to_supervisor:
                notify(b"e")
        else:
            if reply_to_supervisor:
                notify(b"c")
        finally:
            serving["active"] = False
            if tray:
                tray.active = False

    def request_available(fd, condition):
        if condition & GLib.IOCondition.HUP:
            Gtk.main_quit()
            return False
        command = os.read(fd, 1)
        if command == b"o":
            launch(True)
        return bool(command)

    with redirect_stdout(sys.stderr):
        small_recognition_model()
        streaming_model()
        recognition_model()
        warm_speech()
        try:
            tray = Tray(launch)
        except (ImportError, ValueError, RuntimeError):
            pass
        GLib.io_add_watch(sys.stdin.fileno(), GLib.PRIORITY_DEFAULT,
                          GLib.IOCondition.IN | GLib.IOCondition.HUP, request_available)
        notify(b"r")
        Gtk.main()


if __name__ == "__main__":
    if sys.argv[1:] == ["--resident"]:
        serve()
    else:
        open_conversation()
