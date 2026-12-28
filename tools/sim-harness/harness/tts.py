"""Render a line of the simulated participant's speech as the 16 kHz mono signed 16-bit PCM the server takes
(the same format as tools/sim/stim.load hands the driver).

Engines: macOS `say` plus `afconvert`; `espeak-ng` or `espeak` on Linux (or a Mac without `say`); PowerShell's
System.Speech on Windows. Everything else is converted by wav_to_pcm16k, in pure Python. Only the macOS engine is
exercised on a real machine by the maintainers; the others are tested by their commands and the conversion."""
from __future__ import annotations

import contextlib
import math
import os
import shutil
import subprocess
import sys
import tempfile
import wave
from array import array
from pathlib import Path

try:
    import fcntl
except ImportError:        # Windows: no flock; the engine's own serialisation has to do
    fcntl = None

RATE = 16000
BYTES_PER_S = RATE * 2


class TTSError(RuntimeError):
    pass


LOCK = Path(tempfile.gettempdir()) / "rfh-say.lock"

# The persona cards name macOS voices. Other engines get the nearest thing by name.
ESPEAK_VOICES = {"Samantha": "en-us+f3", "Karen": "en-gb+f4", "Daniel": "en-gb+m3"}
DEFAULT_ESPEAK_VOICE = "en-us"
SAPI_GENDER = {"Samantha": "Female", "Karen": "Female", "Daniel": "Male"}
INSTALL_HINT = ("no speech engine found. Install one: macOS has `say` built in; Linux: `sudo apt install espeak-ng` "
                "(or `dnf install espeak-ng`); Windows: PowerShell's built-in System.Speech is used")


@contextlib.contextmanager
def say_lock(path: Path = LOCK):
    """One render at a time across every harness process: three runs rendering at once
    made `say` hang for a minute."""
    with open(path, "w", encoding="utf-8") as f:
        if fcntl is not None:
            fcntl.flock(f, fcntl.LOCK_EX)
        try:
            yield
        finally:
            if fcntl is not None:
                fcntl.flock(f, fcntl.LOCK_UN)


def _run(cmd, timeout=60, tries=2, env=None):
    for attempt in range(tries):
        try:
            r = subprocess.run(cmd, capture_output=True, text=True, timeout=timeout, env=env)
            break
        except subprocess.TimeoutExpired:
            if attempt == tries - 1:
                raise TTSError(f"{cmd[0]} timed out after {timeout}s, {tries} times")
    if r.returncode != 0:
        raise TTSError(f"{cmd[0]} failed: {r.stderr.strip()[:200]}")


def pick_backend(*, platform: str = None, which=shutil.which):
    """'say' (macOS), 'espeak-ng' / 'espeak' (Linux, or a Mac without say), 'sapi' (Windows), or None."""
    platform = platform or sys.platform
    if platform == "darwin" and which("say") and which("afconvert"):
        return "say"
    if platform == "win32" and (which("powershell") or which("pwsh")):
        return "sapi"
    for exe in ("espeak-ng", "espeak"):
        if which(exe):
            return exe
    return None


def preflight(*, platform: str = None, which=shutil.which):
    b = pick_backend(platform=platform, which=which)
    if b is None:
        return False, INSTALL_HINT
    return True, f"speech engine: {b}"


def espeak_command(exe: str, text: str, *, voice: str, rate: int, out: Path) -> list:
    return [exe, "-v", ESPEAK_VOICES.get(voice, DEFAULT_ESPEAK_VOICE), "-s", str(int(rate)), "-w", str(out), "--", text]


def sapi_command(text: str, *, voice: str, rate: int, out: Path, exe: str = "powershell") -> list:
    """PowerShell speech. The text travels in an environment variable, never inside the script."""
    gender = SAPI_GENDER.get(voice, "NotSet")
    sapi_rate = max(-10, min(10, round((int(rate) - 175) / 15)))
    path = str(out).replace("'", "''")
    script = ("Add-Type -AssemblyName System.Speech; $s = New-Object System.Speech.Synthesis.SpeechSynthesizer; "
              f"$s.SelectVoiceByHints([System.Speech.Synthesis.VoiceGender]::{gender}); $s.Rate = {sapi_rate}; "
              f"$s.SetOutputToWaveFile('{path}'); $s.Speak($env:RFH_TEXT); $s.Dispose()")
    return [exe, "-NoProfile", "-NonInteractive", "-Command", script]


def wav_to_pcm16k(path: Path) -> bytes:
    """Any 8- or 16-bit PCM wav to 16 kHz mono signed 16-bit little-endian PCM (pure Python, linear resampling)."""
    with wave.open(str(path), "rb") as w:
        ch, width, rate, n = w.getnchannels(), w.getsampwidth(), w.getframerate(), w.getnframes()
        raw = w.readframes(n)
    if not raw or n == 0:
        raise TTSError("the speech engine produced no audio")
    if width == 1:
        samples = array("h", [(b - 128) << 8 for b in raw])
    elif width == 2:
        samples = array("h")
        samples.frombytes(raw[: len(raw) // 2 * 2])
        if sys.byteorder == "big":
            samples.byteswap()
    else:
        raise TTSError(f"the speech engine wrote {8 * width}-bit audio, which is not supported")
    if ch > 1:
        samples = array("h", [sum(samples[i:i + ch]) // ch for i in range(0, len(samples) - ch + 1, ch)])
    if rate != RATE:
        step = rate / RATE
        m = max(1, int(len(samples) / step))
        out = array("h", [0] * m)
        last = len(samples) - 1
        for j in range(m):
            pos = j * step
            i = int(pos)
            frac = pos - i
            a = samples[min(i, last)]
            b = samples[min(i + 1, last)]
            out[j] = int(a + (b - a) * frac)
        samples = out
    if sys.byteorder == "big":
        samples.byteswap()
    return samples.tobytes()


def render_pcm(text: str, *, voice: str, rate: int = 180) -> bytes:
    if not text or not text.strip():
        raise TTSError("nothing to say")
    backend = pick_backend()
    if backend is None:
        raise TTSError(INSTALL_HINT)
    with tempfile.TemporaryDirectory(prefix="rfh-tts-") as tmp:
        aiff, wav = Path(tmp) / "l.aiff", Path(tmp) / "l.wav"
        with say_lock():
            if backend == "say":
                _run(["say", "-v", voice, "-r", str(int(rate)), "-o", str(aiff), "--", text])
                _run(["afconvert", "-f", "WAVE", "-d", f"LEI16@{RATE}", "-c", "1", str(aiff), str(wav)])
            elif backend == "sapi":
                exe = "powershell" if shutil.which("powershell") else "pwsh"
                _run(sapi_command(text, voice=voice, rate=rate, out=wav, exe=exe), env={**os.environ, "RFH_TEXT": text})
            else:
                _run(espeak_command(backend, text, voice=voice, rate=rate, out=wav))
        if backend == "say":
            with wave.open(str(wav), "rb") as w:
                if (w.getnchannels(), w.getsampwidth(), w.getframerate()) != (1, 2, RATE):
                    raise TTSError("converted audio is not 16 kHz mono 16-bit")
        return wav_to_pcm16k(wav)


def rms(pcm: bytes) -> float:
    samples = array("h")
    samples.frombytes(pcm[: len(pcm) // 2 * 2])
    if not samples:
        return 0.0
    return math.sqrt(sum(s * s for s in samples) / len(samples))
