"""Cost, measured. Only numbers the gateway, the voice service or the run
itself reported appear under "measured". Anything that could not be measured is
listed under "not_measured"; nothing is filled in from a price list.
"""
from __future__ import annotations

import time
from collections import Counter
from typing import Callable, List, Optional, Tuple


def settle(read: Callable[[], Optional[float]], *, interval: float = 15.0, max_wait: float = 120.0,
           sleep: Callable[[float], None] = time.sleep) -> Tuple[Optional[float], bool]:
    """Read a counter that the gateway updates in batches until two reads in a row
    agree. Returns (value, settled). A failed read (None) does not count."""
    waited, last = 0.0, None
    prev = read()
    while True:
        if prev is not None and prev == last:
            return prev, True
        if waited >= max_wait:
            return (prev if prev is not None else last), False
        sleep(interval)
        waited += interval
        last = prev if prev is not None else last
        prev = read()


def upstream_counts(events: List[dict]) -> dict:
    c = Counter(f"{e.get('upstream')}/{e.get('purpose')}" for e in events if e.get("type") == "upstream_attempt")
    return dict(c)


def character_text_chars(events: List[dict]) -> int:
    return sum(len(e.get("text") or "") for e in events if e.get("type") == "assistant_turn")


def _delta(a, b):
    return None if a is None or b is None else round(b - a, 8)


class Meter:
    def __init__(self):
        self.spend_before: Optional[float] = None
        self.spend_after: Optional[float] = None
        self.spend_settled: Optional[bool] = None
        self.voice_before: Optional[int] = None
        self.voice_after: Optional[int] = None
        self.persona: List[dict] = []

    def summary(self, *, events: List[dict], character_chars: int) -> dict:
        costs = [r.get("gateway_cost") for r in self.persona if r.get("gateway_cost") is not None]
        return {
            "measured": {
                "gateway_key_spend_usd": {
                    "before": self.spend_before, "after": self.spend_after,
                    "delta": _delta(self.spend_before, self.spend_after), "settled": self.spend_settled},
                "persona_llm": {
                    "calls": len(self.persona),
                    "input_tokens": sum(r.get("input_tokens") or 0 for r in self.persona),
                    "output_tokens": sum(r.get("output_tokens") or 0 for r in self.persona),
                    "gateway_reported_cost_usd": round(sum(costs), 8) if costs else None,
                    "retries": sum(max(0, (r.get("attempts") or 1) - 1) for r in self.persona)},
                "voice_characters": {
                    "before": self.voice_before, "after": self.voice_after,
                    "delta": _delta(self.voice_before, self.voice_after)},
            },
            "counted": {
                "server_upstream_calls": upstream_counts(events),
                "character_text_chars": character_chars,
            },
            "not_measured": [
                "tokens and price of the server's own gateway calls (speech-to-text, the character's reply, "
                "steering): the server records only that each call happened and how long it took, and this key "
                "may not read the gateway's spend logs",
                "the voice service's price per character: only the characters used are counted",
            ],
        }
