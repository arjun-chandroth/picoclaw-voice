# PicoClaw Voice for Ubuntu

An Ubuntu desktop companion for [Sipeed PicoClaw](https://github.com/sipeed/picoclaw). Use the same assistant from a terminal or a microphone, with a tray, live captions, local text-to-speech, browser search, and conversation history.

## Install

Ubuntu 24.04 desktop on x86-64 is the target. Run this from a graphical login with working microphone and audio output. Install [Ollama](https://ollama.com/download/linux) and [Go](https://go.dev/doc/install) 1.25.7 or later first. Start Ollama if it is not already running.

```sh
sudo apt update
sudo apt install build-essential git curl unzip python3-pip python3-gi gir1.2-gtk-3.0 gir1.2-ayatanaappindicator3-0.1 pulseaudio-utils xdg-utils

git clone https://github.com/arjun-chandroth/picoclaw-voice.git
cd picoclaw-voice
./install.sh
```

The installer builds a pinned upstream PicoClaw commit and downloads the Vosk, Whisper, Piper, and Ollama models. It installs the wrapper and voice service for the current user. Existing PicoClaw configuration and workspace files are preserved. Existing Python wrappers get a one-time backup with a `.pre-voice-install` suffix. For NVIDIA acceleration, run the installer with `PICOCLAW_INSTALL_CUDA=1` after verifying the driver with `nvidia-smi`. Voice recognition falls back to CPU when CUDA is unavailable.

## Use

- Say **“Voice mode on”** or choose the tray entry. Say **“Voice mode off”** to return to standby.
- For text, run `~/.local/bin/picoclaw-voice`. Type `voice mode` to open the voice window.
- Try “Could you open Firefox?”, “Look up Kerala in Firefox”, or “Remember that I prefer dark mode.”
- Say “Forget my dark mode preference” or “Delete our conversation about Kerala” to remove matching records.
- Installed app launching and search are supported directly. Model-driven tools depend on the backend and default to PicoClaw’s workspace. The browser must already be installed.

Local chat runs with Ollama. Optional OpenRouter model entries can be added to your local `~/.picoclaw/config.json` using the names `desktop-openrouter`, `llama-openrouter`, or `voice-flash`. Keep credentials out of Git. For OpenAI Realtime, the terminal has `voice setup` and `openai voice mode`; it requires a separate API key and suitable account access. Wake detection stays local. Adding cloud credentials can send active requests to the configured provider. Built-in speaker playback uses the Stop button; voice interruption during playback is available on detected headsets. Local conversation history is stored under `~/.picoclaw/workspace/memory`.

## Troubleshoot

```sh
systemctl --user status picoclaw-voice.service
tail -n 40 ~/.local/state/picoclaw-voice/wake.log
ollama list
```

To stop voice and disable login startup, run `systemctl --user stop picoclaw-voice.service` and remove `~/.config/autostart/picoclaw-voice.desktop`. This keeps your settings and conversations.

The installer includes the standard Vosk, Whisper and Piper route. Run `PICOCLAW_INSTALL_EXTRAS=1 ./install.sh` to download optional Moonshine and Kokoro models. Cloud backends require your own credentials. PicoClaw upstream is distributed under its [MIT license](https://github.com/sipeed/picoclaw/blob/d18a319b0ccaeea00618c22d25e6bb6baa57df0f/LICENSE). Downloaded models follow their upstream terms.
