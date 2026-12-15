#!/usr/bin/env bash
set -euo pipefail
umask 077
repo=$(cd -- "$(dirname -- "$0")" && pwd)
app="$HOME/.picoclaw"
upstream=d18a319b0ccaeea00618c22d25e6bb6baa57df0f
for tool in git go make curl unzip ollama systemctl; do
    command -v "$tool" >/dev/null || { echo "Install $tool first. See README.md." >&2; exit 1; }
done
/usr/bin/python3 -c 'import gi; gi.require_version("Gtk", "3.0"); from gi.repository import Gtk'
tmp=$(mktemp -d)
trap 'rm -rf -- "$tmp"' EXIT
mkdir -p "$app"/{bin,voices,workspace/memory,workspace/scripts}
git init -q "$tmp/upstream"
git -C "$tmp/upstream" fetch -q --depth 1 https://github.com/sipeed/picoclaw.git "$upstream"
git -C "$tmp/upstream" checkout -q FETCH_HEAD
make -C "$tmp/upstream" build
install -m 755 "$tmp/upstream/build/picoclaw" "$app/bin/picoclaw"
cp -an "$tmp/upstream/workspace/." "$app/workspace/"
for script in "$repo"/src/*.py; do
    target="$app/${script##*/}"
    if [[ -f "$target" && ! -f "$target.pre-voice-install" ]]; then
        cp -p "$target" "$target.pre-voice-install"
    fi
    install -m 600 "$script" "$target"
done
pip_to() {
    target=$1; shift
    /usr/bin/python3 -m pip install --upgrade --target "$app/$target" "$@"
}
pip_to voice-deps vosk webrtcvad-wheels piper-tts==1.8.0 'websockets>=14,<16'
pip_to whisper-deps faster-whisper==1.2.1
download() {
    local url=$1 dest=$2
    [[ -s "$dest" ]] && return 0
    curl -fL --retry 3 "$url" -o "$dest.partial"
    mv -f -- "$dest.partial" "$dest"
}
if [[ ! -f "$app/vosk-model-small-en-us-0.15/conf/model.conf" ]]; then
    download https://alphacephei.com/vosk/models/vosk-model-small-en-us-0.15.zip "$tmp/vosk.zip"
    unzip -oq "$tmp/vosk.zip" -d "$app"
fi
whisper() {
    local size=$1 file
    mkdir -p "$app/whisper-$size-en"
    for file in config.json model.bin tokenizer.json vocabulary.txt; do
        download "https://huggingface.co/Systran/faster-whisper-$size.en/resolve/main/$file" "$app/whisper-$size-en/$file"
    done
}
whisper base
for file in en_US-lessac-medium.onnx en_US-lessac-medium.onnx.json; do
    download "https://huggingface.co/rhasspy/piper-voices/resolve/main/en/en_US/lessac/medium/$file" "$app/voices/$file"
done
if [[ "${PICOCLAW_INSTALL_CUDA:-0}" == 1 ]]; then
    whisper small
    pip_to cuda-voice-deps --no-deps 'nvidia-cublas-cu12>=12,<13' 'nvidia-cudnn-cu12==9.6.0.74'
fi
if [[ "${PICOCLAW_INSTALL_EXTRAS:-0}" == 1 ]]; then
    pip_to moonshine-deps moonshine-voice==0.1.6
    PYTHONPATH="$app/moonshine-deps" /usr/bin/python3 - "$app" <<'PYTHON'
from pathlib import Path
import sys
from moonshine_voice import ModelArch, get_model_for_language
app = Path(sys.argv[1])
model, _ = get_model_for_language("en", ModelArch.SMALL_STREAMING, cache_root=app / "moonshine-models")
(app / "moonshine-small-model.path").write_text(str(model) + "\n")
PYTHON
    pip_to kokoro-deps kokoro-onnx==0.6.1
    mkdir -p "$app/voices/kokoro"
    for file in kokoro-v1.0.int8.onnx voices-v1.0.bin; do
        download "https://github.com/thewh1teagle/kokoro-onnx/releases/download/model-files-v1.0/$file" "$app/voices/kokoro/$file"
    done
fi
if [[ ! -e "$app/config.json" ]]; then
    install -m 600 "$repo/config.example.json" "$app/config.json"
fi
ollama pull qwen2.5:1.5b
mkdir -p "$HOME/.local/bin" "$HOME/.config/systemd/user" "$HOME/.config/autostart"
install -m 755 "$repo/picoclaw-voice" "$HOME/.local/bin/picoclaw-voice"
install -m 644 "$repo/picoclaw-voice.service" "$HOME/.config/systemd/user/picoclaw-voice.service"
install -m 644 "$repo/picoclaw-voice.desktop" "$HOME/.config/autostart/picoclaw-voice.desktop"
systemctl --user daemon-reload
systemctl --user restart picoclaw-voice.service
echo 'Ready. Say “Voice mode on” or run ~/.local/bin/picoclaw-voice.'
