"""Run with python3 tests/smoke.py from the repository."""
import sys
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Event
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))
import quiet_console as console
from voice_chat import TurnRouter

with TemporaryDirectory() as directory:
    console.memory = Path(directory) / "MEMORY.md"
    with patch.object(console, "launch_desktop", side_effect=lambda commands, args, reply: reply):
        assert console.respond("Could you open Firefox?") == "Opened Firefox."
        router = TurnRouter(lambda text, cancel: console.respond(text, voice=True, cancel=cancel))
        reply = "".join(router.stream("Look up Kerala in Firefox", Event(), lambda *_: None))
        assert "Kerala" in reply and "Firefox" in reply
    assert "Saved" in console.respond("Could you remember that my project is Marigold?")
    assert "Marigold" in console.respond("List memories")
    assert "Deleted" in console.respond("Forget Marigold")
    assert "Marigold" not in console.respond("List memories")
print("Desktop routing and local memory smoke test passed.")
