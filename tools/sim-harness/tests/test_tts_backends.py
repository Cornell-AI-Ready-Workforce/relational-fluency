"""Speech for the simulated participant on macOS, Linux and Windows. Only the macOS engine can be run here; the
others are tested by their commands and by the audio conversion, with the engine faked."""
import math
import struct
import subprocess
import sys
import wave
from pathlib import Path

import pytest

from harness import tts


def sine_wav(path: Path, *, rate=22050, channels=1, seconds=0.5, width=2, freq=440):
    n = int(rate * seconds)
    frames = bytearray()
    for i in range(n):
        v = int(12000 * math.sin(2 * math.pi * freq * i / rate))
        for _ in range(channels):
            frames += struct.pack("<h", v) if width == 2 else struct.pack("<B", (v >> 8) + 128)
    with wave.open(str(path), "wb") as w:
        w.setnchannels(channels); w.setsampwidth(width); w.setframerate(rate); w.writeframes(bytes(frames))


@pytest.mark.parametrize("rate,channels,width", [(22050, 1, 2), (44100, 2, 2), (16000, 1, 2), (8000, 1, 1)])
def test_any_wav_becomes_16k_mono_16_bit_pcm_of_about_the_same_length(tmp_path, rate, channels, width):
    p = tmp_path / "a.wav"
    sine_wav(p, rate=rate, channels=channels, width=width)
    pcm = tts.wav_to_pcm16k(p)
    assert abs(len(pcm) / 2 / tts.RATE - 0.5) < 0.02
    assert tts.rms(pcm) > 1000


def test_a_wav_with_no_audio_is_an_error(tmp_path):
    p = tmp_path / "e.wav"
    with wave.open(str(p), "wb") as w:
        w.setnchannels(1); w.setsampwidth(2); w.setframerate(16000); w.writeframes(b"")
    with pytest.raises(tts.TTSError, match="no audio"):
        tts.wav_to_pcm16k(p)


def which(*present):
    return lambda name: f"/usr/bin/{name}" if name in present else None


def test_macos_uses_say_when_say_and_afconvert_exist():
    assert tts.pick_backend(platform="darwin", which=which("say", "afconvert")) == "say"


def test_linux_uses_espeak_ng_then_espeak():
    assert tts.pick_backend(platform="linux", which=which("espeak-ng")) == "espeak-ng"
    assert tts.pick_backend(platform="linux", which=which("espeak")) == "espeak"


def test_windows_uses_powershell_speech():
    assert tts.pick_backend(platform="win32", which=which("powershell")) == "sapi"


def test_a_mac_without_say_falls_back_to_espeak_if_it_is_installed():
    assert tts.pick_backend(platform="darwin", which=which("espeak-ng")) == "espeak-ng"


def test_no_engine_at_all_gives_none_and_a_preflight_that_says_what_to_install():
    assert tts.pick_backend(platform="linux", which=which()) is None
    ok, msg = tts.preflight(platform="linux", which=which())
    assert ok is False and "espeak-ng" in msg and "apt" in msg


def test_preflight_names_the_engine_when_there_is_one():
    ok, msg = tts.preflight(platform="darwin", which=which("say", "afconvert"))
    assert ok is True and "say" in msg


def test_the_espeak_command_has_the_voice_the_rate_and_the_text_after_a_double_dash():
    cmd = tts.espeak_command("espeak-ng", "Hello there.", voice="Samantha", rate=190, out=Path("/x/o.wav"))
    assert cmd[0] == "espeak-ng" and "-w" in cmd and "/x/o.wav" in cmd and cmd[-2:] == ["--", "Hello there."]
    assert cmd[cmd.index("-s") + 1] == "190" and cmd[cmd.index("-v") + 1].startswith("en")


def test_each_known_persona_voice_maps_to_a_distinct_espeak_voice():
    cmds = [tts.espeak_command("espeak", "x", voice=v, rate=180, out=Path("o.wav")) for v in ("Samantha", "Karen", "Daniel")]
    voices = {c[c.index("-v") + 1] for c in cmds}
    assert len(voices) == 3


def test_an_unknown_voice_name_still_speaks_with_a_default_voice():
    cmd = tts.espeak_command("espeak", "x", voice="NoSuchVoice", rate=180, out=Path("o.wav"))
    assert "-v" in cmd


def test_the_powershell_command_passes_the_text_as_data_not_as_code():
    cmd = tts.sapi_command("It's a \"test\"; Remove-Item *", voice="Daniel", rate=180, out=Path("C:/o.wav"))
    assert cmd[0] == "powershell" and "-NoProfile" in cmd
    script = cmd[cmd.index("-Command") + 1]
    assert "Remove-Item" not in script and "$env:RFH_TEXT" in script


def test_render_pcm_with_a_fake_espeak_goes_through_the_whole_path(tmp_path, monkeypatch):
    def fake_run(cmd, timeout=60, tries=2, env=None):
        sine_wav(Path(cmd[cmd.index("-w") + 1]))
    monkeypatch.setattr(tts, "_run", fake_run)
    monkeypatch.setattr(tts, "pick_backend", lambda **k: "espeak-ng")
    pcm = tts.render_pcm("Hello there.", voice="Karen", rate=180)
    assert abs(len(pcm) / 2 / tts.RATE - 0.5) < 0.02 and tts.rms(pcm) > 1000
