"""Canned lines for the vendored driver.

The driver says lines by name through stim.load(name) and stim.text(name). A
LineBank answers both from lines rendered with `say`, installed for the length of
a run and then taken out again, so vendor/rf_sim/tools/sim/driver.py stays as
shipped.
"""
from __future__ import annotations

from contextlib import contextmanager
from typing import Callable, Dict, Iterable, Tuple

from . import tts

Bank = Dict[str, Tuple[bytes, str]]
DEFAULT_RATE = 180


def build_bank(script: Iterable[dict], *, render: Callable = None) -> Bank:
    render = render or (lambda text, voice, rate: tts.render_pcm(text, voice=voice, rate=rate))
    bank: Bank = {}
    for line in script:
        name, text = line["name"], (line.get("text") or "").strip()
        if not text:
            raise ValueError(f"line {name!r} has no text")
        if name in bank:
            raise ValueError(f"line {name!r} appears twice")
        bank[name] = (render(text, line["voice"], int(line.get("rate", DEFAULT_RATE))), text)
    return bank


@contextmanager
def installed(stim, bank: Bank):
    """Replace stim.load and stim.text with lookups into `bank`; restore on exit."""
    orig_load, orig_text = stim.load, stim.text
    stim.load = lambda name: bank[name][0]
    stim.text = lambda name: bank[name][1]
    try:
        yield
    finally:
        stim.load, stim.text = orig_load, orig_text


def steps_for(script: Iterable[dict], *, lead_in_s: float = 3, tail_s: float = 3) -> str:
    """The driver's own step syntax: room tone, each line in turn, room tone."""
    parts = [f"tone:{lead_in_s:g}"] + [f"say:{line['name']}" for line in script] + [f"tone:{tail_s:g}"]
    return ",".join(parts)
