"""Canned lines are rendered with `say` and handed to the vendored driver
through its own stim.load / stim.text hooks, so driver.py stays as shipped."""
from types import SimpleNamespace

import pytest

from harness import linebank as LB


def fake_tts(text, voice, rate):
    return b"\x01\x02" * 1600


SCRIPT = [
    {"name": "l1", "text": "Hello, how can I help?", "voice": "Samantha"},
    {"name": "l2", "text": "Thanks, one moment.", "voice": "Samantha", "rate": 170},
]


def test_a_bank_holds_pcm_and_the_words_for_each_line():
    bank = LB.build_bank(SCRIPT, render=fake_tts)
    assert set(bank) == {"l1", "l2"}
    assert bank["l1"][1] == "Hello, how can I help?" and len(bank["l1"][0]) == 3200


def test_installing_a_bank_replaces_the_drivers_two_hooks_and_restores_them():
    stim = SimpleNamespace(load=lambda n: b"orig", text=lambda n: "orig")
    bank = LB.build_bank(SCRIPT, render=fake_tts)
    with LB.installed(stim, bank):
        assert stim.load("l1") == bank["l1"][0] and stim.text("l2") == "Thanks, one moment."
        with pytest.raises(KeyError):
            stim.load("nope")
    assert stim.load("l1") == b"orig" and stim.text("l1") == "orig"


def test_steps_put_room_tone_around_the_lines_in_the_drivers_own_syntax():
    steps = LB.steps_for(SCRIPT, lead_in_s=3, tail_s=3)
    assert steps == "tone:3,say:l1,say:l2,tone:3"


def test_a_script_with_a_duplicate_or_empty_line_is_rejected():
    with pytest.raises(ValueError):
        LB.build_bank(SCRIPT + [SCRIPT[0]], render=fake_tts)
    with pytest.raises(ValueError):
        LB.build_bank([{"name": "x", "text": " ", "voice": "Samantha"}], render=fake_tts)
