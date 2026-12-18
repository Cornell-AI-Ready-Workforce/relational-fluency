import shutil
import sys

import pytest

from harness import tts

needs_say = pytest.mark.skipif(sys.platform != "darwin" or not shutil.which("say")
                               or not shutil.which("afconvert"), reason="macOS say needed")


@needs_say
def test_a_line_renders_to_16k_mono_pcm_that_is_not_silent():
    pcm = tts.render_pcm("Hello, thanks for calling.", voice="Samantha", rate=180)
    seconds = len(pcm) / tts.BYTES_PER_S
    assert 0.6 < seconds < 6.0, seconds
    assert tts.rms(pcm) > 200


@needs_say
def test_the_same_text_renders_to_the_same_length():
    a = tts.render_pcm("One two three.", voice="Samantha", rate=180)
    b = tts.render_pcm("One two three.", voice="Samantha", rate=180)
    assert len(a) == len(b)


def test_a_failed_render_is_an_error_not_a_silent_default(monkeypatch):
    def boom(*a, **k):
        raise tts.TTSError("no such voice")
    monkeypatch.setattr(tts, "_run", boom)
    with pytest.raises(tts.TTSError):
        tts.render_pcm("hi", voice="Nope", rate=180)


def test_empty_text_is_refused():
    with pytest.raises(tts.TTSError):
        tts.render_pcm("   ", voice="Samantha", rate=180)


def test_a_say_that_times_out_is_retried_once_then_reported_as_a_render_error(monkeypatch):
    """Seen with three runs rendering at once: say hung for 60 s and killed a run."""
    import subprocess
    from harness import tts
    calls = []

    def fake_run(cmd, **kw):
        calls.append(cmd)
        if len(calls) == 1:
            raise subprocess.TimeoutExpired(cmd, kw.get("timeout"))
        return subprocess.CompletedProcess(cmd, 0, "", "")

    monkeypatch.setattr(subprocess, "run", fake_run)
    tts._run(["say", "x"], timeout=1)
    assert len(calls) == 2
    calls.clear()
    monkeypatch.setattr(subprocess, "run", lambda cmd, **kw: (_ for _ in ()).throw(subprocess.TimeoutExpired(cmd, 1)))
    with pytest.raises(tts.TTSError, match="timed out"):
        tts._run(["say", "x"], timeout=1)


def test_the_speech_lock_is_held_exclusively_across_processes(tmp_path):
    import fcntl
    from harness import tts
    lock = tmp_path / "say.lock"
    with tts.say_lock(lock):
        f = open(lock, "w", encoding="utf-8")
        with pytest.raises(BlockingIOError):
            fcntl.flock(f, fcntl.LOCK_EX | fcntl.LOCK_NB)
        f.close()
    f = open(lock, "w", encoding="utf-8")
    fcntl.flock(f, fcntl.LOCK_EX | fcntl.LOCK_NB)      # free again
    f.close()
